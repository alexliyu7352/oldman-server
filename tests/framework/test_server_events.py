import asyncio
import signal

from contextlib import closing
from socket import socket

import pytest

from oldman_server.testing.testing import HOST

from oldman_server import Blueprint, OldmanServer
from oldman_server.exceptions import BadRequest, OldmanServerException

from .conftest import get_port


AVAILABLE_LISTENERS = [
    "before_server_start",
    "after_server_start",
    "before_server_stop",
    "after_server_stop",
]


def create_listener(listener_name, in_list):
    async def _listener(app, loop):
        print(f"DEBUG MESSAGE FOR PYTEST for {listener_name}")
        in_list.insert(0, app.name + listener_name)

    return _listener


def create_listener_no_loop(listener_name, in_list):
    async def _listener(app):
        print(f"DEBUG MESSAGE FOR PYTEST for {listener_name}")
        in_list.insert(0, app.name + listener_name)

    return _listener


def start_stop_app(random_name_app, **run_kwargs):
    @random_name_app.after_server_start
    async def shutdown(app):
        await asyncio.sleep(1.1)
        app.stop()

    try:
        random_name_app.run(
            HOST, get_port(), single_process=True, **run_kwargs
        )
    except KeyboardInterrupt:
        pass


@pytest.mark.parametrize("listener_name", AVAILABLE_LISTENERS)
def test_single_listener(app, listener_name):
    """Test that listeners on their own work"""
    output = []
    # Register listener
    app.listener(listener_name)(create_listener(listener_name, output))
    start_stop_app(app)
    assert app.name + listener_name == output.pop()


@pytest.mark.parametrize("listener_name", AVAILABLE_LISTENERS)
def test_single_listener_no_loop(app, listener_name):
    """Test that listeners on their own work"""
    output = []
    # Register listener
    app.listener(listener_name)(create_listener_no_loop(listener_name, output))
    start_stop_app(app)
    assert app.name + listener_name == output.pop()


@pytest.mark.parametrize("listener_name", AVAILABLE_LISTENERS)
def test_register_listener(app, listener_name):
    """
    Test that listeners on their own work with
    app.register_listener method
    """
    output = []
    # Register listener
    listener = create_listener(listener_name, output)
    app.register_listener(listener, event=listener_name)
    start_stop_app(app)
    assert app.name + listener_name == output.pop()


def test_all_listeners(app):
    output = []
    for listener_name in AVAILABLE_LISTENERS:
        listener = create_listener(listener_name, output)
        app.listener(listener_name)(listener)
    start_stop_app(app)
    for listener_name in AVAILABLE_LISTENERS:
        assert app.name + listener_name == output.pop()


def test_all_listeners_as_convenience(app):
    output = []
    for listener_name in AVAILABLE_LISTENERS:
        listener = create_listener(listener_name, output)
        method = getattr(app, listener_name)
        method(listener)
    start_stop_app(app)
    for listener_name in AVAILABLE_LISTENERS:
        assert app.name + listener_name == output.pop()


@pytest.mark.asyncio
async def test_trigger_before_events_create_server(app, port):
    class MyDb:
        pass

    @app.listener("before_server_start")
    async def init_db(app, loop):
        app.ctx.db = MyDb()

    srv = await app.create_server(
        debug=True, return_asyncio_server=True, port=port
    )
    await srv.startup()
    await srv.before_start()

    assert hasattr(app.ctx, "db")
    assert isinstance(app.ctx.db, MyDb)


@pytest.mark.parametrize("steps", (*range(12), 50, 500))
def test_a_cancelled_create_server_leaves_no_server(app, port, steps):
    # Its start went on without it, and the server had no owner to close it.
    # (asyncio's own loop.create_server() leaves one when it is cancelled at
    # its last step.)
    uvloop = pytest.importorskip("uvloop")

    async def main():
        start = asyncio.ensure_future(
            app.create_server("127.0.0.1", port, return_asyncio_server=True)
        )
        for _ in range(steps):
            await asyncio.sleep(0)
        start.cancel()
        try:
            server = await start
        except asyncio.CancelledError:
            pass
        else:  # it was there before
            server.close()
            await server.wait_closed()
        # What still runs by itself starts its server.
        await asyncio.sleep(0.05)
        with closing(socket()) as client:
            return client.connect_ex(("127.0.0.1", port))

    assert uvloop.run(main())


@pytest.mark.asyncio
async def test_trigger_before_events_create_server_missing_event(app):
    class MyDb:
        pass

    with pytest.raises(BadRequest):

        @app.listener
        async def init_db(app, loop):
            app.ctx.db = MyDb()

    assert not hasattr(app.ctx, "db")


@pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="no SIGALRM on Windows")
def test_create_server_trigger_events(loop, app):
    """Test if create_server can trigger server events"""

    def stop_on_alarm(signum, frame):
        raise KeyboardInterrupt("...")

    flag1 = False
    flag2 = False
    flag3 = False

    async def stop(app, loop):
        nonlocal flag1
        flag1 = True

    async def before_stop(app, loop):
        nonlocal flag2
        flag2 = True

    async def after_stop(app, loop):
        nonlocal flag3
        flag3 = True

    app.listener("after_server_start")(stop)
    app.listener("before_server_stop")(before_stop)
    app.listener("after_server_stop")(after_stop)

    # Use random port for tests

    signal.signal(signal.SIGALRM, stop_on_alarm)
    signal.alarm(1)
    with closing(socket()) as sock:
        sock.bind(("127.0.0.1", 0))

        serv_coro = app.create_server(
            return_asyncio_server=True, sock=sock, debug=True
        )
        serv_task = asyncio.ensure_future(serv_coro, loop=loop)
        server = loop.run_until_complete(serv_task)
        loop.run_until_complete(server.startup())
        loop.run_until_complete(server.after_start())
        try:
            loop.run_forever()
        except KeyboardInterrupt:
            # run_forever has returned. (loop.stop() here would end the next
            # run_until_complete after one iteration, before a server that
            # takes several to close has closed.)
            pass
        finally:
            # Run the on_stop function if provided
            loop.run_until_complete(server.before_stop())

            # Wait for server to close
            close_task = server.close()
            loop.run_until_complete(close_task)

            # Complete all tasks on the loop
            for connection in server.connections:
                connection.close_if_idle()
            loop.run_until_complete(server.after_stop())
        assert flag1 and flag2 and flag3


@pytest.mark.asyncio
async def test_missing_startup_raises_exception(app, port):
    @app.listener("before_server_start")
    async def init_db(app, loop): ...

    srv = await app.create_server(
        debug=True, return_asyncio_server=True, port=port
    )

    with pytest.raises(OldmanServerException):
        await srv.before_start()


def test_reload_listeners_attached(app):
    async def dummy(*_): ...

    app.reload_process_start(dummy)
    app.reload_process_stop(dummy)
    app.listener("reload_process_start")(dummy)
    app.listener("reload_process_stop")(dummy)

    assert len(app.listeners.get("reload_process_start")) == 2
    assert len(app.listeners.get("reload_process_stop")) == 2


def test_priority_ordering(app):
    output = []
    bp = Blueprint("bp")

    @app.before_server_start
    async def first(app):
        output.append("first")

    @app.listener("before_server_start", priority=2)
    async def second(app):
        output.append("second")

    @app.before_server_start(priority=3)
    async def third(app):
        output.append("third")

    @bp.before_server_start
    async def bp_first(app):
        output.append("bp_first")

    @bp.listener("before_server_start", priority=2)
    async def bp_second(app):
        output.append("bp_second")

    @bp.before_server_start(priority=3)
    async def bp_third(app):
        output.append("bp_third")

    @app.before_server_start
    async def fourth(app):
        output.append("fourth")

    app.blueprint(bp)
    start_stop_app(app)

    # The order of the listeners is:
    # priority descending, app before bp, definition order ascending
    assert output == [
        "third",
        "bp_third",
        "second",
        "bp_second",
        "first",
        "fourth",
        "bp_first",
    ]


SHORTCUTS = [
    "main_process_start",
    "main_process_ready",
    "main_process_stop",
    "reload_process_start",
    "reload_process_stop",
    "before_reload_trigger",
    "after_reload_trigger",
    "before_server_start",
    "after_server_start",
    "before_server_stop",
    "after_server_stop",
]


@pytest.mark.parametrize("event", SHORTCUTS)
def test_every_listener_shortcut_takes_a_priority(app, event):
    async def plain(app):
        ...

    async def called(app):
        ...

    async def prioritized(app):
        ...

    shortcut = getattr(app, event)
    shortcut(plain)
    shortcut()(called)
    shortcut(priority=5)(prioritized)
    futures = [future for future in app._future_listeners if future.event == event]
    assert [future.listener.__name__ for future in futures] == ["plain", "called", "prioritized"]
    assert [future.priority for future in futures] == [0, 0, 5]


def test_stop_listeners_run_by_priority(app):
    output = []

    @app.after_server_stop
    async def plain(app):
        output.append("plain")

    @app.after_server_stop(priority=10)
    async def outer(app):
        output.append("outer")

    start_stop_app(app)
    # The stop events run in the reverse of the start order: the highest
    # priority, the first set up, is released last.
    assert output == ["plain", "outer"]


def new_loop(kind):
    if kind == "asyncio":
        return asyncio.SelectorEventLoop
    return pytest.importorskip("uvloop").new_event_loop


@pytest.mark.parametrize("kind", ("asyncio", "uvloop"))
@pytest.mark.parametrize("event, caller", (
    ("before_server_start", "this"), ("after_server_start", "this"), ("after_server_start", "another"),
))
def test_app_stop_as_a_step_of_the_start_ends(app, port, monkeypatch, event, caller, kind):
    """In the very turn of the event loop in which the listeners of the start
    end, that is, from a request or a task: the server stops, as if it had been
    called a turn earlier or later. The same loop serves the other application."""
    monkeypatch.setattr(asyncio, "new_event_loop", new_loop(kind))
    app.add_fixed_response("/", "")
    app.prepare(host="127.0.0.1", port=port, single_process=True)
    other = OldmanServer("other")
    other.add_fixed_response("/", "")
    if caller == "another":
        other.prepare(host="127.0.0.1", port=get_port(), single_process=True)
    late = []

    def too_late():
        late.append(event)
        app.stop()

    @app.listener(event)
    async def soon(app):
        loop = asyncio.get_running_loop()
        assert type(loop).__module__.startswith(kind)
        loop.call_soon((app if caller == "this" else other).stop)
        loop.call_later(2, too_late)

    OldmanServer.serve_single(primary=app)
    assert not late
