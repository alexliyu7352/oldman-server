"""Clients that leave in the middle of a response or an upload: nothing of their
connections stays open. (write_timeout_ms is 0 here: no limit ends them later.)"""
import asyncio
import contextlib
import dataclasses
import socket
import struct

from oldman_server import OldmanServer
from oldman_server.response import file, file_stream, raw
import pytest
import uvloop

from test_http import config
from test_sanic_http1 import on_backend

CLIENTS = 4
PIECE = b"p" * 100_000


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

    @app.websocket("/socket")
    async def messages(request, ws):
        while True:
            await ws.send("m" * 100_000)
    return app


def heads(kind):
    """The request of a client: a download, or an upload answered before its body is read."""
    if kind == "socket":
        return b"GET /socket HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" \
               b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"
    method, _, target = kind.partition(" ")
    if method == "GET":
        return f"GET /{target} HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    return f"POST /{target} HTTP/1.1\r\nHost: x\r\nContent-Length: 10000000\r\n\r\n".encode()


def leaves(backend, tmp_path, *kinds):
    """Clients of each kind read nothing of their response and reset the connection."""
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
            for kind in kinds:
                clients = [socket.create_connection(("127.0.0.1", settings.server.http_port)) for _ in range(CLIENTS)]
                for client in clients:
                    client.setblocking(False)
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    await loop.sock_sendall(client, heads(kind))
                if kind.startswith("POST"):
                    for client in clients:  # more than the host takes while the handler does not read
                        for _ in range(10):
                            await asyncio.sleep(.01)
                            with contextlib.suppress(BlockingIOError):
                                client.send(PIECE)
                await asyncio.sleep(.2)  # until the responses wait for the clients to read
                for client in clients:
                    client.close()
                deadline, before = loop.time() + 2, sum(stays.values())
                while (left := engine.server_stats()["connections_open"] - before) and loop.time() < deadline:
                    await asyncio.sleep(.01)
                if left:
                    stays[kind] = left
            assert not stays
    uvloop.run(scenario())


UPLOADS = ["POST raw", "POST file", "POST file_stream", "POST pieces"]
DOWNLOADS = ["GET raw", "GET file", "GET file_stream", "GET pieces", "socket"]


def test_downloads(tmp_path):
    leaves("epoll", tmp_path, *DOWNLOADS)


def test_downloads_on_io_uring(tmp_path):
    leaves("io_uring", tmp_path, *DOWNLOADS)


def test_uploads(tmp_path):
    leaves("epoll", tmp_path, *UPLOADS)


def test_uploads_on_io_uring(tmp_path):
    leaves("io_uring", tmp_path, *UPLOADS)
