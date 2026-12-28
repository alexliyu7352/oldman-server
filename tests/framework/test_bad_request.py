import asyncio

import pytest

from oldman_server import OldmanServer
from oldman_server.response import text


def test_bad_request_response(app: OldmanServer):
    lines = []

    app.get("/")(lambda x: ...)

    @app.listener("after_server_start")
    async def _request(sanic, loop):
        nonlocal lines
        connect = asyncio.open_connection("127.0.0.1", 42101)
        reader, writer = await connect
        writer.write(b"not http\r\n\r\n")
        while True:
            line = await reader.readline()
            if not line:
                break
            lines.append(line)
        app.stop()

    app.run(host="127.0.0.1", port=42101, debug=False, single_process=True)
    assert lines[0] == b"HTTP/1.1 400 Bad Request\r\n"
    assert b"Bad Request" in lines[-2]


@pytest.mark.parametrize(
    "target, status",
    ((b"sip:nm", b"400"), (b"//[::1", b"404"), (b"/" + b"\xff" * 5_000, b"400"), (b"/" + b"\xff" * 20_000, b"413")),
    ids=("scheme", "host", "bytes", "too long"),
)
def test_a_target_that_cannot_be_parsed_is_answered(app: OldmanServer, port, target, status):
    app.add_route(lambda request: text("found"), "/", name="index")
    received = []

    @app.after_server_start
    async def ask(app):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET " + target + b" HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        received.append(await asyncio.wait_for(reader.read(), 5))
        writer.close()
        app.stop()

    app.run(host="127.0.0.1", port=port, single_process=True)
    assert received[0].split(b" ", 2)[1] == status
