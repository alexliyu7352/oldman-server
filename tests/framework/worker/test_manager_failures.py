"""The worker manager ends the service on startup failures and shutdown
signals, and workers do not outlive the main process.

Each scenario runs a real app with two worker processes in its own session.
"""
import os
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


def start(directory: Path, body: str) -> subprocess.Popen:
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
                        access_log=False)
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
            stat = (entry / "stat").read_text()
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
        process.wait(timeout=15)
        elapsed = time.monotonic() - began
    finally:
        text = finish(process)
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


def test_workers_end_when_the_main_process_is_killed(tmp_path):
    process = start(
        tmp_path,
        """
        @app.after_server_start
        async def report(app):
            print(f"worker pid {os.getpid()}", flush=True)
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
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.stdout.close()


def get(port: int) -> str:
    import urllib.request

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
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
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(tmp_path)},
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
