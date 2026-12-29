"""Preloaded by multiprocessing's fork server, the process that starts all
others with the start method "forkserver" (state.start_shared_state).

A stop signal for the service can reach every process: a systemd stop
(KillMode=control-group) sends SIGTERM to all of the unit. The fork server
has to stay until the others have ended, since it alone tells when they do.
Once it is gone, multiprocessing takes them all for ended: the main process
did not wait for the workers, which lost their shared state while they were
stopping, nor did it end the process of that state, and with Python 3.12 and
3.13 its own exit then waited for this one forever. The fork server ends by
itself when the main process and all that it started are gone.
"""

import os
import signal
import sys

from functools import partial


_TERM = {signal.SIGTERM}
_restore = _mask = None


def _before() -> None:
    global _mask
    if _restore is not None:
        # One for a process that has just begun waits, and is not ignored
        _mask = signal.pthread_sigmask(signal.SIG_BLOCK, _TERM)


def _after(child: bool) -> None:
    """A process that it starts takes the signal as any other; those which
    that one forks have what it has. (Not state.signal_here(), by which only
    this process could end it: it is the main process that does.)"""
    global _restore
    if _restore is None:
        return
    if child:
        signal.signal(signal.SIGTERM, _restore)
        _restore = None
    signal.pthread_sigmask(signal.SIG_SETMASK, _mask)


# Only there: anything else that imports this keeps its SIGTERM.
if any("multiprocessing.forkserver import main" in each for each in sys.orig_argv):
    _restore = signal.signal(signal.SIGTERM, signal.SIG_IGN) or signal.SIG_DFL
    os.register_at_fork(
        before=_before,
        after_in_parent=partial(_after, False),
        after_in_child=partial(_after, True),
    )
