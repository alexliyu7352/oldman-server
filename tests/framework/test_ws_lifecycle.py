"""How a WebSocket connection ends: its tasks finish with it, and a lost
connection reaches the handler. The suite runs on both servers (the native
host, and the asyncio server with OLDMAN_SERVER_NATIVE_SERVER=false)."""
import asyncio
import contextlib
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
from websockets.exceptions import ConnectionClosed, ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close, Frame, Opcode
from websockets.protocol import State
from websockets.server import ServerProtocol

from oldman_server import OldmanServer, Websocket
from oldman_server.exceptions import NotFound, OldmanServerException, WebsocketClosed
from oldman_server.native import native_server
from oldman_server.response import text


def websocket_tasks():
    """Pending tasks of WebSocket connections (auto-closer, keepalive ping)."""
    return sorted(
        task.get_coro().__qualname__
        for task in asyncio.all_tasks()
        if task.get_coro().__qualname__.startswith("WebsocketImplProtocol.")
    )


def connection_tasks():
    """The tasks of the asyncio server's connections."""
    return [
        task for task in asyncio.all_tasks()
        if task.get_coro().__qualname__.endswith(".connection_task")
    ]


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


@pytest.mark.parametrize("reads", ["recv", "recv_burst", "recv_streaming", "async for"])
@pytest.mark.parametrize("lost", [True, False], ids=["lost", "closed"])
async def test_the_end_of_a_connection_is_a_websocket_closed(reads, lost):
    # What send() raises: one except clause for both, and that of the
    # websockets library still catches it.
    app = OldmanServer("WsEndIsClosed")
    app.ctx.errors = []

    @app.websocket("/held")
    async def held(request, ws):
        try:
            if reads == "async for":
                async for _ in ws:
                    pass
            elif reads == "recv_streaming":
                async for _ in ws.recv_streaming():
                    pass
            elif reads == "recv_burst":
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(30)  # it waits for nothing itself
                await ws.recv_burst()
            else:
                await ws.recv()
        except WebsocketClosed as error:
            app.ctx.errors.append(error)
            with pytest.raises(WebsocketClosed):
                await ws.send("late")
        app.ctx.errors.append("ended")

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/held")
        await asyncio.sleep(0.2)
        if lost:
            ws.transport.abort()  # no closing handshake
        else:
            await ws.close()
        assert await until(lambda: "ended" in app.ctx.errors), app.ctx.errors
    *errors, _ = app.ctx.errors
    if reads == "async for" and not lost:
        assert not errors  # the end of the loop
        return
    (error,) = errors
    if lost:
        assert isinstance(error, ConnectionClosedError) and error.rcvd is None
    else:
        assert isinstance(error, ConnectionClosedOK) and error.rcvd.code == 1000


async def test_a_handler_that_reads_on_after_the_end_does_not_hold_the_loop():
    # A loop for bad messages catches the end as well and goes round for ever:
    # everything else must run beside it.
    app = OldmanServer("WsReadsOn")
    app.ctx.caught = 0
    others = []

    @app.websocket("/loop")
    async def loop(request, ws):
        while not others and app.ctx.caught < 10_000:
            try:
                await ws.recv()
            except OldmanServerException:
                if not app.ctx.caught:
                    asyncio.get_running_loop().call_soon(others.append, "ran")
                app.ctx.caught += 1

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/loop")
        await ws.close()
        assert await until(lambda: others)
    assert app.ctx.caught < 10, app.ctx.caught


async def test_the_end_of_another_connection_is_logged(caplog):
    # In a request handler it is an error like any other, not a quiet one.
    app = OldmanServer("WsEndInARequest")

    @app.websocket("/held")
    async def held(request, ws):
        app.ctx.ws = ws
        await asyncio.sleep(30)

    @app.get("/")
    async def reads(request):
        return text(await app.ctx.ws.recv())

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/held")
        assert await until(lambda: hasattr(app.ctx, "ws"))
        await ws.close()
        _, response = await client.get("/")
    assert response.status == 500
    assert any(
        record.exc_info and isinstance(record.exc_info[1], ConnectionClosedOK)
        for record in caplog.records
    )


# The time a handler gets when another task has read the end: long enough to
# tell from a cancellation at once.
GRACE = 0.4


async def read(app, ws, pause=None):
    """What a task beside the handler does: every message, then the end."""
    async for message in ws:
        app.ctx.received.append(message)
        if pause:
            await asyncio.sleep(pause)
    app.ctx.events.append("reader ended")


async def read_raising(app, ws):
    while True:
        app.ctx.received.append(await ws.recv())


async def write(ws):
    """A writer that nobody gives anything to send."""
    await ws.send(await asyncio.Queue().get())


async def closes(ws):
    await ws.close()


async def closes_after_a_pause(ws):
    await asyncio.sleep(0.05)
    await ws.close()


async def is_lost(ws):
    await asyncio.sleep(0.05)
    ws.transport.abort()  # no closing handshake


async def play(handler, leave=closes, *, grace=GRACE, messages=(), before=None):
    """Run ``handler(app, ws)`` for a client that sends ``messages`` at once
    and leaves; the app, once the handler has ended: ``ctx.took`` seconds
    after the client."""
    app = OldmanServer("WsHandlerEnds")
    app.config.WEBSOCKET_HANDLER_GRACE = grace
    app.ctx.received, app.ctx.events, app.ctx.ended = [], [], None

    @app.websocket("/ws")
    async def handle(request, ws):
        app.ctx.ws = ws
        try:
            await handler(app, ws)
            app.ctx.ended = "returned"
        except BaseException as error:
            app.ctx.ended = type(error).__name__
            raise
        finally:
            app.ctx.took = time.monotonic() - app.ctx.left

    @app.signal("websocket.handler.after")
    async def after(**_):
        app.ctx.events.append("after signal")

    if before:
        app.add_signal(before, "websocket.handler.before")

    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/ws")
        for message in messages:
            ws.protocol.send_text(message.encode())
        ws.transport.write(b"".join(ws.protocol.data_to_send()))
        app.ctx.left = time.monotonic()
        await leave(ws)
        # Here, as the server's stop cancels a handler that is still there.
        assert await until(lambda: app.ctx.ended), "the handler does not end"
        assert await until(lambda: not app.websocket_tasks)
        assert await until(lambda: not websocket_tasks()), websocket_tasks()
    return app


async def sleeps_beside_a_reader(app, ws):
    app.ctx.reader = asyncio.create_task(read(app, ws))
    await asyncio.sleep(30)


async def stops_its_reader(app, ws):
    # Cancelled too early, this handler would end the reader before it has
    # taken the messages left.
    reader = asyncio.create_task(read(app, ws, pause=0.03))
    try:
        await asyncio.sleep(30)
    finally:
        reader.cancel()


async def sleeps_beside_a_task_of_the_app(app, ws):
    app.add_task(read(app, ws))
    await asyncio.sleep(30)


async def takes_from_a_queue(app, ws):
    # The last message wakes this handler in the turn that ends the reader.
    queue = asyncio.Queue()

    async def feed():
        async for message in ws:
            queue.put_nowait(message)

    app.ctx.reader = asyncio.create_task(feed())
    while True:
        app.ctx.received.append(await queue.get())


async def looks_around_now_and_then(app, ws):
    # Awake again and again, for reasons of its own.
    app.ctx.reader = asyncio.create_task(read(app, ws))
    while True:
        await asyncio.sleep(0.001)


async def gathers_a_reader_and_a_writer(app, ws):
    await asyncio.gather(read(app, ws), write(ws))


async def groups_a_reader_and_a_writer(app, ws):
    async with asyncio.TaskGroup() as group:
        group.create_task(read(app, ws))
        group.create_task(write(ws))


@pytest.mark.parametrize(
    "handler, leave",
    [
        (sleeps_beside_a_reader, closes),
        (sleeps_beside_a_reader, is_lost),
        (stops_its_reader, closes),
        (stops_its_reader, is_lost),
        (sleeps_beside_a_task_of_the_app, closes),
        (takes_from_a_queue, closes),
        (looks_around_now_and_then, closes),
        (gathers_a_reader_and_a_writer, closes),
        (groups_a_reader_and_a_writer, closes),
    ],
    ids=lambda value: value.__name__,
)
async def test_a_handler_beside_its_reader_does_not_outlive_the_client(
    handler, leave, caplog
):
    # The end of the messages reaches the task that reads. The handler waits
    # for something else: it is cancelled, after the time it had to finish.
    app = await play(handler, leave, messages=MESSAGES)
    assert "WEBSOCKET_HANDLER_GRACE" in caplog.text
    assert app.ctx.received == MESSAGES
    assert app.ctx.ended == "CancelledError"
    assert app.ctx.took > GRACE * 0.9
    assert "after signal" not in app.ctx.events


async def awaits_its_reader(app, ws):
    with contextlib.suppress(ConnectionClosed):
        await asyncio.create_task(read(app, ws))


async def gathers_a_reader_that_raises(app, ws):
    with contextlib.suppress(ConnectionClosed):
        await asyncio.gather(read_raising(app, ws), write(ws))


async def groups_a_reader_that_raises(app, ws):
    with contextlib.suppress(ExceptionGroup):
        async with asyncio.TaskGroup() as group:
            group.create_task(read_raising(app, ws))
            group.create_task(write(ws))


async def awaits_a_task_that_gathers(app, ws):
    await asyncio.create_task(gathers_a_reader_that_raises(app, ws))


async def is_told_by_its_reader(app, ws):
    told = asyncio.Event()

    async def read_and_tell():
        with contextlib.suppress(ConnectionClosed):
            await read(app, ws)
        told.set()

    app.ctx.reader = asyncio.create_task(read_and_tell())
    await told.wait()


async def works_off_a_queue(app, ws):
    # Slower than the messages come: most are left when the reader ends.
    queue = asyncio.Queue()

    async def feed():
        with contextlib.suppress(ConnectionClosed):
            async for message in ws:
                queue.put_nowait(message)
        queue.put_nowait(None)

    async def work():
        while (message := await queue.get()) is not None:
            await asyncio.sleep(0.02)
            app.ctx.received.append(message)

    await asyncio.gather(feed(), work())


async def waits_for_a_message_or_an_item(app, ws):
    message = asyncio.create_task(ws.recv())
    item = asyncio.create_task(asyncio.Queue().get())
    while True:
        await asyncio.wait({message, item}, return_when=asyncio.FIRST_COMPLETED)
        try:
            app.ctx.received.append(message.result())
        except ConnectionClosed:
            item.cancel()
            return
        message = asyncio.create_task(ws.recv())


async def waits_for_the_connection_to_be_lost(app, ws):
    app.ctx.reader = asyncio.create_task(read(app, ws))
    await ws.wait_for_connection_lost()


@pytest.mark.parametrize(
    "leave", [closes_after_a_pause, is_lost], ids=lambda value: value.__name__
)
@pytest.mark.parametrize(
    "handler",
    [
        awaits_its_reader,
        gathers_a_reader_that_raises,
        groups_a_reader_that_raises,
        awaits_a_task_that_gathers,
        is_told_by_its_reader,
        works_off_a_queue,
        waits_for_a_message_or_an_item,
        waits_for_the_connection_to_be_lost,
    ],
    ids=lambda value: value.__name__,
)
async def test_a_handler_that_ends_after_its_reader_is_not_cancelled(handler, leave):
    # However it learns of the end, it has the time to finish.
    async def then_cleans_up(app, ws):
        await handler(app, ws)
        await asyncio.sleep(0.05)
        app.ctx.events.append("cleaned up")

    app = await play(then_cleans_up, leave, messages=MESSAGES)
    assert app.ctx.received == MESSAGES
    assert app.ctx.ended == "returned"
    assert app.ctx.events[-2:] == ["cleaned up", "after signal"]
    assert app.ctx.ws.handler_timer.cancelled()  # it would keep the connection


@pytest.mark.parametrize("reads_on", [False, True], ids=["alone", "then_another_task"])
async def test_a_handler_that_reads_the_end_itself_has_no_limit(reads_on):
    async def handler(app, ws):
        await read(app, ws)
        if reads_on:
            app.ctx.reader = asyncio.create_task(read(app, ws))
        await asyncio.sleep(0.3)

    app = await play(handler, messages=MESSAGES, grace=0.05)
    assert app.ctx.received == MESSAGES
    assert app.ctx.ended == "returned"


async def gathers_a_reader_that_saves(app, ws):
    async def read_and_save():
        await read(app, ws)
        await asyncio.sleep(0.3)
        app.ctx.events.append("saved")

    await asyncio.gather(read_and_save(), write(ws))


async def test_the_time_of_the_handler_begins_when_its_reader_has_ended():
    # What the reader does after the last message is not cut off by the
    # handler's cancellation, which gather() passes on.
    app = await play(gathers_a_reader_that_saves, messages=MESSAGES, grace=0.05)
    assert app.ctx.events == ["reader ended", "saved"]
    assert app.ctx.ended == "CancelledError"


def test_the_time_of_the_handler_is_limited_by_default():
    assert OldmanServer("WsDefaultGrace").config.WEBSOCKET_HANDLER_GRACE == 10


@pytest.mark.parametrize("grace", [None, 0, -1])
async def test_no_limit_for_a_handler_beside_its_reader(grace):
    async def handler(app, ws):
        app.ctx.reader = asyncio.create_task(read(app, ws))
        await app.ctx.reader
        await asyncio.sleep(0.3)

    app = await play(handler, messages=MESSAGES, grace=grace)
    assert app.ctx.ended == "returned"


async def test_a_handler_is_cancelled_once():
    # The connection is lost while nobody reads: the handler is cancelled at
    # once. The reader, which asks from time to time, finds the end while the
    # handler saves.
    async def handler(app, ws):
        async def ask():
            while True:
                app.ctx.received.extend(await ws.recv_burst())
                await asyncio.sleep(0.05)

        app.ctx.reader = asyncio.create_task(ask())
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.3)
            app.ctx.events.append("saved")

    app = await play(handler, closes_after_a_pause, messages=MESSAGES, grace=0.05)
    assert app.ctx.received == MESSAGES
    assert app.ctx.events == ["saved"]
    assert app.ctx.ended == "CancelledError"


@pytest.mark.parametrize("goes_on", [False, True], ids=["saves", "goes_on"])
async def test_a_handler_that_somebody_else_has_cancelled(goes_on):
    # What it does about that is not cut short, though it takes longer than
    # the handler has. One that goes on all the same is cancelled later.
    async def handler(app, ws):
        me = asyncio.current_task()

        async def read_and_cancel():
            await read(app, ws)
            me.cancel()

        app.ctx.reader = asyncio.create_task(read_and_cancel())
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            app.ctx.events.append("saved")
            if not goes_on:
                raise
            me.uncancel()
            await asyncio.sleep(30)

    app = await play(handler, messages=MESSAGES, grace=0.05)
    assert app.ctx.events == ["reader ended", "saved"]
    assert app.ctx.ended == "CancelledError"


async def test_a_task_that_reads_many_connections_keeps_none_of_them():
    # It lives as long as the application, and reads each connection to its
    # end: nothing of a connection stays with it once the handler has ended.
    app = OldmanServer("WsManyConnections")
    app.ctx.open, app.ctx.seen, app.ctx.received = [], [], []
    app.ctx.readers = []

    async def ask_all():
        while True:
            for ws in list(app.ctx.open):
                try:
                    app.ctx.received.extend(await ws.recv_burst())
                except ConnectionClosed:
                    app.ctx.readers.append(ws.handler_reader)
                    app.ctx.open.remove(ws)
            await asyncio.sleep(0.01)

    @app.websocket("/ws")
    async def handler(request, ws):
        app.ctx.seen.append(ws)
        app.ctx.open.append(ws)
        while ws in app.ctx.open:
            await asyncio.sleep(0.01)

    async with app.async_test_client as client:
        for _ in range(5):
            async with connect(f"ws://127.0.0.1:{client.port}/ws") as ws:
                await send_messages(ws)
        # Only now: with messages left, the end waits for whoever reads them.
        reader = asyncio.create_task(ask_all())
        assert await until(lambda: not app.ctx.open and not app.websocket_tasks)
        assert app.ctx.readers == [reader] * 5
        for ws in app.ctx.seen:
            assert ws.handler_reader is None
            assert not reader.remove_done_callback(ws._limit_handler)
        reader.cancel()
    assert app.ctx.received == MESSAGES * 5


async def test_a_task_that_goes_on_reading_after_the_end():
    # One callback for the handler's time, however often it meets the end.
    async def handler(app, ws):
        async def read_on():
            for _ in range(5):
                with contextlib.suppress(ConnectionClosed):
                    await read_raising(app, ws)
            reader = asyncio.current_task()
            app.ctx.events.append(reader.remove_done_callback(ws._limit_handler))

        await asyncio.create_task(read_on())

    app = await play(handler, messages=MESSAGES)
    assert app.ctx.events == [1, "after signal"]


async def until_lost(websocket, **_):
    """A before signal that takes longer than the client stays."""
    await asyncio.wait_for(websocket.wait_for_connection_lost(), 3)


async def test_a_handler_that_starts_after_the_client_has_left():
    # Nobody could tell it: it learns of the end when it reads, or else is
    # cancelled.
    async def reads(app, ws):
        await read(app, ws, pause=0.03)
        await asyncio.sleep(0.3)

    app = await play(reads, messages=MESSAGES, grace=0.05, before=until_lost)
    assert app.ctx.received == MESSAGES
    assert app.ctx.ended == "returned"

    app = await play(reads, grace=0.05, before=until_lost)  # nothing to read
    assert app.ctx.ended == "returned"

    app = await play(gathers_a_reader_that_saves, grace=0.05, before=until_lost)
    assert app.ctx.events == ["reader ended", "saved"]

    app = await play(lambda app, ws: asyncio.sleep(30), before=until_lost)
    assert app.ctx.ended == "CancelledError"
    assert app.ctx.took > GRACE * 0.9


class HandlesRequestsItself(OldmanServer):
    """Not on the fast path of the native host."""

    async def handle_request(self, request):
        await super().handle_request(request)


@pytest.mark.parametrize("app_class", [OldmanServer, HandlesRequestsItself])
@pytest.mark.parametrize("cancels", [False, True], ids=["raises", "cancels_the_request"])
async def test_a_cancellation_before_the_handler_closes_the_connection(app_class, cancels, caplog):
    # As one does that the signal handler gets from a task it waits for.
    app = app_class("WsCancelledBefore")
    started = []

    @app.websocket("/ws")
    async def handler(request, ws):
        started.append(ws)

    @app.signal("websocket.handler.before")
    async def before(request, websocket):
        if cancels:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        raise asyncio.CancelledError

    async with app.async_test_client as client:
        async with connect(f"ws://127.0.0.1:{client.port}/ws") as ws:
            with pytest.raises(ConnectionClosed) as closed:
                await asyncio.wait_for(ws.recv(), 3)
        assert await until(lambda: not websocket_tasks()), websocket_tasks()
    if native_server(app.config):
        assert closed.value.rcvd.code == 1001
    assert not started
    if not cancels:
        errors = [r.exc_info[1] for r in caplog.records if r.name == "oldman_server.error" and r.exc_info]
        assert [type(error) for error in errors] == [asyncio.CancelledError]


@pytest.mark.parametrize("beside", [False, True], ids=["handler", "another_task"])
async def test_a_message_that_is_not_utf8_ends_recv_with_connection_closed_error(beside):
    # The server closes the connection for it (1007), and the reader, which
    # waits for that, gets the reason: it is not cancelled when it happens.
    async def handler(app, ws):
        async def read_wrong():
            try:
                await read_raising(app, ws)
            except ConnectionClosedError as error:
                app.ctx.events.append(error.sent.code)

        if beside:
            await asyncio.create_task(read_wrong())
        else:
            await read_wrong()
        await asyncio.sleep(0.05)
        app.ctx.events.append("cleaned up")

    async def sends_wrong(ws):
        ws.protocol.send_text(b"\xff")
        ws.transport.write(b"".join(ws.protocol.data_to_send()))
        await ws.wait_closed()

    app = await play(handler, sends_wrong, messages=MESSAGES)
    assert app.ctx.received == MESSAGES
    assert app.ctx.events == [1007, "cleaned up", "after signal"]
    assert app.ctx.ended == "returned"


async def test_a_recv_given_up_while_the_connection_closes_has_told_nobody():
    # After a message that is not UTF-8, recv() waits for the connection to
    # close. A handler that gives that up is cancelled when it does.
    ws = Websocket(ServerProtocol())
    ws.connection_lost_waiter = asyncio.get_running_loop().create_future()
    ws.assembler.put(Frame(Opcode.TEXT, b"\xff"))
    ws.fail_connection = lambda *_: None

    async def handler():
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.01)
        await asyncio.sleep(30)

    task = asyncio.create_task(handler())
    ws.handler_started(task, None)
    await asyncio.sleep(0.05)
    ws.connection_lost(None)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)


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


def frame(opcode, data, mask=False):
    return Frame(opcode, data).serialize(mask=mask)


def closing(code):
    """The server's closing frame with that code and no reason."""
    return frame(Opcode.CLOSE, Close(code, "").serialize())


async def bytes_after_the_101(port):
    """All that the server sends once it has switched to the WebSocket, until
    the connection ends, to a client that answers the closing handshake."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        b"Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        assert head.startswith(b"HTTP/1.1 101 ")
        received = b""
        with contextlib.suppress(ConnectionResetError):
            while data := await asyncio.wait_for(reader.read(65536), 3):
                if not received:
                    writer.write(frame(Opcode.CLOSE, Close(1000, "").serialize(), mask=True))
                received += data
        return received
    finally:
        writer.close()


async def fails(request, ws):
    raise ValueError("the handler")


async def responds(request, ws):
    await request.respond(text("an HTTP response"))


async def streams_a_response(request, ws):
    with pytest.raises(RuntimeError, match="already started"):
        response = await request.respond()
        await response.send("an HTTP response")
    await ws.send("goes on")


async def greets(request, ws):
    await ws.send("hi")


@pytest.mark.parametrize(
    "handler, fails_in, expected",
    [
        (greets, "before", closing(1001)),
        (fails, "exception", closing(1011)),
        (responds, None, closing(1011)),
        (streams_a_response, None, frame(Opcode.TEXT, b"goes on") + closing(1000)),
        (greets, "middleware", frame(Opcode.TEXT, b"hi") + closing(1000)),
    ],
    ids=["before_signal", "exception_signal", "respond", "send", "middleware"],
)
async def test_no_http_response_enters_a_websocket(handler, fails_in, expected):
    # Whatever tries to answer the request once it is a WebSocket: the client
    # gets its frames only, and the connection ends.
    app = OldmanServer("WsNoHttpResponse")
    app.websocket("/ws")(handler)
    app.ctx.handled = []

    @app.exception(Exception)
    async def handle(request, exception):
        app.ctx.handled.append(exception)
        return text("an error page", 500)

    if fails_in == "middleware":

        @app.on_request
        async def answers(request):
            await request.respond(text("an HTTP response"))  # not sent yet

    elif fails_in:

        @app.signal(f"websocket.handler.{fails_in}")
        async def failing(**_):
            raise ValueError("the signal")

    async with app.async_test_client as client:
        assert await bytes_after_the_101(client.port) == expected
        assert await until(lambda: not connection_tasks()), connection_tasks()
    assert app.ctx.handled == []


async def fails_quietly(request, ws):
    raise NotFound("the handler")  # not logged


async def fails_after_it_has_closed(request, ws):
    await ws.close(4000, "enough")
    raise ValueError("the handler")


async def is_cancelled(request, ws):
    raise asyncio.CancelledError


async def sends_after_it_has_closed(request, ws):
    await ws.close(4000, "enough")
    await ws.send("late")


async def loses_a_connection_of_its_own(request, ws):
    raise ConnectionClosedError(Close(1011, ""), None)  # to an upstream


async def sends_on_a_closed_connection_of_its_own(request, ws):
    raise WebsocketClosed("to an upstream")


async def fails_after_the_client_has_left(request, ws):
    with contextlib.suppress(ConnectionClosedOK):
        await ws.recv()
    raise ValueError("the cleanup")


async def close_seen(handler, **signals):
    """The code and the reason that the client gets when the connection ends."""
    app = OldmanServer("WsCloseCode")
    app.websocket("/ws")(handler)
    for name, receiver in signals.items():
        app.add_signal(receiver, f"websocket.handler.{name}")
    async with app.async_test_client as client:
        ws = await connect(f"ws://127.0.0.1:{client.port}/ws")
        if handler is fails_after_the_client_has_left:
            await ws.close()
        await asyncio.wait_for(ws.wait_closed(), 3)
    return ws.close_code, ws.close_reason


@pytest.mark.parametrize(
    "handler, code, reason",
    [
        (fails, 1011, ""),  # without the text of the exception
        (fails_quietly, 1011, ""),
        (loses_a_connection_of_its_own, 1011, ""),
        (sends_on_a_closed_connection_of_its_own, 1011, ""),
        (fails_after_it_has_closed, 4000, "enough"),
        (is_cancelled, 1000, ""),
        (sends_after_it_has_closed, 4000, "enough"),
        (fails_after_the_client_has_left, 1000, ""),
        (greets, 1000, ""),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
async def test_the_close_code_tells_that_the_handler_has_failed(handler, code, reason):
    reported = []

    async def report(exception, **_):
        reported.append(exception)

    assert await close_seen(handler, exception=report) == (code, reason)
    if handler is not fails_after_the_client_has_left:  # (which does not wait for it)
        assert len(reported) == (code == 1011 or handler is fails_after_it_has_closed)


async def test_the_close_code_and_the_signals_of_the_handler():
    async def failing(**_):
        raise ValueError("the signal")

    async def closes_itself(websocket, **_):
        await websocket.close(4001)

    assert await close_seen(greets, after=failing) == (1011, "")
    assert await close_seen(fails, exception=failing) == (1011, "")
    assert await close_seen(fails, exception=closes_itself) == (4001, "")


async def test_the_write_deadline_of_a_response_is_not_for_a_websocket():
    # (The native host has one for whatever it writes.)
    app = OldmanServer("WsSlowReader")
    if native_server(app.config):
        pytest.skip("the asyncio server's timeouts")
    app.config.KEEP_ALIVE_TIMEOUT = app.config.GRACEFUL_TCP_CLOSE_TIMEOUT = 0.1

    @app.websocket("/large")
    async def large(request, ws):
        for _ in range(8):  # more than the system's buffers hold
            await ws.send(bytes(1 << 21))

    async with app.async_test_client as client:
        async with connect(f"ws://127.0.0.1:{client.port}/large", max_size=None) as ws:
            ws.transport.pause_reading()
            await asyncio.sleep(0.8)
            ws.transport.resume_reading()
            for _ in range(8):
                assert len(await ws.recv()) == 1 << 21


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
