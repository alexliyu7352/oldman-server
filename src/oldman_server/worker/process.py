from __future__ import annotations

import os

from collections.abc import MutableMapping
from contextlib import suppress
from datetime import datetime, timezone
from functools import partial
from inspect import signature
from multiprocessing import Semaphore, current_process
from multiprocessing.context import BaseContext
from multiprocessing.sharedctypes import RawValue
from signal import SIGINT, SIGTERM, raise_signal
from threading import Thread
from time import monotonic, sleep
from typing import Any

from oldman_server.compat import OS_IS_WINDOWS
from oldman_server.log import Colors, logger
from oldman_server.logging.formatter import AutoFormatter
from oldman_server.worker.constants import ProcessState, RestartOrder
from oldman_server.worker.reloader import Reloader
from oldman_server.worker.state import signals_before


SIGKILL: int
if not OS_IS_WINDOWS:
    from signal import SIGKILL
else:
    SIGKILL = SIGINT  # os.kill terminates the process there


def get_now():
    now = datetime.now(tz=timezone.utc)
    return now


def _stop(process) -> None:
    """Process.terminate(). On Windows that would end a server worker or the
    reloader at once (TerminateProcess), its stop listeners not run: there the
    process sends itself the signal (_stop_when)."""
    if process.stop_request is None:
        process.terminate()
    else:
        process.stop_request.release()


def _stop_when(requested) -> None:
    requested.acquire()
    raise_signal(SIGTERM)


def acknowledge() -> None:
    """Tell the main process that this process, one of its workers, has
    started."""
    if (acknowledged := getattr(current_process(), "acknowledged", None)) is not None:
        acknowledged.value = 1


def has_acknowledged() -> bool:
    acknowledged = getattr(current_process(), "acknowledged", None)
    return acknowledged is not None and bool(acknowledged.value)


def _run(environment, worker_state, target, /, **kwargs):
    """A process of the start method "forkserver" has the environment that
    multiprocessing's server started with, so its name comes with it. One of
    "fork" has the main process's handlers, which the others do not."""
    signals_before()
    if (request := getattr(current_process(), "stop_request", None)) is not None:
        Thread(target=_stop_when, args=(request,), daemon=True).start()
    os.environ.update(environment)
    # Read when the module was imported, which it has been by now
    AutoFormatter.IDENT = environment["OLDMAN_SERVER_WORKER_IDENTIFIER"]
    # Stopped while it started: Python loses a KeyboardInterrupt that is raised
    # in a callback of the garbage collector's or of a fork's.
    state = worker_state[environment["OLDMAN_SERVER_WORKER_NAME"]].get("state")
    if state == ProcessState.TERMINATED.name:
        return
    target(**kwargs)


class WorkerProcess:
    """A worker process."""

    THRESHOLD = 300  # == 30 seconds
    SERVER_LABEL = "Server"
    SERVER_IDENTIFIER = "Srv"

    def __init__(
        self,
        factory,
        name,
        ident,
        target,
        kwargs,
        worker_state,
        restartable: bool = False,
        slot: int | None = None,
    ):
        self.state = ProcessState.IDLE
        # A server worker's number among the current server workers
        # (OLDMAN_SERVER_WORKER_SLOT; oldman_server.native.cpus.worker_number).
        self.slot = slot
        self.factory = factory
        self.name = name
        self.ident = ident
        self.target = target
        self.kwargs = kwargs
        self.worker_state = worker_state
        self.restartable = restartable
        if self.name not in self.worker_state:
            self.worker_state[self.name] = {
                "server": self.SERVER_LABEL in self.name
            }
        # The processes zero-downtime restarts replaced, each kept until its
        # replacement acknowledges; terminate() stops those still there.
        self._previous: set[Any] = set()
        # Those terminate() stopped: exit() waits for them too.
        self._stopped_previous: list[Any] = []
        # When the manager starts, or has started, a replacement for a server
        # worker that ended (WorkerManager._plan_replacement), and how long
        # that waits; None for a process that is no replacement.
        self.replace_at = 0.0
        self.replace_delay: float | None = None
        self.spawn()

    def set_state(self, state: ProcessState, force=False):
        if not force and state < self.state:
            raise Exception("...")
        self.state = state
        self.worker_state[self.name] = {
            **self.worker_state[self.name],
            "state": self.state.name,
            "pid": self.pid,
        }

    def start(self):
        environment = self._environment()
        os.environ.update(environment)
        logger.debug(
            f"{Colors.BLUE}Starting a process: {Colors.BOLD}"
            f"{Colors.PINK}%s{Colors.END}",
            self.name,
        )
        self.set_state(ProcessState.STARTING)
        try:
            self._current_process.start()
        except BrokenPipeError:
            # Ended before it had read what it is to run, by a stop signal to
            # every process of the service, say. Raised, it would end the main
            # process ahead of the others; the stop ends this other one.
            self.state = ProcessState.IDLE
            self.spawn()
            self._current_process.start()
        finally:
            for name in environment:
                del os.environ[name]
        self.set_state(ProcessState.STARTED)
        if not self.worker_state[self.name].get("starts"):
            self.worker_state[self.name] = {
                **self.worker_state[self.name],
                "start_at": get_now(),
                "starts": 1,
            }

    def _environment(self) -> dict[str, str]:
        """How the process knows which one it is."""
        environment = {
            "OLDMAN_SERVER_WORKER_NAME": self.name,
            "OLDMAN_SERVER_WORKER_IDENTIFIER": self.ident,
        }
        if self.slot is not None:
            environment["OLDMAN_SERVER_WORKER_SLOT"] = str(self.slot)
        return environment

    def join(self):
        self.set_state(ProcessState.JOINED)
        self._current_process.join()

    def stopped(self) -> bool:
        """Whether the process, and the previous ones terminate() stopped,
        have ended."""
        return not self.is_alive() and not any(
            previous.is_alive() for previous in self._stopped_previous
        )

    def kill(self):
        """SIGKILL the process and the previous ones terminate() stopped."""
        for process in (self._current_process, *self._stopped_previous):
            with suppress(AttributeError, ProcessLookupError, TypeError):
                if process.is_alive():
                    os.kill(process.pid, SIGKILL)

    def kill_now(self, timeout: float = 5.0) -> None:
        """SIGKILL the current process and reap it (a worker the manager gave
        up on): its restart then starts the replacement without stopping it
        first."""
        with suppress(AttributeError, ProcessLookupError, TypeError):
            if self._current_process.is_alive():
                os.kill(self._current_process.pid, SIGKILL)
        with suppress(AssertionError, AttributeError):
            self._current_process.join(timeout)

    def exit(self, timeout: float = 10.0):
        """Wait up to `timeout` seconds for the process (and the previous ones
        terminate() stopped) to end, then drop its shared state."""
        deadline = monotonic() + timeout
        while not self.stopped() and monotonic() < deadline:
            sleep(0.1)

        if not self.is_alive():
            try:
                del self.worker_state[self.name]
            except (
                BrokenPipeError,
                ConnectionRefusedError,
                ConnectionResetError,
                EOFError,
            ):
                logger.debug("Monitor process has already exited.")
            except KeyError:
                logger.debug("Could not find worker state to delete.")

    def terminate(self):
        """Stop the process (gracefully: _stop_signal), and any previous
        process a zero-downtime restart still keeps."""
        while self._previous:
            try:
                previous = self._previous.pop()
            except KeyError:  # the restart's own thread took the last one
                break
            with suppress(AttributeError, ProcessLookupError):
                _stop(previous)
            self._stopped_previous.append(previous)
        if self.state is not ProcessState.TERMINATED:
            logger.debug(
                f"{Colors.BLUE}Terminating a process: "
                f"{Colors.BOLD}{Colors.PINK}"
                f"%s {Colors.BLUE}[%s]{Colors.END}",
                self.name,
                self.pid,
            )
            try:
                self.set_state(ProcessState.TERMINATED, force=True)
            except (BrokenPipeError, ConnectionResetError, EOFError):
                pass
            try:
                if self._current_process.stop_request is not None:
                    _stop(self._current_process)
                elif self.is_alive():  # or its pid may be another's by now
                    os.kill(self.pid, self._stop_signal)
            except (KeyError, AttributeError, ProcessLookupError):
                ...

    @property
    def _stop_signal(self) -> int:
        """The signal that stops this process gracefully. A server worker
        handles SIGINT and SIGTERM alike once it has set up its signal
        handling (server.runners._setup_system_signals); before that, while
        it still imports its modules, SIGTERM's default action ends it
        quietly, where SIGINT would raise KeyboardInterrupt at whatever line
        it was importing and print a traceback. Other processes (those
        manage() starts) stop on SIGINT, their contract; the reloader, which
        imports the program too, handles both."""
        both = self.SERVER_LABEL in self.name or isinstance(self.target, Reloader)
        return SIGTERM if both else SIGINT

    def restart(self, restart_order=RestartOrder.SHUTDOWN_FIRST, **kwargs):
        logger.debug(
            f"{Colors.BLUE}Restarting a process: {Colors.BOLD}{Colors.PINK}"
            f"%s {Colors.BLUE}[%s]{Colors.END}",
            self.name,
            self.pid,
        )
        self.set_state(ProcessState.RESTARTING, force=True)
        self.replace_delay = None
        if restart_order is RestartOrder.SHUTDOWN_FIRST:
            self._terminate_now()
            # Kept until it ends: the shutdown waits for it and kills it if
            # it does not stop (stopped(), kill()). One that has ended is
            # dropped. So is one of which that is not true (its fork server was
            # killed, and multiprocessing asks that): its pipe closes with the
            # object, by which it learns that nobody watches it, and stops.
            if self._current_process.pid is not None:
                self._stopped_previous.append(self._current_process)
            self._stopped_previous = [
                process for process in self._stopped_previous if process.is_alive()
            ]
        else:
            previous = self._current_process
            self._previous.add(previous)
        if self._add_config():
            self.kwargs.update(
                {"config": {k.upper(): v for k, v in kwargs.items()}}
            )
        try:
            self.spawn()
            self.start()
        except AttributeError:
            raise RuntimeError("Restart failed")

        if restart_order is RestartOrder.STARTUP_FIRST:
            self._terminate_soon(previous)

        self.worker_state[self.name] = {
            **self.worker_state[self.name],
            "starts": self.worker_state[self.name]["starts"] + 1,
            "restart_at": get_now(),
        }

    def is_alive(self):
        try:
            return self._current_process.is_alive()
        except AssertionError:
            return False

    def spawn(self):
        if self.state not in (ProcessState.IDLE, ProcessState.RESTARTING):
            raise Exception("Cannot spawn a worker process until it is idle.")
        self._current_process = self.factory(
            name=self.name,
            target=_run,
            args=(self._environment(), self.worker_state, self.target),
            kwargs=self.kwargs,
            daemon=True,
        )
        # Its own, not a part of the shared state: the process that it replaces
        # has the same name there, and each writes that state back as a whole.
        self._current_process.acknowledged = RawValue("b", 0)
        # For _stop(). Not an Event: its set() waits for the process to wake,
        # for ever if that has died.
        self._current_process.stop_request = (
            Semaphore(0) if OS_IS_WINDOWS and self._stop_signal == SIGTERM else None
        )

    @property
    def acknowledged(self) -> bool:
        """Whether the current process has started (acknowledge())."""
        return bool(self._current_process.acknowledged.value)

    @property
    def pid(self):
        return self._current_process.pid

    @property
    def exitcode(self):
        return self._current_process.exitcode

    def _terminate_now(self):
        if not self._current_process.is_alive():
            return
        logger.debug(
            f"{Colors.BLUE}Begin restart termination: "
            f"{Colors.BOLD}{Colors.PINK}"
            f"%s {Colors.BLUE}[%s]{Colors.END}",
            self.name,
            self._current_process.pid,
        )
        _stop(self._current_process)

    def _terminate_soon(self, previous):
        logger.debug(
            f"{Colors.BLUE}Begin restart termination: "
            f"{Colors.BOLD}{Colors.PINK}"
            f"%s {Colors.BLUE}[%s]{Colors.END}",
            self.name,
            self._current_process.pid,
        )
        termination_thread = Thread(
            target=partial(self._wait_to_terminate, previous)
        )
        termination_thread.start()

    def _wait_to_terminate(self, previous):
        """Stop `previous` once its replacement acknowledges, unless
        terminate() stopped it first (the manager is shutting down)."""
        logger.debug(
            f"{Colors.BLUE}Waiting for process to be acked: "
            f"{Colors.BOLD}{Colors.PINK}"
            f"%s {Colors.BLUE}[%s]{Colors.END}",
            self.name,
            previous.pid,
        )
        misses = 0
        while self.state is not ProcessState.ACKED:
            if previous not in self._previous:
                return
            sleep(0.1)
            misses += 1
            if misses > self.THRESHOLD:
                raise TimeoutError(
                    f"Worker {self.name} failed to come ack within "
                    f"{self.THRESHOLD / 10} seconds"
                )
        try:
            self._previous.remove(previous)
        except KeyError:  # terminate() took it meanwhile
            return
        logger.debug(
            f"{Colors.BLUE}Process acked. Terminating: "
            f"{Colors.BOLD}{Colors.PINK}"
            f"%s {Colors.BLUE}[%s]{Colors.END}",
            self.name,
            previous.pid,
        )
        _stop(previous)

    def _add_config(self) -> bool:
        sig = signature(self.target)
        if "config" in sig.parameters or any(
            param.kind == param.VAR_KEYWORD
            for param in sig.parameters.values()
        ):
            return True
        return False


class Worker:
    # Not containing SERVER_LABEL: worker kinds are told apart by substring.
    WORKER_PREFIX = "Oldman"

    def __init__(
        self,
        ident: str,
        name: str,
        serve,
        server_settings,
        context: BaseContext,
        worker_state: MutableMapping[str, Any],
        num: int = 1,
        restartable: bool = False,
        tracked: bool = True,
        auto_start: bool = True,
        slot: int | None = None,
    ):
        self.ident = ident
        self.slot = slot
        self.name = name
        self.num = num
        self.context = context
        self.serve = serve
        self.server_settings = server_settings
        self.worker_state = worker_state
        self.processes: set[WorkerProcess] = set()
        self.restartable = restartable
        self.tracked = tracked
        self.auto_start = auto_start
        for _ in range(num):
            self.create_process()

    def create_process(self) -> WorkerProcess:
        process = WorkerProcess(
            # Need to ignore this typing error - The problem is the
            # BaseContext itself has no Process. But, all of its
            # implementations do. We can safely ignore as it is a typing
            # issue in the standard lib.
            factory=self.context.Process,  # type: ignore
            name="-".join(
                [self.WORKER_PREFIX, self.name, str(len(self.processes))]
            ),
            ident=self.ident,
            target=self.serve,
            kwargs={**self.server_settings},
            worker_state=self.worker_state,
            restartable=self.restartable,
            slot=self.slot,
        )
        self.processes.add(process)
        return process

    def has_alive_processes(self) -> bool:
        return any(process.is_alive() for process in self.processes)
