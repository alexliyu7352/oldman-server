"""The same-thread mode's batches: the shard hands over the complete requests of
one poll together, Python runs them one after the other, and their answers are
written together (Engine's _batch). One native runtime per test process."""
import asyncio
from contextlib import asynccontextmanager
import contextvars
import faulthandler
import os
import random
import socket
import subprocess
import sys
import time

import pytest
import uvloop

from oldman_server import OldmanServer
from oldman_server.native import _native, engine as api, native_cache
from oldman_server.native.host import serve
from oldman_server.response import empty, json, raw, text
from probes.sanic_spike.run import quiescent
from test_http import free_port

GET = "GET {} HTTP/1.1\r\nHost: x\r\n\r\n"


class Batches:
    """The Engine's batch, recording how many requests each run had."""

    def __init__(self, batch):
        self.batch, self.runs, self.refused = batch, [], 0

    def __len__(self):
        return len(self.batch)

    def pump(self, native, *args):
        # The native rounds (Batch.pump) left to the Engine's own code.
        native.turn()
        return _native.QUEUED

    def run(self, *args):
        self.runs.append(len(self.batch))
        return self.batch.run(*args)

    def refuse(self, native):
        self.refused += len(self.batch)
        self.batch.refuse(native)


class Peer:
    """A client connection on the loop's own thread: what several send without
    an await in between arrives in one poll of the shard."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.received = b""

    def send(self, *targets):
        self.sock.sendall("".join(GET.format(target) for target in targets).encode())

    async def response(self):
        """Status, headers (lower-case names) and body; None at the end."""
        return await asyncio.to_thread(self._response)

    def _response(self):
        while b"\r\n\r\n" not in self.received:
            if not self._more():
                return None
        head, _, self.received = self.received.partition(b"\r\n\r\n")
        status, *lines = head.decode("latin-1").split("\r\n")
        headers = [(name.lower(), value) for name, value in (line.split(": ", 1) for line in lines)]
        length = int(dict(headers).get("content-length", 0))
        while len(self.received) < length:
            assert self._more()
        body, self.received = self.received[:length], self.received[length:]
        return int(status.split(" ")[1]), headers, body

    def _more(self):
        data = self.sock.recv(65536)
        self.received += data
        return bool(data)


@pytest.fixture(params=["native", "engine"], autouse=True)
def rounds(request, monkeypatch):
    """Whose rounds run the batches: the native ones, or the Engine's."""
    monkeypatch.setattr("test_native_batch.WATCHED", request.param == "engine")


WATCHED = False


def ran(engine, sizes, requests=None):
    """Whether the batches had these sizes when they ran, and how many requests
    were started if not all."""
    batch = engine._batch
    if WATCHED:
        assert batch.runs == sizes
        batch = batch.batch
    return (batch.rounds, batch.ran) == (len(sizes), sum(sizes) if requests is None else requests)


def make_app(name="native_batch"):
    app = OldmanServer(f"{name}_{'engine' if WATCHED else 'native'}", configure_logging=False)
    app.config.ACCESS_LOG = False
    app.ctx.seen, app.ctx.release = [], asyncio.Event()

    @app.get("/now/<name>")
    async def now(request, name):
        app.ctx.seen.append(name)
        return text(name)

    @app.get("/later/<name>")
    async def later(request, name):
        app.ctx.seen.append(name)
        await app.ctx.release.wait()
        return text(name)
    return app


@asynccontextmanager
async def serving(app, peers, *, backlog=64, batch_time=60, **server):
    """The Engine and its Batches, and `peers` connections it has accepted. The
    time does not end a batch, for the sizes to be the same on a busy machine."""
    config = api.Config(shard_cpus=(sorted(os.sched_getaffinity(0))[-1],), same_thread=True,
                        completion_batch=backlog, batch_time=batch_time,
                        server=api.ServerConfig(http_port=free_port(), application_dispatch_all=True, **server))
    async with serve(app, config) as engine:
        connections = [Peer(config.server.http_port) for _ in range(peers)]
        async with asyncio.timeout(5):
            while engine.server_stats()["connections_open"] < peers:
                await asyncio.sleep(.001)
        if WATCHED:
            engine._batch = Batches(engine._batch)
        try:
            yield engine, connections
        finally:
            for connection in connections:
                connection.sock.close()


@pytest.fixture
def ends():
    """A stop that waits for ever holds the loop's thread: no timeout of the loop ends it."""
    faulthandler.dump_traceback_later(20, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


def run(scenario):
    async def limited():
        async with asyncio.timeout(20):
            await scenario()
    uvloop.run(limited())


async def bodies(peers):
    return [(await peer.response())[0::2] for peer in peers]


def test_requests_of_one_poll_run_together():
    async def scenario():
        app = make_app()
        async with serving(app, 3) as (engine, peers):
            before = engine.server_stats()["decision_return_items"]
            for i, peer in enumerate(peers):
                peer.send(f"/now/{i}")
            assert await bodies(peers) == [(200, b"0"), (200, b"1"), (200, b"2")]
            assert ran(engine, [3]) and sorted(app.ctx.seen) == ["0", "1", "2"]
            stats = engine.server_stats()
            assert stats["decision_return_items"] == before  # answered without the queue
            assert stats["python_application_started"] == stats["python_application_finished"] == 3
            assert stats["active_requests"] == stats["reserved_bytes"] == 0
            assert not engine._application_tasks
    run(scenario)


def test_a_long_batch_leaves_the_loop_its_turns():
    # No more requests than completion_batch run without a turn of the loop.
    async def scenario():
        app = make_app()
        async with serving(app, 5, backlog=2) as (engine, peers):
            for i, peer in enumerate(peers):
                peer.send(f"/now/{i}")
            assert await bodies(peers) == [(200, str(i).encode()) for i in range(5)]
            assert ran(engine, [5, 3, 1], 5)
    run(scenario)


class Turns:
    """How many handlers run between two turns of the loop."""

    def __init__(self):
        self.between, self.loop = [0], asyncio.get_running_loop()
        self._turn()

    def _turn(self):
        self.between.append(0)
        self.timer = self.loop.call_soon(self._turn)

    def ran(self):
        self.between[-1] += 1

    def most(self):
        self.timer.cancel()
        return max(self.between)


# As many requests at a time as argv[2], for a second: half of them only wait.
LOAD = """
import asyncio, sys, time
async def client(number):
    reader, writer = await asyncio.open_connection("127.0.0.1", int(sys.argv[1]))
    while time.monotonic() < end:
        writer.write(b"GET /" + (b"busy", b"waits")[number % 2] + b" HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
        await reader.readuntil(b"done")
async def main():
    await asyncio.gather(*[client(number) for number in range(int(sys.argv[2]))])
end = time.monotonic() + 1
asyncio.run(main())
"""


@pytest.mark.parametrize("backlog", [8, 16])
def test_the_loop_has_its_turns_while_requests_keep_coming(backlog):
    async def scenario():
        app = make_app(f"native_batch_load{backlog}")

        @app.get("/busy")
        async def busy(request):
            turns.ran()
            until = time.perf_counter() + .0002
            while time.perf_counter() < until:
                pass
            return text("done")

        @app.get("/waits")
        async def waits(request):
            turns.ran()
            await asyncio.sleep(.002)
            return text("done")

        async with serving(app, 0, backlog=backlog) as (engine, _):
            turns = Turns()
            load = await asyncio.create_subprocess_exec(
                sys.executable, "-c", LOAD, str(engine.config.server.http_port), "32", stderr=subprocess.PIPE)
            _, errors = await load.communicate()
            assert not load.returncode, errors
            # `backlog` start in one callback at most. One that started fewer
            # may be followed by another (three in all: the round that was due,
            # the answers to write, the shard's events). Under this load what
            # they start stays below twice that; it reaches three times that
            # where a round that is due does not hold the others back.
            assert sum(turns.between) > 100 and turns.most() < 2 * backlog
    run(scenario)


def test_slow_handlers_leave_the_loop_its_turns():
    # Of handlers that hold the thread for longer than batch_time, one runs
    # between two turns of the loop.
    async def scenario():
        app = make_app("native_batch_slow")

        @app.get("/slow")
        async def slow(request):
            turns.ran()
            time.sleep(.003)
            return text("done")

        async with serving(app, 20, batch_time=.001) as (engine, peers):
            turns = Turns()
            for peer in peers:
                peer.send("/slow")
            assert await bodies(peers) == [(200, b"done")] * 20
            assert sum(turns.between) == 20 and turns.most() == 1
    run(scenario)


@pytest.mark.parametrize("limit", ["requests", "time"])
def test_requests_that_come_with_the_answers_count_as_well(limit):
    # They run without a turn of the loop after those answered (the shard has
    # them as it writes the answers): the limits are for all of these together.
    async def scenario():
        app = make_app(f"native_batch_together_{limit}")

        @app.get("/first")
        async def first(request):
            for peer in peers:
                peer.send("/more")
            return await more(request)

        @app.get("/more")
        async def more(request):
            turns.ran()
            if limit == "time":
                time.sleep(.015)
            return text("done")

        async with serving(app, 10, **{"requests": {"backlog": 8}, "time": {"batch_time": .02}}[limit]) as (_, peers):
            turns = Turns()
            peers[0].send("/first")
            assert await bodies(peers + peers[:1]) == [(200, b"done")] * 11
            assert sum(turns.between) == 11 and turns.most() <= {"requests": 8, "time": 2}[limit]
    run(scenario)


@pytest.mark.parametrize("how", ["answers", "streams", "fails"])
def test_a_request_does_not_see_the_context_of_another(how):
    # The answer of a request that waited is written in a callback, which also
    # starts the requests that have come: not in that request's context.
    user = contextvars.ContextVar("user", default="nobody")

    async def scenario():
        app = make_app(f"native_batch_context_{how}")

        @app.exception(LookupError)
        async def failed(request, error):
            return text(str(error))

        @app.get("/as/<name>")
        async def as_user(request, name):
            user.set(name)
            await asyncio.sleep(.001)
            # Runs right before the callback this answer schedules.
            asyncio.get_running_loop().call_soon(peers[1].send, "/who")
            if how == "fails":
                raise LookupError(name)
            if how == "streams":
                response = await request.respond(headers={"Content-Length": str(len(name))})
                await response.send(name)
                return await response.eof()
            return text(name)

        @app.get("/who")
        async def who(request):
            return text(user.get())

        async with serving(app, 2) as (engine, peers):
            for _ in range(20):
                peers[0].send("/as/alice")
                assert await bodies(peers) == [(200, b"alice"), (200, b"nobody")]
    run(scenario)


@pytest.mark.parametrize("limit", ["requests", "memory"])
def test_the_limits_hold_within_a_batch(limit):
    # A request counts from when the shard hands it over, not once Python runs.
    async def scenario():
        app = make_app(f"native_batch_{limit}")
        limits = {"max_requests": 1} if limit == "requests" else {"max_bytes": 12000}
        async with serving(app, 2, **limits) as (engine, peers):
            for _ in range(2):
                for i, peer in enumerate(peers):
                    peer.send(f"/now/{i}")
                assert sorted(status for status, _ in await bodies(peers)) == [200, 503]
            assert ran(engine, [1, 1])
            # A request that waits for its answer holds its place as well.
            peers[0].send("/later/held")
            while app.ctx.seen[-1] != "held":
                await asyncio.sleep(.001)
            peers[1].send("/now/refused")
            assert (await peers[1].response())[0] == 503
            app.ctx.release.set()
            assert await bodies(peers[:1]) == [(200, b"held")]
            peers[1].send("/now/again")
            assert await bodies(peers[1:]) == [(200, b"again")]
            stats = engine.server_stats()
            assert stats["active_requests"] == stats["reserved_bytes"] == 0
    run(scenario)


def test_a_request_behind_a_blocking_handler_is_served_after_it():
    # The shard sees it only then, when the first no longer counts.
    async def scenario():
        app = make_app()

        @app.get("/block")
        async def block(request):
            app.ctx.peer.send("/now/behind")
            time.sleep(.05)
            return text("blocked")

        async with serving(app, 2, max_requests=1) as (engine, peers):
            app.ctx.peer = peers[1]
            peers[0].send("/block")
            assert await bodies(peers) == [(200, b"blocked"), (200, b"behind")]
    run(scenario)


def test_pipelined_requests_and_handlers_that_suspend_keep_their_order():
    async def scenario():
        app = make_app()
        async with serving(app, 2) as (engine, peers):
            peers[0].send("/now/a", "/later/b", "/now/c")
            peers[1].send("/now/d", "/now/e")
            assert await bodies(peers[1:] * 2) == [(200, b"d"), (200, b"e")]
            assert app.ctx.seen == ["a", "d", "b", "e"] and ran(engine, [2, 2])
            app.ctx.release.set()
            assert await bodies(peers[:1] * 3) == [(200, b"a"), (200, b"b"), (200, b"c")]
    run(scenario)


@pytest.mark.parametrize("backlog", [1, 2, 3, 64])
def test_what_follows_on_a_connection_is_served_whatever_the_limit(backlog):
    # The next request of a connection is read as the answer before it is
    # written: nothing else tells the loop of it.
    async def scenario():
        app = make_app(f"native_batch_{backlog}")

        @app.post("/body")
        async def body(request):  # through the queue: its body comes later
            return raw(request.body)

        async with serving(app, 2, backlog=backlog) as (engine, peers):
            for peer in peers:
                peer.send(*(f"/now/{i}" for i in range(7)))
            for i in range(7):
                assert await bodies(peers) == [(200, str(i).encode())] * 2
            peers[0].sock.sendall(GET.format("/now/a").encode() +
                                  b"POST /body HTTP/1.1\r\nHost: x\r\nContent-Length: 4\r\n\r\nab")
            assert await bodies(peers[:1]) == [(200, b"a")]
            peers[0].sock.sendall(b"cd" + GET.format("/now/b").encode())
            assert await bodies(peers[:1] * 2) == [(200, b"abcd"), (200, b"b")]
    run(scenario)


@pytest.mark.parametrize("waits", [False, True])
def test_every_kind_of_answer(waits):
    async def scenario():
        app = make_app(f"native_batch_kinds_{waits}")

        if waits:
            @app.on_request
            async def wait(request):
                await asyncio.sleep(.002)

        @app.get("/headers")
        async def headers(request):
            response = json({"a": 1}, status=201, headers={"X-Own": "é"})
            response.add_cookie("a", "1")
            response.add_cookie("b", "2")
            return response

        @app.get("/empty")
        async def nothing(request):
            return empty()

        @app.get("/large")
        async def large(request):
            return raw(b"x" * 100000)

        @app.get("/stream")
        async def stream(request):
            response = await request.respond(headers={"Content-Length": "4"})
            await response.send(b"ab")
            await response.send(b"cd")
            await response.eof()

        @app.get("/fails")
        async def fails(request):
            raise RuntimeError("no")

        async with serving(app, 6, max_response_bytes=100000) as (engine, peers):
            for target, peer in zip(("/headers", "/empty", "/large", "/stream", "/fails", "/now/last"), peers):
                peer.send(target)
            first, *others = [await peer.response() for peer in peers]
            assert first[0::2] == (201, b'{"a":1}')
            assert ("x-own", "é".encode().decode("latin-1")) in first[1]
            assert [value.split("=")[0] for name, value in first[1] if name == "set-cookie"] == ["a", "b"]
            assert others[0][0::2] == (204, b"") and "content-length" not in dict(others[0][1])
            assert others[1][0::2] == (200, b"x" * 100000)
            assert others[2][0::2] == (200, b"abcd")
            assert others[3][0] == 500
            assert others[4][0::2] == (200, b"last")
            assert ran(engine, [6])
            if waits:
                return
            # Of these only the large, the streamed ones took the queue: the
            # answers with headers of their own do not.
            before = engine.server_stats()["decision_return_items"]
            peers[0].send("/headers")
            assert (await peers[0].response())[0] == 201
            assert engine.server_stats()["decision_return_items"] == before
    run(scenario)


def test_what_a_batch_did_is_counted_when_an_exception_ends_it():
    async def scenario():
        app, raised = make_app(), []
        async with serving(app, 3) as (engine, peers):
            loop, register = asyncio.get_running_loop(), engine._register_application

            def failing(*args):
                register(*args)
                engine._register_application = register
                raise RuntimeError("once")
            engine._register_application = failing
            loop.set_exception_handler(lambda loop, context: raised.append(context["exception"]))
            for peer, target in zip(peers, ("/now/0", "/later/1", "/now/2")):
                peer.send(target)
            assert [(await peers[i].response())[2] for i in (0, 2)] == [b"0", b"2"]
            app.ctx.release.set()
            assert (await peers[1].response())[2] == b"1"
            assert [str(error) for error in raised] == ["once"]
            stats = engine.server_stats()
            assert stats["python_application_started"] == stats["python_application_finished"] == 3
    run(scenario)


def test_a_body_that_the_application_keeps_stays_as_it_was():
    # What held the body of a request that is over holds that of a later one.
    async def scenario():
        app = make_app()
        kept = []

        @app.post("/<how>")
        async def take(request, how):
            copy = bytes(bytearray(request.body))
            assert hash(request.body) == hash(copy)
            if how != "none":
                kept.append((request.body if how == "body" else memoryview(request.body), copy))
            return raw(request.body)
        sent = []
        async with serving(app, 2) as (engine, peers):
            for i in range(120):
                peer, how = peers[i // 2 % 2], ("none", "body", "view", "none", "none")[i % 5]
                size = (600, 1024, 16384, 900, 1025, 513, 700, 512, 16385, 700, 8000)[i % 11]
                sent.append(bytes([33 + i % 90]) * (size - 1) + b".")
                peer.sock.sendall(f"POST /{how} HTTP/1.1\r\nHost: x\r\nContent-Length: {size}\r\n\r\n".encode() + sent[-1])
                if i % 4 == 3:  # two of each connection at once
                    answers = await bodies([*peers, *peers])
                    assert answers == [(200, body) for body in (sent[-4], sent[-2], sent[-3], sent[-1])]
            assert len(kept) == 48 and all(body == copy for body, copy in kept)
    run(scenario)


def test_the_response_timeout_counts_from_the_request():
    # The time its handler and those before it held the thread counts too.
    async def scenario():
        app = make_app()

        @app.get("/slow")
        async def slow(request):
            time.sleep(.3)
            await asyncio.sleep(.2)
            return text("too late")

        async with serving(app, 3, decision_timeout_ms=400) as (engine, peers):
            for target, peer in zip(("/slow", "/later/never"), peers):
                peer.send(target)
                status, headers, body = await peer.response()
                assert status == 503 and b"Response Timeout" in body
            peers[2].send("/now/on")
            assert await bodies(peers[2:]) == [(200, b"on")]
            assert not engine._application_tasks
    run(scenario)


def test_a_peer_that_leaves_cancels_its_handler():
    async def scenario():
        app = make_app()
        cancelled = asyncio.Event()

        @app.get("/wait")
        async def wait(request):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async with serving(app, 3) as (engine, peers):
            peers[0].send("/wait")
            peers[1].send("/now/gone")
            peers[2].send("/now/stays")
            peers[0].sock.close()  # before Python runs any of them
            peers[1].sock.close()
            assert await bodies(peers[2:]) == [(200, b"stays")]
            await asyncio.wait_for(cancelled.wait(), 5)
            async with asyncio.timeout(5):
                while engine.server_stats()["connections_open"] > 1 or engine._application_tasks:
                    await asyncio.sleep(.001)
            assert engine.server_stats()["active_requests"] == 0
    run(scenario)


def test_requests_that_wait_are_answered_without_the_queue():
    # Those of one turn of the loop together, as those of a batch are.
    async def scenario():
        app = make_app("native_batch_waits")

        @app.get("/fails/<name>")
        async def fails(request, name):
            await app.ctx.release.wait()
            raise LookupError(name)

        @app.exception(LookupError)
        async def failed(request, error):
            return text(str(error), 404)

        async with serving(app, 5) as (engine, peers):
            stats = engine.server_stats()
            before = stats["decision_return_items"], stats["decision_return_batches"]
            for _ in range(2):  # the second time on the same connections
                app.ctx.release.clear()
                for i, peer in enumerate(peers):
                    peer.send(f"/later/{i}" if i else "/fails/0")
                async with asyncio.timeout(5):
                    while engine.server_stats()["pending_decisions"] < 5:
                        await asyncio.sleep(.001)
                assert engine.server_stats()["active_requests"] == 5
                app.ctx.release.set()
                assert await bodies(peers) == [(200 if i else 404, str(i).encode()) for i in range(5)]
            stats = await quiescent(engine)
            assert (stats["decision_return_items"], stats["decision_return_batches"]) == before
            assert stats["python_application_started"] == stats["python_application_finished"] == 10
            assert not engine._application_tasks
    run(scenario)


@pytest.mark.parametrize("answer", ["error", "own", "none"])
def test_a_handler_that_waits_past_the_response_timeout(answer):
    # It is cancelled, and its answer is the connection's last, whatever it is;
    # without one the host answers after two more seconds.
    async def scenario():
        app = make_app(f"native_batch_timeout_{answer}")
        app.ctx.done = asyncio.Event()

        @app.get("/wait")
        async def wait(request):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                if answer == "error":
                    raise
                if answer == "none":
                    try:
                        await asyncio.sleep(10)
                    except asyncio.CancelledError:
                        app.ctx.done.set()  # the host has answered
                return text("own")

        async with serving(app, 2, decision_timeout_ms=100) as (engine, peers):
            peers[0].send("/wait", "/now/never")
            status, headers, body = await peers[0].response()
            assert ("connection", "close") in headers
            assert (status, body == b"own") == {"error": (503, False), "own": (200, True), "none": (504, False)}[answer]
            assert await peers[0].response() is None
            assert engine.server_stats()["decision_timeouts"] == 1 and not app.ctx.seen
            if answer == "none":  # what it answers then goes nowhere
                await app.ctx.done.wait()
            peers[1].send("/now/on")
            assert await bodies(peers[1:]) == [(200, b"on")]
            await quiescent(engine)
            assert not engine._application_tasks
    run(scenario)


def test_an_answer_that_the_last_deadline_overtakes():
    # The host answers 504 while the handler's answer lies in the slot, before
    # Python has had it written: the connection goes on once, not for each.
    async def scenario():
        app = make_app("native_batch_overtaken")

        @app.get("/wait")
        async def wait(request):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await asyncio.sleep(1.8)  # the host answers 2 seconds after the timeout
                engine._flush_application = held_back
                return text("too late")

        def held_back():
            del engine._flush_application
            deadline = time.monotonic() + 1
            while engine.server_stats()["pending_decisions"] and time.monotonic() < deadline:
                engine._native.turn()
            overtaken.append(engine.server_stats()["pending_decisions"])
            engine._flush_application()

        overtaken = []
        async with serving(app, 2, decision_timeout_ms=100) as (engine, peers):
            peers[0].send("/wait", "/now/never")
            assert (await peers[0].response())[0] == 504
            assert await peers[0].response() is None
            assert overtaken == [0]
            peers[1].send("/now/on", "/now/again")
            assert await bodies([peers[1]] * 2) == [(200, b"on"), (200, b"again")]
            stats = await quiescent(engine)
            assert stats["active_requests"] == 0 and app.ctx.seen == ["on", "again"]
    run(scenario)


@pytest.mark.parametrize("answers", [False, True])
def test_a_peer_that_leaves_while_its_handler_waits(answers):
    async def scenario():
        app = make_app(f"native_batch_leaves_{answers}")
        cancelled = []

        @app.get("/wait")
        async def wait(request):
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.append(request.path)
                if answers:
                    return text("to nobody")
                raise

        async with serving(app, 3) as (engine, peers):
            peers[0].send("/wait", "/now/never")
            peers[1].send("/later/stays")
            async with asyncio.timeout(5):
                while engine.server_stats()["pending_decisions"] < 2:
                    await asyncio.sleep(.001)
                peers[0].sock.close()
                while engine.server_stats()["connections_open"] > 2:
                    await asyncio.sleep(.001)
            assert cancelled == ["/wait"] and len(engine._application_tasks) == 1
            app.ctx.release.set()
            peers[2].send("/now/on")
            assert await bodies(peers[1:]) == [(200, b"stays"), (200, b"on")]
            assert app.ctx.seen == ["stays", "on"]
            await quiescent(engine)
    run(scenario)


@pytest.mark.parametrize("waits", [False, True])
@pytest.mark.parametrize("fails", ["raises", "sends_too_much"])
def test_a_stream_that_fails_in_the_step_it_began(waits, fails):
    # What was sent goes out, then the connection ends: its error is no answer.
    async def scenario():
        app = make_app(f"native_batch_fails_{waits}_{fails}")

        @app.get("/stream")
        async def stream(request):
            if waits:
                await asyncio.sleep(.002)
            response = await request.respond(headers={"Content-Length": "4"})
            await response.send(b"ab")
            if fails == "raises":
                raise LookupError
            await response.send(b"cdefgh")

        async with serving(app, 1) as (engine, [peer]):
            peer.send("/stream", "/now/never")
            received = b""
            while data := await asyncio.to_thread(peer.sock.recv, 65536):
                received += data
            head, _, body = received.partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 200 ") and body == b"ab" and not app.ctx.seen
            await quiescent(engine)
    run(scenario)


def test_a_handler_that_goes_on_after_its_stream():
    # The next request of its connection waits already as it ends.
    async def scenario():
        app = make_app("native_batch_goes_on")
        ended = asyncio.Event()

        @app.get("/stream")
        async def stream(request):
            await asyncio.sleep(.002)
            response = await request.respond(headers={"Content-Length": "4"})
            await response.send(b"abcd")
            await response.eof()
            while not app.ctx.seen:
                await asyncio.sleep(.001)
            ended.set()

        async with serving(app, 1) as (engine, [peer]):
            for _ in range(2):
                app.ctx.release.clear()
                app.ctx.seen.clear()
                ended.clear()
                peer.send("/stream", "/later/next", "/now/last")
                assert (await peer.response())[2] == b"abcd"
                await ended.wait()
                await asyncio.sleep(.01)
                assert app.ctx.seen == ["next"] and len(engine._application_tasks) == 1
                app.ctx.release.set()
                assert await bodies([peer, peer]) == [(200, b"next"), (200, b"last")]
    run(scenario)


@pytest.mark.parametrize("stops", [False, True])
def test_a_mixed_load(stops, ends):
    # Answers at once and after a wait, bodies, streams, timeouts and peers that
    # leave, on connections that send several requests at a time; the server
    # stops in the middle of it, or not.
    async def scenario():
        app = make_app(f"native_batch_mixed_{stops}")

        @app.route("/<how>/<name>", methods=["GET", "POST"])
        async def handle(request, how, name):
            if how == "turn":
                await asyncio.sleep(0)
            elif how in ("wait", "stream", "large"):
                await asyncio.sleep(random.random() * .004)
            elif how == "never":
                await asyncio.Future()
            if how == "stream":
                response = await request.respond(headers={"X-Name": name})
                await response.send(name)
                await asyncio.sleep(0)
                await response.send(request.body)
                return await response.eof()
            return raw(name.encode() + request.body + b"-" * (40000 if how == "large" else 0))

        async def client(number, port):
            try:
                await requests(number, port)
            except (OSError, asyncio.IncompleteReadError):
                assert stops and (engine._closed or engine._draining)  # cut off, or refused

        async def requests(number, port):
            hows = random.Random(number)
            for turn in range(12):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                expected = []
                for i in range(hows.randrange(1, 12)):
                    how = hows.choice(["once", "turn", "wait", "wait", "wait", "stream", "large"])
                    name, body = f"{number}.{turn}.{i}", b"+" * hows.choice([0, 0, 7, 3000])
                    head = f"POST /{how}/{name} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n"
                    writer.write(head.encode() + body)
                    expected.append((how, name.encode() + body))
                end = hows.choice(["close", "leave", "never"])
                if end == "never" and number % 4 == 0:
                    writer.write(GET.format("/never/x").encode())
                for how, body in expected[:len(expected) // 2 if end == "leave" else None]:
                    head = await reader.readuntil(b"\r\n\r\n")
                    if stops and engine._closed and head.startswith(b"HTTP/1.1 503"):
                        return
                    assert head.startswith(b"HTTP/1.1 200")
                    if how == "stream":
                        pieces = b""
                        while size := int(await reader.readuntil(b"\r\n"), 16):
                            pieces += await reader.readexactly(size + 2)
                            pieces = pieces[:-2]
                        await reader.readuntil(b"\r\n")
                        assert pieces == body
                    else:
                        size = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
                        assert size == len(body) + (40000 if how == "large" else 0)
                        assert (await reader.readexactly(size)).rstrip(b"-") == body
                if end == "never" and number % 4 == 0:
                    last = await reader.read()
                    assert last.startswith(b"HTTP/1.1 503") or stops and not last
                writer.close()

        async with serving(app, 0, decision_timeout_ms=300) as (engine, _):
            port = engine.config.server.http_port
            async with asyncio.TaskGroup() as clients:
                for number in range(40):
                    clients.create_task(client(number, port))
                if stops:
                    await asyncio.sleep(.1)
                    assert engine._application_tasks
                    await engine.drain_applications(.02)
                    await engine.aclose()
            async with asyncio.timeout(5):
                while engine.server_stats()["connections_open"] or engine._application_tasks:
                    await asyncio.sleep(.001)
            stats = engine.server_stats()
            assert stats["active_requests"] == stats["reserved_bytes"] == stats["pending_decisions"] == 0
            assert stats["python_application_started"] == stats["python_application_finished"]
    run(scenario)


@pytest.mark.parametrize("when", ["before", "during"])
def test_a_stop_with_requests_in_a_batch(when):
    async def scenario():
        app = make_app(f"native_batch_{when}")
        closing = []

        @app.get("/stop")
        async def stop(request):
            closing.append(asyncio.ensure_future(engine.aclose()))
            await asyncio.Future()

        async with serving(app, 3) as (engine, peers):
            if when == "before":  # the shard takes them while the Engine closes
                closing.append(asyncio.ensure_future(engine.aclose()))
                await asyncio.sleep(0)
            for target, peer in zip(("/stop", "/later/x", "/now/y"), peers):
                peer.send(target)
            replies = [await peer.response() for peer in peers]
            await asyncio.wait_for(closing[0], 5)
            assert not engine._application_tasks
            if when == "during":
                assert ran(engine, [3])
                assert replies[2][0::2] == (200, b"y")
            # Refused, or the connection had closed already.
            assert all(reply is None or reply[0] == 503 for reply in replies[:2]), replies
    run(scenario)


def test_a_closing_engine_refuses_the_batch():
    async def scenario():
        app = make_app("native_batch_closed")
        async with serving(app, 2) as (engine, peers):
            for peer in peers:
                peer.send("/now/late")
            time.sleep(.02)  # the shard finds both, once the Engine closes
            engine._closed = True
            engine._pump()
            engine._closed = False
            replies = [await peer.response() for peer in peers]
            assert [reply[0] for reply in replies] == [503, 503] and not app.ctx.seen
            if WATCHED:
                assert engine._batch.refused == 2
            assert engine.server_stats()["active_requests"] == 0
            peers[0].send("/now/on")  # refused, not cut off
            assert await bodies(peers[:1]) == [(200, b"on")]
    run(scenario)


@pytest.mark.parametrize("state", ["taken", "running", "waiting", "answered"])
def test_a_stop_settles_what_a_batch_holds(state, ends):
    # The shard stops between taking the requests and going on with their
    # connections: Python has not begun them, or their handlers wait, also when
    # the batch has gone on without them, or their answers are to be written.
    async def scenario():
        app = make_app(f"native_batch_{state}")
        async with serving(app, 2) as (engine, peers):
            for peer in peers:
                peer.send("/later/x")
            time.sleep(.02)
            if state == "taken":
                engine._native.poll()
            else:
                engine._pump()
            assert len(app.ctx.seen) == (0 if state == "taken" else 2)
            if state in ("waiting", "answered"):
                engine._deliver()
                assert engine.server_stats()["pending_decisions"] == 2
            if state == "answered":
                app.ctx.release.set()
                while engine._application_tasks:
                    await asyncio.sleep(0)
            assert engine.server_stats()["active_requests"] == 2
            started = time.monotonic()
            engine._native.stop_server(engine._server_generation)
            assert time.monotonic() - started < 1  # not their deadlines
            stats = engine.server_stats()
            assert stats["connections_open"] == stats["pending_decisions"] == 0
            assert [await peer.response() for peer in peers] == [None, None]
            async with asyncio.timeout(5):
                while engine.server_stats()["active_requests"]:
                    await asyncio.sleep(.001)
            assert len(app.ctx.seen) == (0 if state == "taken" else 2)
    run(scenario)


@pytest.mark.parametrize("target", ["/now/last", "/later/last"])
def test_an_answer_of_a_batch_while_the_server_drains(target):
    async def scenario():
        app = make_app(f"native_batch_drain{target[1:4]}")
        async with serving(app, 1) as (engine, [peer]):
            peer.send(target)
            time.sleep(.02)
            if target == "/now/last":
                engine._native.poll()  # taken: the drain leaves the connection open
            else:
                engine._pump()
                engine._deliver()
            engine._native.drain_server(engine._server_generation)
            app.ctx.release.set()
            status, headers, body = await peer.response()
            assert (status, body) == (200, b"last") and ("connection", "close") in headers
            assert await peer.response() is None
    run(scenario)


def test_a_cached_response_whose_handler_suspends():
    async def scenario():
        app = make_app()
        calls = []

        @app.get("/cached")
        @native_cache(5)
        async def cached(request):
            calls.append(request.path)
            await asyncio.sleep(0)
            return text("kept")

        async with serving(app, 2, response_cache=True) as (engine, peers):
            for peer in peers:
                peer.send("/cached")
                assert await bodies([peer]) == [(200, b"kept")]
            assert len(calls) == 1
    run(scenario)


def test_a_loop_s_task_factory_makes_the_tasks():
    async def scenario():
        app = make_app()
        made = []

        def factory(loop, coroutine, **options):
            task = asyncio.Task(coroutine, loop=loop, **options)
            made.append(task)
            return task

        async with serving(app, 2) as (engine, peers):
            loop = asyncio.get_running_loop()
            loop.set_task_factory(factory)
            try:
                for i, peer in enumerate(peers):
                    peer.send(f"/now/{i}")
                assert await bodies(peers) == [(200, b"0"), (200, b"1")]
            finally:
                loop.set_task_factory(None)
            assert ran(engine, [2]) and len(made) >= 2
            assert not engine._application_tasks
    run(scenario)
