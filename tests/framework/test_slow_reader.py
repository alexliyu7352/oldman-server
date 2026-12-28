"""A client that reads slowly or stops reading, and a stream that sends
slowly: both servers apply the same rules. RESPONSE_TIMEOUT runs until the
response starts; after that a write that waits for the client longer than
KEEP_ALIVE_TIMEOUT + GRACEFUL_TCP_CLOSE_TIMEOUT cuts the connection, which
cancels the handler as the client leaving does."""
import asyncio
import socket
import sys
import threading
import time

from contextlib import suppress

import pytest

from oldman_server.config import Config
from oldman_server.native import native_server
from oldman_server.response import raw, text

CHUNK = b"x" * 65536
TOTAL = 256  # chunks: 16 MiB, far more than the socket buffers hold
# Windows takes a write of any size at once if its buffer has room, and tells
# nothing of what the client has taken since: no deadline runs for the first
# write of a response, and one for each of the others.
WRITES_AT_ONCE = sys.platform == "win32"


def test_a_client_that_stops_reading_is_cut_off_after_the_write_deadline(app, port):
    app.config.KEEP_ALIVE_TIMEOUT = 0.5
    app.config.GRACEFUL_TCP_CLOSE_TIMEOUT = 0.5
    app.config.RESPONSE_TIMEOUT = 60
    outcome = {}
    cancelled = threading.Event()

    @app.get("/stream")
    async def stream(request):
        response = await request.respond(content_type="application/octet-stream")
        outcome["started"] = time.monotonic()
        try:
            for _ in range(TOTAL):
                await response.send(CHUNK)
            await response.eof()
            outcome["finished"] = True
        except asyncio.CancelledError:
            outcome["cancelled"] = time.monotonic()
            cancelled.set()
            raise

    def client():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.settimeout(20)
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET /stream HTTP/1.1\r\nHost: x\r\n\r\n")
            data = sock.recv(256)  # the head, then it stops reading
            cancelled.wait(20)
            try:
                while chunk := sock.recv(65536):
                    data += chunk
            except ConnectionError:
                pass
            outcome["received"] = data

    @app.after_server_start
    async def drive(app):
        app.ctx.client = threading.Thread(target=client)
        app.ctx.client.start()
        for _ in range(200):
            if cancelled.is_set():
                break
            await asyncio.sleep(0.1)
        app.stop()

    app.run(single_process=True, port=port)
    app.ctx.client.join(20)

    assert "finished" not in outcome
    assert "cancelled" in outcome, outcome.keys()
    # The deadline (1 s) after the buffers filled, with room for a busy machine.
    assert outcome["cancelled"] - outcome["started"] < 8
    received = outcome["received"]
    assert len(received) < TOTAL * len(CHUNK)
    assert not received.endswith(b"0\r\n\r\n")


def test_a_slow_stream_is_not_cut_by_the_response_timeout(app):
    app.config.RESPONSE_TIMEOUT = 0.3

    @app.get("/slow")
    async def slow(request):
        response = await request.respond(content_type="text/plain")
        await response.send("0")  # the response has started
        for number in (1, 2):
            await asyncio.sleep(0.5)  # longer than RESPONSE_TIMEOUT
            await response.send(str(number))
        await response.eof()

    @app.get("/late")
    async def late(request):
        await asyncio.sleep(1)
        return text("late")

    _, response = app.test_client.get("/slow")
    assert response.status == 200
    assert response.text == "012"
    # Before the response starts, RESPONSE_TIMEOUT applies as before.
    _, response = app.test_client.get("/late")
    assert response.status == 503


@pytest.mark.parametrize("connection", ("keep-alive", "close"))
def test_a_client_that_reads_slowly_gets_the_whole_response(app, port, connection):
    # The time without progress counts, not the time the response takes (the
    # system's buffers hold what takes the client up to a second).
    app.config.KEEP_ALIVE_TIMEOUT = 2
    app.config.GRACEFUL_TCP_CLOSE_TIMEOUT = 0.5
    app.config.RESPONSE_TIMEOUT = 0.5
    size = 16 * 1024 * 1024
    outcome = {}

    @app.get("/")
    async def whole(request):
        return raw(b"x" * size)

    @app.get("/next")
    async def following(request):
        return text("the next one")

    def client():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            sock.settimeout(20)
            sock.connect(("127.0.0.1", port))
            sock.sendall(f"GET / HTTP/1.1\r\nHost: x\r\nConnection: {connection}\r\n\r\n".encode())
            began, received = time.monotonic(), 0
            head = b""
            while b"\r\n\r\n" not in head:
                head += sock.recv(1024)
            received = len(head.partition(b"\r\n\r\n")[2])
            try:
                while received < size and (chunk := sock.recv(65536)):
                    received += len(chunk)
                    # 4 MiB a second: some four seconds in all.
                    time.sleep(max(0, began + received / (4 << 20) - time.monotonic()))
                if connection == "keep-alive":
                    sock.sendall(b"GET /next HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                while chunk := sock.recv(65536):
                    outcome["after"] = outcome.get("after", b"") + chunk
            except ConnectionError:
                pass
            outcome["received"] = received

    @app.after_server_start
    async def drive(app):
        thread = threading.Thread(target=client)
        thread.start()
        await asyncio.get_running_loop().run_in_executor(None, thread.join)
        app.stop()

    app.run(single_process=True, port=port)
    assert outcome["received"] == size
    # (With the response written at once, the connection is idle after that,
    # and closed after KEEP_ALIVE_TIMEOUT; the client gets the rest all the same.)
    kept = connection == "keep-alive" and not WRITES_AT_ONCE
    assert outcome.get("after", b"").endswith(b"the next one") is kept


@pytest.mark.parametrize("pause, whole", ((1, True), (4, WRITES_AT_ONCE)))
def test_a_client_that_stops_reading_a_whole_response(app, port, pause, whole):
    # As with a stream: cut off after the write deadline, here two seconds.
    app.config.KEEP_ALIVE_TIMEOUT = 0.5
    app.config.GRACEFUL_TCP_CLOSE_TIMEOUT = 1.5
    body = CHUNK * TOTAL
    outcome = {}

    @app.get("/")
    async def handler(request):
        return raw(body)

    def client():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.settimeout(20)
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = bytearray(sock.recv(256))
            time.sleep(pause)
            try:
                while chunk := sock.recv(1 << 20):
                    data += chunk
            except ConnectionError:
                pass
            outcome["received"] = len(data.partition(b"\r\n\r\n")[2])

    @app.after_server_start
    async def drive(app):
        thread = threading.Thread(target=client)
        thread.start()
        await asyncio.get_running_loop().run_in_executor(None, thread.join)
        app.stop()

    app.run(single_process=True, port=port)
    assert (outcome["received"] == len(body)) is whole


@pytest.mark.parametrize("framing", ("chunked", "content-length"))
def test_a_large_piece_of_a_stream_goes_out_whole(app, port, framing):
    # Its sender gives up waiting for a client that reads slowly, and another
    # task sends meanwhile: neither leaves half a chunk, or puts something in
    # the middle of one, which the client would take the next response for.
    big, small = b"x" * (12 << 20), b"0123456789"
    outcome = {}

    @app.get("/")
    async def handler(request):
        length = {"content-length": str(len(big) + 3 * len(small))}
        response = await request.respond(
            content_type="text/plain", headers=length if framing == "content-length" else {}
        )
        await response.send(small)
        sending = asyncio.ensure_future(response.send(big))
        await asyncio.sleep(0.1)
        meanwhile = asyncio.ensure_future(response.send(small))
        await asyncio.sleep(0.1)
        sending.cancel()
        await asyncio.wait([sending, meanwhile])
        await response.send(small)
        await response.eof()

    @app.get("/next")
    async def following(request):
        return text("the next one")

    def client():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            sock.settimeout(20)
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.5)
            sock.sendall(b"GET /next HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = bytearray()
            while chunk := sock.recv(1 << 20):
                data += chunk
            outcome["received"] = bytes(data)

    @app.after_server_start
    async def drive(app):
        thread = threading.Thread(target=client)
        thread.start()
        await asyncio.get_running_loop().run_in_executor(None, thread.join)
        app.stop()

    app.run(single_process=True, port=port)
    pieces = (small, big, small, small)
    if framing == "chunked":
        body = b"".join(b"%x\r\n%b\r\n" % (len(piece), piece) for piece in pieces) + b"0\r\n\r\n"
    else:
        body = b"".join(pieces)
    _, _, received = outcome["received"].partition(b"\r\n\r\n")
    assert received[: len(body)] == body
    assert received[len(body):].startswith(b"HTTP/1.1 200 OK\r\n")
    assert received.endswith(b"the next one")


@pytest.mark.skipif(native_server(Config()), reason="the asyncio server's connection task")
def test_a_client_that_leaves_owes_no_request_body(app, port):
    # It leaves in the middle of the response, with a part of its request not
    # sent: the connection's task ends, instead of waiting for the rest.
    ended = threading.Event()

    @app.get("/")
    async def handler(request):
        response = await request.respond(content_type="text/plain")
        for _ in range(TOTAL):
            await response.send(CHUNK)

    @app.signal("http.lifecycle.complete")
    async def complete(conn_info):
        ended.set()

    def client():
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nContent-Length: 1\r\n\r\n")
            assert sock.recv(256)

    @app.after_server_start
    async def drive(app):
        await asyncio.to_thread(client)
        app.ctx.ended = await asyncio.to_thread(ended.wait, 5)
        app.stop()

    app.run(single_process=True, port=port)
    assert app.ctx.ended


def test_a_handler_that_stops_waiting_for_its_last_send(app, port):
    # The client has the whole response, and the connection goes on.
    body = CHUNK * TOTAL

    @app.get("/")
    async def handler(request):
        response = await request.respond(headers={"content-length": str(len(body))})
        await response.send(body[:10])
        with suppress(TimeoutError):
            async with asyncio.timeout(0.2):
                await response.send(body[10:])

    @app.get("/next")
    async def following(request):
        return text("the next one")

    outcome = {}

    def client():
        with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.6)
            sock.sendall(b"GET /next HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = bytearray()
            while chunk := sock.recv(1 << 20):
                data += chunk
            outcome["received"] = bytes(data)

    @app.after_server_start
    async def drive(app):
        thread = threading.Thread(target=client)
        thread.start()
        await asyncio.get_running_loop().run_in_executor(None, thread.join)
        app.stop()

    app.run(single_process=True, port=port)
    received = outcome["received"].partition(b"\r\n\r\n")[2]
    assert received[: len(body)] == body
    assert received.endswith(b"the next one")


@pytest.mark.skipif(native_server(Config()), reason="a part of a stream has one deadline on the native host")
def test_two_tasks_that_send_large_parts_to_a_client_that_reads_slowly(app, port):
    # It takes more than a MiB within each write deadline, and gets all of it.
    app.config.KEEP_ALIVE_TIMEOUT = 2.5 if WRITES_AT_ONCE else 0.4
    app.config.GRACEFUL_TCP_CLOSE_TIMEOUT = app.config.KEEP_ALIVE_TIMEOUT
    part, outcome = b"x" * (4 << 20), {}

    @app.get("/")
    async def handler(request):
        response = await request.respond(content_type="text/plain")

        async def send():
            for _ in range(2):
                await response.send(part)

        await asyncio.gather(send(), send())
        await response.eof()

    def client():
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            sock.settimeout(20)
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data, began = bytearray(), time.monotonic()
            while chunk := sock.recv(65536):
                data += chunk
                time.sleep(max(0, began + len(data) / (4 << 20) - time.monotonic()))
            outcome["received"] = bytes(data)

    @app.after_server_start
    async def drive(app):
        thread = threading.Thread(target=client)
        thread.start()
        await asyncio.get_running_loop().run_in_executor(None, thread.join)
        app.stop()

    app.run(single_process=True, port=port)
    body = outcome["received"].partition(b"\r\n\r\n")[2]
    assert body == 4 * (b"%x\r\n%b\r\n" % (len(part), part)) + b"0\r\n\r\n"
