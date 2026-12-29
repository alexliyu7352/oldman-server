from __future__ import annotations

import os

from collections.abc import Iterable, MutableMapping
from contextlib import suppress
from enum import IntEnum, auto
from itertools import chain, count
from multiprocessing import active_children
from multiprocessing.connection import Connection
from multiprocessing.context import BaseContext
from random import choice
from signal import SIGINT, SIGTERM, Signals
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, Callable

from oldman_server.compat import OS_IS_WINDOWS
from oldman_server.exceptions import ServerKilled
from oldman_server.log import error_logger, logger
from oldman_server.worker.constants import RestartOrder
from oldman_server.worker.process import ProcessState, Worker, WorkerProcess
from oldman_server.worker.restarter import Restarter
from oldman_server.worker.state import signal_here

if TYPE_CHECKING:
    from oldman_server.worker.health import Watch


SIGKILL: int
if not OS_IS_WINDOWS:
    from signal import SIGKILL
else:
    SIGKILL = SIGINT


def _how_it_ended(exitcode: int | None) -> str:
    if exitcode is not None and exitcode < 0:
        with suppress(ValueError):  # a signal without a name
            return Signals(-exitcode).name
    return f"exit code {exitcode}"


class MonitorCycle(IntEnum):
    BREAK = auto()
    CONTINUE = auto()


class WorkerManager:
    """Manage all of the processes.

    This class is used to manage all of the processes. It is instantiated
    by the application when in multiprocess mode (which is OOTB default) and is used
    to start, stop, and restart the worker processes.

    You can access it to interact with it **ONLY** when on the main process.

    Therefore, you should really only access it from within the
    `main_process_ready` event listener.

    ```python
    from oldman_server import OldmanServer

    app = OldmanServer("MyApp")

    @app.main_process_ready
    async def ready(app: OldmanServer, _):
        app.manager.manage("MyProcess", my_process, {"foo": "bar"})
    ```
    """

    THRESHOLD = 300  # == 30 seconds
    MAIN_NAME = "Oldman-Main"
    # A server worker that ends is replaced at once; if its replacement ends
    # too, that one after 1 s, then 2 s, 4 s and so on up to REPLACE_DELAY_MAX,
    # until one has served for REPLACE_STEADY seconds.
    REPLACE_DELAY_MAX = 30.0
    REPLACE_STEADY = 60.0

    def __init__(
        self,
        number: int,
        serve: Callable[..., Any],
        server_settings: dict[str, Any],
        context: BaseContext,
        monitor_pubsub: tuple[Connection[Any, Any], Connection[Any, Any]],
        worker_state: MutableMapping[str, Any],
        stop_timeout: float = 35.0,
        health: Watch | None = None,
    ):
        self.num_server = number
        # How long cleanup() waits for the processes to stop before killing
        # those still running: as long as a worker's graceful stop can take
        # (serve() passes it from GRACEFUL_SHUTDOWN_TIMEOUT).
        self.stop_timeout = stop_timeout
        self.context = context
        self.transient: dict[str, Worker] = {}
        self.durable: dict[str, Worker] = {}
        self.restarter = Restarter()
        self.monitor_publisher, self.monitor_subscriber = monitor_pubsub
        self.worker_state = worker_state
        self.worker_state[self.MAIN_NAME] = {"pid": self.pid}
        self._shutting_down = False
        # Set by a stop signal; the main thread begins the shutdown at its
        # next monitoring step (_shutdown_if_requested).
        self._stop_requested = False
        self._serve = serve
        self._server_settings = server_settings
        # WORKER_HEALTH_TIMEOUT (oldman_server.worker.health): the heartbeat
        # table the server workers write; None when it is off.
        self.health = health
        self._server_count = count()
        # Those of the workers that shutdown_server() stopped, until they end.
        self._leaving: list[WorkerProcess] = []

        if number == 0:
            raise RuntimeError("Cannot serve with no workers")

        for _ in range(number):
            self.create_server()

        signal_here(self.shutdown_signal, SIGINT, SIGTERM)

    def manage(
        self,
        name: str,
        func: Callable[..., Any],
        kwargs: dict[str, Any],
        transient: bool = False,
        restartable: bool | None = None,
        tracked: bool = True,
        auto_start: bool = True,
        workers: int = 1,
        ident: str = "",
        slot: int | None = None,
    ) -> Worker:
        """Instruct the worker manager to manage a custom process.

        Args:
            name (str): A name for the worker process
            func (Callable[..., Any]): The function to call in the background process
            kwargs (Dict[str, Any]): Arguments to pass to the function
            transient (bool, optional): Whether to mark the process as transient. If `True`
                then the Worker Manager will restart the process along
                with any global restart (ex: auto-reload), defaults to `False`
            restartable (Optional[bool], optional): Whether to mark the process as restartable. If
                `True` then the Worker Manager will be able to restart the process
                if prompted. If `transient=True`, this property will be implied
                to be `True`, defaults to `None`
            tracked (bool, optional): Whether to track the process after completion,
                defaults to `True`
            auto_start (bool, optional): Whether to start the process immediately, defaults to `True`
            workers (int, optional): The number of worker processes to run. Defaults to `1`.
            ident (str, optional): The identifier for the worker. If not provided, the name
                passed will be used. Defaults to `""`.

        Returns:
            Worker: The Worker instance
        """  # noqa: E501
        if name in self.transient or name in self.durable:
            raise ValueError(f"Worker {name} already exists")
        restartable = restartable if restartable is not None else transient
        if transient and not restartable:
            raise ValueError(
                "Cannot create a transient worker that is not restartable"
            )
        container = self.transient if transient else self.durable
        worker = Worker(
            ident or name,
            name,
            func,
            kwargs,
            self.context,
            self.worker_state,
            workers,
            restartable,
            tracked,
            auto_start,
            slot,
        )
        container[worker.name] = worker
        return worker

    def create_server(self) -> Worker:
        """Create a new server process.

        Returns:
            Worker: The Worker instance
        """
        server_number = next(self._server_count)
        # The lowest number no current server worker has: what the native
        # host's CPU groups, accept turns and NATIVE_WORKER_LISTEN go by, so
        # they stay 0..n-1 through scaling (the name's count keeps growing).
        taken = {worker.slot for worker in self.transient.values()}
        slot = next(number for number in count() if number not in taken)
        return self.manage(
            f"{WorkerProcess.SERVER_LABEL}-{server_number}",
            self._serve,
            self._server_settings,
            transient=True,
            restartable=True,
            ident=f"{WorkerProcess.SERVER_IDENTIFIER}{server_number:2}",
            slot=slot,
        )

    def shutdown_server(self, name: str | None = None) -> None:
        """Shutdown a server process.

        Args:
            name (Optional[str], optional): The name of the server process to shutdown.
                If `None` then a random server will be chosen. Defaults to `None`.
        """  # noqa: E501
        if not name:
            servers = [
                worker
                for worker in self.transient.values()
                if worker.name.startswith(WorkerProcess.SERVER_LABEL)
            ]
            if not servers:
                error_logger.error(
                    "Server shutdown failed because a server was not found."
                )
                return
            # First one that has ended and waits for its replacement.
            ended = [
                worker
                for worker in servers
                if not any(process.is_alive() for process in worker.processes)
            ]
            worker = choice(ended or servers)  # nosec B311
        else:
            worker = self.transient[name]

        for process in worker.processes:
            process.terminate()

        self._leaving.extend(worker.processes)
        del self.transient[worker.name]

    def run(self):
        """Run the worker manager."""
        self.start()
        self.monitor()
        self.join()
        self.terminate()
        self.cleanup()

    def start(self):
        """Start the worker processes: none once a stop was requested."""
        for worker in self.workers:
            for process in worker.processes:
                if not worker.auto_start:
                    process.set_state(ProcessState.NONE, True)
                    continue
                if self._stop_requested:
                    return
                process.start()

    def join(self):
        """Join the worker processes."""
        logger.debug("Joining processes", extra={"verbosity": 1})
        joined = set()
        for process in self.processes:
            logger.debug(
                f"Found {process.pid} - {process.state.name}",
                extra={"verbosity": 1},
            )
            if process.state < ProcessState.JOINED:
                logger.debug(f"Joining {process.pid}", extra={"verbosity": 1})
                joined.add(process.pid)
                process.join()
        if joined:
            self.join()

    def terminate(self):
        """Terminate the worker processes."""
        if not self._shutting_down:
            for process in self.processes:
                process.terminate()

    def cleanup(self):
        """Wait up to stop_timeout in all for the processes to end, kill
        those still running (a worker stuck in code that does not await: a
        stop cancels a start at its next await), then drop their state."""
        processes = [*self.processes, *self._leaving]
        deadline = monotonic() + self.stop_timeout
        while monotonic() < deadline and not all(
            process.stopped() for process in processes
        ):
            sleep(0.1)
        for process in processes:
            if not process.stopped():
                error_logger.warning(
                    "%s [%s] did not stop within %ss of the shutdown: killing it",
                    process.name, process.pid, self.stop_timeout,
                )
                process.kill()
        for process in processes:
            process.exit(1.0)

    def restart(
        self,
        process_names: list[str] | None = None,
        restart_order=RestartOrder.SHUTDOWN_FIRST,
        **kwargs,
    ):
        """Restart the worker processes.

        Args:
            process_names (Optional[List[str]], optional): The names of the processes to restart.
                If `None` then all processes will be restarted. Defaults to `None`.
            restart_order (RestartOrder, optional): The order in which to restart the processes.
                Defaults to `RestartOrder.SHUTDOWN_FIRST`.
        """  # noqa: E501
        self.restarter.restart(
            transient_processes=list(self.transient_processes),
            durable_processes=list(self.durable_processes),
            process_names=process_names,
            restart_order=restart_order,
            **kwargs,
        )

    def scale(self, num_worker: int):
        if num_worker <= 0:
            raise ValueError("Cannot scale to 0 workers.")

        change = num_worker - self.num_server
        if change == 0:
            logger.info(
                f"No change needed. There are already {num_worker} workers."
            )
            return

        logger.info(f"Scaling from {self.num_server} to {num_worker} workers")
        if change > 0:
            for _ in range(change):
                worker = self.create_server()
                for process in worker.processes:
                    process.start()
        else:
            for _ in range(abs(change)):
                self.shutdown_server()
        self.num_server = num_worker

    def monitor(self):
        """Monitor the worker processes.

        First, wait for all of the workers to acknowledge that they are ready.
        Then, wait for messages from the workers. If a message is received
        then it is processed and the state of the worker is updated.

        Also used to restart, shutdown, and scale the workers.

        Raises:
            ServerKilled: Raised when a worker fails to come online.
        """
        try:
            self.wait_for_ack()
        except InterruptedError:  # Ctrl+C, which has requested the stop
            if not OS_IS_WINDOWS:
                raise
        while not self._shutdown_if_requested():
            try:
                cycle = self._poll_monitor()
                if cycle is MonitorCycle.BREAK:
                    break
                elif cycle is MonitorCycle.CONTINUE:
                    continue
                self._sync_states()
                self._check_starts()
                self._check_health()
                self._replace_ended()
                self._cleanup_non_tracked_workers()
                self._drop_left()
                # Reaps every child that has ended: also those a restart or a
                # smaller scale left, which are in no worker any more.
                active_children()
            except InterruptedError:
                if not OS_IS_WINDOWS:
                    raise

    def wait_for_ack(self):  # no cov
        """Wait for all of the workers to acknowledge that they are ready."""
        misses = 0
        message = (
            "It seems that one or more of your workers failed to come "
            "online in the allowed time. oldman-server is shutting down to avoid a "
            f"deadlock. The current threshold is {self.THRESHOLD / 10}s. "
            "If startup legitimately takes longer, raise "
            "WorkerManager.THRESHOLD (in units of 0.1 s)."
        )
        while not self._all_workers_ack():
            if self._shutdown_if_requested():
                return
            if self.monitor_subscriber.poll(0.1):
                monitor_msg = self.monitor_subscriber.recv()
                if not isinstance(monitor_msg, str) or not monitor_msg.startswith(
                    ("__TERMINATE_EARLY__", "__STARTUP_FAILED__")
                ):
                    self.monitor_publisher.send(monitor_msg)
                    continue
                misses = self.THRESHOLD
                message = (
                    "One of your worker processes terminated before startup "
                    "was completed. Please solve any errors experienced "
                    "during startup. If you do not see an exception traceback "
                    "in your error logs, try running the server in a single "
                    "process with app.run(single_process=True). "
                    "Once you are confident that the server is able to start "
                    "without errors you can switch back to multiprocess mode."
                )
            misses += 1
            if misses > self.THRESHOLD:
                error_logger.error(
                    "Not all workers acknowledged a successful startup. "
                    "Shutting down.\n\n" + message
                )
                self.kill()

    @property
    def workers(self) -> list[Worker]:
        """Get all of the workers."""
        return list(self.transient.values()) + list(self.durable.values())

    @property
    def all_workers(self) -> Iterable[tuple[str, Worker]]:
        return chain(self.transient.items(), self.durable.items())

    @property
    def processes(self):
        """Get all of the processes."""
        for worker in self.workers:
            for process in worker.processes:
                if not process.pid:
                    continue
                yield process

    @property
    def transient_processes(self):
        """Get all of the transient processes."""
        for worker in self.transient.values():
            yield from worker.processes

    @property
    def durable_processes(self):
        for worker in self.durable.values():
            yield from worker.processes

    def kill(self):
        """Kill the worker processes, then raise ServerKilled.

        Worker processes share the main process's group, so killing their
        group would kill the main process too, before its own
        shutdown: only a worker that leads a group of its own has the group
        killed. The main process then stops as usual and exits with 1.
        """
        # (The pid of one that has ended may be another process's by now.)
        processes = [
            process
            for worker in chain(self.processes, self._leaving)
            for process in (worker, *worker.previous)
            if process.is_alive()
        ]
        if OS_IS_WINDOWS:
            # No process groups there; os.kill terminates the process.
            for process in processes:
                logger.info("Killing %s [%s]", process.name, process.pid)
                with suppress(OSError):
                    os.kill(process.pid, SIGTERM)
            raise ServerKilled
        own_group = os.getpgrp()
        for process in processes:
            logger.info("Killing %s [%s]", process.name, process.pid)
            with suppress(ProcessLookupError):
                try:
                    group = os.getpgid(process.pid)
                except OSError:
                    group = own_group
                if group == own_group:
                    os.kill(process.pid, SIGKILL)
                else:
                    os.killpg(group, SIGKILL)
        raise ServerKilled

    def shutdown_signal(self, signal, frame):
        """Handle a stop signal: request the shutdown, which the main thread
        begins at its next monitoring step. A second signal kills the
        workers."""
        if self._stop_requested or self._shutting_down:
            logger.info("Shutdown interrupted. Killing.")
            with suppress(ServerKilled):
                self.kill()
            return

        logger.info("Received signal %s. Shutting down.", Signals(signal).name)
        # Only the request. Stopping the processes from here would stop those
        # that exist now, while the main thread this interrupted may be
        # creating one (a restart, scaling, a managed process) that nothing
        # would stop, and that join() then waits for forever. It may also be
        # inside a call to the shared worker state, whose reply a call of the
        # handler's own would take.
        self._stop_requested = True

    def _shutdown_if_requested(self) -> bool:
        """Whether the manager is shutting down, beginning the shutdown a stop
        signal requested. Called on the main thread between messages: the
        shutdown comes after any restart, scaling or new process it was in
        the middle of, covers every process that exists, and none is created
        after it."""
        if self._stop_requested and not self._shutting_down:
            self.shutdown()
        return self._shutting_down

    def shutdown(self):
        """Shutdown the worker manager: stop every process, including one a
        zero-downtime restart keeps until its replacement acknowledges."""
        self._shutting_down = True
        for process in self.processes:
            process.terminate()

    def remove_worker(self, worker: Worker) -> None:
        if worker.tracked:
            error_logger.error(
                f"Worker {worker.name} is tracked and cannot be removed."
            )
            return
        if worker.has_alive_processes():
            error_logger.error(
                f"Worker {worker.name} has alive processes and cannot be "
                "removed."
            )
            return
        self.transient.pop(worker.name, None)
        self.durable.pop(worker.name, None)
        for process in worker.processes:
            self.worker_state.pop(process.name, None)
        logger.info("Removed worker %s", worker.name)
        del worker

    @property
    def pid(self):
        """Get the process ID of the main process."""
        return os.getpid()

    def _all_workers_ack(self):
        # A worker a stop signal reached while it started exits cleanly
        # without acknowledging: stopped, not failed, and not waited for.
        workers = [process for process in self.processes if process.slot is not None]
        return len(workers) == self.num_server and all(
            process.acknowledged
            or (not process.is_alive() and process.exitcode == 0)
            for process in workers
        )

    def _sync_states(self):
        """Note which processes have started or ended. Their shared state is
        for app.m.workers: a worker that sets a value of its own at the same
        time writes an older state (and pid) back, which is put right here."""
        for process in self.processes:
            try:
                shown = self.worker_state[process.name]
            except KeyError:
                process.set_state(ProcessState.TERMINATED, True)
                continue
            # Skip state sync if process is restarting to avoid race condition
            if process.state == ProcessState.RESTARTING:
                continue
            state = process.state
            if not process.is_alive():
                acked = process.acknowledged
                if process.slot is not None and (
                    acked or process.replace_delay is not None
                ):
                    # Not when it is part of the service's stop: a signal
                    # reaches the workers too, and app.stop() has sent its
                    # message before the worker ends.
                    if not self._stop_requested and not self.monitor_subscriber.poll():
                        self._plan_replacement(process, acked)
                    continue
                state = (
                    ProcessState.FAILED if process.exitcode else ProcessState.COMPLETED
                )
            elif process.acknowledged and state < ProcessState.ACKED:
                state = ProcessState.ACKED
                process.stop_previous()
            if process.state is not state or (
                shown.get("state"), shown.get("pid")
            ) != (state.name, process.pid):
                process.set_state(state, True)

    def _plan_replacement(self, process: WorkerProcess, acked: bool = True) -> None:
        """Have _replace_ended() start a server worker again, which ended or
        was killed though nothing asked it to stop. One that fails as it first
        starts, or in a restart that was asked for, does not come here: it
        would fail again until the program is mended."""
        now = monotonic()
        if process.replace_delay is None or (
            acked and now - process.replace_at >= self.REPLACE_STEADY
        ):
            delay = 0.0
        else:
            delay = min(2 * process.replace_delay or 1.0, self.REPLACE_DELAY_MAX)
        logger.warning(
            "%s [%s] ended unexpectedly (%s): its replacement starts in %gs",
            process.name, process.pid, _how_it_ended(process.exitcode), delay,
        )
        process.set_state(ProcessState.RESTARTING, True)
        process.replace_delay = delay
        process.replace_at = now + delay

    def _replace_ended(self) -> None:
        """Start the replacements that are due, through the restart path of
        app.m.restart(): of the same name and worker number."""
        for process in list(self.transient_processes):
            if self._stop_requested:
                return
            if (
                process.state is ProcessState.RESTARTING
                and monotonic() >= process.replace_at
            ):
                delay, ended = process.replace_delay, process._current_process
                try:
                    # Not a reason to stop one that a zero-downtime restart
                    # has kept: it serves until this one does.
                    self.restart([process.name], RestartOrder.STARTUP_FIRST)
                except InterruptedError:  # the stop, on Windows
                    raise
                except Exception:
                    # Too little memory or too many processes, say, which may
                    # be what ended the worker. Raised, it would end the others.
                    error_logger.exception(
                        "The replacement of %s could not be started", process.name
                    )
                    process._current_process = ended
                    process.replace_delay = delay
                    self._plan_replacement(process, False)
                else:
                    process.replace_delay = delay

    def _check_starts(self) -> None:
        """Look for server workers that have not acknowledged their start
        within THRESHOLD, which is also the limit for the start of the service.
        The replacement of a worker that ended is killed and tried again, as
        one that fails: nobody watches it, and what it hangs on (a connection
        to a database that does not answer, say) may work the next time. One
        that somebody has asked for is logged and left alone: it may only be
        slow."""
        if self._stop_requested:
            return
        for process in list(self.transient_processes):
            # Longer with each try: under the load that ended the worker, the
            # start may take longer than it does for the service.
            limit = self.THRESHOLD / 10 + (process.replace_delay or 0)
            if (
                process.slot is None
                or process.state not in (ProcessState.STARTING, ProcessState.STARTED)
                or process.started_at is None
                or monotonic() - process.started_at <= limit
            ):
                continue
            if process.replace_delay is not None:
                logger.warning(
                    "%s [%s] has not started within %gs: killing it",
                    process.name, process.pid, limit,
                )
                process.kill_now()
                self._plan_replacement(process, False)
                continue
            process.started_at = None  # logged once
            error_logger.error(
                "%s [%s] has not started within %gs. A process that it is to "
                "replace with zero downtime has not been stopped. If its start "
                "takes longer, raise WorkerManager.THRESHOLD (in units of 0.1 s).",
                process.name, process.pid, limit,
            )

    def _check_health(self) -> None:
        """Kill every acknowledged server worker whose event loop has been
        silent past WORKER_HEALTH_TIMEOUT, after it has written its threads'
        stacks to its stderr, and have it replaced as one that ended
        (_plan_replacement). Not a graceful stop: its loop has been blocked
        longer than the timeout, every request on it is stalled, and with
        shard threads of its own it would keep taking connections that it
        never answers. Workers still starting or restarting are not checked,
        and nothing is restarted once the shutdown has begun."""
        watch = self.health
        if watch is None or self._stop_requested or self._shutting_down:
            return
        now = monotonic()
        for worker in list(self.transient.values()):
            slot = worker.slot
            if slot is None or slot >= len(watch.slots):
                continue
            for process in list(worker.processes):
                if process.state is not ProcessState.ACKED or not process.is_alive():
                    continue
                silent = watch.silent_for(process.pid, slot, now)
                if silent <= watch.seconds:
                    continue
                pid = process.pid
                logger.warning(
                    "%s [%s] has not answered for %.1fs (WORKER_HEALTH_TIMEOUT "
                    "is %ss): killing it and starting a replacement",
                    process.name, pid, silent, watch.seconds,
                )
                watch.forget(pid)
                dumped = watch.dump_stack(pid)
                process.kill_now()
                logger.warning(
                    "%s [%s] killed%s",
                    process.name, pid,
                    "; the stacks of its threads were written to its stderr"
                    if dumped else "",
                )
                self._plan_replacement(process)

    def _drop_left(self) -> None:
        """Drop the state of the workers that shutdown_server() stopped and
        that have ended. Their last one can be any: a worker that sets a value
        of its own writes its whole state back, over the TERMINATED that the
        main process has written meanwhile."""
        for process in [process for process in self._leaving if process.stopped()]:
            process.exit(0)
            self._leaving.remove(process)

    def _cleanup_non_tracked_workers(self) -> None:
        to_remove = [
            worker
            for worker in self.workers
            if not worker.tracked and not worker.has_alive_processes()
        ]

        for worker in to_remove:
            self.remove_worker(worker)

    def _poll_monitor(self) -> MonitorCycle | None:
        if self.monitor_subscriber.poll(0.1):
            message = self.monitor_subscriber.recv()
            logger.debug(f"Monitor message: {message}", extra={"verbosity": 2})
            if message == "__TERMINATE__":
                self._handle_terminate()
                return MonitorCycle.BREAK
            elif isinstance(message, str) and message.startswith("__STARTUP_FAILED__"):
                # A worker whose start failed after it acknowledged it
                # (after_server_start, or its native host): wait_for_ack did
                # not see this.
                pid = message.partition(":")[2]
                if any(
                    str(process.pid) == pid and process.replace_delay is not None
                    for process in self.transient_processes
                ):
                    error_logger.error(
                        "The replacement of a worker process failed to start; "
                        "the other workers go on serving. Please solve the "
                        "error above."
                    )
                    return MonitorCycle.CONTINUE
                error_logger.error(
                    "A worker process failed after acknowledging its startup "
                    "(in after_server_start or starting its server). Shutting "
                    "down. Please solve any errors experienced during startup."
                )
                self.kill()
            elif message == "__TERMINATE_EARLY__":
                # Past wait_for_ack this is a restarted worker that failed
                # before acknowledging (auto-reload picking up a broken file,
                # say). Not the name of a process to restart; the others go on.
                error_logger.error(
                    "A restarted worker process failed to start; the other "
                    "workers go on serving. Please solve the error above."
                )
                return MonitorCycle.CONTINUE
            elif isinstance(message, tuple) and (
                len(message) == 7 or len(message) == 8
            ):
                self._handle_manage(*message)  # type: ignore
                return MonitorCycle.CONTINUE
            elif not isinstance(message, str):
                error_logger.error(
                    "Monitor received an invalid message: %s", message
                )
                return MonitorCycle.CONTINUE
            return self._handle_message(message)
        return None

    def _handle_terminate(self) -> None:
        self.shutdown()

    def _handle_message(self, message: str) -> MonitorCycle | None:
        logger.debug(
            "Incoming monitor message: %s",
            message,
            extra={"verbosity": 1},
        )
        split_message = message.split(":", 2)
        if message.startswith("__SCALE__"):
            self.scale(int(split_message[-1]))
            return MonitorCycle.CONTINUE

        processes = split_message[0]
        reloaded_files = split_message[1] if len(split_message) > 1 else None
        process_names: list[str] | None = [
            name.strip() for name in processes.split(",")
        ]
        if process_names and "__ALL_PROCESSES__" in process_names:
            process_names = None
        order = (
            RestartOrder.STARTUP_FIRST
            if "STARTUP_FIRST" in split_message
            else RestartOrder.SHUTDOWN_FIRST
        )
        self.restart(
            process_names=process_names,
            reloaded_files=reloaded_files,
            restart_order=order,
        )

        return None

    def _handle_manage(
        self,
        name: str,
        func: Callable[..., Any],
        kwargs: dict[str, Any],
        transient: bool,
        restartable: bool | None,
        tracked: bool,
        auto_start: bool,
        workers: int,
    ) -> None:
        try:
            worker = self.manage(
                name,
                func,
                kwargs,
                transient=transient,
                restartable=restartable,
                tracked=tracked,
                auto_start=auto_start,
                workers=workers,
            )
        except Exception:
            error_logger.exception("Failed to manage worker %s", name)
        else:
            if not auto_start:
                return
            for process in worker.processes:
                process.start()
