from __future__ import annotations

import multiprocessing
import os
import sys

from collections.abc import ItemsView, Iterator, KeysView, Mapping, ValuesView
from collections.abc import Mapping as MappingType
from functools import cache, partial
from multiprocessing.managers import SyncManager
from signal import SIG_DFL, SIG_IGN, SIGINT, SIGTERM, getsignal, signal
from threading import Thread, local
from time import monotonic, sleep
from typing import Any, Callable

from oldman_server.log import logger


# prctl(2) option: the signal this process gets when its parent dies.
PR_SET_PDEATHSIG = 1


def start_shared_state() -> SyncManager:
    """Start the process that holds the workers' shared state (the worker
    manager's and the workers' state dict)."""
    if multiprocessing.get_start_method() == "forkserver":
        _keep_fork_server()
    manager = SyncManager()
    manager.start(_shared_state_process)
    return manager


def _keep_fork_server() -> None:
    """multiprocessing's fork server, which starts with the first process,
    preloads what has it outlast a stop signal; what the application has it
    preload stays."""
    from multiprocessing.forkserver import _forkserver

    ours, others = "oldman_server.worker.forkserver", _forkserver._preload_modules
    if ours in others:
        return
    _forkserver.set_forkserver_preload([*others, ours])
    former = _forkserver._forkserver_pid
    if former is None:
        return
    # One that has ended is started again, with this.
    _forkserver.ensure_running()
    if _forkserver._forkserver_pid == former:
        logger.warning(
            "multiprocessing's fork server was started before oldman-server. A "
            "stop signal that reaches every process of the service, as from "
            "systemd, ends it too, and the service may then not stop. Start "
            "processes and managers of your own in a main_process_start "
            "listener."
        )


def _shared_state_process() -> None:
    """In the shared state's process: the main process stops it (shutdown()),
    once the service has stopped; a stop signal meant for the service does
    not. Ctrl+C reaches every process of the group and a systemd stop
    (KillMode=control-group) every process of the unit: ended by it, this
    process took the state with it while the main process and the workers
    were still stopping, and each of their state calls failed. It ends with
    the main process all the same (Linux), not left behind if that is
    killed."""
    signal(SIGINT, SIG_IGN)
    signal(SIGTERM, SIG_IGN)
    if sys.platform.startswith("linux"):
        from signal import SIGKILL

        signal_with_parent(SIGKILL)


# signal: what signal_here() set, and what was there before
_here: dict[int, tuple[Any, Any]] = {}
_forking = local()


def signal_here(handler: Callable[[int, Any], Any], *signums: int) -> None:
    """signal.signal(), but for one thing: in a process forked from this one (by
    the application: multiprocessing's start method "fork", os.fork) a signal
    from this one has the effect that it has without the server.

    The handler, which is the forked process's too, only stood in the way:
    Process.terminate() did not end the process, and the service did not end
    either, since multiprocessing waits for it. Any other signal still goes to
    the handler: Ctrl+C and a systemd stop reach every process, and what a pool
    or a consumer has to do for the requests in progress is done. Only the
    native extension tells the two apart; without it all go to the handler."""
    former, handle = {}, handler
    sent_by_parent = _watch_forks()
    if sent_by_parent is not None:

        def handle(signum, frame):
            if not sent_by_parent(signum):
                return handler(signum, frame)
            signal(signum, former[signum])
            os.kill(os.getpid(), signum)

    for signum in signums:
        former[signum] = getsignal(signum) or SIG_DFL
        if signum in _here and former[signum] is _here[signum][0]:
            former[signum] = _here[signum][1]
        signal(signum, handle)
        _here[signum] = handle, former[signum]


def signals_before() -> None:
    """Undo signal_here(), in a process forked from the one that called it."""
    for signum, (handle, former) in _here.items():
        if getsignal(signum) is handle:
            signal(signum, former)


@cache
def _watch_forks() -> Callable[[int], bool] | None:
    """Have the processes forked from here on note who sends them a signal: the
    function that tells whether it was this one."""
    try:
        from signal import SIG_BLOCK, SIG_SETMASK, pthread_sigmask
    except ImportError:  # Windows
        return None
    # The extension would make an ImportError of a KeyboardInterrupt, or lose it
    mask = pthread_sigmask(SIG_BLOCK, (SIGINT, SIGTERM))
    try:
        from oldman_server.native._native import note_parent, sent_by_parent
    except ImportError:  # not on Linux, or installed without the extension
        return None
    finally:
        pthread_sigmask(SIG_SETMASK, mask)

    # As in forkserver.py, whose processes take every signal as any other: it
    # is not the one that ends them.
    def before() -> None:
        # Python forgets a signal that comes before the new process runs
        _forking.mask = pthread_sigmask(SIG_BLOCK, _here)

    def after(child: bool) -> None:
        if child:
            for signum, (handle, former) in _here.items():
                if callable(now := getsignal(signum)):  # the application's, perhaps
                    note_parent(signum, now is handle and former is SIG_DFL)
        pthread_sigmask(SIG_SETMASK, _forking.mask)

    os.register_at_fork(
        before=before,
        after_in_parent=partial(after, False),
        after_in_child=partial(after, True),
    )
    return sent_by_parent


def signal_taken(limit: float = 1.0) -> None:
    """Wait until the processes that the application has started have taken the
    signal that stops this one, if it went to all of them (systemd, Ctrl+C). On
    a busy machine one may not have run yet, and a second signal of the same
    number is lost then: that of Process.terminate(), which multiprocessing
    sends as this process exits, before it waits for them without a limit.

    A process that blocks the signal holds the stop up for the whole `limit`.
    Taken by the process is not yet seen by its Python, where two that come
    together are one as well: only the native extension still tells then that
    one was its parent's. Without it such a process can, rarely, keep a stop
    waiting: on a machine that is very busy, or if the signal comes in the
    moment before the process sleeps, which its Python sees with the next one.
    """
    if not sys.platform.startswith("linux"):
        return
    deadline = monotonic() + limit
    for process in multiprocessing.active_children():
        while _signal_waits(process.pid) and monotonic() < deadline:
            sleep(0.005)


def _signal_waits(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/status") as status:
            (waiting,) = (line.split()[1] for line in status if line.startswith("ShdPnd:"))
    except (OSError, ValueError):  # it has ended
        return False
    return bool(int(waiting, 16) & (1 << SIGINT - 1 | 1 << SIGTERM - 1))


def ended_by(pid: int) -> bool:
    """Whether that process ends this one as it exits, even if this one leaves
    alone every signal that its signal_here() handler gets: a daemon process of
    multiprocessing's, where a signal of the parent's is told from others."""
    parent = multiprocessing.parent_process()
    return (
        parent is not None
        and parent.pid == pid
        and multiprocessing.current_process().daemon
        and _watch_forks() is not None
    )


def signal_with_parent(signum: int) -> None:
    """This process gets the signal when the main process that started it
    dies, even by SIGKILL. Linux only."""
    parent = multiprocessing.parent_process()
    if parent is None or not sys.platform.startswith("linux"):
        return
    if os.getppid() != parent.pid:
        # With the start method "forkserver" the parent is multiprocessing's
        # server, and the main process is waited for. (Or that is dead already.)
        Thread(target=_wait_for, args=(parent, signum), daemon=True).start()
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_PDEATHSIG, signum) != 0:
        return
    if os.getppid() != parent.pid:
        # The parent died before the request took effect.
        os.kill(os.getpid(), signum)


def _wait_for(parent, signum: int) -> None:
    parent.join()
    os.kill(os.getpid(), signum)


class WorkerState(Mapping):
    RESTRICTED = (
        "health",
        "pid",
        "requests",
        "restart_at",
        "server",
        "start_at",
        "starts",
        "state",
    )

    def __init__(self, state: dict[str, Any], current: str) -> None:
        self._name = current
        self._state = state

    def __getitem__(self, key: str) -> Any:
        return self._state[self._name][key]

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self.RESTRICTED:
            self._write_error([key])
        self._state[self._name] = {
            **self._state[self._name],
            key: value,
        }

    def __delitem__(self, key: str) -> None:
        if key in self.RESTRICTED:
            self._write_error([key])
        self._state[self._name] = {
            k: v for k, v in self._state[self._name].items() if k != key
        }

    def __iter__(self) -> Iterator[Any]:
        return iter(self._state[self._name])

    def __len__(self) -> int:
        return len(self._state[self._name])

    def __repr__(self) -> str:
        return repr(self._state[self._name])

    def __eq__(self, other: object) -> bool:
        return self._state[self._name] == other

    def keys(self) -> KeysView[str]:
        return self._state[self._name].keys()

    def values(self) -> ValuesView[Any]:
        return self._state[self._name].values()

    def items(self) -> ItemsView[str, Any]:
        return self._state[self._name].items()

    def update(self, mapping: MappingType[str, Any]) -> None:
        if any(k in self.RESTRICTED for k in mapping.keys()):
            self._write_error(
                [k for k in mapping.keys() if k in self.RESTRICTED]
            )
        self._state[self._name] = {
            **self._state[self._name],
            **mapping,
        }

    def pop(self) -> None:
        raise NotImplementedError

    def full(self) -> dict[str, Any]:
        # One call to the shared dict; dict() makes one for each worker, and
        # raises if the main process drops a worker's state in between.
        return self._state.copy()

    def _write_error(self, keys: list[str]) -> None:
        raise LookupError(
            f"Cannot set restricted key{'s' if len(keys) > 1 else ''} on "
            f"WorkerState: {', '.join(keys)}"
        )
