"""The flat native path must match the generic handle_request path exactly."""
import asyncio
import gc
import logging
import weakref

from abc import ABC
from functools import cached_property
from inspect import get_annotations
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from oldman_server import Blueprint, OldmanServer
from oldman_server.exceptions import NotFound, OldmanServerException
from oldman_server.request import Request
from oldman_server.response import empty, html, json, raw, redirect, text
import uvloop

from oldman_server.native.engine import ApplicationRequest
from oldman_server.native.host import NativeApplication, _changes_request


def native(method, target, body=b"", headers=()):
    headers = ((b"Host", b"127.0.0.1"), (b"Content-Length", str(len(body)).encode())) + headers
    return ApplicationRequest(method, target, headers, body, http_version="1.1",
                              client=("127.0.0.1", 40000), server=("127.0.0.1", 8000))


# The http.* events the native host dispatches (on either path).
SIGNALS = ("http.lifecycle.request", "http.lifecycle.handle", "http.routing.before",
           "http.routing.after", "http.handler.before", "http.handler.after",
           "http.lifecycle.response", "http.lifecycle.exception")


def build(name, log, kept, signals=False):
    app = OldmanServer(name, configure_logging=False)
    bp = Blueprint("bp", url_prefix="/bp")

    def record(event, attach_to=None):
        async def observe(**context):
            response = context.get("response")
            log.append(("signal", event, attach_to, context["request"].path, context["request"].body, sorted(context),
                        getattr(response, "status", response), context.get("kwargs"),
                        getattr(context.get("route"), "path", None),
                        getattr(context.get("handler"), "__qualname__", None)))
        return observe

    if signals:
        for event in SIGNALS:
            app.signal(event)(record(event))
        for event in ("http.middleware.before", "http.middleware.after"):
            for attach_to in ("request", "response"):
                app.signal(event, condition={"attach_to": attach_to})(record(event, attach_to))

    @app.on_request
    async def enter(request):
        log.append(("enter", request.path))
        if request.path == "/short":
            return text("short", status=202)
        if request.path == "/falsy":
            return 0
        if request.path == "/mw-raise":
            raise OldmanServerException("request middleware failed", status_code=418)

    @app.on_response
    async def leave(request, response):
        log.append(("leave", request.path, response.status))
        if not request.path.startswith("/kept"):
            response.headers["x-seen"] = "1"
        if request.path == "/replace":
            return text("replaced", status=201)
        if request.path == "/resp-raise":
            raise RuntimeError("response middleware failed")

    @bp.on_request
    def bp_enter(request):
        log.append(("bp", request.path))

    # Called only when they find what they need.
    @app.on_request(needs_cookie="session_id")
    async def load(request):
        log.append(("load", request.path))
        request.ctx.session = request.cookies["session_id"]

    @app.on_response(needs_ctx="session", priority=1)
    def save(request, response):
        log.append(("save", request.path, request.ctx.session))
        response.headers["x-saved"] = "1"

    @bp.get("/item/<value:int>")
    async def item(request, value):
        return json({"value": value, "args": request.args})
    app.blueprint(bp)

    @app.get("/json")
    async def json_route(request):
        return json({"message": "Hello, World!"})

    @app.get("/kept")
    async def kept_route(request):
        # Headers never touched before the send; read them only afterwards.
        response = json({"kept": True})
        kept.append(response)
        return response

    @app.get("/kept-empty")
    async def kept_empty(request):
        response = empty()
        kept.append(response)
        return response

    @app.get("/text")
    def text_route(request):
        response = text("plain", headers={"X-A": "a\r\nb"})
        response.add_cookie("k", "v")
        return response

    @app.post("/body")
    async def body_route(request):
        return raw(request.headers["host"].encode() + b":" + request.body,
                   content_type="application/octet-stream")

    @app.get("/ignored")
    async def ignored(request):
        return raw(b"[" + request.body + b"]")

    def plain(path):
        async def handler(request):
            return text(path)
        return handler

    for path in ("/short", "/falsy", "/mw-raise", "/replace", "/resp-raise"):
        app.get(path, name=path.strip("/").replace("-", "_"))(plain(path))

    @app.get("/raise")
    async def raises(request):
        raise ValueError("boom")

    @app.get("/notfound")
    async def notfound(request):
        raise NotFound("nothing")

    @app.get("/respond")
    async def respond(request):
        response = await request.respond(text("early"))
        assert response is not None
        return None

    @app.get("/both")
    async def both(request):
        await request.respond(text("first"))
        return text("ignored")

    @app.get("/none")
    async def none(request):
        return None

    @app.get("/dict")
    async def wrong_type(request):
        return {"not": "a response"}

    @app.get("/nocontent")
    async def nocontent(request):
        return empty()

    @app.get("/html")
    async def html_route(request):
        return html("<b>x</b>")

    @app.get("/redirect")
    async def redirect_route(request):
        return redirect("/json")

    @app.get("/duplicate")
    async def duplicate(request):
        response = text("dup")
        response.headers.add("x-dup", "1")
        response.headers.add("x-dup", "2")
        return response

    @app.get("/length")
    async def length(request):
        return raw(b"abc", headers={"content-length": "4"})

    @app.exception(KeyError)
    async def key_error(request, exception):
        return text("key handled", status=409)

    @app.get("/keyerror")
    async def key_route(request):
        raise KeyError("x")

    return app


REQUESTS = [
    ("GET", b"/json", b""), ("GET", b"/kept", b""), ("GET", b"/kept-empty", b""), ("GET", b"/text", b""), ("POST", b"/body", b"payload"),
    ("GET", b"/ignored", b"unread"), ("GET", b"/bp/item/7?q=1&q=2", b""),
    ("GET", b"/bp/item/nope", b""), ("GET", b"/short", b""), ("GET", b"/falsy", b""),
    ("GET", b"/mw-raise", b""), ("GET", b"/replace", b""), ("GET", b"/resp-raise", b""),
    ("GET", b"/raise", b""), ("GET", b"/notfound", b""), ("GET", b"/respond", b""),
    ("GET", b"/both", b""), ("GET", b"/none", b""), ("GET", b"/dict", b""),
    ("GET", b"/nocontent", b""), ("GET", b"/html", b""), ("GET", b"/redirect", b""),
    ("GET", b"/duplicate", b""), ("GET", b"/length", b""), ("GET", b"/keyerror", b""),
    ("GET", b"/missing", b""), ("POST", b"/json", b""), ("HEAD", b"/json", b""),
]


COOKIE = ((b"Cookie", b"a=1; session_id=2"),)


def run_all(flat, signals=False):
    log, kept = [], []

    async def scenario():
        app = build(f"flat_equivalence_{flat}_{signals}", log, kept, signals)
        app.state.native_loop = asyncio.get_running_loop()
        await app._startup()
        adapter = NativeApplication(app, 65536)
        assert adapter._flat  # The fixture uses only features the flat path covers.
        adapter._flat = flat
        results = []
        for headers in ((), COOKIE):
            for method, target, body in REQUESTS:
                try:
                    results.append(await adapter(native(method, target, body, headers)))
                except Exception as error:  # Compare escaping failures too.
                    results.append(("raised", type(error).__name__, str(error)))
        return results

    results = uvloop.run(scenario())
    return results, log, [list(response.headers.items()) for response in kept]


@pytest.mark.parametrize("signals", [False, True])
def test_flat_path_matches_generic_handle_request(signals):
    flat, flat_log, flat_kept = run_all(True, signals)
    generic, generic_log, generic_kept = run_all(False, signals)
    assert flat_kept == generic_kept
    assert flat_kept == [[("content-type", "application/json")], [],
                         [("x-saved", "1"), ("content-type", "application/json")], [("x-saved", "1")]]
    for request, left, right in zip(REQUESTS * 2, flat, generic, strict=True):
        assert left == right, request
    assert flat_log == generic_log
    # Spot-check that the fixture exercises what it claims.
    statuses = {request[:2]: result[0] for request, result in zip(REQUESTS, flat)}
    assert statuses["GET", b"/json"] == 200 and statuses["POST", b"/json"] == 405
    assert statuses["GET", b"/short"] == 202 and statuses["GET", b"/replace"] == 201
    assert statuses["GET", b"/keyerror"] == 409 and statuses["GET", b"/missing"] == 404
    assert statuses["GET", b"/raise"] == 500 and statuses["GET", b"/bp/item/7?q=1&q=2"] == 200
    events = {entry[1:3] for entry in flat_log if entry[0] == "signal"}
    assert events == ({(event, None) for event in SIGNALS} | {
        (event, attach_to) for event in ("http.middleware.before", "http.middleware.after")
        for attach_to in ("request", "response")} if signals else set())


@pytest.mark.parametrize("change, reason", [
    ("signal", "the signal http.lifecycle.* is a parameterized http event"),
    ("request_class", "Custom'> replaces respond"),
    ("handle_request", "Overridden replaces handle_request"),
    ("touchup", "TOUCHUP is off"),
])
def test_flat_path_is_not_used_outside_its_contract(change, reason, caplog):
    async def scenario():
        from oldman_server.request import Request
        if change == "request_class":
            class Custom(Request):
                async def respond(self, *args, **kwargs):
                    return await super().respond(*args, **kwargs)
            app = OldmanServer(f"flat_off_{change}", configure_logging=False, request_class=Custom)
        elif change == "handle_request":
            class Overridden(OldmanServer):
                async def handle_request(self, request):
                    return await super().handle_request(request)
            app = Overridden(f"flat_off_{change}", configure_logging=False)
        elif change == "touchup":
            app = OldmanServer(f"flat_off_{change}", configure_logging=False)
            app.config.TOUCHUP = False  # as debug mode sets it
        else:
            app = OldmanServer(f"flat_off_{change}", configure_logging=False)

            # One named by a parameter: TouchUp cannot tell which dispatches it receives.
            @app.signal("http.lifecycle.<stage>")
            async def observe(stage, **context):
                pass

        @app.get("/")
        async def handler(request):
            return text("ok")
        app.state.native_loop = asyncio.get_running_loop()
        await app._startup()
        with caplog.at_level(logging.INFO, logger="oldman_server.server"):
            adapter = NativeApplication(app, 65536)
        assert not adapter._flat
        # Said once, at startup, with the reason.
        notes = [record.getMessage() for record in caplog.records
                 if "without its fast path" in record.getMessage()]
        assert len(notes) == 1 and reason in notes[0], notes
        assert (await adapter(native("GET", b"/")))[:2] == (200, b"ok")
    uvloop.run(scenario())


class Context:
    user = None


class Mixin:
    kind = "mixin"

    def describe(self):
        return self.kind, self.path


class Added(Request):
    """With what a class of an application adds."""
    account: Any = None

    @cached_property
    def lang(self):
        return self.headers.get("accept-language", "en")


class WithContext(Request[OldmanServer, Context]):
    __slots__ = ()

    def make_context(self):
        return Context()


class WithSlot(Request):
    __slots__ = ("account",)


class Numbered(Request):
    numbers = count(1)

    def generate_id(self):
        return next(self.numbers)


ADDING = {"plain": Request, "empty": type("Empty", (Request,), {}), "attributes": Added, "context": WithContext,
          "slot": WithSlot, "id": Numbered, "mixin first": type("First", (Mixin, Added), {}),
          "mixin last": type("Last", (Request, Mixin), {}),
          "two put together": type("Request", (WithContext, Added), {})}


@pytest.mark.parametrize("case", ADDING)
def test_a_request_class_that_only_adds_keeps_the_flat_path(case, caplog):
    cls = ADDING[case]
    get_annotations(cls)  # which leaves names in the class

    async def scenario():
        app = OldmanServer("flat_adding_" + case.replace(" ", "_"), configure_logging=False, request_class=cls)
        made = []

        @app.on_request
        def first(request):
            request.ctx.seen = request.path

        @app.get("/<number:int>")
        async def handler(request, number):
            await asyncio.sleep(0)
            assert type(request) is cls and Request.get_current() is cls.get_current() is request
            assert request.ctx.seen == request.path
            if hasattr(request, "__dict__"):
                assert "seen" not in vars(request)
                request.cycle = [request]
            if issubclass(cls, WithContext):
                assert type(request.ctx) is Context and request.ctx.user is None
            else:
                assert type(request.ctx) is SimpleNamespace
            if issubclass(cls, Added):
                assert (request.account, request.lang) == (None, "zh")
            if issubclass(cls, Mixin):
                assert request.describe() == ("mixin", request.path)
            if cls is WithSlot:
                assert not hasattr(request, "account")
                request.account = request.id
            if cls is Numbered:
                assert request.id == request.id == number
            made.append(weakref.ref(request))
            return json({"number": number}, headers={"x-a": "1"})

        app.state.native_loop = asyncio.get_running_loop()
        await app._startup()
        with caplog.at_level(logging.INFO, logger="oldman_server.server"):
            adapter = NativeApplication(app, 65536)
        assert adapter._flat and not [each for each in caplog.records if "fast path" in each.getMessage()]
        for number in range(1, 20):
            answer = await adapter(native("GET", b"/%d" % number, headers=((b"Accept-Language", b"zh"),)))
            assert answer[:2] == (200, b'{"number":%d}' % number)
        assert (await adapter(native("GET", b"/none")))[0] == 404
        assert (await adapter(native("GET", b"no url")))[0] == 400  # made in Python
        gc.collect()
        assert len(made) == 19 and not any(reference() for reference in made)
    uvloop.run(scenario())


class Installs:
    def __set_name__(self, owner, name):
        owner.respond = None


class Falsy:
    def __bool__(self):
        return False


@pytest.mark.parametrize("cls, change", [
    (type("C", (Request,), {"__init__": lambda self, *args, **kwargs: None}), "replaces __init__"),
    (type("C", (Request,), {"__getattr__": lambda self, name: None}), "replaces __getattr__"),
    (type("C", (Request,), {"json": None}), "replaces json"),
    (type("C", (Request,), {"__slots__": ("_headers",)}), "replaces _headers"),
    (type("C", (Request,), {"installs": Installs()}), "replaces respond"),
    (type("C", (Mixin, type("B", (Request,), {"ip": "::"})), {}), "replaces ip"),
    (type("C", (Request, Falsy), {}), "replaces __bool__"),
    (type("C", (Request, ABC), {}), "has a metaclass"),
    (Request[OldmanServer, Context], "is not a subclass of Request"),
    (SimpleNamespace, "is not a subclass of Request"),
], ids=lambda value: value if isinstance(value, str) else "")
def test_a_request_class_that_changes_a_step_has_none(cls, change):
    assert _changes_request(cls) == change
    app = OldmanServer("flat_changing", configure_logging=False, request_class=cls)
    app.config.TOUCHUP = True
    try:
        uvloop.run(finalized(app))
        assert NativeApplication._flat_unsupported(app) == f"its request class {cls!r} {change}"
    finally:
        OldmanServer.unregister_app(app)


async def finalized(app):
    app.add_route(lambda request: text("ok"), "/", name="index")
    await app._startup()


def test_flat_path_is_used_without_a_note(caplog):
    async def scenario():
        app = OldmanServer("flat_on", configure_logging=False)

        @app.get("/")
        async def handler(request):
            return text("ok")
        app.state.native_loop = asyncio.get_running_loop()
        await app._startup()
        with caplog.at_level(logging.INFO, logger="oldman_server.server"):
            adapter = NativeApplication(app, 65536)
        assert adapter._flat
        assert not [record for record in caplog.records if "fast path" in record.getMessage()]
    uvloop.run(scenario())


BODY_CASES = ("received", "streamed", "ignored", "streamed since", "ignored since", "another handler since",
              "set already", "at the limit", "too large", "a route of the application's type")


@pytest.mark.parametrize("case", BODY_CASES)
def test_what_becomes_of_a_body(case):
    """What the handler finds received, whether there is more to read, and what.
    "since": the route or its handler said so once the adapter was made."""
    async def takes(request):
        received, more = request.body.decode(), request.stream.request_body
        return json([received, more, [part.decode() async for part in request.stream]])

    async def streams(request):
        return await takes(request)
    streams.is_stream = True

    async def scenario(flat):
        app = OldmanServer(f"body_{case}_{flat}".replace(" ", "_").replace("'", ""), configure_logging=False)
        if case == "set already":
            @app.signal("http.routing.before")
            async def before(request):
                request.body = b"set"

        async def handler(request, **_):
            return await takes(request)
        path = "/body"
        if case == "a route of the application's type":
            app.router.register_pattern("own", str.upper, r"[a-z]+")
            path = "/<name:own>"
        app.config.REQUEST_MAX_SIZE = {"at the limit": 7, "too large": 6}.get(case, 100)
        app.post(path, name="body", ignore_body=case == "ignored")(streams if case == "streamed" else handler)
        app.state.native_loop = asyncio.get_running_loop()
        await app._startup()
        adapter = NativeApplication(app, 65536)
        assert adapter._flat
        adapter._flat = flat
        route, = app.router.routes
        if case == "streamed since":
            handler.is_stream = True
        elif case == "ignored since":
            route.extra.ignore_body = True
        elif case == "another handler since":
            route.handler = streams
        return [await adapter(native("POST", b"/body", b"payload")) for _ in range(2)]

    flat, generic = uvloop.run(scenario(True)), uvloop.run(scenario(False))
    assert flat == generic
    received = b'["payload",false,[]]'
    for status, body, _ in flat:
        assert (status, body) == {
            "streamed": (200, b'["",true,["payload"]]'), "streamed since": (200, b'["",true,["payload"]]'),
            "ignored": (200, b'["",true,["payload"]]'), "ignored since": (200, b'["",true,["payload"]]'),
            "another handler since": (200, b'["",true,["payload"]]'), "set already": (200, b'["set",true,["payload"]]'),
            "too large": (413, body)}.get(case, (200, received))


@pytest.mark.parametrize("where", ["there", "here"])
def test_the_response_middleware_is_that_of_the_request_s_application(where):
    async def scenario(flat):
        served, other = (OldmanServer(f"{name}_{where}_{flat}", configure_logging=False)
                         for name in ("served", "other"))

        @served.get("/")
        async def handler(request):
            request.app = other
            return text("x")
        served.state.native_loop = asyncio.get_running_loop()
        await served._startup()
        adapter = NativeApplication(served, 65536)
        assert adapter._flat
        adapter._flat = flat

        async def mark(request, response):
            response.headers["x-marked"] = "1"
        (other if where == "there" else served).response_middleware.append(mark)  # (its routes have theirs already)
        return await adapter(native("GET", b"/"))

    flat, generic = uvloop.run(scenario(True)), uvloop.run(scenario(False))
    assert flat == generic
    assert (b"x-marked" in dict(flat[2])) == (where == "there")
