import asyncio
import logging
import multiprocessing
import os
import pickle
import random
import signal
import sys
import tempfile

from asyncio import sleep
from pathlib import Path

import pytest

from oldman_server.testing.testing import HOST

from oldman_server import Blueprint, text
from oldman_server.compat import use_context
from oldman_server.log import logger


pytestmark = pytest.mark.xdist_group(name="process_spawning")


@pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"),
    reason="SIGALRM is not implemented for this platform, we have to come "
    "up with another timeout strategy to test these",
)
@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="This test requires fork context",
)
def test_multiprocessing(app, port):
    """Tests that the number of children we produce is correct"""
    # Selects a number at random so we can spot check
    num_workers = random.choice(range(2, multiprocessing.cpu_count() * 2 + 1))
    process_list = set()

    @app.after_server_start
    async def shutdown(app):
        await sleep(2.1)
        app.stop()

    def stop_on_alarm(*args):
        for process in multiprocessing.active_children():
            process_list.add(process.pid)

    signal.signal(signal.SIGALRM, stop_on_alarm)
    signal.alarm(2)
    with use_context("fork"):
        app.run(HOST, port, workers=num_workers, debug=True)

    assert len(process_list) == num_workers + 1


@pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"),
    reason="SIGALRM is not implemented for this platform",
)
@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="This test requires fork context",
)
def test_multiprocessing_with_blueprint(app: object, port) -> object:
    # Selects a number at random so we can spot check
    num_workers = random.choice(range(2, multiprocessing.cpu_count() * 2 + 1))
    process_list = set()

    @app.after_server_start
    async def shutdown(app):
        await sleep(2.1)
        app.stop()

    def stop_on_alarm(*args):
        for process in multiprocessing.active_children():
            process_list.add(process.pid)

    signal.signal(signal.SIGALRM, stop_on_alarm)
    signal.alarm(2)

    bp = Blueprint("test_text")
    app.blueprint(bp)
    with use_context("fork"):
        app.run(HOST, port, workers=num_workers, debug=True)

    assert len(process_list) == num_workers + 1


# this function must be outside a test function so that it can be
# able to be pickled (local functions cannot be pickled).
def handler(request):
    return text("Hello")


def stop(app):
    app.stop()


# Multiprocessing on Windows requires app to be able to be pickled
@pytest.mark.parametrize("protocol", [3, 4])
def test_pickle_app(app, protocol, port):
    app.route("/")(handler)
    app.after_server_start(stop)
    app.router.reset()
    app.signal_router.reset()
    p_app = pickle.dumps(app, protocol=protocol)
    del app
    up_p_app = pickle.loads(p_app)
    assert up_p_app
    up_p_app.run(single_process=True, port=port)


@pytest.mark.parametrize("protocol", [3, 4])
def test_pickle_app_with_bp(app, protocol, port):
    bp = Blueprint("test_text")
    bp.route("/")(handler)
    bp.after_server_start(stop)
    app.blueprint(bp)
    app.router.reset()
    app.signal_router.reset()
    p_app = pickle.dumps(app, protocol=protocol)
    del app
    up_p_app = pickle.loads(p_app)
    assert up_p_app
    up_p_app.run(single_process=True, port=port)


@pytest.mark.parametrize("protocol", [3, 4])
def test_pickle_app_with_static(app, protocol):
    app.route("/")(handler)
    app.after_server_start(stop)
    app.static("/static", "/tmp/static")
    app.router.reset()
    app.signal_router.reset()
    p_app = pickle.dumps(app, protocol=protocol)
    del app
    up_p_app = pickle.loads(p_app)
    assert up_p_app
    up_p_app.run(single_process=True)


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="This test requires fork context",
)
def test_main_process_event(app, caplog, port):
    # Selects a number at random so we can spot check
    num_workers = random.choice(range(2, multiprocessing.cpu_count() * 2 + 1))

    app.after_server_start(stop)

    @app.listener("main_process_start")
    def main_process_start(app, loop):
        logger.info("main_process_start")

    @app.listener("main_process_stop")
    def main_process_stop(app, loop):
        logger.info("main_process_stop")

    @app.main_process_start
    def main_process_start2(app, loop):
        logger.info("main_process_start")

    @app.main_process_stop
    def main_process_stop2(app, loop):
        logger.info("main_process_stop")

    with use_context("fork"):
        with caplog.at_level(logging.INFO):
            app.run(HOST, port, workers=num_workers)

    assert (
        caplog.record_tuples.count(("oldman_server.root", 20, "main_process_start"))
        == 2
    )
    assert (
        caplog.record_tuples.count(("oldman_server.root", 20, "main_process_stop"))
        == 2
    )


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="This test requires fork context",
)
@pytest.mark.parametrize("workers", (1, 2))
def test_main_process_stop_runs_in_reverse_order(app, port, workers):
    """Like every stop event, main_process_stop runs in the reverse of its
    registration: what was set up first is released last."""
    order = []

    @app.main_process_stop
    async def first(app):
        order.append("first")

    @app.main_process_stop
    async def second(app):
        order.append("second")

    @app.after_server_start
    async def stop(app):
        app.stop()

    with use_context("fork"):
        app.run(HOST, port, workers=workers)

    assert order == ["second", "first"]


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"),
    reason="This test requires fork context",
)
@pytest.mark.parametrize("workers", (1, 2))
def test_a_failing_main_process_stop_does_not_skip_the_others(app, tmp_path, caplog, workers):
    order = []
    # A unix socket's path is short (108 characters, on macOS 104).
    directory = tempfile.TemporaryDirectory(dir="/tmp")
    unix = Path(directory.name, "s")

    @app.main_process_stop
    async def last(app):
        order.append("last")

    @app.main_process_stop
    async def first(app):
        order.append("first")
        raise ValueError("of the first")

    @app.main_process_stop
    async def cancelled(app):
        order.append("cancelled")
        raise asyncio.CancelledError

    @app.main_process_stop
    async def second(app):
        order.append("second")
        raise ValueError("of the second")

    @app.after_server_start
    async def stop(app):
        tmp_path.joinpath("served").touch()
        app.stop()

    with directory, use_context("fork"):
        with pytest.raises(ValueError, match="of the second"):
            app.run(unix=str(unix), workers=workers)
        assert not unix.exists()

    assert tmp_path.joinpath("served").exists()
    assert order == ["second", "cancelled", "first", "last"]
    assert "ValueError: of the first" in caplog.text
    # Nor what the main process does after them
    assert "OLDMAN_SERVER_STARTUP_LOGGED" not in os.environ
    assert not multiprocessing.active_children()
