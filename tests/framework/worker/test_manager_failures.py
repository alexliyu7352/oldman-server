"""The worker manager ends the service on startup failures and shutdown
signals, and workers do not outlive the main process.

Each scenario runs a real app with two worker processes in its own session.
"""
import os
import re
import select
import signal
import socket
import subprocess
import sys
import textwrap
import time

from pathlib import Path

import pytest


# Each scenario has a session of its own and is ended by POSIX signals.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and signals")


APP = textwrap.dedent(
    """
    import asyncio
    import os
    import sys

    from oldman_server import OldmanServer
    from oldman_server.response import text

    app = OldmanServer("ManagerFailures")


    @app.get("/")
    async def index(request):
        return text("ok")


    @app.main_process_stop
    async def main_stopped(app):
        print("main process stopped", flush=True)

    """
)


def start(directory: Path, body: str, options: str = "") -> subprocess.Popen:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    path = directory / "app.py"
    path.write_text(
        APP
        + textwrap.dedent(body)
        + textwrap.dedent(
            f"""
            if __name__ == "__main__":
                app.run(host="127.0.0.1", port={port}, workers=2,
                        access_log=False{options})
            """
        )
    )
    return subprocess.Popen(
        [sys.executable, str(path)],
        cwd=directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def read_until(process: subprocess.Popen, marker: bytes, count=1, timeout=20):
    output = b""
    deadline = time.monotonic() + timeout
    while output.count(marker) < count:
        assert time.monotonic() < deadline, output.decode(errors="replace")
        ready, _, _ = select.select([process.stdout], [], [], 0.1)
        if ready:
            chunk = os.read(process.stdout.fileno(), 4096)
            assert chunk, output.decode(errors="replace")
            output += chunk
    return output


def finish(process: subprocess.Popen, timeout=15) -> str:
    try:
        output, _ = process.communicate(timeout=timeout)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return output.decode(errors="replace")


def gone(pid: int, timeout=10) -> bool:
    """Whether pid has exited: no such process, or a zombie (exited and not yet
    reaped; in a container whose init does not reap orphans it stays one)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = Path(f"/proc/{pid}/status").read_text().splitlines()
        except (FileNotFoundError, ProcessLookupError):
            # ProcessLookupError (ESRCH): reaped between the open and the read.
            return True
        if any(line.split()[:2] == ["State:", "Z"] for line in status):
            return True
        time.sleep(0.1)
    return False


def session_processes(session: int) -> list[int]:
    """The live (not zombie) processes of a session: what of a service
    started with start_new_session is still running."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # The name of another's process may be cut in the middle of a character.
            stat = (entry / "stat").read_text(errors="replace")
        except OSError:
            continue
        # pid (comm) state ppid pgrp session ...; comm may hold spaces.
        fields = stat.rsplit(")", 1)[1].split()
        if fields[0] != "Z" and int(fields[3]) == session:
            found.append(int(entry.name))
    return found


def session_gone(session: int, timeout=10) -> bool:
    deadline = time.monotonic() + timeout
    while session_processes(session):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def describe(pid: int) -> str:
    """A surviving process's state, for the failure message."""
    try:
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        wchan = Path(f"/proc/{pid}/wchan").read_text()
    except OSError as error:
        return f"{pid}: {error}"
    fields = [line for line in status
              if line.split(":")[0] in ("State", "PPid", "SigBlk", "SigIgn", "SigCgt", "Threads")]
    return f"{pid}: {fields} wchan={wchan}"


def test_a_worker_failing_after_it_acknowledged_ends_the_service(tmp_path):
    # A worker acknowledges after before_server_start; one whose
    # after_server_start fails then sends __TERMINATE_EARLY__, which the
    # manager must not read as the name of a process to restart.
    process = start(
        tmp_path,
        """
        @app.after_server_start
        async def fail_late(app):
            # Long enough for the main process to have left its startup wait.
            await asyncio.sleep(0.5)
            if app.m.name.startswith("Oldman-Server-0"):
                raise RuntimeError("expected late startup failure")
        """,
    )
    text = finish(process)
    assert "expected late startup failure" in text
    assert "failed after acknowledging its startup" in text
    assert "Failed to restart processes" not in text
    # The manager kills the workers, not itself: the main process shuts down.
    assert "main process stopped" in text
    assert process.returncode == 1


@pytest.mark.parametrize("listener", ["before_server_start", "after_server_start"])
def test_a_shutdown_signal_while_workers_start_ends_the_service(tmp_path, listener):
    # The workers' startup is cancelled at its next await: the stop
    # listeners paired with what ran still run, and nothing waits for the
    # main process's stop timeout.
    process = start(
        tmp_path,
        f"""
        app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5

        @app.{listener}
        async def slow(app):
            print("worker starting", flush=True)
            await asyncio.sleep(30)

        @app.before_server_stop
        async def stopping(app):
            print("worker stopping", flush=True)

        @app.after_server_stop
        async def stopped(app):
            print("worker stopped", flush=True)
        """,
    )
    try:
        read_until(process, b"worker starting", count=2)
        began = time.monotonic()
        os.kill(process.pid, signal.SIGTERM)
    finally:
        # Reads as it waits: on macOS a worker's write to the pipe that both
        # share may otherwise last until somebody reads, however little is in it.
        text = finish(process)
    elapsed = time.monotonic() - began
    assert elapsed < 5, text
    assert text.count("Startup interrupted by a stop signal") == 2, text
    assert text.count("worker stopped") == 2, text
    # before_server_stop pairs with after_server_start.
    expected = 2 if listener == "after_server_start" else 0
    assert text.count("worker stopping") == expected, text
    assert "killing it" not in text, text
    assert "Traceback" not in text, text
    assert process.returncode == 0, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("zero_downtime", (False, True), ids=["restart", "zero-downtime"])
def test_a_stop_signal_while_a_restart_is_handled_ends_the_service(tmp_path, zero_downtime):
    # The stop signal reaches the main process while it handles a worker's
    # restart message (sent by the process itself here, to fix the order).
    # The process the restart starts is stopped with the others: nothing is
    # left running, and the main process does not wait for it forever.
    marker = tmp_path / "restarted"
    process = start(
        tmp_path,
        f"""
        import signal

        from oldman_server.worker.manager import WorkerManager

        _handle_message = WorkerManager._handle_message


        def _stop_while_restarting(self, message):
            os.kill(os.getpid(), signal.SIGTERM)
            return _handle_message(self, message)


        WorkerManager._handle_message = _stop_while_restarting


        @app.after_server_start
        async def restart_once(app):
            print("worker ready", flush=True)
            if app.m.name.startswith("Oldman-Server-0") and not os.path.exists({str(marker)!r}):
                open({str(marker)!r}, "w").close()
                app.m.restart(zero_downtime={zero_downtime})
        """,
    )
    try:
        text = finish(process, timeout=30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert marker.exists(), text
    assert "main process stopped" in text, text
    assert process.returncode == 0, text
    left = session_processes(process.pid) if not session_gone(process.pid) else []
    assert not left, [describe(pid) for pid in left]


def test_a_worker_stopped_while_it_starts_cancels_its_start(tmp_path):
    # A stop signal during before_server_start cancels the step at its next
    # await; after_server_stop runs and the worker exits as a stopped one:
    # the main process does not take it for a failed start and serves on
    # with the other worker.
    go = tmp_path / "go"
    process = start(
        tmp_path,
        f"""
        @app.before_server_start
        async def wait_for_go(app):
            print(f"worker starting {{os.getpid()}}", flush=True)
            while not os.path.exists({str(go)!r}):
                await asyncio.sleep(0.05)
            print(f"worker started {{os.getpid()}}", flush=True)

        @app.after_server_stop
        async def stopped(app):
            print(f"worker stopped {{os.getpid()}}", flush=True)
        """,
    )
    try:
        output = read_until(process, b"worker starting", count=2)
        pids = [int(line.split()[-1]) for line in output.decode().splitlines()
                if line.startswith("worker starting")]
        os.kill(pids[0], signal.SIGTERM)
        output += read_until(process, f"worker stopped {pids[0]}".encode())
        assert gone(pids[0], timeout=5), describe(pids[0])
        go.touch()
        output += read_until(process, f"worker started {pids[1]}".encode())
        time.sleep(0.5)
        assert process.poll() is None, output.decode(errors="replace")
        os.kill(process.pid, signal.SIGTERM)
        text = output.decode(errors="replace") + finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert f"worker started {pids[0]}" not in text, text
    assert "Startup interrupted by a stop signal" in text, text
    assert "Not all workers acknowledged" not in text, text
    assert "Traceback" not in text, text
    assert text.count("worker stopped") == 2, text
    assert process.returncode == 0, text


@pytest.mark.parametrize("sequence", ["ctrl-c", "systemd"])
def test_one_stop_reaching_a_starting_worker_twice_stops_it_once(tmp_path, sequence):
    # Ctrl+C sends SIGINT to the whole process group, a systemd stop
    # (KillMode=control-group) SIGTERM to every process; the main process
    # then stops each worker as well. A worker counts that as one stop: its
    # start is cancelled once, after_server_stop runs once, no error.
    process = start(
        tmp_path,
        """
        @app.before_server_start
        async def stuck(app):
            print(f"worker starting {os.getpid()}", flush=True)
            await asyncio.Event().wait()

        @app.after_server_stop
        async def stopped(app):
            print(f"worker stopped {os.getpid()}", flush=True)
        """,
    )
    try:
        output = read_until(process, b"worker starting", count=2)
        pids = [int(line.split()[-1]) for line in output.decode().splitlines()
                if line.startswith("worker starting")]
        signum = signal.SIGINT if sequence == "ctrl-c" else signal.SIGTERM
        began = time.monotonic()
        os.killpg(process.pid, signum)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        text = output.decode(errors="replace") + finish(process)
        elapsed = time.monotonic() - began
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert elapsed < 5, text
    for pid in pids:
        assert text.count(f"worker stopped {pid}") == 1, text
    assert "Traceback" not in text, text
    assert "killing it" not in text, text
    assert process.returncode == 0, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_worker_stuck_starting_is_killed_after_the_stop_timeout(tmp_path):
    # A systemd stop (SIGTERM to every process) while a worker is stuck in
    # before_server_start code that does not await, which a stop cannot
    # cancel: the main process kills it after its stop timeout, and nothing
    # of the service is left.
    process = start(
        tmp_path,
        """
        import time

        app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5

        @app.before_server_start
        async def stuck(app):
            print("worker starting", flush=True)
            time.sleep(60)
        """,
    )
    try:
        read_until(process, b"worker starting", count=2)
        os.killpg(process.pid, signal.SIGTERM)
        text = finish(process, timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert text.count("killing it") == 2, text
    assert process.returncode == 0, text
    assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]


def single_process(directory: Path, body: str) -> subprocess.Popen:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (directory / "app.py").write_text(APP + textwrap.dedent(body) + textwrap.dedent(
        f"""
        @app.before_server_stop
        async def stopping(app):
            print("stopping", flush=True)

        @app.after_server_stop
        async def stopped(app):
            print("stopped", flush=True)

        if __name__ == "__main__":
            app.run(host="127.0.0.1", port={port}, single_process=True, access_log=False)
        """
    ))
    return subprocess.Popen(
        [sys.executable, "app.py"], cwd=directory,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    )


@pytest.mark.parametrize("listener", ["before_server_start", "after_server_start"])
def test_a_stop_signal_cancels_a_single_process_start(tmp_path, listener):
    # The startup listener is cancelled at its next await; the stop
    # listeners paired with what ran still run, and the process exits 0.
    process = single_process(tmp_path, f"""
        @app.{listener}
        async def stuck(app):
            print("starting", flush=True)
            await asyncio.Event().wait()
        """)
    try:
        output = read_until(process, b"starting")
        began = time.monotonic()
        os.kill(process.pid, signal.SIGTERM)
        text = output.decode(errors="replace") + finish(process, timeout=10)
        elapsed = time.monotonic() - began
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert elapsed < 3, text
    assert "Startup interrupted by a stop signal" in text, text
    assert "stopped" in text.split("Startup interrupted", 1)[1], text
    assert ("stopping" in text) == (listener == "after_server_start"), text
    assert "Traceback" not in text, text
    assert process.returncode == 0, text


@pytest.mark.parametrize("signals", [1, 2])
def test_a_single_process_start_that_does_not_await(tmp_path, signals):
    # Code that does not await cannot be cancelled: with one signal it ends
    # first, then the start is interrupted. A second signal stops at once,
    # in the middle of it; after_server_stop still runs.
    seconds = 2 if signals == 1 else 30
    process = single_process(tmp_path, f"""
        import time

        @app.before_server_start
        def blocking(app):
            print("starting", flush=True)
            time.sleep({seconds})
            print("slept", flush=True)
        """)
    try:
        output = read_until(process, b"starting")
        began = time.monotonic()
        os.kill(process.pid, signal.SIGINT)
        time.sleep(0.5)
        assert process.poll() is None, "the first signal ended code that does not await"
        if signals == 2:
            os.kill(process.pid, signal.SIGINT)
        text = output.decode(errors="replace") + finish(process, timeout=10)
        elapsed = time.monotonic() - began
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert ("slept" in text) == (signals == 1), text
    assert elapsed < (4 if signals == 1 else 3), text
    assert "Startup interrupted by a stop signal" in text, text
    assert "stopped" in text, text
    assert "Traceback" not in text, text
    assert process.returncode == 0, text


def stop_single(directory: Path, body: str, marker: bytes | None = b"up") -> tuple[int, str]:
    """The exit code and output of a process that serves alone, stopped once it
    has printed `marker` (None: it ends by itself)."""
    process = single_process(directory, body)
    output = b""
    try:
        if marker:
            output = read_until(process, marker)
            os.kill(process.pid, signal.SIGTERM)
        text = output.decode(errors="replace") + finish(process, timeout=10)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    return process.returncode, text


@pytest.mark.parametrize("uvloop", [True, False], ids=("uvloop", "asyncio"))
@pytest.mark.parametrize("listener", ["before_server_start", "after_server_start"])
def test_a_stop_signal_wakes_an_idle_loop(tmp_path, listener, uvloop):
    # Python runs the handler once the loop's wait ends, and a signal does not
    # always end it: not when it comes just before the wait, nor when another
    # thread takes it, as here. An idle server then did not stop.
    code, text = stop_single(tmp_path, f"""
        import signal, threading, time
        app.config.USE_UVLOOP = {uvloop}

        def take():
            time.sleep(0.5)
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)

        @app.{listener}
        async def begin(app):
            threading.Thread(target=take).start()
            if {listener == "before_server_start"}:
                await asyncio.Event().wait()
        """, None)
    assert code == 0 and "stopped" in text, text


def test_a_stop_during_the_stop_ends_nothing_early(tmp_path):
    # Each app.stop() ends the run of the loop it comes in: after three a step
    # was left halfway, and while a connection drained, one was an error.
    code, text = stop_single(tmp_path, """
        import socket

        @app.get("/slow")
        async def slow(request):
            await asyncio.sleep(1)
            return text("answered")

        async def ask(app):
            loop = asyncio.get_running_loop()
            with socket.socket() as client:
                client.setblocking(False)
                await loop.sock_connect(client, ("127.0.0.1", app.state.server_info[0].settings["port"]))
                await loop.sock_sendall(client, b"GET /slow HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n")
                loop.call_later(0.2, lambda: print("up", flush=True))
                answer = b""
                while data := await loop.sock_recv(client, 4096):
                    answer += data
            print(answer.decode().splitlines()[-1], flush=True)

        @app.after_server_start
        async def begin(app):
            app.ctx.client = asyncio.create_task(ask(app))

        @app.before_server_stop
        async def again(app):
            for _ in range(5):
                app.stop(terminate=False)
                await asyncio.sleep(0.01)
            print("listener ended", flush=True)
            for turn in range(5):  # while the request is still being answered
                asyncio.get_running_loop().call_later(0.1 + turn / 100, app.stop, False)
        """)
    order = [text.find(mark) for mark in ("up", "listener ended", "answered", "stopped")]
    assert -1 not in order and order == sorted(order), text
    assert "Traceback" not in text and code == 0, text


# A task that needs the event loop for its cleanup; the listeners after it.
BACKGROUND = """
        async def background(app):
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.3)
                print("background ended", flush=True)

        @app.before_server_start
        async def begin(app):
            app.add_task(background, name="background")

        def up():
            asyncio.get_running_loop().call_later(0.2, lambda: print("up", flush=True))
"""


@pytest.mark.parametrize("listener", ["before_server_start", "after_server_start"])
@pytest.mark.parametrize("how", ["fails", "is interrupted"])
def test_a_start_that_does_not_end_ends_its_tasks(tmp_path, listener, how):
    # The process waited for them without running the loop, for ever, and did
    # not say why the start failed.
    code, text = stop_single(tmp_path, BACKGROUND + f"""
        @app.{listener}
        async def start(app):
            await asyncio.sleep(0.1)
            if {how == "fails"}:
                raise RuntimeError("no database")
            up()
            await asyncio.Event().wait()
        """, None if how == "fails" else b"up")
    assert text.index("background ended") < text.index("stopped"), text
    if how == "fails":
        assert "RuntimeError: no database" in text and code, text
    else:
        assert "Startup interrupted by a stop signal" in text and code == 0, text


def test_a_stop_lets_tasks_clean_up(tmp_path):
    # The event loop runs for it, and they are cancelled once. One that they
    # start meanwhile ends as well; one that stops the app again changes nothing.
    code, text = stop_single(tmp_path, BACKGROUND + """
        async def successor(app):
            try:
                await asyncio.Event().wait()
            finally:
                print("successor ended", flush=True)

        async def watchdog(app):
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.1)
                app.add_task(successor, name="successor")
                await asyncio.sleep(0.05)  # it begins
                app.stop()
                await asyncio.sleep(0.05)
                print("watchdog ended", flush=True)

        @app.after_server_start
        async def started(app):
            app.add_task(watchdog, name="watchdog")
            up()
        """)
    for name in ("background", "watchdog", "successor"):
        assert f"{name} ended" in text.split("stopped")[0], text
    assert "Traceback" not in text and code == 0, text


# A task that ends the process as it ends, while the others still do.
LEAVING = BACKGROUND + """
        async def leaving(app):
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.1)
                sys.exit(3)

        @app.before_server_start
        async def begin_leaving(app):
            app.add_task(leaving, name="leaving")
"""


def test_a_task_that_exits_as_it_ends_leaves_the_others_to_end(tmp_path):
    code, text = stop_single(tmp_path, LEAVING + """
        @app.after_server_start
        async def started(app):
            up()
        """)
    assert "background ended" in text and "stopped" in text and code == 3, text


def test_a_task_that_exits_while_a_request_drains_leaves_the_stop_to_end(tmp_path):
    code, text = stop_single(tmp_path, LEAVING + """
        app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5

        @app.get("/slow")
        async def slow(request):
            up()
            try:
                await asyncio.Event().wait()
            finally:
                print("request ended", flush=True)

        @app.after_server_start
        async def started(app):
            port = app.state.server_info[0].settings["port"]
            _, app.ctx.writer = await asyncio.open_connection("127.0.0.1", port)
            app.ctx.writer.write(b"GET /slow HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
        """)
    order = [text.find(mark) for mark in ("stopping", "background ended", "request ended", "stopped")]
    assert -1 not in order and order == sorted(order) and code == 3, text


@pytest.mark.parametrize("how", ["fails", "is interrupted"])
def test_a_task_that_exits_does_not_hide_a_start_that_does_not_end(tmp_path, how):
    code, text = stop_single(tmp_path, LEAVING + f"""
        @app.before_server_start
        async def connect(app):
            await asyncio.sleep(0.05)
            if {how == "fails"}:
                raise RuntimeError("no database")
            up()
            await asyncio.Event().wait()
        """, None if how == "fails" else b"up")
    assert "background ended" in text and "stopped" in text, text
    assert ("RuntimeError: no database" in text and code == 1) if how == "fails" else code == 0, text


def test_a_task_that_ignores_its_cancellation_is_left_behind(tmp_path):
    # Also by the next run in the process, which has its own to wait for.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    began = time.monotonic()
    code, text = stop_single(tmp_path, f"""
        import signal

        app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5

        async def stubborn(app):
            while True:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass

        async def polite(app):
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.1)
                print("polite ended", flush=True)

        @app.after_server_start
        async def ready(app):
            if app.ctx.runs == 1:
                app.add_task(stubborn, name="stubborn")
            app.add_task(polite, name="polite")
            asyncio.get_running_loop().call_later(0.2, os.kill, os.getpid(), signal.SIGTERM)

        for app.ctx.runs in (1, 2):
            app.run(host="127.0.0.1", port={port}, single_process=True, access_log=False)
            print("run", app.ctx.runs, "is over", flush=True)
        sys.exit()
        """, None)
    first, second = text.split("run 1 is over")
    assert "Tasks still running after they were cancelled: stubborn" in first, text
    assert "polite ended" in first and "polite ended" in second and "run 2 is over" in second, text
    assert "still running" not in second and code == 0, text
    assert time.monotonic() - began < 10, text


def free_ports(count: int) -> list[int]:
    probes = [socket.socket() for _ in range(count)]
    try:
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        return [probe.getsockname()[1] for probe in probes]
    finally:
        for probe in probes:
            probe.close()


# A second application, served beside the first.
SECOND = BACKGROUND + """
        second = OldmanServer("Second")
        second.add_route(index, "/")
        second.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5
        second.prepare(host="127.0.0.1", port=PORT, single_process=True, access_log=False)

        @second.after_server_stop
        async def second_stopped(app):
            print("Second stopped", flush=True)
"""


@pytest.mark.parametrize("how", ["factory=make", "app_loader=AppLoader(factory=make)", ""])
def test_the_workers_share_the_addresses_that_they_prepare_again(tmp_path, how):
    """No application exists before serve() calls the factory, and each worker
    prepares the addresses once more: it uses those that the main process has
    opened all the same. So does a program that prepares them as it loads."""
    ports = free_ports(3)
    (tmp_path / "app.py").write_text(textwrap.dedent(f"""
        from oldman_server import OldmanServer
        from oldman_server.response import text
        from oldman_server.worker.loader import AppLoader

        async def up(app):
            print("up", flush=True)

        def make():
            first, second = OldmanServer("first"), OldmanServer("second")
            for app, port in zip((first, first, second), {ports}):
                app.prepare("127.0.0.1", port, workers=2)
            for app in (first, second):
                app.get("/")(lambda request: text(request.app.name))
                app.after_server_start(up)
            return first

        if not {how!r}:
            make()
        if __name__ == "__main__":
            OldmanServer.serve({how})
    """))
    process = subprocess.Popen([sys.executable, "app.py"], cwd=tmp_path, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, start_new_session=True)
    try:
        output = read_until(process, b"up", count=4)
        assert output.count(b"up") >= 4 and b"in use" not in output, output.decode(errors="replace")
        assert [get(port) for port in ports] == ["first", "first", "second"]
        process.terminate()
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == 0, output.decode(errors="replace")
    if sys.platform.startswith("linux"):  # it reads /proc
        assert session_gone(process.pid)


@pytest.mark.parametrize(("method", "workers"), [("spawn", 1), ("spawn", 2), ("fork", 1), ("fork", 2)])
def test_a_worker_makes_other_applications_than_the_main_process(tmp_path, method, workers):
    """A name with the process id in it, and an application without an address
    that only the main process has: every address is served all the same."""
    ports = free_ports(2)
    (tmp_path / "app.py").write_text(textwrap.dedent(f"""
        import os
        from oldman_server import OldmanServer
        from oldman_server.response import text

        OldmanServer.start_method = {method!r}

        def make():
            app = OldmanServer(f"app-{{os.getpid()}}")
            if "OLDMAN_SERVER_WORKER_NAME" not in os.environ:
                OldmanServer("tools")
            for port in {ports}:
                app.prepare("127.0.0.1", port, workers={workers})
            app.get("/")(lambda request: text("served"))

            @app.after_server_start
            async def up(app):
                print("up", flush=True)

            return app

        if __name__ == "__main__":
            OldmanServer.serve(factory=make)
    """))
    process = subprocess.Popen([sys.executable, "app.py"], cwd=tmp_path, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, start_new_session=True)
    try:
        output = read_until(process, b"up", count=workers)
        assert output.count(b"up") >= workers and b"in use" not in output, output.decode(errors="replace")
        assert [get(port) for port in ports] == ["served", "served"]
        process.terminate()
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == 0, output.decode(errors="replace")
    if sys.platform.startswith("linux"):  # it reads /proc
        assert session_gone(process.pid)


@pytest.mark.parametrize(("how", "workers"), [("", 1), ("", 2), ("factory=make", 1), ("factory=make", 2)])
def test_a_worker_has_an_address_of_its_own(tmp_path, how, workers):
    """One that the main process does not open (each worker's metrics, say) is
    served besides those that it does."""
    port, *own = free_ports(1 + workers)
    (tmp_path / "app.py").write_text(textwrap.dedent(f"""
        import os
        from oldman_server import OldmanServer
        from oldman_server.response import text

        def make():
            app = OldmanServer("app")
            app.prepare("127.0.0.1", {port}, workers={workers})
            if name := os.environ.get("OLDMAN_SERVER_WORKER_NAME"):  # Oldman-Server-0-0
                app.prepare("127.0.0.1", {own}[int(name.split("-")[-2])])
            app.get("/")(lambda request: text("served"))

            @app.after_server_start
            async def up(app):
                print("up", flush=True)

            return app

        if not {how!r}:
            make()
        if __name__ == "__main__":
            OldmanServer.serve({how})
    """))
    process = subprocess.Popen([sys.executable, "app.py"], cwd=tmp_path, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, start_new_session=True)
    try:
        output = read_until(process, b"up", count=workers)
        assert output.count(b"up") >= workers and b"in use" not in output, output.decode(errors="replace")
        assert [get(each) for each in (port, *own)] == ["served"] * (1 + workers)
        process.terminate()
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == 0, output.decode(errors="replace")
    if sys.platform.startswith("linux"):  # it reads /proc
        assert session_gone(process.pid)


@pytest.mark.parametrize("how", ["stops", "fails", "is interrupted"])
def test_every_address_and_application_is_stopped(tmp_path, how):
    # The servers beside the first one: the second application takes longer
    # than the others to stop, and has a task of its own.
    ports = free_ports(3)
    code, text = stop_single(tmp_path, BACKGROUND.replace('"background ended"', 'app.name, "background ended"') + f"""
        second, third = OldmanServer("Second"), OldmanServer("Third")
        second.before_server_start(begin)

        @second.before_server_stop
        async def slowly(app):
            await asyncio.sleep(0.5)

        for each in (second, third):
            each.add_route(index, "/")

            @each.after_server_stop
            async def ended(app):
                print(app.name, "ended", flush=True)

        app.prepare(host="127.0.0.1", port={ports[0]}, single_process=True, access_log=False)
        second.prepare(host="127.0.0.1", port={ports[1]}, single_process=True, access_log=False)
        third.prepare(host="127.0.0.1", port={ports[2]}, single_process=True, access_log=False)

        @app.after_server_start
        async def start(app):
            if {how == "fails"}:
                raise RuntimeError("no database")
            up()
            if {how == "is interrupted"}:
                await asyncio.Event().wait()
        """, None if how == "fails" else b"up")
    assert "ManagerFailures background ended" in text and "Third ended" in text, text
    assert text.index("ManagerFailures background ended") < text.index("stopped"), text
    assert text.index("Second background ended") < text.index("Second ended"), text
    assert text.count("stopping") == text.count("stopped") == 2, text  # app's, at its two addresses
    assert ("RuntimeError: no database" in text and code) if how == "fails" else code == 0, text


@pytest.mark.parametrize("error", ["RuntimeError", "asyncio.CancelledError"])
def test_a_second_application_stops_in_every_step(tmp_path, error):
    # Whatever happens meanwhile: the first application is stopped again, by
    # its task; the second's before_server_stop, which runs while its address
    # still answers, takes its time and fails; a task of the second does not end.
    port = str(free_ports(1)[0])
    code, text = stop_single(tmp_path, SECOND.replace("PORT", port) + """
        async def watchdog(app):
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.05)
                app.stop()

        async def stubborn(app):
            while True:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass

        @app.after_server_start
        async def started(app):
            app.add_task(watchdog, name="watchdog")
            up()

        @second.before_server_start
        async def begin_second(app):
            app.add_task(background, name="background")
            app.add_task(stubborn, name="stubborn")

        @second.before_server_stop
        async def fail(app):
            await asyncio.sleep(0.2)
            _, writer = await asyncio.open_connection("127.0.0.1", PORT)
            writer.close()
            print("Second stopping", flush=True)
            raise ERROR("cannot flush")
        """.replace("PORT", port).replace("ERROR", error))
    order = [text.find(mark) for mark in (
        "Second stopping", "background ended", "were cancelled: stubborn", "Second stopped", "Server Stopped")]
    assert -1 not in order and order == sorted(order), text
    assert "Exception while Second stops" in text and "Error: cannot flush" in text, text
    assert "never retrieved" not in text and code == 0, text


@pytest.mark.parametrize("uvloop", [True, False])
@pytest.mark.parametrize("path", ["/", "/slow"])
def test_a_client_of_another_address_does_not_hold_the_stop(tmp_path, uvloop, path):
    # Its connection stays open, idle or with a request that is not answered in
    # time. asyncio's own server waits for it to close. (Python 3.14's closes
    # an idle one itself, where it is stopped by cancelling serve_forever().)
    began = time.monotonic()
    code, text = stop_single(tmp_path, f"""
        app.config.USE_UVLOOP = {uvloop}
        app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5
        app.prepare(host="127.0.0.1", port={free_ports(1)[0]}, single_process=True, access_log=False)

        async def client(app):
            other = app.state.server_info[1].settings["port"]
            reader, app.ctx.writer = await asyncio.open_connection("127.0.0.1", other)
            app.ctx.writer.write(b"GET {path} HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
            print("up", await reader.readline(), flush=True)

        @app.get("/slow")
        async def slow(request):
            print("up", flush=True)
            await asyncio.Event().wait()

        @app.after_server_start
        async def started(app):
            app.ctx.client = asyncio.create_task(client(app))
        """)
    assert ("200 OK" in text) is (path == "/") and code == 0, text
    assert text.splitlines().count("stopped") == 2, text  # the listener's
    assert time.monotonic() - began < 8, text


@pytest.mark.parametrize("how", ["fails", "is interrupted"])
def test_a_second_application_that_does_not_start_is_stopped(tmp_path, how):
    # In the steps that pair with those of its start; the first serves on.
    code, text = stop_single(tmp_path, SECOND.replace("PORT", str(free_ports(1)[0])) + f"""
        second.before_server_start(begin)

        @second.before_server_start
        async def connect(app):
            await asyncio.sleep(0.05)
            if {how == "fails"}:
                raise RuntimeError("no database")
            await asyncio.Event().wait()

        @second.before_server_stop
        async def second_stopping(app):
            print("Second stopping", flush=True)

        @app.after_server_start
        async def started(app):
            up()
        """)
    assert text.index("background ended") < text.index("Second stopped"), text
    assert "Second stopping" not in text and code == 0, text
    if how == "fails":
        assert "Exception while Second starts" in text and "RuntimeError: no database" in text, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the native host is Linux only")
def test_the_native_host_of_a_second_application_ends_its_requests(tmp_path):
    # Those that take longer than GRACEFUL_SHUTDOWN_TIMEOUT, on its own.
    port = str(free_ports(1)[0])
    code, text = stop_single(tmp_path, SECOND.replace("PORT", port) + f"""
        app.config.NATIVE_SERVER, second.config.NATIVE_SERVER = False, True

        @second.get("/slow")
        async def slow(request):
            print("up", flush=True)
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.1)
                print("request ended", flush=True)

        @app.after_server_start
        async def started(app):
            _, app.ctx.writer = await asyncio.open_connection("127.0.0.1", {port})
            app.ctx.writer.write(b"GET /slow HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
        """)
    assert "request ended" in text and "Second stopped" in text, text
    assert text.index("request ended") < text.index("Second stopped") and code == 0, text


@pytest.mark.parametrize("fails", [False, True], ids=["stop", "failed start"])
@pytest.mark.parametrize("taken", ["raise ConnectionError('connection lost')", "pass"], ids=["error", "caught"])
@pytest.mark.parametrize("listener", ["before_server_start", "after_server_start"])
def test_a_second_application_whose_start_takes_the_cancellation_is_stopped(tmp_path, listener, taken, fails):
    # A stop cancels it once: a start that raises another error for that, or
    # goes on, was waited for ever.
    code, text = stop_single(tmp_path, SECOND.replace("PORT", str(free_ports(1)[0])) + f"""
        @second.{listener}
        async def connect(app):
            app.ctx.connecting = True
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                {taken}

        @second.after_server_start
        async def ready(app):
            print("Second started", flush=True)

        @second.before_server_stop
        async def second_stopping(app):
            print("Second stopping", flush=True)

        @app.after_server_start
        async def started(app):
            while not hasattr(second.ctx, "connecting"):
                await asyncio.sleep(0.01)
            if {fails}:
                raise RuntimeError("no database")
            up()
        """, None if fails else b"up")
    assert ("Second stopping" in text) is (listener == "after_server_start"), text
    assert ("Second started" in text) is (listener == "after_server_start" and taken == "pass"), text
    assert text.count("Second stopped") == text.count("background ended") == 1, text
    assert ("ConnectionError: connection lost" in text) is (taken != "pass"), text
    assert ("RuntimeError: no database" in text and code) if fails else code == 0, text


def test_a_second_application_that_stops_the_first_as_it_starts(tmp_path):
    # The cancellation comes once its listener has returned: not in one of the
    # steps of its stop.
    code, text = stop_single(tmp_path, SECOND.replace("PORT", str(free_ports(1)[0])) + """
        @second.before_server_start
        async def stop(app):
            while first.state.stage.name != "SERVING" or not hasattr(first.ctx, "up"):
                await asyncio.sleep(0.01)
            first.stop()

        first = app

        @app.after_server_start
        async def started(app):
            asyncio.get_running_loop().call_later(0.2, setattr, app.ctx, "up", True)
        """, None)
    assert "Exception while" not in text and "Second stopped" in text and code == 0, text


def test_other_applications_stop_while_a_first_one_that_failed_does(tmp_path):
    # As in an ordinary stop: the stop takes as long as the longest of theirs.
    _, text = stop_single(tmp_path, SECOND.replace("PORT", str(free_ports(1)[0])) + """
        @second.before_server_stop
        async def second_stopping(app):
            print("Second stopping", flush=True)

        @app.after_server_start
        async def fail(app):
            await asyncio.sleep(0.2)
            raise RuntimeError("no database")

        @app.before_server_stop
        async def flush(app):
            await asyncio.sleep(0.5)
            print("First flushed", flush=True)
        """, None)
    assert text.index("Second stopping") < text.index("First flushed"), text


@pytest.mark.parametrize("how", ["fails", "is interrupted"])
def test_a_start_that_does_not_end_stops_two_addresses_once(tmp_path, how):
    # The server of the second address is there already, but it never served.
    code, text = stop_single(tmp_path, f"""
        app.prepare(host="127.0.0.1", port={free_ports(1)[0]}, single_process=True, access_log=False)

        @app.before_server_start(priority=-1)
        async def connect(app):
            await asyncio.sleep(0.1)
            if {how == "fails"}:
                raise RuntimeError("no database")
            print("up", flush=True)
            await asyncio.Event().wait()
        """, None if how == "fails" else b"up")
    assert "stopping" not in text and text.count("stopped") == 1, text
    assert ("RuntimeError: no database" in text and code) if how == "fails" else code == 0, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_worker_that_fails_to_start_with_a_task_running_ends_the_service(tmp_path):
    process = start(tmp_path, BACKGROUND + """
        @app.after_server_start
        async def fail(app):
            raise RuntimeError("no database")
        """)
    text = finish(process)
    assert "background ended" in text, text
    assert "RuntimeError: no database" in text, text
    assert "main process stopped" in text, text
    assert session_gone(process.pid), text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("method", ["spawn", "forkserver"])
def test_every_process_ends_with_the_signals_for_a_service(tmp_path, method):
    # systemd (KillMode=control-group) sends SIGTERM to every process,
    # multiprocessing's fork server included.
    process = start(
        tmp_path,
        f"""
        OldmanServer.start_method = {method!r}

        @app.after_server_start
        async def started(app):
            print("worker started", flush=True)

        @app.after_server_stop
        async def stopped(app):
            print("worker stopped", flush=True)
        """,
    )
    try:
        text = read_until(process, b"worker started", count=2).decode()
        os.killpg(process.pid, signal.SIGTERM)
        text += finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert text.count("worker stopped") == 2, text
    assert "Traceback" not in text, text
    assert process.returncode == 0, text
    assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("method", ["fork", "spawn", "forkserver"])
def test_the_main_process_waits_for_workers_when_all_get_the_signal(tmp_path, method):
    # multiprocessing's fork server alone tells when a worker has ended.
    process = start(
        tmp_path,
        f"""
        OldmanServer.start_method = {method!r}

        @app.after_server_start
        async def started(app):
            print("worker started", flush=True)

        @app.before_server_stop
        async def stopping(app):
            await asyncio.sleep(1)
            print("worker stopping", app.m.state["state"], flush=True)
        """,
    )
    try:
        text = read_until(process, b"Worker ready", count=2).decode()
        os.killpg(process.pid, signal.SIGTERM)
        text += finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert text.count("worker stopping") == 2, text
    assert text.rindex("worker stopping") < text.index("main process stopped"), text
    assert "Traceback" not in text, text
    assert process.returncode == 0, text
    assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("preload", [None, ["json"], []])
def test_processes_of_the_application_end_with_sigterm_under_forkserver(tmp_path, preload):
    # The fork server ignores it, the processes that it starts do not.
    process = start(
        tmp_path,
        f"""
        import multiprocessing
        import signal
        import time

        OldmanServer.start_method = "forkserver"
        if {preload!r} is not None and __name__ == "__main__":
            multiprocessing.set_forkserver_preload({preload!r})

        def own():
            time.sleep(60)

        @app.main_process_ready
        async def ready(app):
            child = multiprocessing.Process(target=own)
            child.start()
            child.terminate()
            child.join(10)
            server = multiprocessing.forkserver._forkserver
            ignored = [line.split()[1] for line in open(f"/proc/{{server._forkserver_pid}}/status")
                       if line.startswith("SigIgn")][0]
            print("child", child.exitcode, "ignores", bool(int(ignored, 16) >> signal.SIGTERM - 1 & 1),
                  "preloads", server._preload_modules, flush=True)
        """,
    )
    try:
        text = read_until(process, b"preloads", count=1).decode()
        text += read_until(process, b"Worker ready", count=2 - text.count("Worker ready")).decode()
        os.kill(process.pid, signal.SIGTERM)
        text += finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert "child -15 ignores True" in text, text
    assert "oldman_server.worker.forkserver" in text, text
    assert all(f"'{name}'" in text for name in preload or ()), text
    assert "Traceback" not in text and process.returncode == 0, text


@pytest.mark.parametrize("when", ["before", "before, and has ended", "in main_process_start"])
def test_a_fork_server_that_runs_already_is_warned_about(tmp_path, when):
    # It cannot be told to outlast a stop signal any more; the next one can.
    process = start(
        tmp_path,
        f"""
        import multiprocessing
        import os
        import time

        from multiprocessing.forkserver import _forkserver

        OldmanServer.start_method = "forkserver"

        def own():
            pass

        def run_own(*_):
            child = multiprocessing.Process(target=own)
            child.start()
            child.join()

        if {when.startswith("before")} and __name__ == "__main__":
            multiprocessing.set_start_method("forkserver")
            run_own()
            if {when.endswith("ended")}:
                os.kill(_forkserver._forkserver_pid, 9)
                time.sleep(1)
        elif not {when.startswith("before")}:
            app.main_process_start(run_own)
        """,
    )
    warned = when == "before"
    try:
        text = read_until(process, b"Worker ready", count=2).decode()
        (os.kill if warned else os.killpg)(process.pid, signal.SIGTERM)
        text += finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert ("fork server was started before" in text) == warned, text
    assert "Traceback" not in text and process.returncode == 0, text


@pytest.mark.parametrize("method", ["spawn", "forkserver"])
def test_workers_end_when_the_main_process_is_killed(tmp_path, method):
    process = start(
        tmp_path,
        f"""
        OldmanServer.start_method = {method!r}

        @app.after_server_start
        async def report(app):
            print(f"worker pid {{os.getpid()}}", flush=True)
        """,
    )
    try:
        output = read_until(process, b"worker pid", count=2)
        pids = [int(line.split()[-1]) for line in output.decode().splitlines()
                if line.startswith("worker pid")]
        os.kill(process.pid, signal.SIGKILL)
        process.wait()
        survivors = [pid for pid in pids if not gone(pid)]
        assert not survivors, [describe(pid) for pid in survivors]
        if sys.platform.startswith("linux"):  # it reads /proc
            assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.stdout.close()


@pytest.mark.parametrize("method", ["fork", "spawn", "forkserver"])
def test_a_worker_knows_which_one_it_is(tmp_path, method):
    # A process of the start method "forkserver" does not get what the main
    # process has put into its environment since: the name of the worker.
    process = start(
        tmp_path,
        f"""
        from oldman_server.log import logger
        from oldman_server.native.cpus import worker_number

        OldmanServer.start_method = {method!r}
        second = OldmanServer("Second")
        second.add_route(index, "/")

        @second.after_server_start
        async def beside(app):
            print("second in", app.m.name, flush=True)

        @app.after_server_start
        async def report(app):
            logger.info("logged")
            print("first in", app.m.name, worker_number(), app.shared_ctx.is_locked, flush=True)

        @app.main_process_ready
        async def ready(app):
            print("start method", app._get_context().get_start_method(), flush=True)

        if __name__ == "__main__":
            second.prepare(host="127.0.0.1", port={free_ports(1)[0]}, workers=2, access_log=False)
        """,
    )
    try:
        text = read_until(process, b" in Oldman-Server-", count=4).decode()
        os.kill(process.pid, signal.SIGTERM)
        text += finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert f"start method {method}" in text, text
    for number in range(2):
        assert f"second in Oldman-Server-{number}-0" in text, text
        assert f"first in Oldman-Server-{number}-0 {number} True" in text, text
        assert re.search(rf"^Srv {number} .* logged$", text, re.M), text
    assert process.returncode == 0, text


def get(port: int, path: str = "/") -> str:
    import urllib.request

    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
        return response.read().decode()


def test_a_worker_failing_while_it_stops_does_not_end_the_service(tmp_path):
    # Worker 0 restarts itself; its after_server_stop fails. That is the end
    # of an old process, not a failed start: the service goes on.
    marker = tmp_path / "restarted"
    process = start(
        tmp_path,
        f"""
        @app.after_server_start
        async def restart_once(app):
            if app.m.name.startswith("Oldman-Server-0") and not os.path.exists({str(marker)!r}):
                open({str(marker)!r}, "w").close()
                app.m.restart()
            print("worker ready", flush=True)

        @app.after_server_stop
        async def fail_on_stop(app):
            if app.m.name.startswith("Oldman-Server-0"):
                raise ValueError("expected stop failure")
        """,
    )
    try:
        output = read_until(process, b"worker ready", count=3)
        time.sleep(1)
        assert process.poll() is None, output.decode(errors="replace")
        os.kill(process.pid, signal.SIGTERM)
        text = output.decode(errors="replace") + finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert "expected stop failure" in text
    assert "failed after acknowledging" not in text
    assert "main process stopped" in text
    assert process.returncode == 0, text


def test_a_restarted_worker_that_fails_to_start_leaves_the_others(tmp_path):
    # As with auto-reload picking up a broken file: the restarted worker
    # fails before acknowledging; the others go on serving.
    marker = tmp_path / "restarted"
    (tmp_path / "broken_app.py").write_text(
        APP
        + textwrap.dedent(
            f"""
            if os.environ.get("OLDMAN_SERVER_WORKER_NAME", "").startswith(
                    "Oldman-Server-0") and os.path.exists({str(marker)!r}):
                raise SyntaxError("expected import failure")

            @app.after_server_start
            async def restart_once(app):
                if app.m.name.startswith("Oldman-Server-0") and not os.path.exists({str(marker)!r}):
                    open({str(marker)!r}, "w").close()
                    app.m.restart()
                print("worker ready", flush=True)
            """
        )
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Each worker loads the module by name (as oldman's runner does), so the
    # restarted one imports the broken file again.
    (tmp_path / "run.py").write_text(textwrap.dedent(
        f"""
        from oldman_server import OldmanServer
        from oldman_server.worker.loader import AppLoader

        if __name__ == "__main__":
            loader = AppLoader("broken_app:app")
            app = loader.load()
            app.prepare(host="127.0.0.1", port={port}, workers=2)
            OldmanServer.serve(primary=app, app_loader=loader)
        """
    ))
    process = subprocess.Popen(
        [sys.executable, "run.py"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(
            [str(tmp_path), *filter(None, [os.environ.get("PYTHONPATH")])])},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
    )
    try:
        output = read_until(process, b"expected import failure")
        time.sleep(1)
        assert process.poll() is None, output.decode(errors="replace")
        assert get(port) == "ok"
        os.kill(process.pid, signal.SIGTERM)
        text = output.decode(errors="replace") + finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert "failed after acknowledging" not in text
    assert "failed to start" in text
    # Nothing starts it again until the file is mended and it is restarted.
    assert text.count("SyntaxError: expected import failure") == 1, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the native host is Linux only")
@pytest.mark.parametrize("groups, same_thread", [("0,4000;1,4001", False), ("4000;4001", True)],
                         ids=["shards", "same-thread"])
def test_a_native_worker_whose_engine_cannot_start_ends_the_service(tmp_path, groups, same_thread):
    # The worker acknowledges, then its native host fails to start (CPUs
    # that do not exist): the service ends instead of running without it.
    # The groups' size says the mode, whatever the environment sets.
    process = start(
        tmp_path,
        f"""
        app.config.NATIVE_SERVER = True
        app.config.NATIVE_WORKER_CPUS = "{groups}"
        app.config.NATIVE_SAME_THREAD = {same_thread}
        """,
    )
    try:
        text = finish(process, timeout=30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert "shard_cpus must be distinct" in text
    # Reported as a failed start: by the startup wait, or after it.
    assert ("terminated before startup was completed" in text
            or "failed after acknowledging" in text), text
    assert process.returncode == 1


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_worker_stopped_while_it_imports_exits_quietly(tmp_path):
    # The manager stopped every process with SIGINT: a server worker still
    # importing the application's modules (its signal handling not set up
    # yet) raised KeyboardInterrupt there and printed a traceback. A server
    # worker is stopped with SIGTERM, whose default action ends it quietly.
    process = start(
        tmp_path,
        """
        if os.environ.get("OLDMAN_SERVER_WORKER_NAME", "").startswith("Oldman-Server"):
            import time
            print("worker importing", flush=True)
            time.sleep(30)
        """,
    )
    try:
        output = read_until(process, b"worker importing", count=2)
        began = time.monotonic()
        os.kill(process.pid, signal.SIGTERM)
        text = output.decode(errors="replace") + finish(process)
        assert time.monotonic() - began < 10, text
        assert process.returncode == 0, text
        assert "Traceback" not in text and "KeyboardInterrupt" not in text, text
        assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def test_every_application_has_the_main_process_s_state_in_the_workers(tmp_path):
    # A worker that is a new process imports the applications again: what
    # prepare() set in the main process comes with the start, for each.
    process = start(
        tmp_path,
        f"""
        second = OldmanServer("Second")
        second.add_route(index, "/")

        def state(app):
            return (app.state.mode.name, app.config.ACCESS_LOG, app.config.NOISY_EXCEPTIONS,
                    getattr(app.shared_ctx, "name", None))

        @app.main_process_start
        async def share(app):
            app.shared_ctx.name, second.shared_ctx.name = "one", "two"

        @app.after_server_start
        async def first_state(app):
            print("first:", *state(app), flush=True)

        @second.after_server_start
        async def second_state(app):
            print("second:", *state(app), flush=True)

        OldmanServer.start_method = "spawn"
        if __name__ == "__main__":
            second.prepare(host="127.0.0.1", port={free_ports(1)[0]}, workers=2, debug=True,
                           access_log=True, noisy_exceptions=True)
        """,
    )
    try:
        text = read_until(process, b"first:", count=2).decode()
        while text.count("second:") < 2:
            text += read_until(process, b"second:").decode()
        os.kill(process.pid, signal.SIGTERM)
        text += finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert text.count("first: PRODUCTION False False one") == 2, text
    assert text.count("second: DEBUG True True two") == 2, text
    assert process.returncode == 0, text


# The first worker that stops is the one that scale(1) takes, whichever it is.
LEAVES = """
        @app.get("/scale")
        async def scale(request):
            app.m.scale(1)
            return text("scaling")

        @app.before_server_stop
        async def leave(app):
            try:
                os.close(os.open("left", os.O_CREAT | os.O_EXCL))
            except FileExistsError:
                return
            print("leaving", app.m.name, flush=True)
            {then}

        @app.get("/names")
        async def names(request):
            return text(" ".join(app.m.workers))
"""
# What is left when the worker sets a value of its own as it is told to stop:
# it reads its state, the main process writes TERMINATED, it writes its back.
WRITES_BACK = """
            states = app.m.state._state
            states[app.m.name] = {**states[app.m.name], "state": "ACKED"}
"""


def port_of(directory: Path) -> int:
    return int(re.search(r"port=(\d+)", (directory / "app.py").read_text())[1])


def scale_away(directory: Path, then: str) -> tuple[subprocess.Popen, str, str]:
    """A service of which one worker has begun to stop: with its port and
    that worker's name."""
    process = start(directory, LEAVES.replace("{then}", then))
    port = port_of(directory)
    try:
        # Not while one still starts: its stop listeners would not run.
        read_until(process, b"Worker ready", count=2)
        get(port, "/scale")
        output = read_until(process, b"leaving").decode()
        while not (left := re.search(r"leaving (\S+)\n", output)):
            output += read_until(process, b"\n").decode()
    except BaseException:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise
    return process, port, left[1]


@pytest.mark.parametrize("last", ("TERMINATED", "ACKED"))
def test_a_stop_waits_for_a_worker_scaled_away_until_it_ends(tmp_path, last):
    then = f"""{WRITES_BACK if last == "ACKED" else ""}
            await asyncio.sleep(1.5)
            print("left", flush=True)
"""
    process, _, _ = scale_away(tmp_path, then)
    try:
        os.kill(process.pid, signal.SIGTERM)
        began = time.monotonic()
        text = finish(process, timeout=30)
        took = time.monotonic() - began
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    assert process.returncode == 0, text
    assert "timed out" not in text
    assert text.index("left\n") < text.index("Server Stopped"), text
    assert took < 10, text  # the wait for a state that nobody changes any more


def test_the_state_of_a_worker_scaled_away_goes_when_it_ends(tmp_path):
    process, port, left = scale_away(tmp_path, WRITES_BACK)
    try:
        deadline = time.monotonic() + 10
        while left in (names := get(port, "/names").split()):
            assert time.monotonic() < deadline, names
            time.sleep(0.1)
        assert len(names) == 2, names  # the main process and the other worker
        os.kill(process.pid, signal.SIGTERM)
        text = finish(process)
        assert process.returncode == 0, text
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_second_signal_kills_a_worker_scaled_away(tmp_path):
    process, _, _ = scale_away(tmp_path, "__import__('time').sleep(60)")
    try:
        os.kill(process.pid, signal.SIGTERM)
        read_until(process, b"Shutting down")
        # One that comes while the main process still writes that line is
        # taken for the same stop.
        time.sleep(0.5)
        os.kill(process.pid, signal.SIGTERM)
        text = finish(process)
        assert "Killing" in text, text
        assert session_gone(process.pid, timeout=3), text
    finally:
        for pid in session_processes(process.pid):
            os.kill(pid, signal.SIGKILL)
        process.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("change", ("restart()", "restart(zero_downtime=True)", "scale(1)"))
def test_a_worker_that_was_replaced_or_scaled_away_is_reaped(tmp_path, change):
    # The main process starts nothing else afterwards, which would reap it
    # by chance.
    marker = tmp_path / "restarted"
    process = start(
        tmp_path,
        f"""
        @app.after_server_start
        async def change_once(app):
            if app.m.name.startswith("Oldman-Server-0") and not os.path.exists({str(marker)!r}):
                open({str(marker)!r}, "w").close()
                app.m.{change}

        @app.after_server_stop
        async def stopped(app):
            print(f"worker {{os.getpid()}} stopped", flush=True)
        """,
    )
    try:
        output = read_until(process, b" stopped").decode()
        ended = Path("/proc") / re.search(r"worker (\d+) stopped", output)[1]
        deadline = time.monotonic() + 10
        while ended.exists():  # until it is reaped, once it has ended
            assert time.monotonic() < deadline, output
            time.sleep(0.1)
        assert process.poll() is None
        os.kill(process.pid, signal.SIGTERM)
        text = finish(process)
        assert process.returncode == 0, text
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


READY = """
        from oldman_server.native.cpus import worker_number

        @app.after_server_start
        async def ready(app):
            print("ready", app.m.name, worker_number(), os.getpid(), flush=True)
"""


def ready_workers(output: bytes) -> list[tuple[str, int]]:
    """What READY printed: each worker's name and number, and its pid."""
    return [(name.decode(), int(pid))
            for name, pid in re.findall(rb"ready (\S+ \d+) (\d+)", output)]


@pytest.mark.parametrize("end, how", [
    ("os.kill(os.getpid(), 9)", "SIGKILL"),
    ("os.kill(os.getpid(), 15)", "exit code 0"),  # stops as it does at a restart
    ("os._exit(3)", "exit code 3"),
])
def test_a_worker_that_ends_is_replaced(tmp_path, end, how):
    ended = tmp_path / "ended"
    process = start(
        tmp_path,
        READY + f"""
        @app.after_server_start
        async def end_once(app):
            def end():
                {end}

            if app.m.name == "Oldman-Server-0-0" and not os.path.exists({str(ended)!r}):
                open({str(ended)!r}, "w").close()
                asyncio.get_running_loop().call_later(0.5, end)
        """,
    )
    try:
        output = read_until(process, b"ready Oldman", count=3)
        # Every process gets the signal: the workers end, some of them perhaps
        # before the main process has begun the stop, and none is replaced.
        os.killpg(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    text = output.decode()
    first, *_, last = [pid for name, pid in ready_workers(output) if name == "Oldman-Server-0-0 0"]
    assert first != last and len(ready_workers(output)) == 3, text
    assert f"Oldman-Server-0-0 [{first}] ended unexpectedly ({how}): its replacement starts in 0s" in text
    assert text.count("ended unexpectedly") == 1, text
    assert process.returncode == 0, text


@pytest.mark.parametrize("listener, failure", [
    ("before_server_start", "raise RuntimeError('expected failure')"),
    ("after_server_start", "raise RuntimeError('expected failure')"),
    ("after_server_start", "os._exit(3)"),
])
def test_a_replacement_that_ends_is_tried_again_later(tmp_path, listener, failure):
    # The database that a worker needs to start is away, say. The other worker
    # serves on, and the delay grows: a start costs CPU, and fills the log.
    ended, back = tmp_path / "ended", tmp_path / "back"
    process = start(
        tmp_path,
        READY + f"""
        @app.{listener}
        async def fail(app):
            if (app.m.name == "Oldman-Server-0-0" and os.path.exists({str(ended)!r})
                    and not os.path.exists({str(back)!r})):
                {failure}

        @app.after_server_start
        async def end_once(app):
            if app.m.name == "Oldman-Server-0-0" and not os.path.exists({str(ended)!r}):
                open({str(ended)!r}, "w").close()
                asyncio.get_running_loop().call_later(0.5, os._exit, 1)
        """,
    )
    try:
        output = read_until(process, b"its replacement starts in 2s")
        back.touch()
        (other,) = [pid for name, pid in ready_workers(output) if name == "Oldman-Server-1-0 1"]
        os.kill(other, 0)  # it is there
        ready = len(ready_workers(output))
        while len(ready_workers(output)) == ready:
            output += read_until(process, b"ready Oldman")
        os.kill(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    text = output.decode()
    assert re.findall(r"its replacement starts in (\S+)s", text) == ["0", "1", "2"], text
    assert process.returncode == 0, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_value_of_the_old_worker_does_not_undo_the_start_of_the_new_one(tmp_path):
    # app.m.state is read and written back as a whole: a value that the old
    # worker of a zero-downtime restart sets as the new one starts. Both served
    # from then on.
    process = start(tmp_path, READY + """
        @app.get("/restart")
        async def restart(request):
            states = app.m.state._state
            app.m.restart(zero_downtime=True)
            while (new := states[app.m.name])["state"] != "ACKED" or new["pid"] == os.getpid():
                read = new
            states[app.m.name] = {**read, "mine": 1}
            return text(str(os.getpid()))
    """)
    try:
        output = read_until(process, b"ready Oldman", count=2)
        old = int(get(port_of(tmp_path), "/restart"))
        output += read_until(process, b"ready Oldman")
        assert gone(old), output.decode()
        os.kill(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == 0, output.decode()


HANGS = """
        from oldman_server.worker.manager import WorkerManager

        WorkerManager.THRESHOLD = 50  # 5 seconds

        @app.before_server_start
        async def wait_for_the_database(app):
            if app.m.name.startswith("Oldman-Server") and os.path.exists("away"):
                print("hangs", os.getpid(), flush=True)
                {wait}

        @app.get("/pid")
        async def pid(request):
            return text(str(os.getpid()))
"""


def assert_answering(port: int, workers: set[int]) -> None:
    """All of `workers` answer, and no other does; each request is on a
    connection of its own."""
    found, deadline = set(), time.monotonic() + 10
    while len(found) < len(workers) and time.monotonic() < deadline:
        for _ in range(40):
            found.add(int(get(port, "/pid")))
    assert found == workers


@pytest.mark.parametrize("wait", ["await asyncio.sleep(3600)", "import time; time.sleep(3600)"],
                         ids=["awaits", "blocks"])
def test_a_replacement_that_hangs_is_tried_again(tmp_path, wait):
    # It neither fails nor ends: nothing noticed it, and with one worker the
    # service had stopped answering for good.
    process = start(tmp_path, READY + HANGS.format(wait=wait))
    away = tmp_path / "away"
    try:
        output = read_until(process, b"ready Oldman", count=2)
        first = dict(ready_workers(output))["Oldman-Server-0-0 0"]
        away.touch()
        os.kill(first, signal.SIGKILL)
        output += read_until(process, b"hangs", count=2)
        away.unlink()
        output += read_until(process, b"ready Oldman")
        os.kill(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    text = output.decode()
    hung = [int(pid) for pid in re.findall(r"hangs (\d+)", text)]
    assert f"Oldman-Server-0-0 [{hung[0]}] has not started within 5s" in text, text
    assert all(gone(pid, timeout=1) for pid in hung), text
    # A slow machine may take one more.
    assert re.findall(r"its replacement starts in (\S+)s", text)[:3] == ["0", "1", "2"], text
    assert process.returncode == 0, text


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
@pytest.mark.parametrize("again", ["", "zero_downtime=True"], ids=["restart", "zero-downtime"])
def test_a_restart_ends_what_a_failed_zero_downtime_restart_left(tmp_path, again):
    # The new worker does not come up in time, and the old one serves on. It
    # stayed for good, beside that of the next restart, and answered with the
    # old code.
    process = start(tmp_path, READY + HANGS.format(wait="await asyncio.sleep(3600)") + f"""
        @app.get("/restart/<name>")
        async def restart(request, name):
            options = dict(zero_downtime=True) if name == "zero" else dict({again})
            app.m.restart("Oldman-Server-0-0", **options)
            return text("ok")
    """)
    away = tmp_path / "away"
    try:
        output = read_until(process, b"ready Oldman", count=2)
        port = port_of(tmp_path)
        workers = dict(ready_workers(output))
        old, other = workers["Oldman-Server-0-0 0"], workers["Oldman-Server-1-0 1"]
        away.touch()
        get(port, "/restart/zero")
        output += read_until(process, b"has not started within 5s")
        assert_answering(port, {old, other})
        away.unlink()
        get(port, "/restart/again")
        output += read_until(process, b"ready Oldman")
        new = ready_workers(output)[-1][1]
        assert gone(old), output.decode()
        hung = int(re.search(rb"hangs (\d+)", output)[1])
        assert gone(hung, timeout=1), output.decode()
        assert_answering(port, {new, other})
        os.kill(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert b"Traceback" not in output and process.returncode == 0, output.decode()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_zero_downtime_restart_leaves_one_managed_process(tmp_path):
    # It never acknowledges its start, so that the old one ran on beside it.
    process = start(tmp_path, READY + """
        import time

        def job():
            print("job", os.getpid(), flush=True)
            time.sleep(3600)

        @app.main_process_ready
        async def manage(app):
            app.manager.manage("Job", job, {}, transient=True)

        @app.get("/restart")
        async def restart(request):
            app.m.restart(all_workers=True, zero_downtime=True)
            return text("ok")
    """)
    try:
        output = b""
        while not (output.count(b"ready Oldman") == 2 and b"job " in output):
            output += read_until(process, b"\n")
        port = port_of(tmp_path)
        get(port, "/restart")
        while output.count(b"job ") < 2:
            output += read_until(process, b"\n")
        jobs = [int(pid) for pid in re.findall(rb"job (\d+)", output)]
        assert gone(jobs[0]) and not gone(jobs[1], timeout=0.5), output.decode()
        os.kill(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == 0, output.decode()


@pytest.mark.parametrize("then", ["starts", "stops"])
def test_a_replacement_that_the_system_does_not_start(tmp_path, then):
    # No memory for another process, say, which may be what ended the worker:
    # the main process and the other worker go on.
    ended, back = tmp_path / "ended", tmp_path / "back"
    process = start(
        tmp_path,
        READY + f"""
        from multiprocessing import util

        spawn = util.spawnv_passfds

        def fail(path, args, passfds):
            if os.path.exists({str(ended)!r}) and not os.path.exists({str(back)!r}):
                raise BlockingIOError(11, "expected failure")
            return spawn(path, args, passfds)

        util.spawnv_passfds = fail

        @app.after_server_start
        async def end_once(app):
            if app.m.name == "Oldman-Server-0-0" and not os.path.exists({str(ended)!r}):
                open({str(ended)!r}, "w").close()
                asyncio.get_running_loop().call_later(0.5, os._exit, 1)
        """,
    )
    try:
        output = read_until(process, b"its replacement starts in 2s")
        if then == "starts":
            back.touch()
            output += read_until(process, b"ready Oldman")
        os.kill(process.pid, signal.SIGTERM)
        output += finish(process).encode()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    text = output.decode()
    assert text.count("The replacement of Oldman-Server-0-0 could not be started") == 2, text
    assert len(ready_workers(output)) == (3 if then == "starts" else 2), text
    assert "main process stopped" in text and process.returncode == 0, text


@pytest.mark.skipif(not hasattr(os, "waitid"), reason="macOS has os.waitid from Python 3.13 on")
def test_a_process_that_is_ended_as_it_is_started(tmp_path):
    # A stop signal to every process of the service, while the main process
    # starts one: Python 3.14 raises BrokenPipeError for it, which ended the
    # main process with exit code 1, after it had waited for the others.
    process = start(
        tmp_path,
        """
        from multiprocessing import util

        spawn, spawned = util.spawnv_passfds, []

        def ended_at_once(path, args, passfds):
            pid = spawn(path, args, passfds)
            if "--multiprocessing-fork" in map(os.fsdecode, args):
                spawned.append(pid)
                if len(spawned) == 2:  # the first has the shared state
                    os.kill(pid, 15)
                    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
                    os.kill(os.getpid(), 15)
            return pid

        util.spawnv_passfds = ended_at_once
        """,
    )
    text = finish(process)
    assert "Traceback" not in text and "main process stopped" in text, text
    assert process.returncode == 0, text
