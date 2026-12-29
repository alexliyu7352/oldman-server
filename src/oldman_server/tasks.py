"""The background tasks of an application: app.tasks."""
from __future__ import annotations

from asyncio import (
    AbstractEventLoop,
    Future,
    Task,
    TimerHandle,
    current_task,
    get_running_loop,
    wait,
)
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from inspect import isawaitable, iscoroutine
from time import time
from typing import Any
from weakref import WeakSet

from oldman_server.exceptions import OldmanServerException
from oldman_server.log import error_logger, logger

# Seconds for the cleanup of tasks that a stop cancels only when its time for
# them is up.
_LATE_CLEANUP = 1.0

# The ended tasks of add_task(name=) that get_task() still finds: beyond this
# many entries they are dropped (Sanic keeps them until purge_tasks()).
_MAX_NAMED = 1000

_STOPPED = (
    "The server has stopped, and nothing waits for a task that starts now: "
    "await the function instead"
)

# The tasks that a stop has cancelled (cancel_once).
_cancelled: WeakSet[Task] = WeakSet()


def cancel_once(task: Task) -> None:
    """Cancel a task because the app stops, unless a stop has already: another
    cancellation would interrupt its cleanup. (Task.cancelling() does not tell:
    it counts one that the task took earlier, and went on after, as well.) One
    that an earlier run left behind, whose loop is closed, stays as it is."""
    if task not in _cancelled and not task.get_loop().is_closed():
        _cancelled.add(task)
        task.cancel()


@dataclass(slots=True, eq=False)
class _Persistent:
    """A task of TaskManager.add(), running or not."""

    name: str
    call: Callable[[], Awaitable[Any]]
    restart_delay: float
    max_restarts: int
    status: str = "stopped"
    restarts: int = 0
    started_at: float | None = None  # time.time(), for status()
    begun: float = 0.0  # the loop's time
    task: Task | None = None
    timer: TimerHandle | None = None
    waits: bool = True  # for the server to start
    passing: bool = False  # added while the application ran: gone with the run
    # Counts start(), stop() and remove(): of several at once, the last counts.
    turn: int = field(default=0, repr=False)

    def alive(self) -> bool:
        return self.task is not None and not self.task.done()

    def halt(self) -> Task | None:
        """Cancel it, or its coming restart. The task to wait for, if any."""
        self.waits = False
        self.status = "stopped"  # so its end is no reason to start it again
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if not self.alive():
            return None
        cancel_once(self.task)
        return self.task


class TaskManager:
    """The background tasks of an application, as `app.tasks`.

    `spawn()` runs a coroutine function once. `add()` keeps one running for as
    long as the server does. The manager holds every task until it ends, logs
    the failures (and dispatches `server.exception.report`), and ends the tasks
    when the server stops: after the last request, before the
    `after_server_stop` listeners. Those of `spawn()`, and the signal handlers
    that `app.dispatch()` runs in the background, may finish first, within
    `GRACEFUL_SHUTDOWN_TIMEOUT`; the others are cancelled.

    Each worker process has its own tasks. All methods belong to the event
    loop's thread.

    Iterating gives the tasks that run, and those of `app.add_task(name=...)`
    that have ended and that `app.get_task()` still finds.
    """

    def __init__(
        self,
        report: Callable[[Exception], Awaitable[Any]] | None = None,
    ) -> None:
        self._report = report
        self._persistent: dict[str, _Persistent] = {}
        self._once: dict[str, Task] = {}
        self._dispatched: set[Task] = set()  # app.dispatch()'s
        # app.add_task()'s: those that run, and by name.
        self._added: set[Task] = set()
        self._named: dict[str, Task] = {}
        self._max_named = _MAX_NAMED
        self._doubled: set[str] = set()  # names warned about in _hold()
        self._spawned = 0  # makes the names
        # The loop of the application's run, from its start until its stop has
        # ended the tasks; and that of a run whose tasks have ended: nothing
        # would wait for one that starts there now.
        self._opened: AbstractEventLoop | None = None
        self._ended: AbstractEventLoop | None = None
        # The server has started: add() starts its task at once.
        self._serving = False
        # Its stop has cancelled the tasks of add(): none starts again.
        self._stopping = False
        # The application's further addresses (_share()): done when their
        # requests have ended, and what they wait for then.
        self._shared: dict[Future, Future] = {}

    def __iter__(self) -> Iterator[Task]:
        return iter(
            dict.fromkeys(
                (
                    *self._named.values(),
                    *self._added,
                    *self._once.values(),
                    *self._dispatched,
                    *(
                        record.task
                        for record in self._persistent.values()
                        if record.task is not None
                    ),
                )
            )
        )

    # -------------------------------------------------------------------- #
    # Tasks that run once
    # -------------------------------------------------------------------- #

    def spawn(
        self,
        func: Callable[..., Awaitable[Any]],
        *args: Any,
        name: str | None = None,
        **kwargs: Any,
    ) -> Task[Any]:
        """Run `func(*args, **kwargs)` in the background, once.

        When the server stops, the task may finish, within
        `GRACEFUL_SHUTDOWN_TIMEOUT`.

        Args:
            func (Callable): The coroutine function; not a coroutine.
            name (str, optional): The task's name; made from the function's by
                default.

        Returns:
            Task: The task, for its result. It need not be kept.

        Raises:
            RuntimeError: Outside the event loop, or when the server's stop
                has ended the tasks.
            ValueError: A task of this name runs.
        """
        self._check_function(func)
        loop = self._running_loop()
        if name is None:
            self._spawned += 1
            name = f"{getattr(func, '__name__', 'task')}-{self._spawned}"
        self._check_name(name)
        # Called here: wrong arguments raise where they are given.
        awaitable = func(*args, **kwargs)
        if not isawaitable(awaitable):
            raise TypeError(f"{func!r} is not a coroutine function")
        task = loop.create_task(
            self._run(name, lambda: awaitable), name=name
        )
        self._once[name] = task
        task.add_done_callback(partial(self._once_ended, name, awaitable))
        return task

    def _once_ended(self, name: str, awaitable: Any, task: Task) -> None:
        if self._once.get(name) is task:
            del self._once[name]
        if iscoroutine(awaitable):
            awaitable.close()  # cancelled before it began
        if not task.cancelled():
            task.exception()  # it has been logged

    # -------------------------------------------------------------------- #
    # Tasks that run as long as the server
    # -------------------------------------------------------------------- #

    def add(
        self,
        name: str,
        func: Callable[..., Awaitable[Any]],
        *args: Any,
        restart_delay: float = 30,
        max_restarts: int = -1,
        **kwargs: Any,
    ) -> None:
        """Keep `func(*args, **kwargs)` running while the server does.

        It starts with the server, after the `before_server_start` listeners,
        or at once if the server runs already. Whenever it ends, by an error or
        not, it is started again. Added before the application runs, it is
        there in each of its runs, otherwise in this one.

        Args:
            name (str): The task's name.
            func (Callable): The coroutine function; not a coroutine.
            restart_delay (float): The least time between two starts, in
                seconds: a function that returns runs at this interval.
            max_restarts (int): How many times it is started again; -1 for no
                limit.

        Raises:
            ValueError: There is a task of this name already.
        """
        self._check_function(func)
        self._check_name(name)
        loop = self._running_loop() if self._serving else None
        self._persistent[name] = record = _Persistent(
            name, partial(func, *args, **kwargs), restart_delay, max_restarts
        )
        with suppress(RuntimeError):
            record.passing = get_running_loop() is self._opened
        if loop is not None:
            self._launch(record, loop)

    async def start(self, name: str) -> None:
        """Start a task of `add()` that does not run, or start it afresh if it
        does. Its count of restarts begins again."""
        record = self._find(name)
        loop = self._running_loop()
        if self._stopping:
            raise RuntimeError(_STOPPED)
        if record.alive() and record.task is current_task():
            raise RuntimeError(
                "A task cannot start itself afresh: it is started again when "
                "it returns"
            )
        latest = await self._halt(record)
        if latest and not self._stopping and loop is not self._ended:
            record.restarts = 0
            self._launch(record, loop)

    async def stop(self, name: str) -> None:
        """Cancel a task of `add()` and wait until it has ended. It stays
        known, for `start()`; the next run of the server starts it again.

        It is cancelled once, so that nothing interrupts its cleanup: a
        function that goes on after `CancelledError` holds this up."""
        await self._halt(self._find(name))

    async def remove(self, name: str) -> None:
        """Stop a task of `add()` and forget it."""
        record = self._find(name)
        if await self._halt(record):
            del self._persistent[name]
            if record.alive():  # it removes itself, and has yet to end
                self._hold(record.task, None)

    async def _halt(self, record: _Persistent) -> bool:
        """Wait until the task has ended, unless it is the caller. False if
        another start(), stop() or remove() has come meanwhile: the last one
        counts."""
        ending = record.halt()
        record.turn = turn = record.turn + 1
        if ending is not None and ending is not current_task():
            await wait([ending])
        return record.turn == turn

    def status(self) -> dict[str, dict[str, Any]]:
        """The tasks of `add()`, by name.

        For each: `status` (`running`; `restarting`: waiting for its next
        start; `stopped`; `completed` or `failed`: it has ended and
        `max_restarts` is used up), `restarts` and `started_at` (the time of
        its last start, None before the first).
        """
        return {
            record.name: {
                "status": record.status,
                "restarts": record.restarts,
                "started_at": record.started_at,
            }
            for record in self._persistent.values()
        }

    def _find(self, name: str) -> _Persistent:
        try:
            return self._persistent[name]
        except KeyError:
            raise OldmanServerException(
                f'Task named "{name}" not found.'
            ) from None

    @staticmethod
    def _check_function(func: Any) -> None:
        if not callable(func):
            raise TypeError(
                "A coroutine function and its arguments are expected, "
                f"not {func!r}"
            )

    def _check_name(self, name: str) -> None:
        other = self._once.get(name)
        if name in self._persistent or (
            other is not None and not other.done()
        ):
            raise ValueError(f"There is a task named {name!r} already")

    def _running_loop(self) -> AbstractEventLoop:
        """The loop, for a task that starts now."""
        try:
            loop = get_running_loop()
        except RuntimeError:
            raise RuntimeError(
                "A task starts on the running event loop only: use "
                "app.tasks.add() before the server runs, and "
                "loop.call_soon_threadsafe() in another thread"
            ) from None
        if loop is self._ended:
            raise RuntimeError(_STOPPED)
        return loop

    def _launch(self, record: _Persistent, loop: AbstractEventLoop) -> None:
        record.timer = None
        record.waits = False
        record.status = "running"
        record.started_at = time()
        record.begun = loop.time()
        record.task = loop.create_task(
            self._run(record.name, record.call), name=record.name
        )
        record.task.add_done_callback(partial(self._persistent_ended, record))

    def _persistent_ended(self, record: _Persistent, task: Task) -> None:
        error = None if task.cancelled() else task.exception()
        if record.task is not task:
            return
        record.task = None
        if record.status != "running":  # stop(), or the server's
            return
        if error is not None and not isinstance(error, Exception):
            record.status = "failed"  # sys.exit(): the server ends with it
            return
        if 0 <= record.max_restarts <= record.restarts:
            failed = error is not None or task.cancelled()
            record.status = "failed" if failed else "completed"
            if record.max_restarts:
                error_logger.error(
                    "Task %s has ended and is not started again: "
                    "max_restarts (%s) is used up",
                    record.name,
                    record.max_restarts,
                )
            return
        record.restarts += 1
        record.status = "restarting"
        loop = task.get_loop()
        delay = max(0, record.begun + record.restart_delay - loop.time())
        record.timer = loop.call_later(delay, self._launch, record, loop)
        logger.debug("Task %s starts again in %.1f s", record.name, delay)

    async def _run(
        self, name: str, call: Callable[[], Awaitable[Any]]
    ) -> Any:
        try:
            return await call()
        except Exception as error:
            error_logger.exception("Task %s failed", name)
            if self._report is not None:
                await self._report(error)
            raise

    # -------------------------------------------------------------------- #
    # Those of app.dispatch() and app.add_task()
    # -------------------------------------------------------------------- #

    def _hold_dispatched(self, task: Task) -> None:
        """The handlers of a signal: held while they run, and when the server
        stops they may finish, as a task of spawn()."""
        self._dispatched.add(task)
        task.add_done_callback(self._dispatched.discard)

    def _hold(self, task: Task, name: str | None) -> None:
        """A task of app.add_task(): held while it runs, cancelled when the
        server stops."""
        self._added.add(task)
        task.add_done_callback(self._added.discard)
        if not name:
            return
        other = self._named.get(name)
        if (
            other is not None
            and other is not task
            and not other.done()
            and name not in self._doubled
        ):
            self._doubled.add(name)
            error_logger.warning(
                "app.add_task(): a task named %s runs already; get_task() and "
                "cancel_task() now find the new one",
                name,
            )
        if len(self._named) >= self._max_named:
            self._purge()
            self._max_named = max(_MAX_NAMED, 2 * len(self._named))
        self._named[name] = task

    def _purge(self) -> None:
        for name in [n for n, task in self._named.items() if task.done()]:
            del self._named[name]
        self._doubled.intersection_update(self._named)

    # -------------------------------------------------------------------- #
    # The server's run
    # -------------------------------------------------------------------- #

    def _open(self) -> None:
        """A run of the application begins. The tasks that an earlier one left
        behind are gone with its loop, and those it had added with it."""
        loop = get_running_loop()
        if loop is self._opened:
            return  # another server of the same run (app.create_server())
        self._opened, self._ended = loop, None
        self._serving = self._stopping = False
        gone = {task for task in self if task.get_loop().is_closed()}
        self._added -= gone
        self._dispatched -= gone
        for name in [n for n, task in self._once.items() if task in gone]:
            del self._once[name]
        for drained in list(self._shared):
            if drained.get_loop().is_closed():
                del self._shared[drained]
        for name, record in list(self._persistent.items()):
            if record.passing:
                del self._persistent[name]
                continue
            if record.timer is not None:  # that run had no stop
                record.timer.cancel()
                record.timer = None
            if record.task in gone:
                record.task = None
            if not record.alive():
                record.status = "stopped"
                record.waits = True

    def _serve(self) -> None:
        """The server starts to serve: so do the tasks of add()."""
        self._serving = True
        loop = get_running_loop()
        for record in list(self._persistent.values()):
            if record.waits:
                record.restarts = 0
                self._launch(record, loop)

    def _share(self) -> Callable[[], Future]:
        """A further address of the application serves. Its requests use the
        tasks as well, which end with the server that started the application:
        _end() waits until this has been called, when they have ended, and
        what it gives is done once the tasks have."""
        loop = get_running_loop()
        drained, over = loop.create_future(), loop.create_future()
        self._shared[drained] = over

        def leave() -> Future:
            drained.set_result(None)
            return over

        return leave

    async def _end(
        self,
        timeout: float,
        finish: float | None = None,
        keep: Task | None = None,
    ) -> None:
        """End the tasks, except those of the servers, `keep` and the caller's,
        with those they start meanwhile: the app stops, or its start has
        failed.

        Those of spawn() and dispatch() may go on for `finish` seconds
        (`timeout` by default), the others are cancelled at once. Those still
        running after `timeout` seconds are left behind, with a warning."""
        loop = get_running_loop()
        if loop is self._ended:
            return
        until = loop.time() + (timeout if finish is None else finish)
        try:
            if self._shared:
                await wait(self._shared)
            await self._end_all(loop, timeout, until, (keep, current_task()))
        finally:
            for over in self._shared.values():
                if not over.done():
                    over.set_result(None)
            self._shared.clear()
            self._purge()
            self._serving = self._stopping = False
            self._opened, self._ended = None, loop

    async def _end_all(
        self,
        loop: AbstractEventLoop,
        timeout: float,
        until: float,
        kept: tuple[Task | None, ...],
    ) -> None:
        end = loop.time() + timeout
        self._serving, self._stopping = False, True
        for record in self._persistent.values():
            record.halt()

        def running() -> list[Task]:
            return [
                task
                for task in self
                if not task.done()
                and task not in kept
                and task.get_name() != "RunServer"
                and task.get_loop() is loop  # else an earlier run's
            ]

        def finishing() -> set[Task]:
            return self._dispatched.union(self._once.values()).intersection(running())

        async def settle(until: float, all_of_them: bool) -> None:
            while tasks := running():
                spared = set() if all_of_them else finishing()
                for task in tasks:
                    if task not in spared:
                        cancel_once(task)
                await wait(tasks, timeout=max(until - loop.time(), 0))
                if loop.time() >= until:
                    break

        def names(tasks) -> str:
            return ", ".join(sorted(task.get_name() for task in tasks))

        if tasks := finishing():
            logger.info(
                "Waiting up to %.0f s for tasks to finish: %s",
                max(until - loop.time(), 0),
                names(tasks),
            )
        await settle(until, all_of_them=False)
        if tasks := finishing():
            error_logger.warning(
                "Tasks cancelled before they finished: %s", names(tasks)
            )
            end = max(end, loop.time() + _LATE_CLEANUP)
        await settle(end, all_of_them=True)
        if tasks := running():
            error_logger.warning(
                "Tasks still running after they were cancelled: %s",
                names(tasks),
            )
