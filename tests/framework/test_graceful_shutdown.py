import asyncio
import logging
import socket
import threading
import time

from contextlib import suppress

import pytest

from pytest import LogCaptureFixture

from oldman_server.config import Config
from oldman_server.native import native_server
from oldman_server.response import empty, raw
from oldman_server.server import serve
from oldman_server.server.websockets.impl import WebsocketImplProtocol


UPGRADE = (
    b"GET / HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
    b"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n\r\n"
)


def response_head(sock) -> bytes:
    """The head of the next response, in lower case; b"" when the connection
    is closed instead."""
    data = b""
    with suppress(ConnectionError):
        while b"\r\n\r\n" not in data and (chunk := sock.recv(4096)):
            data += chunk
    return data.partition(b"\r\n\r\n")[0].lower()


def serve_at(app, port, address):
    """Run `app` at `port`, its first address or a further one (which on a
    native server is the asyncio server's)."""
    if address == "a further":
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            first = probe.getsockname()[1]
        app.prepare(host="127.0.0.1", port=first, single_process=True)
    app.run(host="127.0.0.1", single_process=True, port=port)


def test_no_exceptions_when_cancel_pending_request(
    app, caplog: LogCaptureFixture, port
):
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 1
    cancelled = []

    @app.get("/")
    async def handler(request):
        request.app.ctx.handling.set()
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    @app.listener("after_server_start")
    async def _request(sanic, loop):
        sanic.ctx.handling = asyncio.Event()
        # Kept on the app: a collected StreamWriter closes its connection.
        _, sanic.ctx.writer = await asyncio.open_connection("127.0.0.1", port)
        sanic.ctx.writer.write(b"GET / HTTP/1.1\r\n\r\n")
        # Stop only once the request is in its handler (else the server
        # closes the connection as idle).
        await sanic.ctx.handling.wait()
        app.stop()

    started = time.monotonic()
    with caplog.at_level(logging.INFO):
        app.run(single_process=True, access_log=True, port=port)

    # Cut off after the graceful timeout, not awaited to its end.
    assert time.monotonic() - started < 4
    assert cancelled == [True]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    if not native_server(app.config):
        # The asyncio server logs the request it cut off.
        assert "Request: GET http:/// stopped. Transport is closed." in caplog.text


def test_completes_request(app, caplog: LogCaptureFixture, port):
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 1

    @app.get("/")
    async def handler(request):
        await asyncio.sleep(0.5)
        return empty()

    @app.listener("after_server_start")
    async def _request(sanic, loop):
        connect = asyncio.open_connection("127.0.0.1", port)
        _, writer = await connect
        writer.write(b"GET / HTTP/1.1\r\n\r\n")
        app.stop()

    with caplog.at_level(logging.INFO):
        app.run(single_process=True, access_log=True, port=port)

    assert ("oldman_server.access", 20, "") in caplog.record_tuples

    # Make sure that the server starts shutdown process before access log
    index_stopping = 0
    for idx, record in enumerate(caplog.records):
        if record.message.startswith("Stopping worker"):
            index_stopping = idx
            break
    index_request = caplog.record_tuples.index(("oldman_server.access", 20, ""))
    assert index_request > index_stopping > 0


@pytest.mark.parametrize("attempt", range(5))
def test_a_request_cut_off_after_the_grace_period_gets_no_answer(app, port, attempt):
    """A handler still running when GRACEFUL_SHUTDOWN_TIMEOUT ends is
    cancelled and its connection closed without any answer, on both servers
    (the native host used to race a 503 against the close)."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.2
    received = []

    @app.get("/")
    async def handler(request):
        request.app.ctx.handling.set()
        await asyncio.sleep(100)

    def client():
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
            received.append(data)

    @app.listener("after_server_start")
    async def _request(app, loop):
        app.ctx.handling = asyncio.Event()
        app.ctx.client = threading.Thread(target=client)
        app.ctx.client.start()
        await app.ctx.handling.wait()
        app.stop()

    app.run(single_process=True, port=port)
    app.ctx.client.join(timeout=10)
    assert received == [b""]


@pytest.mark.parametrize("address", ("the first", "a further"))
def test_a_stream_cut_off_after_the_grace_period_can_still_end(app, port, address):
    """The handler is cancelled while its connection is there: what it sends
    in its `finally` arrives, on both servers."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.3
    received, errors = [], []

    @app.get("/")
    async def handler(request):
        response = await request.respond(content_type="text/plain")
        try:
            while True:
                await response.send("x")
                request.app.ctx.handling.set()
                await asyncio.sleep(0.05)
        finally:
            try:
                await response.send("bye")
                await response.eof()
            except Exception as error:
                errors.append(repr(error))

    def client():
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
            received.append(data)

    @app.listener("after_server_start")
    async def _request(app, loop):
        app.ctx.handling = asyncio.Event()
        app.ctx.client = threading.Thread(target=client)
        app.ctx.client.start()
        await app.ctx.handling.wait()
        app.stop()

    serve_at(app, port, address)
    app.ctx.client.join(timeout=10)
    assert errors == []
    assert received[0].endswith(b"3\r\nbye\r\n0\r\n\r\n")


@pytest.mark.skipif(not native_server(Config()), reason="native host")
@pytest.mark.parametrize("reads", (True, False), ids=["reads late", "never reads"])
def test_an_ended_stream_is_written_before_the_connection_is_cut(app, port, reads):
    """The end of the stream is queued behind data its client has not taken
    yet: the shard writes both before it closes the connection, but it does
    not wait for a client that takes nothing for longer than a second."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.2
    body = b"x" * (16 << 20)  # far more than the socket buffers hold
    ended, received = threading.Event(), []

    @app.get("/")
    async def handler(request):
        response = await request.respond(content_type="text/plain")
        sending = asyncio.ensure_future(response.send(body))
        request.app.ctx.handling.set()
        try:
            await asyncio.sleep(60)
        finally:
            await response.eof()
            await sending
            ended.set()

    def client():
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            assert ended.wait(10)
            time.sleep(0.3 if reads else 4)
            data = bytearray()
            try:
                while chunk := sock.recv(1 << 20):
                    data += chunk
            except ConnectionError:
                pass
            received.append(bytes(data))

    @app.listener("after_server_start")
    async def _request(app, loop):
        app.ctx.handling = asyncio.Event()
        app.ctx.client = threading.Thread(target=client)
        app.ctx.client.start()
        await app.ctx.handling.wait()
        app.stop()

    started = time.monotonic()
    app.run(host="127.0.0.1", single_process=True, port=port)
    took = time.monotonic() - started
    app.ctx.client.join(timeout=15)
    if reads:
        head, _, sent = received[0].partition(b"\r\n\r\n")
        assert sent == b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
    else:
        assert took < 3.5
        assert len(received[0]) < len(body)


@pytest.mark.skipif(native_server(Config()), reason="the asyncio server's transport")
@pytest.mark.parametrize("new_loop", (asyncio.new_event_loop, asyncio.SelectorEventLoop), ids=["default", "asyncio"])
def test_what_the_transport_holds_goes_out_before_the_connection_is_cut(app, port, monkeypatch, new_loop):
    """The transport still holds a little of the stream, less than makes a
    send wait, when the handler sends its end: both arrive."""
    monkeypatch.setattr(asyncio, "new_event_loop", new_loop)
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.2
    ended, received, sent = threading.Event(), [], []

    @app.get("/")
    async def handler(request):
        response = await request.respond(content_type="text/plain")
        while not request.transport.get_write_buffer_size():
            await response.send("x" * 8000)
            sent.append(8000)
            await asyncio.sleep(0)
        request.app.ctx.handling.set()
        try:
            await asyncio.sleep(60)
        finally:
            await response.send("bye")
            await response.eof()
            ended.set()

    def client():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.settimeout(10)
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            assert ended.wait(10)
            time.sleep(0.2)
            data = bytearray()
            while chunk := sock.recv(1 << 20):
                data += chunk
            received.append(bytes(data))

    @app.listener("after_server_start")
    async def _request(app, loop):
        app.ctx.handling = asyncio.Event()
        app.ctx.client = threading.Thread(target=client)
        app.ctx.client.start()
        await app.ctx.handling.wait()
        app.stop()

    app.run(host="127.0.0.1", single_process=True, port=port)
    app.ctx.client.join(timeout=10)
    assert received[0].count(b"x" * 8000) == len(sent)
    assert received[0].endswith(b"3\r\nbye\r\n0\r\n\r\n")


@pytest.mark.parametrize("busy", ("the client", "the handler"))
def test_a_kept_alive_connection_is_closed_once_its_response_ends(app, port, busy):
    """When the stop begins, the client is still taking a large response, or
    the handler has not answered yet. The server closes the connection after
    the response; it does not wait for the client to do so, or for the time
    to be up."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 8
    size = 16 << 20
    received = []

    @app.get("/")
    async def handler(request):
        if busy == "the handler":
            request.app.ctx.go.set()
            await asyncio.sleep(1)
        return raw(b"x" * size)

    def client(loop):
        with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            data = bytearray(sock.recv(1024))
            loop.call_soon_threadsafe(app.ctx.go.set)
            if busy == "the client":
                time.sleep(1)
            while chunk := sock.recv(1 << 20):
                data += chunk
            received.append(len(data.partition(b"\r\n\r\n")[2]))

    @app.listener("after_server_start")
    async def _request(app, loop):
        app.ctx.go = asyncio.Event()
        app.ctx.client = threading.Thread(target=client, args=(loop,))
        app.ctx.client.start()
        await app.ctx.go.wait()
        app.stop()

    started = time.monotonic()
    app.run(host="127.0.0.1", single_process=True, port=port)
    assert time.monotonic() - started < 5
    app.ctx.client.join(timeout=10)
    assert received == [size]


@pytest.mark.skipif(native_server(Config()), reason="the asyncio server's connections")
def test_a_websocket_is_asked_to_close_once(app, port, monkeypatch):
    """Its handler goes on after the cancellation, and the close has to wait
    for a task that sends to this client, which reads nothing: the server
    does not start another close each time it looks."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 1
    asked = []
    close = WebsocketImplProtocol.close

    def ask(self, code=1000, reason=""):
        asked.append(code)
        return close(self, code, reason)

    monkeypatch.setattr(WebsocketImplProtocol, "close", ask)

    async def broadcast(ws):
        while True:  # (The first one is written at once, the second waits.)
            await ws.send(b"x" * (16 << 20))

    @app.websocket("/")
    async def handler(request, ws):
        app.add_task(broadcast(ws))
        app.loop.call_later(0.2, app.stop)
        with suppress(asyncio.CancelledError):
            await ws.recv()

    @app.listener("after_server_start")
    async def _request(app, loop):
        app.ctx.client = socket.create_connection(("127.0.0.1", port))
        app.ctx.client.sendall(UPGRADE)

    app.run(host="127.0.0.1", single_process=True, port=port)
    app.ctx.client.close()
    assert asked.count(1001) == 1


@pytest.mark.parametrize("address", ("the first", "a further"))
def test_a_response_during_the_stop_says_that_its_connection_closes(app, port, address):
    """Else the client sends its next request on a connection that the server
    is about to close, on both servers."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 8
    heads = []

    @app.get("/")
    async def handler(request):
        request.app.ctx.handling.set()
        await request.app.ctx.stopping.wait()
        await asyncio.sleep(0.3)
        return empty()

    def client():
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            heads.append(response_head(sock))

    @app.after_server_start
    async def start(app):
        app.ctx.handling, app.ctx.stopping = asyncio.Event(), asyncio.Event()
        app.ctx.client = threading.Thread(target=client)
        app.ctx.client.start()
        await app.ctx.handling.wait()
        app.stop()

    @app.before_server_stop
    async def stopping(app):
        app.ctx.stopping.set()

    serve_at(app, port, address)
    app.ctx.client.join(timeout=10)
    assert b"\r\nconnection: close" in heads[0]


@pytest.mark.asyncio
async def test_a_server_after_a_stopped_one_keeps_its_connections(app, port):
    """In the same process: the stop of the first is not that of the second."""
    heads = []

    @app.get("/")
    async def handler(request):
        return empty()

    for _ in range(2):
        server = await serve(
            "127.0.0.1", port, app, run_async=True, loop=asyncio.get_running_loop()
        )
        await server.startup()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        heads.append((await reader.readuntil(b"\r\n\r\n")).lower())
        writer.close()
        await server.close()
    assert all(head.startswith(b"http/1.1 204") for head in heads)
    assert not any(b"connection: close" in head for head in heads)


def test_a_websocket_opened_during_the_stop_is_refused(app, port):
    """The stop cancels the WebSocket handlers once; one that began after that
    held it up for all of GRACEFUL_SHUTDOWN_TIMEOUT. A later run accepts them
    again."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 6
    heads = []

    async def upgrade():
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(UPGRADE)
        heads.append(await reader.readuntil(b"\r\n\r\n"))
        app.ctx.writers.append(writer)

    # Of the stop's listeners the ones added last run first: this one runs
    # once the handlers have been cancelled, while the server still accepts.
    @app.before_server_stop
    async def stopping(app):
        await upgrade()

    @app.websocket("/")
    async def handler(request, ws):
        await ws.recv()

    @app.after_server_start
    async def start(app):
        app.ctx.writers = []
        await upgrade()
        app.stop()

    started = time.monotonic()
    for _ in range(2):
        app.run(host="127.0.0.1", single_process=True, port=port)
    assert [head.split()[1] for head in heads] == [b"101", b"503"] * 2
    assert time.monotonic() - started < 5


def test_a_failing_stop_listener_does_not_leave_the_websockets_open(app, port):
    """Their handlers are cancelled after the listeners that were added later
    than the first WebSocket route; skipped, that held the stop up for all of
    GRACEFUL_SHUTDOWN_TIMEOUT."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 6

    @app.websocket("/")
    async def handler(request, ws):
        await ws.recv()

    @app.before_server_stop
    async def fail(app):
        raise ValueError("the listener's own")

    @app.after_server_start
    async def start(app):
        reader, app.ctx.writer = await asyncio.open_connection("127.0.0.1", port)
        app.ctx.writer.write(UPGRADE)
        await reader.readuntil(b"\r\n\r\n")
        app.stop()

    started = time.monotonic()
    with pytest.raises(ValueError, match="the listener's own"):
        app.run(host="127.0.0.1", single_process=True, port=port)
    assert time.monotonic() - started < 4


@pytest.mark.asyncio
async def test_a_server_made_after_a_stopped_one_accepts_websockets(app, port):
    """Of the same application, by a program that manages its servers itself
    and has no second startup() to call: that is the application's."""
    heads = []

    @app.websocket("/")
    async def handler(request, ws):
        await ws.recv()

    for run in range(2):
        server = await app.create_server(
            "127.0.0.1", port, return_asyncio_server=True
        )
        if run == 0:
            await server.startup()
        await server.before_start()
        await server.after_start()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(UPGRADE)
        heads.append(await reader.readuntil(b"\r\n\r\n"))
        writer.close()
        await server.before_stop()
        await server.close()
        await server.after_stop()
    assert [head.split()[1] for head in heads] == [b"101"] * 2


def test_a_websocket_handler_that_the_stop_overtakes_is_cancelled(app, port):
    """Its client was accepted before the stop, and a signal handler took
    until after it: the handler is cancelled as those that ran are."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 6
    ended = []

    @app.before_server_stop
    async def stopping(app):  # after the cancellation, as above
        app.ctx.go_on.set()

    @app.websocket("/")
    async def handler(request, ws):
        await ws.recv()
        ended.append("received")

    @app.signal("websocket.handler.before")
    async def before(request, websocket):
        app.loop.call_later(0.2, app.stop)
        await app.ctx.go_on.wait()

    @app.after_server_start
    async def start(app):
        app.ctx.go_on = asyncio.Event()
        _, app.ctx.writer = await asyncio.open_connection("127.0.0.1", port)
        app.ctx.writer.write(UPGRADE)

    started = time.monotonic()
    app.run(host="127.0.0.1", single_process=True, port=port)
    assert time.monotonic() - started < 4
    assert ended == []


@pytest.mark.parametrize(
    "address, keep_alive",
    (("the first", 120), ("a further", 120), ("the first", float("inf"))),
)
def test_a_connection_used_in_the_last_second_is_not_idle_to_the_stop(app, port, address, keep_alive):
    """Its client may be about to send a request, which a POST is not sent
    again when the connection closes: it is answered. A connection on which
    nothing comes is closed once it has been idle for a second; one that has
    been already, at once. On both servers."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 8
    app.config.KEEP_ALIVE_TIMEOUT = keep_alive
    app.add_fixed_response("/fixed", "fixed")
    heads, idle = [], []

    @app.post("/")
    async def handler(request):
        return empty()

    def connect():
        return socket.create_connection(("127.0.0.1", port), timeout=10)

    def send(sock, method=b"POST", path=b"/"):
        sock.sendall(b"%b %b HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n" % (method, path))
        return response_head(sock)

    def client(loop):
        with connect() as old:
            time.sleep(1.2)
            opened_at = time.monotonic()
            with connect() as silent, connect() as opened, connect() as used, connect() as fixed:
                send(used)
                send(fixed, b"GET", b"/fixed")
                time.sleep(0.1)
                loop.call_soon_threadsafe(app.stop)
                old.recv(1)  # closed: the server has looked at its connections
                idle.append(time.monotonic() - opened_at)
                heads.extend(send(sock) for sock in (opened, used, fixed))
                silent.recv(1)
                idle.append(time.monotonic() - opened_at)

    @app.after_server_start
    async def start(app):
        app.ctx.client = threading.Thread(target=client, args=(asyncio.get_running_loop(),))
        app.ctx.client.start()

    serve_at(app, port, address)
    app.ctx.client.join(timeout=10)
    assert [head.partition(b"\r\n")[0] for head in heads] == [b"http/1.1 204 no content"] * 3
    assert all(b"\r\nconnection: close" in head for head in heads)
    assert idle[0] < 0.9 < idle[1] < 4


@pytest.mark.parametrize("sends", (True, False), ids=("another request", "nothing more"))
def test_after_a_response_that_said_keep_alive_before_the_stop(app, port, sends):
    """The client is still taking it when the stop begins, and may then send
    its next request, within a second."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 8
    app.config.KEEP_ALIVE_TIMEOUT = float("inf")
    size = 16 << 20
    stopping, heads = threading.Event(), []

    @app.get("/")
    async def handler(request):
        return raw(b"x" * size)

    @app.get("/next")
    async def following(request):
        return empty()

    def client(loop):
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            data = bytearray(sock.recv(1024))
            loop.call_soon_threadsafe(app.stop)
            assert stopping.wait(10)
            time.sleep(0.3)
            size_with_head = data.index(b"\r\n\r\n") + 4 + size
            while len(data) < size_with_head:
                data += sock.recv(1 << 20)
            if sends:
                sock.sendall(b"GET /next HTTP/1.1\r\nHost: x\r\n\r\n")
            heads.append(response_head(sock))

    @app.after_server_start
    async def start(app):
        app.ctx.client = threading.Thread(target=client, args=(asyncio.get_running_loop(),))
        app.loop.call_later(0.2, app.ctx.client.start)

    @app.before_server_stop
    async def stop(app):
        stopping.set()

    started = time.monotonic()
    app.run(host="127.0.0.1", single_process=True, port=port)
    assert time.monotonic() - started < 5
    app.ctx.client.join(timeout=10)
    if sends:
        assert heads[0].startswith(b"http/1.1 204") and b"\r\nconnection: close" in heads[0]
    else:
        assert heads == [b""]


@pytest.mark.parametrize("address", ("the first", "a further"))
def test_the_rest_of_a_body_after_its_response_does_not_hold_the_stop(app, port, address):
    """The client goes on sending a large body after a response that did not
    wait for it: such a connection is not one in use."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 6
    heads = []

    def client(loop):
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"POST /missing HTTP/1.1\r\nHost: x\r\nContent-Length: 1000000\r\n\r\n")
            heads.append(response_head(sock))
            loop.call_soon_threadsafe(app.stop)
            with suppress(ConnectionError):
                for _ in range(80):
                    sock.sendall(b"x" * 1000)
                    time.sleep(0.1)

    @app.after_server_start
    async def start(app):
        app.ctx.client = threading.Thread(target=client, args=(asyncio.get_running_loop(),))
        app.loop.call_later(0.2, app.ctx.client.start)

    @app.before_server_stop
    async def stop(app):
        app.ctx.stopped = time.monotonic()

    serve_at(app, port, address)
    assert time.monotonic() - app.ctx.stopped < 4
    app.ctx.client.join(timeout=10)
    assert heads[0].startswith(b"http/1.1 404")


@pytest.mark.parametrize("address", ("the first", "a further"))
def test_a_client_that_keeps_sending_does_not_hold_the_stop(app, port, address):
    """Each of its requests is answered, the last with "Connection: close"."""
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 8
    heads = []

    @app.post("/")
    async def handler(request):
        return empty()

    def client(loop):
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            while not heads or heads[-1] and b"connection: close" not in heads[-1]:
                sock.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
                heads.append(response_head(sock))
                if len(heads) == 20:
                    loop.call_soon_threadsafe(app.stop)
                time.sleep(0.01)

    @app.after_server_start
    async def start(app):
        app.ctx.client = threading.Thread(target=client, args=(asyncio.get_running_loop(),))
        app.loop.call_later(0.2, app.ctx.client.start)

    @app.before_server_stop
    async def stop(app):
        app.ctx.stopped = time.monotonic()

    serve_at(app, port, address)
    assert time.monotonic() - app.ctx.stopped < 4
    app.ctx.client.join(timeout=10)
    assert len(heads) >= 20
    assert all(head.startswith(b"http/1.1 204") for head in heads)


def test_a_connection_just_opened_does_not_outlast_the_grace_period(app, port):
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.2

    @app.after_server_start
    async def start(app):
        _, app.ctx.writer = await asyncio.open_connection("127.0.0.1", port)
        app.stop()

    @app.before_server_stop
    async def stop(app):
        app.ctx.stopped = time.monotonic()

    app.run(host="127.0.0.1", single_process=True, port=port)
    assert time.monotonic() - app.ctx.stopped < 0.9
