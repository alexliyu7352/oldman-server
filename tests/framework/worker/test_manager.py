import multiprocessing
import signal
import sys
import threading
import time

from logging import ERROR, INFO
from multiprocessing.managers import SyncManager
from signal import SIGINT, SIGTERM
from unittest.mock import Mock, call, patch

import pytest

from oldman_server.compat import OS_IS_WINDOWS
from oldman_server.exceptions import ServerKilled
from oldman_server.worker.constants import RestartOrder
from oldman_server.worker.manager import WorkerManager
from oldman_server.worker.process import Worker, _run
from oldman_server.worker.reloader import Reloader


if not OS_IS_WINDOWS:
    from signal import SIGKILL
else:
    SIGKILL = SIGINT

# Kills by process group: POSIX only.
posix_kill = pytest.mark.skipif(OS_IS_WINDOWS, reason="no process groups on Windows")


def fake_serve(): ...


@pytest.fixture(autouse=True)
def stopped_by_signals(monkeypatch):
    """Which mock is stopped shows in its signals, on Windows too, where a real
    process has a semaphore instead (test_stop_listeners.py)."""
    monkeypatch.setattr("oldman_server.worker.process.OS_IS_WINDOWS", False)


@pytest.fixture
def manager() -> WorkerManager:
    p1 = Mock()
    p1.pid = 1234
    context = Mock()
    context.Process.return_value = p1
    pub = Mock()
    manager = WorkerManager(1, fake_serve, {}, context, (pub, Mock()), {})
    return manager


def stop_after(manager: WorkerManager) -> Mock:
    """A Mock for one of the manager's methods that requests a shutdown, as a
    stop signal arriving while it runs does: monitor() then shuts down."""
    manager.shutdown = Mock(  # type: ignore
        side_effect=lambda: setattr(manager, "_shutting_down", True)
    )
    return Mock(side_effect=lambda *_, **__: setattr(manager, "_stop_requested", True))


def test_manager_no_workers():
    message = "Cannot serve with no workers"
    with pytest.raises(RuntimeError, match=message):
        WorkerManager(0, fake_serve, {}, Mock(), (Mock(), Mock()), {})


@patch("oldman_server.worker.process.os")
def test_terminate(os_mock: Mock):
    process = Mock()
    process.pid = 1234
    context = Mock()
    context.Process.return_value = process
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    manager.terminate()
    os_mock.kill.assert_called_once_with(1234, SIGTERM)


@patch("oldman_server.worker.process.os")
def test_shutown(os_mock: Mock):
    process = Mock()
    process.pid = 1234
    process.is_alive.return_value = True
    context = Mock()
    context.Process.return_value = process
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    manager.shutdown()
    os_mock.kill.assert_called_once_with(1234, SIGTERM)


@posix_kill
@patch("oldman_server.worker.manager.os")
def test_kill(os_mock: Mock):
    process = Mock()
    process.pid = 1234
    context = Mock()
    context.Process.return_value = process
    os_mock.getpgid.return_value = 5678
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    with pytest.raises(ServerKilled):
        manager.kill()
    os_mock.getpgid.assert_called_once_with(1234)
    os_mock.killpg.assert_called_once_with(5678, SIGKILL)


@posix_kill
@patch("oldman_server.worker.manager.os")
def test_kill_spares_the_main_process_group(os_mock: Mock):
    # Workers in the main process's group: killpg would kill main too.
    process = Mock()
    process.pid = 1234
    context = Mock()
    context.Process.return_value = process
    os_mock.getpgid.return_value = os_mock.getpgrp.return_value = 42
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    with pytest.raises(ServerKilled):
        manager.kill()
    os_mock.kill.assert_called_once_with(1234, SIGKILL)
    os_mock.killpg.assert_not_called()


@posix_kill
@patch("oldman_server.worker.process.os")
@patch("oldman_server.worker.manager.os")
def test_an_ended_worker_gets_no_signal(manager_os: Mock, process_os: Mock):
    # It waits for its replacement, and its pid may be another process's by now.
    living, ended = Mock(pid=1), Mock(pid=2)
    ended.is_alive.return_value = False
    context = Mock()
    context.Process.side_effect = [living, ended]
    manager = WorkerManager(2, fake_serve, {}, context, (Mock(), Mock()), {})
    manager_os.getpgid.return_value = manager_os.getpgrp.return_value = 42
    with pytest.raises(ServerKilled):
        manager.kill()
    manager_os.kill.assert_called_once_with(1, SIGKILL)
    for process in manager.processes:
        process.terminate()
    process_os.kill.assert_called_once_with(1, SIGTERM)


@patch("oldman_server.worker.manager.OS_IS_WINDOWS", True)
@patch("oldman_server.worker.manager.os")
def test_kill_on_windows(os_mock: Mock):
    # No process groups: each worker is terminated by itself.
    process = Mock()
    process.pid = 1234
    context = Mock()
    context.Process.return_value = process
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    with pytest.raises(ServerKilled):
        manager.kill()
    os_mock.kill.assert_called_once_with(1234, SIGTERM)
    os_mock.killpg.assert_not_called()


@posix_kill
@patch("oldman_server.worker.process.os")
@patch("oldman_server.worker.manager.os")
def test_shutdown_signal_send_kill(
    manager_os_mock: Mock, process_os_mock: Mock
):
    process = Mock()
    process.pid = 1234
    context = Mock()
    context.Process.return_value = process
    manager_os_mock.getpgid.return_value = 5678
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    assert manager._shutting_down is False
    manager.shutdown_signal(SIGINT, None)
    # The signal only requests the shutdown: the main thread begins it.
    process_os_mock.kill.assert_not_called()
    assert manager._shutdown_if_requested() is True
    process_os_mock.kill.assert_called_once_with(1234, SIGTERM)
    manager.shutdown_signal(SIGINT, None)
    manager_os_mock.getpgid.assert_called_once_with(1234)
    manager_os_mock.killpg.assert_called_once_with(5678, SIGKILL)


def test_restart_all():
    p1 = Mock()
    p2 = Mock()
    context = Mock()
    context.Process.side_effect = [p1, p2, p1, p2]
    manager = WorkerManager(2, fake_serve, {}, context, (Mock(), Mock()), {})
    assert len(list(manager.transient_processes))
    manager.restart()
    p1.terminate.assert_called_once()
    p2.terminate.assert_called_once()
    first, second = (
        {
            "OLDMAN_SERVER_WORKER_NAME": f"Oldman-Server-{number}-0",
            "OLDMAN_SERVER_WORKER_IDENTIFIER": f"Srv {number}",
            "OLDMAN_SERVER_WORKER_SLOT": str(number),
        }
        for number in range(2)
    )
    context.Process.assert_has_calls(
        [
            call(
                name="Oldman-Server-0-0",
                target=_run,
                args=(first, manager.worker_state, fake_serve),
                kwargs={},
                daemon=True,
            ),
            call(
                name="Oldman-Server-1-0",
                target=_run,
                args=(second, manager.worker_state, fake_serve),
                kwargs={},
                daemon=True,
            ),
            call(
                name="Oldman-Server-0-0",
                target=_run,
                args=(first, manager.worker_state, fake_serve),
                kwargs={},
                daemon=True,
            ),
            call(
                name="Oldman-Server-1-0",
                target=_run,
                args=(second, manager.worker_state, fake_serve),
                kwargs={},
                daemon=True,
            ),
        ]
    )


@pytest.mark.parametrize("zero_downtime", (False, True))
def test_monitor_all(zero_downtime):
    p1 = Mock()
    p2 = Mock()
    sub = Mock()
    incoming = (
        "__ALL_PROCESSES__::STARTUP_FIRST"
        if zero_downtime
        else "__ALL_PROCESSES__:"
    )
    sub.recv.side_effect = [incoming]
    context = Mock()
    context.Process.side_effect = [p1, p2]
    manager = WorkerManager(2, fake_serve, {}, context, (Mock(), sub), {})
    manager.restart = stop_after(manager)  # type: ignore
    manager.wait_for_ack = Mock()  # type: ignore
    manager.monitor()

    restart_order = (
        RestartOrder.STARTUP_FIRST
        if zero_downtime
        else RestartOrder.SHUTDOWN_FIRST
    )
    manager.restart.assert_called_once_with(
        process_names=None,
        reloaded_files="",
        restart_order=restart_order,
    )


@pytest.mark.parametrize("zero_downtime", (False, True))
def test_monitor_all_with_files(zero_downtime):
    p1 = Mock()
    p2 = Mock()
    sub = Mock()
    incoming = (
        "__ALL_PROCESSES__:foo,bar:STARTUP_FIRST"
        if zero_downtime
        else "__ALL_PROCESSES__:foo,bar"
    )
    sub.recv.side_effect = [incoming]
    context = Mock()
    context.Process.side_effect = [p1, p2]
    manager = WorkerManager(2, fake_serve, {}, context, (Mock(), sub), {})
    manager.restart = stop_after(manager)  # type: ignore
    manager.wait_for_ack = Mock()  # type: ignore
    manager.monitor()

    restart_order = (
        RestartOrder.STARTUP_FIRST
        if zero_downtime
        else RestartOrder.SHUTDOWN_FIRST
    )
    manager.restart.assert_called_once_with(
        process_names=None,
        reloaded_files="foo,bar",
        restart_order=restart_order,
    )


@pytest.mark.parametrize("zero_downtime", (False, True))
def test_monitor_one_process(zero_downtime):
    p1 = Mock()
    p1.name = "Testing"
    p2 = Mock()
    sub = Mock()
    incoming = (
        f"{p1.name}:foo,bar:STARTUP_FIRST"
        if zero_downtime
        else f"{p1.name}:foo,bar"
    )
    sub.recv.side_effect = [incoming]
    context = Mock()
    context.Process.side_effect = [p1, p2]
    manager = WorkerManager(2, fake_serve, {}, context, (Mock(), sub), {})
    manager.restart = stop_after(manager)  # type: ignore
    manager.wait_for_ack = Mock()  # type: ignore
    manager.monitor()

    restart_order = (
        RestartOrder.STARTUP_FIRST
        if zero_downtime
        else RestartOrder.SHUTDOWN_FIRST
    )
    manager.restart.assert_called_once_with(
        process_names=[p1.name],
        reloaded_files="foo,bar",
        restart_order=restart_order,
    )


def test_shutdown_signal():
    pub = Mock()
    manager = WorkerManager(1, fake_serve, {}, Mock(), (pub, Mock()), {})
    manager.shutdown = Mock()  # type: ignore

    manager.shutdown_signal(SIGINT, None)
    # Only a request: no message, nothing stopped from the handler.
    pub.send.assert_not_called()
    manager.shutdown.assert_not_called()
    manager._shutdown_if_requested()
    manager.shutdown.assert_called_once_with()


@patch("oldman_server.worker.process.os")
def test_a_stop_signal_while_a_restart_is_handled_stops_the_new_process(process_os_mock):
    # The signal comes while the main thread restarts a worker: the process
    # the restart starts is stopped too, and the messages after it (here a
    # scale-up) create no process.
    old, new = Mock(pid=1), Mock(pid=2)
    context = Mock()
    context.Process.side_effect = [old, new]
    sub = Mock()
    sub.recv.side_effect = ["Oldman-Server-0-0", "__SCALE__:3"]
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), sub), {})
    manager.wait_for_ack = Mock()  # type: ignore
    restart = manager.restart

    def restart_with_a_stop_signal(**kwargs):
        manager.shutdown_signal(SIGTERM, None)
        restart(**kwargs)

    manager.restart = restart_with_a_stop_signal  # type: ignore

    manager.monitor()

    old.terminate.assert_called_once_with()  # by the restart
    new.start.assert_called_once_with()
    process_os_mock.kill.assert_called_once_with(2, SIGTERM)  # by the shutdown
    assert context.Process.call_count == 2  # no scale-up after the stop
    assert manager.num_server == 1


@patch("oldman_server.worker.process.os")
def test_no_process_is_started_after_a_stop_signal(process_os_mock):
    process = Mock(pid=None)
    context = Mock()
    context.Process.return_value = process
    manager = WorkerManager(2, fake_serve, {}, context, (Mock(), Mock()), {})
    manager.shutdown_signal(SIGTERM, None)
    manager.start()
    process.start.assert_not_called()


@pytest.fixture
def restarted():
    """A manager of one worker, the worker, its processes in their order, and
    what says that the current one has acknowledged."""
    processes = [Mock(pid=pid, name=str(pid)) for pid in range(1, 5)]
    context = Mock()
    context.Process.side_effect = processes
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    (worker,) = manager.processes

    def acknowledge(process=None):
        (process or worker._current_process).acknowledged.value = 1
        manager._sync_states()

    return manager, worker, processes, acknowledge


def stopped(processes) -> list[int]:
    return [process.pid for process in processes if process.terminate.called]


def test_a_zero_downtime_restart_stops_the_previous_process_later(restarted):
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    manager._sync_states()
    assert worker.pid == 2 and stopped(processes) == []
    acknowledge()
    assert stopped(processes) == [1]
    # The shutdown waits for it, and kills it with the others.
    assert not worker.stopped() and worker.previous == processes[:1]


def test_the_processes_that_restarts_have_stopped_are_dropped_as_they_end(restarted):
    # Each holds two descriptors of the main process.
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    for former in processes[:3]:
        manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
        acknowledge()
        assert worker.previous == [former]
        former.is_alive.return_value = False


def test_another_zero_downtime_restart_keeps_the_process_that_serves(restarted):
    # The first one's new process is still starting, or hangs.
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    assert worker.pid == 3 and stopped(processes) == [2]
    acknowledge()
    assert stopped(processes) == [1, 2]


def test_a_zero_downtime_restart_keeps_a_process_that_is_still_starting(restarted):
    # Of an ordinary restart just before. It serves until the new one does; its
    # acknowledgement was taken for that of the new one.
    manager, worker, processes, acknowledge = restarted
    manager.restart()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    acknowledge(processes[1])
    assert worker.pid == 3 and worker.state.name == "STARTED"
    assert stopped(processes) == [1]
    acknowledge()
    assert stopped(processes) == [1, 2]


def test_a_zero_downtime_restart_keeps_a_process_that_has_just_started(restarted):
    # It has acknowledged, and the manager has not looked since.
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    processes[1].acknowledged.value = 1
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    assert worker.pid == 3 and stopped(processes) == []
    acknowledge()
    assert stopped(processes) == [1, 2]


def test_a_replacement_leaves_the_process_that_is_kept(restarted):
    # The new one of a zero-downtime restart acknowledges and ends at once.
    manager, worker, processes, acknowledge = restarted
    manager.monitor_subscriber.poll.return_value = False
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    processes[1].is_alive.return_value, processes[1].exitcode = False, 1
    acknowledge()
    manager._replace_ended()
    assert worker.pid == 3 and stopped(processes) == []
    acknowledge()
    assert stopped(processes) == [1]


def test_a_zero_downtime_restart_keeps_no_process_that_has_ended(restarted):
    # Each held two descriptors until a new one had started.
    manager, worker, processes, acknowledge = restarted
    for former in processes[:3]:
        former.is_alive.return_value = False
        manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
        assert worker.previous == []


def test_a_restart_stops_what_a_zero_downtime_restart_has_kept(restarted):
    # It may hold what the new one needs to start.
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    manager.restart()
    assert worker.pid == 3 and stopped(processes) == [1, 2]


def test_a_zero_downtime_restart_does_not_keep_a_managed_process():
    # It never acknowledges: both ran for good.
    old, new = Mock(pid=1), Mock(pid=2)
    context = Mock()
    context.Process.side_effect = [Mock(pid=3), old, new, Mock(pid=4)]
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    manager.manage("Job", fake_serve, {}, transient=True)
    manager.restart(["Oldman-Job-0"], restart_order=RestartOrder.STARTUP_FIRST)
    old.terminate.assert_called_once_with()
    new.start.assert_called_once_with()


@patch("oldman_server.worker.process.os")
def test_shutdown_stops_a_zero_downtime_restart_s_previous_process(process_os_mock, restarted):
    # The restart keeps the previous process until the new one acknowledges.
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    manager.shutdown()
    assert stopped(processes) == [1]
    process_os_mock.kill.assert_called_once_with(2, SIGTERM)


@posix_kill
@patch("oldman_server.worker.manager.os")
def test_kill_ends_the_processes_that_a_restart_has_replaced(os_mock, restarted):
    # They finish their requests; a second stop signal waited for them.
    os_mock.getpgid.return_value = os_mock.getpgrp.return_value = 5678
    manager, worker, processes, acknowledge = restarted
    manager.restart()
    acknowledge()
    manager.restart(restart_order=RestartOrder.STARTUP_FIRST)
    with pytest.raises(ServerKilled):
        manager.kill()
    assert sorted(each.args for each in os_mock.kill.mock_calls) == [(1, SIGKILL), (2, SIGKILL), (3, SIGKILL)]


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr("oldman_server.worker.manager.monotonic", now)
    monkeypatch.setattr("oldman_server.worker.process.monotonic", now)
    return now


@pytest.mark.parametrize("order", RestartOrder)
def test_a_restarted_worker_that_does_not_start_is_logged_once(restarted, clock, caplog, order):
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    manager.restart(restart_order=order)
    before = stopped(processes)
    for clock.return_value, lines in ((1030, 0), (1031, 1), (1100, 1)):
        manager._sync_states()
        manager._check_starts()
        assert [record.levelno for record in caplog.records if record.levelno > INFO] == [ERROR] * lines
    assert "Oldman-Server-0-0 [2] has not started within 30s" in caplog.text
    assert worker.pid == 2 and stopped(processes) == before
    # It was only slow.
    acknowledge()
    assert stopped(processes) == [1]


def test_a_replacement_that_does_not_start_is_killed_and_tried_again(restarted, clock, caplog):
    manager, worker, processes, acknowledge = restarted
    acknowledge()
    for process in processes:
        process.is_alive.return_value = process is not processes[0]
        process.exitcode = -SIGKILL
    manager.monitor_subscriber.poll.return_value = False

    def look():
        manager._sync_states()
        manager._check_starts()
        manager._replace_ended()
        return worker.pid

    def kill(pid, _):
        processes[pid - 1].is_alive.return_value = False

    with patch("oldman_server.worker.process.os.kill", side_effect=kill) as kills:
        assert look() == 2  # at once
        for clock.return_value, pid in (
            (1030, 2), (1031, 2),      # killed after 30 s,
            (1031.9, 2), (1032, 3),    # tried again after 1 s,
            (1063, 3), (1063.1, 3),    # killed after 31 s,
            (1065, 3), (1065.1, 4),    # tried again after 2 s.
        ):
            assert look() == pid, clock.return_value
        assert [each.args[0] for each in kills.mock_calls] == [2, 3]
        acknowledge()
        clock.return_value = 2000
        assert look() == 4 and kills.call_count == 2
    assert "Oldman-Server-0-0 [3] has not started within 31s: killing it" in caplog.text


@pytest.mark.parametrize("why", ["acknowledged", "raised", "stop", "managed"])
def test_a_start_that_is_not_logged(restarted, clock, caplog, monkeypatch, why):
    manager, worker, processes, acknowledge = restarted
    if why == "managed":
        acknowledge()
        manager.manage("Job", fake_serve, {}, transient=True)
        manager.restart(["Oldman-Job-0"])
    else:
        manager.restart()
    if why == "acknowledged":
        acknowledge()
    elif why == "raised":
        monkeypatch.setattr(manager, "THRESHOLD", 1000)
    elif why == "stop":
        manager._stop_requested = True
    clock.return_value = 1031
    manager._sync_states()
    manager._check_starts()
    assert "has not started" not in caplog.text


class Slow:
    def reply(self, seconds):
        time.sleep(seconds)
        return "slow reply"


class SlowManager(SyncManager):
    pass


SlowManager.register("Slow", Slow)


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="POSIX signals")
@pytest.mark.skipif(sys.platform == "darwin", reason="no fork for the manager process on macOS")
@patch("oldman_server.worker.process.os")
def test_a_shutdown_signal_during_a_shared_state_call_leaves_it_alone(process_os_mock):
    # The signal comes while the main thread waits for the shared state's
    # manager (as _sync_states does); the handler's own state updates must not
    # take that call's reply on the main thread's connection.
    shared = SlowManager(ctx=multiprocessing.get_context("fork"))
    shared.start()
    try:
        state, slow = shared.dict(), shared.Slow()
        process = Mock()
        process.pid = 1234
        context = Mock()
        context.Process.return_value = process
        manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), state)
        (worker_process,) = manager.processes
        name = worker_process.name
        previous = signal.signal(SIGTERM, manager.shutdown_signal)
        timer = threading.Timer(.1, signal.pthread_kill, (threading.main_thread().ident, SIGTERM))
        try:
            timer.start()
            assert slow.reply(.5) == "slow reply"
        finally:
            timer.join()
            signal.signal(SIGTERM, previous)
        # The handler only requested the shutdown; the main thread begins it.
        process_os_mock.kill.assert_not_called()
        assert manager._shutdown_if_requested()
        assert state[name]["state"] == "TERMINATED"
        process_os_mock.kill.assert_called_once_with(1234, SIGTERM)
    finally:
        shared.shutdown()


def test_shutdown_servers(caplog):
    p1 = Mock()
    p1.pid = 1234
    context = Mock()
    context.Process.side_effect = [p1]
    pub = Mock()
    manager = WorkerManager(1, fake_serve, {}, context, (pub, Mock()), {})

    with patch("os.kill") as kill:
        with caplog.at_level(ERROR):
            caplog.clear()
            manager.shutdown_server()

            kill.assert_called_once_with(1234, SIGTERM)
            kill.reset_mock()

            sanic_errors = [
                r for r in caplog.record_tuples if r[0].startswith("oldman_server")
            ]
            assert not sanic_errors

            manager.shutdown_server()

            kill.assert_not_called()

            assert (
                "oldman_server.error",
                ERROR,
                "Server shutdown failed because a server was not found.",
            ) in caplog.record_tuples


def test_shutdown_servers_named():
    p1 = Mock()
    p1.pid = 1234
    p2 = Mock()
    p2.pid = 6543
    context = Mock()
    context.Process.side_effect = [p1, p2]
    pub = Mock()
    manager = WorkerManager(2, fake_serve, {}, context, (pub, Mock()), {})

    with patch("os.kill") as kill:
        with pytest.raises(KeyError):
            manager.shutdown_server("foo")
        manager.shutdown_server("Server-1")

        kill.assert_called_once_with(6543, SIGTERM)


def test_scale(caplog):
    p1 = Mock()
    p1.pid = 1234
    p2 = Mock()
    p2.pid = 3456
    p3 = Mock()
    p3.pid = 5678
    context = Mock()
    context.Process.side_effect = [p1, p2, p3]
    pub = Mock()
    manager = WorkerManager(1, fake_serve, {}, context, (pub, Mock()), {})

    assert len(manager.transient) == 1

    manager.scale(3)
    assert len(manager.transient) == 3

    with patch("os.kill") as kill:
        manager.scale(2)
        assert len(manager.transient) == 2

        manager.scale(1)
        assert len(manager.transient) == 1

        kill.call_count == 2

    with caplog.at_level(INFO):
        manager.scale(1)

    assert (
        "oldman_server.root",
        INFO,
        "No change needed. There are already 1 workers.",
    ) in caplog.record_tuples

    with pytest.raises(ValueError, match=r"Cannot scale to 0 workers\."):
        manager.scale(0)


def test_a_smaller_scale_takes_an_ended_worker_first():
    # The one that waits for its replacement: the others serve.
    processes = [Mock(pid=pid) for pid in range(1, 9)]
    processes[5].is_alive.return_value = False
    context = Mock()
    context.Process.side_effect = processes
    manager = WorkerManager(8, fake_serve, {}, context, (Mock(), Mock()), {})
    with patch("os.kill") as kill:
        manager.scale(7)
        assert [process.pid for process in manager.processes] == [1, 2, 3, 4, 5, 7, 8]
        kill.assert_not_called()
        manager.scale(6)
        kill.assert_called_once()


def test_a_restart_does_not_keep_an_ended_process():
    # Kept, it held a pipe open: a worker that Python takes for ended, because
    # its fork server was killed, served on beside the new one.
    ended, new = Mock(pid=1), Mock(pid=2)
    ended.is_alive.return_value = False
    context = Mock()
    context.Process.side_effect = [ended, new]
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    (process,) = manager.processes
    process.restart()
    assert process._current_process is new and process._stopped_previous == []


def test_manage_basic(manager: WorkerManager):
    assert len(manager.transient) == 1
    assert len(manager.durable) == 0
    manager.manage("TEST", fake_serve, kwargs={"foo": "bar"})
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1

    worker_process = manager.durable["TEST"]

    assert isinstance(worker_process, Worker)
    assert worker_process.server_settings == {"foo": "bar"}
    assert worker_process.restartable is False
    assert worker_process.tracked is True
    assert worker_process.auto_start is True
    assert worker_process.num == 1


def test_manage_transient(manager: WorkerManager):
    manager.manage(
        "TEST", fake_serve, kwargs={"foo": "bar"}, workers=3, transient=True
    )
    assert len(manager.transient) == 2
    assert len(manager.durable) == 0

    worker_process = manager.transient["TEST"]

    assert isinstance(worker_process, Worker)
    assert worker_process.restartable is True
    assert worker_process.tracked is True
    assert worker_process.auto_start is True
    assert worker_process.num == 3


def test_manage_restartable(manager: WorkerManager):
    manager.manage(
        "TEST",
        fake_serve,
        kwargs={"foo": "bar"},
        restartable=True,
        auto_start=False,
    )
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1

    worker_process = manager.durable["TEST"]

    assert isinstance(worker_process, Worker)
    assert worker_process.restartable is True
    assert worker_process.tracked is True
    assert worker_process.auto_start is False


def test_manage_untracked(manager: WorkerManager):
    manager.manage("TEST", fake_serve, kwargs={"foo": "bar"}, tracked=False)
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1

    worker_process = manager.durable["TEST"]

    assert isinstance(worker_process, Worker)
    assert worker_process.restartable is False
    assert worker_process.tracked is False
    assert worker_process.auto_start is True


def test_manage_duplicate_ident(manager: WorkerManager):
    manager.manage("TEST", fake_serve, kwargs={"foo": "bar"})
    message = "Worker TEST already exists"
    with pytest.raises(ValueError, match=message):
        manager.manage("TEST", fake_serve, kwargs={"foo": "bar"})


def test_transient_not_restartable(manager: WorkerManager):
    message = "Cannot create a transient worker that is not restartable"
    with pytest.raises(ValueError, match=message):
        manager.manage(
            "TEST",
            fake_serve,
            kwargs={"foo": "bar"},
            transient=True,
            restartable=False,
        )


def test_remove_worker(manager: WorkerManager, caplog):
    worker = manager.manage("TEST", fake_serve, kwargs={})

    assert "Oldman-TEST-0" in worker.worker_state
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1

    manager.remove_worker(worker)
    message = "Worker TEST is tracked and cannot be removed."

    assert "Oldman-TEST-0" in worker.worker_state
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1
    assert ("oldman_server.error", 40, message) in caplog.record_tuples


def test_remove_untracked_worker(manager: WorkerManager, caplog):
    caplog.set_level(20)
    worker = manager.manage("TEST", fake_serve, kwargs={}, tracked=False)
    worker.has_alive_processes = Mock(return_value=True)

    assert "Oldman-TEST-0" in worker.worker_state
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1

    manager.remove_worker(worker)
    message = "Worker TEST has alive processes and cannot be removed."

    assert "Oldman-TEST-0" in worker.worker_state
    assert len(manager.transient) == 1
    assert len(manager.durable) == 1
    assert ("oldman_server.error", 40, message) in caplog.record_tuples

    worker.has_alive_processes = Mock(return_value=False)
    manager.remove_worker(worker)
    message = "Removed worker TEST"

    assert "Oldman-TEST-0" not in worker.worker_state
    assert len(manager.transient) == 1
    assert len(manager.durable) == 0
    assert ("oldman_server.root", 20, message) in caplog.record_tuples


def test_a_new_server_worker_takes_the_lowest_free_number(monkeypatch):
    # The native host maps the worker number to a CPU group, an accept turn
    # and NATIVE_WORKER_LISTEN's {n}: after a scale down and up, the new
    # worker takes the free number, not the next of an ever-growing count
    # (which left a CPU group idle and moved the addresses).
    from oldman_server.native import cpus

    context = Mock()
    context.Process.side_effect = [Mock(pid=pid) for pid in range(100, 110)]
    manager = WorkerManager(3, fake_serve, {}, context, (Mock(), Mock()), {})
    assert sorted(worker.slot for worker in manager.transient.values()) == [0, 1, 2]
    with patch("os.kill"):
        manager.shutdown_server("Server-1")
    worker = manager.create_server()
    assert worker.name == "Server-3" and worker.slot == 1
    (process,) = worker.processes
    # The process learns its number from the environment it is started with.
    seen = {}
    context.Process.side_effect = None
    context.Process.return_value.start.side_effect = lambda: seen.update(
        number=cpus.worker_number())
    monkeypatch.setenv("OLDMAN_SERVER_WORKER_NAME", "")
    worker2 = manager.create_server()
    (process2,) = worker2.processes
    process2.start()
    assert worker2.slot == 3 and seen == {"number": 3}


@patch("oldman_server.worker.process.os")
def test_server_workers_stop_on_sigterm_and_managed_processes_on_sigint(os_mock: Mock):
    # A server worker handles both alike once set up; before that SIGTERM's
    # default action ends it quietly (SIGINT would print a KeyboardInterrupt
    # traceback from whatever it was importing). So does the reloader. manage()
    # processes keep their SIGINT (KeyboardInterrupt) contract.
    server, custom, reloader = Mock(pid=1234), Mock(pid=5678), Mock(pid=9012)
    context = Mock()
    context.Process.side_effect = [server, custom, reloader]
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), Mock()), {})
    manager.manage("TEST", fake_serve, kwargs={"foo": "bar"})
    manager.manage("Reloader", Reloader(Mock(), 0, set(), Mock()), {})
    manager.terminate()
    assert sorted(os_mock.kill.call_args_list) == [
        call(1234, SIGTERM), call(5678, SIGINT), call(9012, SIGTERM),
    ]


def ended_workers(monkeypatch, managed=()):
    """A manager with one server worker that serves, and the clock."""
    clock = Mock(return_value=1000.0)
    monkeypatch.setattr("oldman_server.worker.manager.monotonic", clock)
    context = Mock()
    context.Process.side_effect = lambda **_: Mock(pid=next(pids), exitcode=None)
    pids = iter(range(1, 100))
    sub = Mock()
    sub.poll.return_value = False
    manager = WorkerManager(1, fake_serve, {}, context, (Mock(), sub), {})
    for name in managed:
        manager.manage(name, fake_serve, {}, transient=True)
    for process in manager.processes:
        acknowledge(manager, process)
    return manager, clock


def acknowledge(manager, process):
    process._current_process.acknowledged.value = 1
    manager._sync_states()


def end(process, exitcode=1):
    process._current_process.is_alive.return_value = False
    process._current_process.exitcode = exitcode


def test_the_delay_of_a_replacement_grows_until_one_lasts(monkeypatch):
    manager, clock = ended_workers(monkeypatch)
    (process,) = manager.processes
    delays = []

    def replaced_after():
        former, since = process.pid, clock.return_value
        manager._sync_states()
        assert process.state.name == manager.worker_state[process.name]["state"] == "RESTARTING"
        manager._replace_ended()
        while process.pid == former:
            clock.return_value += 0.5
            manager._replace_ended()
        return clock.return_value - since

    for _ in range(8):
        end(process)
        delays.append(replaced_after())
        if len(delays) % 2:  # whether it had come up makes no difference
            acknowledge(manager, process)
    assert delays == [0, 1, 2, 4, 8, 16, 30, 30]
    # A start that takes long is none that lasts.
    clock.return_value += manager.REPLACE_STEADY
    end(process)
    assert replaced_after() == 30
    acknowledge(manager, process)
    clock.return_value += manager.REPLACE_STEADY
    end(process)
    assert replaced_after() == 0
    assert (process.name, process.slot) == ("Oldman-Server-0-0", 0)


def test_an_acknowledgement_is_that_of_one_process(monkeypatch):
    # The worker that is replaced has the same name. It may acknowledge late,
    # or write an older state back over what the new one has written.
    manager, _ = ended_workers(monkeypatch)
    (process,) = manager.processes
    process.restart()
    late = process._current_process
    process.restart()
    late.acknowledged.value = 1
    manager.worker_state[process.name] = {**manager.worker_state[process.name], "state": "ACKED"}
    manager._sync_states()
    assert process.state.name == manager.worker_state[process.name]["state"] == "STARTED"
    assert not manager._all_workers_ack()
    acknowledge(manager, process)
    for older in {"state": "STARTED"}, {"pid": late.pid}:
        manager.worker_state[process.name] = {**manager.worker_state[process.name], **older}
        manager._sync_states()
        entry = manager.worker_state[process.name]
        assert process.state.name == entry["state"] == "ACKED" and process.pid == entry["pid"] == 3
    # The same as it ends: it is one that has started, and is replaced.
    manager.worker_state[process.name] = {**manager.worker_state[process.name], "state": "STARTED"}
    assert manager._all_workers_ack()
    end(process)
    manager._sync_states()
    manager._replace_ended()
    assert process.pid == 4


def test_only_a_server_worker_that_served_is_replaced(monkeypatch):
    manager, _ = ended_workers(monkeypatch, managed=("Custom",))
    server, custom = manager.processes
    end(custom)
    manager._sync_states()
    manager._replace_ended()
    assert (custom.pid, custom.state.name) == (2, "FAILED")
    # In a restart that was asked for, it ends before it has acknowledged.
    server.restart()
    end(server)
    manager._sync_states()
    manager._replace_ended()
    assert (server.pid, server.state.name) == (3, "FAILED")


@pytest.mark.parametrize("stop", ("signal", "message"))
def test_a_worker_that_ends_with_the_service_is_not_replaced(monkeypatch, stop):
    manager, _ = ended_workers(monkeypatch)
    (process,) = manager.processes
    end(process, 0)
    if stop == "signal":
        manager.shutdown_signal(SIGTERM, None)
    else:  # app.stop() in the worker: not read yet
        manager.monitor_subscriber.poll.return_value = True
    manager._sync_states()
    manager._replace_ended()
    assert (process.pid, process.state.name) == (1, "ACKED")


def test_no_replacement_starts_after_a_stop_signal(monkeypatch):
    manager, clock = ended_workers(monkeypatch)
    (process,) = manager.processes
    end(process)
    manager._sync_states()
    manager.shutdown_signal(SIGTERM, None)
    clock.return_value += 60
    manager._replace_ended()
    assert process.pid == 1
