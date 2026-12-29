"""A service with worker processes runs its stop listeners to their end, however
it is stopped. On Windows above all, where a process can only end another one at
once and Ctrl+C comes from the console: the service has one of its own here.
"""
import os
import socket
import subprocess
import sys

import pytest


SERVICE = '''
import asyncio
import ctypes
import os
import signal
import subprocess
import sys
import time

from pathlib import Path
from urllib.request import urlopen

from oldman_server import OldmanServer, text

how, port = sys.argv[1:3]
app = OldmanServer("stops")


def pids(event):
    return {path.suffix for path in Path().glob(f"{event}.*")}


def add(event, seconds=0.2):
    @app.listener(event)
    async def listener(app):
        Path(f"{event}-begun.{os.getpid()}").touch()
        await asyncio.sleep(seconds)
        Path(f"{event}.{os.getpid()}").touch()


for event in ("main_process_start", "main_process_stop", "reload_process_start", "reload_process_stop",
              "after_server_start", "after_server_stop"):
    add(event)
add("before_server_start", 5 if how == "start" else 0.2)
add("before_server_stop", 3600 if how == "twice" else 0.2)


@app.after_server_start
async def stop(app):
    async def when_told():
        while not Path("go").exists():
            await asyncio.sleep(0.05)
        app.stop()

    if how == "app.stop":
        app.add_task(when_told())
    if how == "requests":
        app.add_task(beat())


async def beat():
    """Notes for how long the event loop has stood still at most."""
    longest, last = 0, time.monotonic()
    while True:
        await asyncio.sleep(0.05)
        now = time.monotonic()
        if now - last > longest:
            longest = now - last
            Path(f"still.{os.getpid()}").write_text(str(longest))
        last = now


@app.get("/")
async def index(request):
    return text("")


def wait_for(event, count):
    end = time.monotonic() + 40
    while len(pids(event)) < count:
        assert service.poll() is None and time.monotonic() < end, event
        time.sleep(0.05)


def ctrl_c():
    if os.name != "nt":
        os.killpg(0, signal.SIGINT)
    elif not ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0):
        raise ctypes.WinError()


if __name__ == "__main__" and sys.argv[3:]:
    workers = {"workers": 2} if how != "reload" else {"auto_reload": True, "reload_dir": "watched"}
    app.run(host="127.0.0.1", port=int(port), access_log=False, **workers)
elif __name__ == "__main__":
    # The console of the service, which gets Ctrl+C as well
    if os.name == "nt":
        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    signal.signal(signal.SIGINT, lambda *_: None)
    service = subprocess.Popen([sys.executable, __file__, how, port, "serve"])
    try:
        wait_for("before_server_start-begun" if how == "start" else "after_server_start", 1 if how == "reload" else 2)
        time.sleep(1.5)
        if how == "reload":
            os.utime("watched/file.txt", (time.time() + 10,) * 2)
            wait_for("after_server_start", 2)
            time.sleep(0.5)
        for _ in range(8 if how == "requests" else 0):
            urlopen(f"http://127.0.0.1:{port}/").close()
            time.sleep(1.5)
        if how == "app.stop":
            Path("go").touch()
        else:
            ctrl_c()
        if how == "twice":
            wait_for("before_server_stop-begun", 2)
            time.sleep(1)
            assert service.poll() is None
            ctrl_c()
        Path("status").write_text(str(service.wait(15)))
    finally:
        if service.poll() is None and os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(service.pid)])
'''


@pytest.mark.parametrize("how", [
    "ctrl_c", "app.stop", "reload", "start", "twice",
    # A connection that another worker takes holds up none of them (SharedListener)
    pytest.param("requests", marks=pytest.mark.skipif(os.name != "nt", reason="accept() does not wait elsewhere")),
])
def test_the_stop_listeners_run(tmp_path, how):
    tmp_path.joinpath("service.py").write_text(SERVICE)
    tmp_path.joinpath("watched").mkdir()
    tmp_path.joinpath("watched", "file.txt").touch()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    options = (
        {"creationflags": subprocess.CREATE_NEW_CONSOLE} if os.name == "nt" else {"start_new_session": True}
    )
    with open(tmp_path / "output.txt", "wb") as output:
        console = subprocess.Popen([sys.executable, "service.py", how, str(port)], cwd=tmp_path,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=output, **options)
        try:
            console.wait(100)
        finally:
            if os.name == "nt":
                console.kill()
            else:
                try:
                    os.killpg(console.pid, 9)
                except ProcessLookupError:
                    pass
    text = (tmp_path / "output.txt").read_text(errors="replace")

    def pids(event):
        return {path.suffix for path in tmp_path.glob(f"{event}.*")}

    status = tmp_path / "status"
    assert status.exists(), text  # it has ended by itself
    if how == "twice":  # the second ends what the first has the workers run
        assert pids("main_process_stop"), text
        assert not pids("before_server_stop"), text
        return
    for path in tmp_path.glob("still.*"):
        assert float(path.read_text()) < 1.4, text
    assert status.read_text() == "0", text
    assert "Traceback" not in text, text
    for start, stop in (("before_server_start-begun", "after_server_stop"),
                        ("after_server_start-begun", "before_server_stop"),
                        ("main_process_start", "main_process_stop"),
                        ("reload_process_start", "reload_process_stop")):
        assert pids(start) == pids(stop), (stop, text)
    assert len(pids("before_server_start-begun")) == 2, text
