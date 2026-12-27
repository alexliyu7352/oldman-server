"""Clients that leave in the middle of a response or of their request: nothing of
their connections stays open; clients that stay without reading do not hold up a
stop. (No deadline ends them here: write_timeout_ms,
request_timeout_ms and decision_timeout_ms are 0 or longer than the test waits.)"""
import asyncio
import contextlib
import dataclasses
import socket
import struct

from oldman_server import OldmanServer
from oldman_server.response import file, file_stream, raw, text
import uvloop

from test_http import config
from test_sanic_http1 import on_backend

CLIENTS = 4
PIECE = b"p" * 100_000
HANDSHAKE = b" HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" \
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"


def make_app(name, path):
    app = OldmanServer(name, configure_logging=False)
    app.config.ACCESS_LOG = False

    @app.route("/raw", methods=["GET", "POST"], stream=True)
    async def whole(request):
        return raw(PIECE * 80)

    @app.route("/file", methods=["GET", "POST"], stream=True)
    async def one_file(request):
        return await file(path)

    @app.route("/file_stream", methods=["GET", "POST"], stream=True)
    async def streamed_file(request):
        return await file_stream(path)

    @app.route("/pieces", methods=["GET", "POST"], stream=True)
    async def pieces(request):
        response = await request.respond()
        for _ in range(80):
            await response.send(PIECE)
        await response.eof()

    @app.websocket("/sends")
    async def sends(request, ws):
        while True:
            await ws.send("m" * 100_000)

    @app.websocket("/receives")
    async def receives(request, ws):
        async for _ in ws:
            pass

    @app.websocket("/echoes")
    async def echoes(request, ws):
        async for message in ws:
            await ws.send(message)

    @app.websocket("/considers")
    async def considers(request, ws):
        async for message in ws:
            await asyncio.sleep(0)
            await ws.send(message)

    @app.post("/body")
    async def body(request):
        return text("whole")
    return app


async def abandon(clients, head):
    """They read nothing of the response, and reset the connection."""
    for client in clients:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.send(head)
        if head.startswith(b"POST"):  # more than the host takes while the handler does not read
            for _ in range(10):
                await asyncio.sleep(.01)
                with contextlib.suppress(BlockingIOError):
                    client.send(PIECE)
    await asyncio.sleep(.2)  # until the responses wait for the clients to read
    for client in clients:
        client.close()


def stops(backend, tmp_path):
    """Clients that read nothing of a response, and stay, while the host stops."""
    on_backend(backend)
    path = tmp_path / "file"
    path.write_bytes(PIECE * 80)

    async def scenario():
        from oldman_server.native.host import serve
        held = []
        for kind, (head, *_) in {**DOWNLOADS, **{f"upload_{name}": sent for name, sent in UPLOADS.items()}}.items():
            settings = dataclasses.replace(config(application_dispatch_all=True, max_body_bytes=10_000_000,
                                                  max_response_bytes=10_000_000),
                                           reactor_backend=backend)
            async with serve(make_app(f"stops_{backend}_{kind}", path), settings) as engine:
                clients = [socket.create_connection(("127.0.0.1", settings.server.http_port)) for _ in range(CLIENTS)]
                for client in clients:
                    client.sendall(head)
                await asyncio.sleep(.2)  # until the responses wait for the clients to read
                assert engine.server_stats()["connections_open"] == CLIENTS
                stopping = asyncio.ensure_future(engine.aclose())
                await asyncio.wait([stopping], timeout=3)
                if not stopping.done():
                    held.append(kind)
                for client in clients:
                    client.close()
        assert not held
    uvloop.run(scenario())


async def end_with_data(clients, head, data):
    """The connection's end (FIN) comes with the last of their data, in one segment."""
    for client in clients:
        if head:
            client.send(head)
            async with asyncio.timeout(5):
                answer = await asyncio.get_running_loop().sock_recv(client, 4096)
            assert answer.startswith(b"HTTP/1.1 101 ")
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_CORK, 1)
        async with asyncio.timeout(5):
            await asyncio.get_running_loop().sock_sendall(client, data)
        client.shutdown(socket.SHUT_WR)


async def end_with_messages(clients, head, data, least):
    """As end_with_data; the host's answers to the messages still come."""
    await end_with_data(clients, head, data)
    for client in clients:
        received = b""
        async with asyncio.timeout(5):
            while more := await asyncio.get_running_loop().sock_recv(client, 4096):
                received += more
        assert received.count(b"\x82\x02hi") >= least


def leaves(backend, tmp_path, leave, kinds):
    on_backend(backend)
    path = tmp_path / "file"
    path.write_bytes(PIECE * 80)

    async def scenario():
        from oldman_server.native.host import serve
        app = make_app(f"abandoned_{backend}", path)
        settings = dataclasses.replace(config(application_dispatch_all=True, max_body_bytes=10_000_000,
                                              max_response_bytes=10_000_000),
                                       reactor_backend=backend)
        loop, stays = asyncio.get_running_loop(), {}
        async with serve(app, settings) as engine:
            for kind, sent in kinds.items():
                clients = [socket.create_connection(("127.0.0.1", settings.server.http_port)) for _ in range(CLIENTS)]
                for client in clients:
                    client.setblocking(False)
                await asyncio.sleep(.05)  # until the host waits for their requests
                await leave(clients, *sent)
                deadline, before = loop.time() + 2, sum(stays.values())
                while (left := engine.server_stats()["connections_open"] - before) and loop.time() < deadline:
                    await asyncio.sleep(.01)
                if left:
                    stays[kind] = left
                for client in clients:
                    client.close()
            assert not stays
    uvloop.run(scenario())


DOWNLOADS = {name: [f"GET /{name} HTTP/1.1\r\nHost: x\r\n\r\n".encode()]
             for name in ("raw", "file", "file_stream", "pieces")} | {"sends": [b"GET /sends" + HANDSHAKE]}


def test_downloads(tmp_path):
    leaves("epoll", tmp_path, abandon, DOWNLOADS)


def test_downloads_on_io_uring(tmp_path):
    leaves("io_uring", tmp_path, abandon, DOWNLOADS)


def test_a_stop_while_clients_read_nothing(tmp_path):
    stops("epoll", tmp_path)


def test_a_stop_while_clients_read_nothing_on_io_uring(tmp_path):
    stops("io_uring", tmp_path)


# Answered before the body is read.
UPLOADS = {name: [f"POST /{name} HTTP/1.1\r\nHost: x\r\nContent-Length: 10000000\r\n\r\n".encode()]
           for name in ("raw", "file", "file_stream", "pieces")}


def test_uploads(tmp_path):
    leaves("epoll", tmp_path, abandon, UPLOADS)


def test_uploads_on_io_uring(tmp_path):
    leaves("io_uring", tmp_path, abandon, UPLOADS)


ENDS = {"a WebSocket's last message": [b"GET /receives" + HANDSHAKE, b"\x81\x82\0\0\0\0hi"],
        "more messages than one read takes": [
            b"GET /receives" + HANDSHAKE, (b"\x82\xfe" + struct.pack(">Hi", 60_000, 0) + b"m" * 60_000) * 30],
        "a part of a head": [None, b"GET /raw HTTP/1.1\r\nHos"],
        "a part of a body": [None, b"POST /body HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\nabc"],
        "a part of a chunk": [None, b"POST /body HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n64\r\nabc"]}


# (With more messages than its queue takes, a handler that awaits something
# before it answers has the end after most of them, as on the asyncio server.)
ANSWERED = {"messages": [b"GET /echoes" + HANDSHAKE, b"\x82\x82\0\0\0\0hi" * 5, 5],
            "many messages": [b"GET /considers" + HANDSHAKE, b"\x82\x82\0\0\0\0hi" * 100, 80]}


def test_messages_that_come_with_the_end_are_answered(tmp_path):
    leaves("epoll", tmp_path, end_with_messages, ANSWERED)


def test_messages_that_come_with_the_end_are_answered_on_io_uring(tmp_path):
    leaves("io_uring", tmp_path, end_with_messages, ANSWERED)


def test_an_end_that_comes_with_data(tmp_path):
    leaves("epoll", tmp_path, end_with_data, ENDS)


def test_an_end_that_comes_with_data_on_io_uring(tmp_path):
    leaves("io_uring", tmp_path, end_with_data, ENDS)
