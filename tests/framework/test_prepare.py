import logging
import os

from pathlib import Path
from unittest.mock import Mock

import pytest

from oldman_server import OldmanServer
from oldman_server.application.state import ApplicationServerInfo
from oldman_server.native import native_server
from oldman_server.native.cpus import fast_workers


@pytest.fixture(autouse=True)
def no_skip():
    should_auto_reload = OldmanServer.should_auto_reload
    OldmanServer.should_auto_reload = Mock(return_value=False)
    yield
    OldmanServer._app_registry = {}
    OldmanServer.should_auto_reload = should_auto_reload
    try:
        del os.environ["OLDMAN_SERVER_STARTUP_LOGGED"]
    except KeyError:
        ...


def get_primary(app: OldmanServer) -> ApplicationServerInfo:
    return app.state.server_info[0]


def test_dev(app: OldmanServer):
    app.prepare(dev=True)

    assert app.state.is_debug
    assert app.state.auto_reload


@pytest.mark.parametrize("dirs", ("./foo", ("./foo", "./bar")))
def test_reload_dir(app: OldmanServer, dirs, caplog):
    messages = []
    with caplog.at_level(logging.WARNING):
        app.prepare(reload_dir=dirs)

    if isinstance(dirs, str):
        dirs = (dirs,)
        for d in dirs:
            assert Path(d) in app.state.reload_dirs
            messages.append(
                f"Directory {d} could not be located",
            )

    for message in messages:
        assert ("oldman_server.root", logging.WARNING, message) in caplog.record_tuples


def test_fast(app: OldmanServer, caplog):
    @app.after_server_start
    async def stop(app, _):
        app.stop()

    try:
        workers = len(os.sched_getaffinity(0))
    except AttributeError:
        workers = os.cpu_count() or 1
    if native_server(app.config):
        # A native worker runs Python and its shards on 1 + NATIVE_SHARDS CPUs.
        workers = fast_workers(app.config)

    with caplog.at_level(logging.INFO):
        app.prepare(fast=True)

    assert app.state.fast
    assert app.state.workers == workers

    messages = [m[2] for m in caplog.record_tuples]
    fragment = f"(production mode, {workers} worker{'s' if workers != 1 else ''})"
    assert any(message.endswith(fragment) for message in messages), messages


def test_a_run_s_mode_is_its_own(app: OldmanServer):
    from oldman_server.application.state import Mode

    # Within one run, another address can only turn debug and auto-reload on.
    app.prepare(debug=True, auto_reload=True, port=9991)
    app.prepare(port=9992)
    assert app.state.mode is Mode.DEBUG
    assert app.state.auto_reload
    # A run ends by clearing its server_info; the next one starts afresh.
    app.state.server_info.clear()
    app.prepare(port=9993)
    assert app.state.mode is Mode.PRODUCTION
    assert not app.state.auto_reload


@pytest.mark.parametrize("workers", (1, 2))
def test_port_0_is_one_the_system_picks(tmp_path, workers):
    import re
    import subprocess
    import sys

    script = tmp_path / "any_port.py"
    script.write_text(f"""
import urllib.request

from oldman_server import OldmanServer
from oldman_server.response import text

app = OldmanServer("AnyPort")


@app.get("/")
async def index(request):
    return text(f"port {{request.server_port}}")


@app.after_server_start
async def ask(app):
    import asyncio
    import re

    def get():
        port = re.search(r":([0-9]+)$", app.serve_location)[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/", timeout=5) as response:
            return response.read().decode(), port

    print("answer", *await asyncio.get_running_loop().run_in_executor(None, get), flush=True)
    app.stop() if {workers} == 1 else app.m.terminate()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=0, workers={workers}, access_log=False)
""")
    completed = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    output = completed.stdout + completed.stderr
    answer = re.search(r"answer port (\d+) (\d+)", output)
    assert answer, output
    served, located = answer.groups()
    assert served == located and int(served) not in (0, 8000), output
    # Known when it is bound, after the line about the start.
    assert "AnyPort on http://127.0.0.1:0 (" in output, output
    assert output.count(f"AnyPort listens on http://127.0.0.1:{served}\n") == 1, output


@pytest.mark.parametrize("workers", (1, 2))
@pytest.mark.parametrize("first", ("any", "fixed"))
def test_port_0_with_two_applications(tmp_path, port, first, workers):
    # Each address is served by its own application, whichever of them has
    # the port that the system picks.
    import subprocess
    import sys

    script = tmp_path / "two_ports.py"
    script.write_text(f"""
import asyncio
import re
import urllib.request

from oldman_server import OldmanServer
from oldman_server.response import text

first, second = OldmanServer("First"), OldmanServer("Second")
for each in (first, second):
    each.add_route(lambda request, name=each.name: text(name), "/", name="index")


@first.after_server_start
async def ask(app):
    def get(app):
        port = re.search(r":([0-9]+)$", app.serve_location)[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{{port}}/", timeout=5) as response:
            return response.read().decode()

    for _ in range(4):
        print("answers", *[await asyncio.to_thread(get, each) for each in (first, second)], flush=True)
    app.stop() if {workers} == 1 else app.m.terminate()


if __name__ == "__main__":
    first.prepare(host="127.0.0.1", port={port if first == "fixed" else 0}, workers={workers}, access_log=False)
    second.prepare(host="127.0.0.1", port=0, workers={workers}, access_log=False)
    OldmanServer.serve{"_single" if workers == 1 else ""}()
""")
    completed = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    output = completed.stdout + completed.stderr
    answers = [line for line in output.splitlines() if line.startswith("answers")]
    assert len(answers) >= 4 and set(answers) == {"answers First Second"}, output
    assert output.count("Second listens on http://127.0.0.1:") == 1, output
    assert output.count("First listens on http://127.0.0.1:") == (first == "any"), output
