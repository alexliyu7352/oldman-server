"""A streamed response that more than one task of the handler sends. The suite
runs on both servers (the native host, and the asyncio server with
OLDMAN_SERVER_NATIVE_SERVER=false)."""
import asyncio

import pytest

from oldman_server import OldmanServer


PIECE = b"x" * 100_000


async def until(condition, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.02)


async def ask(port):
    """A client that reads nothing yet."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=1000)
    writer.write(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    return reader, writer


@pytest.mark.parametrize("end", ["return", "eof", "abort"])
async def test_the_end_of_a_response_ends_a_send_that_waits(end):
    # A task still waits in send(), for a client that has read little, as the
    # handler ends the response.
    app = OldmanServer("SendingAtTheEnd")

    @app.get("/")
    async def index(request):
        response = await request.respond()
        app.ctx.sent = 0

        async def flood():
            while True:
                await response.send(PIECE)
                app.ctx.sent += 1

        app.ctx.task = asyncio.create_task(flood())
        sent = -1
        while sent != app.ctx.sent:
            sent = app.ctx.sent
            await asyncio.sleep(0.2)
        assert not app.ctx.task.done()
        app.ctx.stuck = True
        if end == "eof":
            await response.eof()
        elif end == "abort":
            response.abort()

    async with app.async_test_client as client:
        reader, writer = await ask(client.port)
        await until(lambda: hasattr(app.ctx, "stuck"))
        with pytest.raises(asyncio.IncompleteReadError):
            await asyncio.wait_for(reader.readexactly(1 << 30), 5)
        await until(app.ctx.task.done)
        assert app.ctx.task.cancelled() or app.ctx.task.exception()
        writer.close()


async def test_several_tasks_may_wait_in_send():
    # One of them gives up, which does not concern the others.
    app = OldmanServer("TwoSend")

    @app.get("/")
    async def index(request):
        response = await request.respond()

        async def send():
            for _ in range(30):
                await response.send(PIECE)

        async def give_up():
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.2):
                    while True:
                        await response.send(PIECE)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(send())
            tasks.create_task(give_up())
            tasks.create_task(send())
        await response.eof()

    async with app.async_test_client as client:
        reader, writer = await ask(client.port)
        await asyncio.sleep(0.5)
        with pytest.raises(asyncio.IncompleteReadError) as answer:
            await asyncio.wait_for(reader.readexactly(1 << 30), 5)
        assert answer.value.partial.count(b"x" * 1000) >= 60 * 99
        assert answer.value.partial.endswith(b"0\r\n\r\n")
        writer.close()
