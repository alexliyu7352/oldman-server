"""How a WebSocket connection ends: its tasks finish with it, and a lost
connection reaches the handler. The suite runs on both servers (the native
host, and the asyncio server with OLDMAN_SERVER_NATIVE_SERVER=false)."""
import asyncio
import os
import signal
import socket
import struct
import subprocess
import sys
import textwrap
import time

import pytest

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK
from websockets.protocol import State

from oldman_server import OldmanServer


def websocket_tasks():
    """Pending tasks of WebSocket connections (auto-closer, keepalive ping)."""
    return sorted(
        task.get_coro().__qualname__
        for task in asyncio.all_tasks()
        if task.get_coro().__qualname__.startswith("WebsocketImplProtocol.")
    )


async def until(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


async def test_websockets_the_server_closes_leave_no_tasks():
    app = OldmanServer("WsLeaveNoTasks")

    @app.websocket("/greet")
    async def greet(request, ws):
        await ws.send("hi")  # then the handler ends: the server closes

    async with app.async_test_client as client:
        for _ in range(20):
            async with connect(f"ws://127.0.0.1:{client.port}/greet") as ws:
                assert await ws.recv() == "hi"
                with pytest.raises(ConnectionClosedOK):
                    await ws.recv()
        assert await until(lambda: not websocket_tasks()), websocket_tasks()


async def test_a_lost_connection_cancels_a_handler_that_does_not_receive():
    app = OldmanServer("WsLostCancels")
    app.ctx.events = []

    @app.websocket("/sleep")
    async def sleep(request, ws):
        try:
            await asyncio.sleep(30)  # not reading: the peer's end cannot reach it
        except asyncio.CancelledError:
            app.ctx.events.append("cancelled")
            raise

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/sleep")
        await asyncio.sleep(0.2)
        ws.transport.abort()  # no closing handshake
        assert await until(lambda: app.ctx.events == ["cancelled"])
        assert await until(lambda: not websocket_tasks()), websocket_tasks()


def collecting_app(name):
    """An app whose handler reads to the end: what it received, and whether
    the code after its loop and the after signal ran."""
    app = OldmanServer(name)
    app.ctx.received, app.ctx.events = [], []

    @app.websocket("/collect")
    async def collect(request, ws):
        async for message in ws:
            app.ctx.received.append(message)
        app.ctx.events.append("after loop")

    @app.signal("websocket.handler.after")
    async def after(request, websocket):
        app.ctx.events.append("after signal")

    @app.signal("websocket.handler.exception")
    async def failed(request, websocket, exception):
        app.ctx.events.append(f"exception {type(exception).__name__}")

    return app


MESSAGES = [f"m{index}" for index in range(5)]


async def send_messages(ws):
    for message in MESSAGES:
        await ws.send(message)


async def test_a_normal_close_comes_after_every_message():
    # The client sends five messages and closes at once: the handler gets
    # all five, its async for ends, and the after signal is dispatched.
    app = collecting_app("WsNormalClose")
    async with app.async_test_client as client:
        async with connect(f"ws://127.0.0.1:{client.port}/collect") as ws:
            await send_messages(ws)
        assert await until(lambda: "after signal" in app.ctx.events), app.ctx.events
    assert app.ctx.received == MESSAGES
    assert app.ctx.events == ["after loop", "after signal"]


def test_a_normal_close_through_the_test_client():
    app = collecting_app("WsNormalCloseTestClient")
    app.test_client.websocket("/collect", mimic=send_messages)
    # The test client sends an empty message after the mimic, then closes.
    assert app.ctx.received == [*MESSAGES, ""]
    assert app.ctx.events == ["after loop", "after signal"]


def test_a_normal_close_through_the_reusable_client():
    from oldman_server.testing.reusable import ReusableClient

    app = collecting_app("WsNormalCloseReusable")
    with ReusableClient(app) as client:
        client.websocket("/collect", mimic=send_messages)
        client.get("/collect")  # the server keeps running: a 426 meanwhile
    assert app.ctx.received == [*MESSAGES, ""]
    assert app.ctx.events == ["after loop", "after signal"]


async def test_a_normal_close_through_the_async_test_client():
    app = collecting_app("WsNormalCloseAsync")
    async with app.async_test_client as client:
        await client.websocket("/collect", mimic=send_messages)
        assert await until(lambda: "after signal" in app.ctx.events), app.ctx.events
    assert app.ctx.received == [*MESSAGES, ""]
    assert app.ctx.events == ["after loop", "after signal"]


async def test_recv_after_a_timeout_still_receives():
    app = OldmanServer("WsRecvAfterTimeout")

    @app.websocket("/late")
    async def late(request, ws):
        assert await ws.recv(timeout=0.05) is None
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.05)
        await ws.send(await ws.recv())

    async with app.async_test_client as client:
        async with connect(f"ws://127.0.0.1:{client.port}/late") as ws:
            await asyncio.sleep(0.3)
            await ws.send("late")
            assert await ws.recv() == "late"


async def test_a_lost_connection_ends_recv_with_connection_closed_error():
    app = OldmanServer("WsLostRecv")
    app.ctx.events = []

    @app.websocket("/held")
    async def held(request, ws):
        try:
            await ws.recv()
        except BaseException as error:
            app.ctx.events.append(type(error).__name__)
            raise

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/held")
        await asyncio.sleep(0.2)
        ws.transport.abort()  # no closing handshake
        assert await until(lambda: app.ctx.events == ["ConnectionClosedError"]), app.ctx.events
        assert await until(lambda: not websocket_tasks()), websocket_tasks()


def reset(ws):
    """End the connection with a reset, as a client that crashed does."""
    ws.transport.get_extra_info("socket").setsockopt(
        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
    )
    ws.transport.abort()


async def test_a_reset_loses_no_message_that_came_before():
    # More messages than the queue takes, so the server has stopped reading
    # the connection: it learns of the reset when it writes (a ping), and the
    # handler, which still has messages to read, is not cancelled.
    app = OldmanServer("WsResetWhileReading")
    app.config.WEBSOCKET_PING_INTERVAL = 0.2
    app.ctx.received, app.ctx.events = [], []

    @app.websocket("/slow")
    async def slow(request, ws):
        try:
            while True:
                app.ctx.received.append(await ws.recv())
                await asyncio.sleep(0.01)
        except BaseException as error:
            app.ctx.events.append(type(error).__name__)
            raise

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/slow")
        for index in range(100):
            ws.protocol.send_text(str(index).encode())
        # At once, for the server to read them all: the kernel drops what a
        # reset finds unread.
        ws.transport.write(b"".join(ws.protocol.data_to_send()))
        await asyncio.sleep(0.1)
        reset(ws)
        assert await until(lambda: app.ctx.events), len(app.ctx.received)
        assert await until(lambda: not websocket_tasks()), websocket_tasks()
    assert app.ctx.received == [str(index) for index in range(100)]
    assert app.ctx.events == ["ConnectionClosedError"]


@pytest.mark.parametrize("closing", [False, True], ids=["open", "closing"])
async def test_a_reset_ends_a_send_that_waits_for_the_peer(closing):
    # The handler has messages to read, but it waits in send() for a client
    # that reads nothing: the reset ends that wait, also once the server has
    # given the client up, which answered no ping, and closes the connection.
    app = OldmanServer("WsResetWhileSending")
    if closing:
        app.config.WEBSOCKET_PING_INTERVAL = app.config.WEBSOCKET_PING_TIMEOUT = 0.4
    app.config.NATIVE_MAX_RESPONSE_SIZE = 100_000  # a message goes in pieces
    app.ctx.events = []

    @app.websocket("/flood")
    async def flood(request, ws):
        app.ctx.ws = ws
        await ws.recv()
        if closing:
            await asyncio.sleep(0.5)  # past the ping, which a send would hold back
        try:
            while True:
                app.ctx.sending = time.monotonic()
                await ws.send(b"x" * 1_000_000)
        except BaseException as error:
            app.ctx.events.append(type(error).__name__)
            raise

    @app.signal("websocket.handler.exception")
    async def failed(request, websocket, exception):
        app.ctx.events.append(f"exception {type(exception).__name__}")

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/flood")
        ws.transport.pause_reading()
        for message in MESSAGES:
            await ws.send(message)
        waits = lambda: time.monotonic() - getattr(app.ctx, "sending", time.monotonic()) > 0.3
        assert await until(waits)
        if closing:
            assert await until(lambda: app.ctx.ws.ws_proto.state is not State.OPEN)
        reset(ws)
        assert await until(lambda: app.ctx.events)
        assert await until(lambda: not websocket_tasks()), websocket_tasks()
    assert app.ctx.events in (["WebsocketClosed"], ["RequestCancelled"])


async def test_sending_after_the_peer_closed_is_not_a_handler_error():
    # The handler is busy while the client closes with messages still unread:
    # it is not cancelled (the end reaches it through recv), and its next
    # send() finds the connection closed, which ends it as the peer leaving,
    # without the exception signal.
    app = OldmanServer("WsSendAfterClose")
    app.ctx.events = []

    @app.websocket("/echo")
    async def echo(request, ws):
        async for message in ws:
            await asyncio.sleep(0.2)
            app.ctx.events.append(f"echo {message}")
            await ws.send(message)

    @app.signal("websocket.handler.exception")
    async def failed(request, websocket, exception):
        app.ctx.events.append(f"exception {type(exception).__name__}")

    async with app.async_test_client as client:
        async with connect(f"ws://127.0.0.1:{client.port}/echo") as ws:
            await ws.send("a")
            await ws.send("b")
        assert await until(lambda: "echo a" in app.ctx.events)
        await asyncio.sleep(0.3)
        assert await until(lambda: not websocket_tasks()), websocket_tasks()
    assert app.ctx.events == ["echo a"]


SERVER = textwrap.dedent(
    """
    import asyncio

    from oldman_server import OldmanServer
    from oldman_server.response import text

    app = OldmanServer("WsStopQuietly")


    @app.websocket("/greet")
    async def greet(request, ws):
        await ws.send("hi")


    @app.get("/tasks")
    async def tasks(request):
        return text(str(sum(
            task.get_coro().__qualname__.startswith("WebsocketImplProtocol.")
            for task in asyncio.all_tasks()
        )))


    if __name__ == "__main__":
        app.run(host="127.0.0.1", port={port}, single_process=True)
    """
)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_stopping_after_websockets_logs_nothing_about_them(tmp_path):
    # A real run whose loop closes at the end: a WebSocket task left pending
    # would be destroyed with it ("Task was destroyed but it is pending",
    # "Error closing websocket connection", "Event loop is closed").
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (tmp_path / "server.py").write_text(SERVER.replace("{port}", str(port)))
    process = subprocess.Popen(
        [sys.executable, "server.py"], cwd=tmp_path, env=os.environ.copy(),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)

        async def sessions():
            for _ in range(20):
                async with connect(f"ws://127.0.0.1:{port}/greet") as ws:
                    assert await ws.recv() == "hi"
                    with pytest.raises(ConnectionClosedOK):
                        await ws.recv()
            await asyncio.sleep(0.3)
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /tasks HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = await reader.read()
            writer.close()
            return data.split(b"\r\n\r\n", 1)[1]

        assert asyncio.run(sessions()) == b"0"
        process.send_signal(signal.SIGINT)
        output, _ = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, output
    for message in ("Task was destroyed", "Error closing websocket connection",
                    "Event loop is closed"):
        assert message not in output, output
