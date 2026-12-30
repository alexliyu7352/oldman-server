"""The flat path's native calls must leave the same state as the Python they replace."""
import asyncio
from collections import OrderedDict, deque
import ctypes
import importlib.util
import itertools
import random
import subprocess
import sys
from types import SimpleNamespace

from httptools import parse_url
from httptools.parser.errors import HttpParserInvalidURLError
import pytest
from oldman_server import Blueprint, OldmanServer
from oldman_server.compat import Header
from oldman_server.cookies import request as cookies
from oldman_server.exceptions import BadURL, URITooLong
from oldman_server.http.constants import Stage
from oldman_server.middleware import Middleware, MiddlewareLocation
from oldman_server.response import HTTPResponse, empty, html, json, raw, redirect, text, types as response_types
import uvloop

from oldman_server.native import _native, host
from oldman_server.native.engine import ApplicationRequest, Engine
from oldman_server.native.host import NativeApplication, _BufferedExchange, _sent_content_type
from oldman_server.request import Request
from oldman_server.request.types import _plain_target, _read_target
from oldman_server.routing.route import Route

_UNSET = object()
REQUEST, RESPONSE = MiddlewareLocation


def native(method, target, body=b"", http_version="1.1", headers=None):
    if headers is None:
        headers = ((b"Host", b"127.0.0.1"), (b"Content-Length", str(len(body)).encode()))
    return ApplicationRequest(method, target, headers, body, http_version=http_version,
                              client=("127.0.0.1", 40000), server=("127.0.0.1", 8000))


def slots(value):
    """Every slot of value, _UNSET where it was never assigned."""
    out = {}
    for cls in type(value).__mro__:
        for name in getattr(cls, "__slots__", ()):
            if name != "__weakref__":
                try:
                    out[name] = cls.__dict__[name].__get__(value, type(value))
                except AttributeError:
                    out[name] = _UNSET
    return out


def python_prepare(request, app, max_body, request_max_size):
    target, version, method, body, more_body = request.sanic_request()
    made = Request._from_native_fields(target, version, method, app, request)
    exchange = _BufferedExchange(body, max_body, request, more_body, request_max_size)
    made.stream = exchange
    return made, exchange


@pytest.mark.parametrize("method, target, body", [
    ("GET", b"/", b""),
    ("GET", b"/user/0?x=1&y=%20", b""),
    ("POST", b"/user", b""),
    ("POST", b"/echo", b"a body"),
    ("DELETE", b"/a/b/c?", b""),
    ("GET", b"http://h:1/a?b#c", b""),
])
def test_sanic_prepare_assigns_what_the_python_path_assigns(method, target, body):
    app, max_body, request_max_size = object(), 1 << 20, float("inf")
    first = native(method, target, body)
    second = native(method, target, body)
    made, exchange, token = second.sanic_prepare(app, max_body, request_max_size, Request)
    expected, expected_exchange = python_prepare(first, app, max_body, request_max_size)
    assert type(made) is Request and type(exchange) is _BufferedExchange
    assert Request._current.get() is made  # set as the Python path sets it
    Request._current.reset(token)
    assert Request._current.get(None) is None
    got, want = slots(made), slots(expected)
    assert got.keys() == want.keys()
    for name in want:
        if name == "stream":
            assert got[name] is exchange
        elif name == "_native_request":
            assert want[name] is first and got[name] is second
        elif name == "app":
            assert got[name] is want[name]
        elif name == "_target" and type(want[name]) is not bytes:
            assert type(got[name]) is type(want[name])
            assert (got[name].path, got[name].query) == (want[name].path, want[name].query)
        elif name == "_match_info":
            assert got[name] == want[name] == {} and got[name] is not want[name]
        else:
            assert got[name] == want[name], name
            assert type(got[name]) is type(want[name]), name
    got, want = slots(exchange), slots(expected_exchange)
    assert got.keys() == want.keys()
    for name in want:
        if name == "native":
            assert want[name] is first and got[name] is second
        else:
            assert got[name] == want[name] and type(got[name]) is type(want[name]), name
    # The made request behaves as one: its lazy fields read the native request.
    assert (made.path, made.query_string, made.headers["host"]) == (
        expected.path, expected.query_string, expected.headers["host"])


def test_targets_are_read_as_parse_url_reads_them():
    starts = b"/", b"/a", b"//", b"/a?", b"/a?b", b"/?", b"/a:80/", b"//h:80", b"/@", b"/a?b?", b"*", b"a:80", b"http://h/a?b"
    ends = b"", b"z", b"?", b"/", b"@h", b":1"
    targets = [start + bytes([byte]) + end for start in starts for byte in range(256) for end in ends]
    plain = 0
    for target in targets:
        try:
            url = parse_url(target)
        except HttpParserInvalidURLError:
            url = None
        made = native("GET", target).sanic_prepare(None, 1, 1, Request)
        if made is None:
            assert url is None, target
            with pytest.raises(BadURL):
                _read_target(target)
            continue
        assert url is not None, target
        Request._current.reset(made[2])
        kept = _read_target(target)
        assert type(kept) is type(made[0]._target), target
        if type(kept) is bytes:
            plain += 1
            assert kept == made[0]._target == target
            assert not (url.schema or url.host or url.port or url.fragment or url.userinfo), target
        if url.path and (url.path + (url.query or b"")).isascii():
            assert (made[0].path, made[0].query_string) == (
                url.path.decode(), (url.query or b"").decode()), target
    assert plain > 4000


def test_any_byte_anywhere_in_a_target_is_seen():
    for size in range(1, 26):
        for at in range(1, size):
            for byte in range(256):
                target = b"/" + bytes([97 + size % 7]) * (size - 1)
                target = target[:at] + bytes([byte]) + target[at + 1:]
                made = native("GET", target).sanic_prepare(None, 1, 1, Request)
                if made is not None:
                    Request._current.reset(made[2])
                assert (made is not None and type(made[0]._target) is bytes) is (_plain_target(target) is not None), target


def test_sanic_prepare_leaves_a_refused_request_to_the_python_path():
    app = object()
    long_target = b"/" + b"a" * 65535
    request = native("GET", long_target)
    assert request.sanic_prepare(app, 1, 1, Request) is None
    with pytest.raises(URITooLong):
        python_prepare(request, app, 1, 1)
    request = native("GET", b"no url")
    assert request.sanic_prepare(app, 1, 1, Request) is None
    with pytest.raises(BadURL):
        python_prepare(request, app, 1, 1)
    # Metadata the adapter requires: the same error either way.
    request = native("GET", b"/", http_version="")
    with pytest.raises(ValueError, match="metadata"):
        request.sanic_prepare(app, 1, 1, Request)
    with pytest.raises(ValueError, match="metadata"):
        request.sanic_request()


def test_sanic_prepare_makes_the_type_of_request_it_is_given():
    class Own(Request):
        lang = "en"

    request = native("GET", b"/a?b=1")
    made, _, token = request.sanic_prepare(None, 1, 1, Own)
    Request._current.reset(token)
    assert type(made) is Own and vars(made) == {} and (made.path, made.lang) == ("/a", "en")
    # Of any other type, its slots would be written where that has none.
    for other in (object, type("Alone", (), {"__slots__": Request.__slots__}), int, None, made):
        with pytest.raises(TypeError, match="type of Request"):
            request.sanic_prepare(None, 1, 1, other)
    with pytest.raises(TypeError, match="type of Request"):
        request.sanic_prepare(None, 1, 1)


FINISHED_FOR = OldmanServer("finished_for", configure_logging=False)  # without middleware
ASKED = OldmanServer("asked", configure_logging=False)


def made(response, max_body=1 << 20, method="GET"):
    """A prepared request and exchange (Python path), ready for sanic_finish."""
    request = native(method, b"/finish")
    made_request, exchange = python_prepare(request, FINISHED_FOR, max_body, float("inf"))
    return request, made_request, exchange, response


def python_finish(made_request, exchange, response):
    # _call_flat's Request.respond and its inlined send(end_stream=True).
    exchange.response = response
    response.stream = exchange
    made_request.responded = True
    response._headers, headers = _sent_content_type(response.content_type)
    exchange.result = response.status, response.body, headers
    exchange.stage = Stage.IDLE


def state(*values):
    return [{name: (id(value) if name in ("stream", "response", "native", "_native_request") else value)
             for name, value in slots(value).items()} for value in values]


@pytest.mark.parametrize("make", [
    lambda: text("plain"), lambda: json({"a": 1}), lambda: html("<b>x</b>"),
    lambda: raw(b"raw", content_type="application/octet-stream"), lambda: text("created", status=201),
])
def test_sanic_finish_leaves_what_respond_and_send_leave(make):
    left, right = made(make()), made(make())
    assert left[0].sanic_finish(*left[1:]) == 1
    python_finish(*right[1:])
    for got, want in zip(state(*left[1:]), state(*right[1:])):
        assert got.keys() == want.keys()
        for name in want:
            if name not in ("stream", "response", "native", "_native_request", "app"):
                assert got[name] == want[name], name
    request, exchange, response = left[1:]
    assert exchange.response is response and response.stream is exchange
    assert request.responded and exchange.stage is Stage.IDLE
    assert exchange.result == right[2].result
    assert response._headers is right[3]._headers  # the one that is cached


def with_cookie():
    response = text("x")
    response.add_cookie("k", "v")
    response.headers["x-a"] = "1"
    return response


def headers_read():
    response = json({}, headers={"X-A": "1"})
    response.headers["x-a"] = "2"
    return response


@pytest.mark.parametrize("make", [
    lambda: json({"a": 1}, 401, {"WWW-Authenticate": 'Basic realm="api"'}),
    lambda: text("x", headers={"X-A": "1", "CONTENT-type": "text/x-own", "x-b": "é\r\n"}),
    lambda: html("x", headers={"content-length": "5", "X-A": ""}),
    lambda: raw(b"x", headers={"X-A": "1"}, content_type=None),
    lambda: HTTPResponse("x", headers=Header([("x-a", "1"), ("X-A", "2")])),
    lambda: HTTPResponse("x", headers=[("x-a", "1"), ("X-A", "2")]),
    lambda: redirect("/x"), with_cookie, headers_read,
])
def test_sanic_finish_sends_the_headers_that_processed_headers_gives(make):
    request, made_request, exchange, response = made(make())
    other = make()
    expected = tuple(pair for pair in other.processed_headers if pair[0].lower() != b"content-length")
    assert request.sanic_finish(made_request, exchange, response) == 1
    assert exchange.result == (response.status, response.body, expected)
    assert exchange.response is response and response.stream is exchange
    assert made_request.responded and exchange.stage is Stage.IDLE
    assert [(k, str(v)) for k, v in response.headers.items()] == [(k, str(v)) for k, v in other.headers.items()]


@pytest.mark.parametrize("method, headers, result", [
    ("HEAD", {"content-length": "5"}, (200, b"x", ((b"content-type", b"text/plain; charset=utf-8"),), 0, 5)),
    ("GET", {"x-a": "1", "é": "1"}, UnicodeEncodeError),
    ("GET", {f"x-{i}": "1" for i in range(128)}, ValueError),  # and the content type
    ("GET", {"x-a": "x" * 8192}, ValueError),
])
def test_what_sanic_finish_leaves_to_the_python_path(method, headers, result):
    request, made_request, exchange, response = made(text("x", headers=headers), method=method)
    assert request.sanic_finish(made_request, exchange, response) == 0
    assert exchange.response is exchange.result is response.stream is None and not made_request.responded
    exchange.respond(response)
    if type(result) is tuple:
        exchange.complete()
        assert exchange.result == result
    else:
        with pytest.raises(result):
            exchange.complete()


def test_a_tuple_assigned_as_the_headers_holds_pairs():
    request, made_request, exchange, response = made(assigned((("x-a", "1"), ("X-A", "2"))))
    assert request.sanic_finish(made_request, exchange, response) == 1
    assert exchange.result[2] == ((b"x-a", b"1"), (b"X-A", b"2"), (b"content-type", b"text/plain; charset=utf-8"))
    for headers in (("a",), (1, 2)):  # as for a response that is given them
        with pytest.raises((TypeError, ValueError)):
            assigned(headers)


def test_another_encoder_of_the_headers_is_used(monkeypatch):
    monkeypatch.setattr(_BufferedExchange, "_encode_headers", lambda self, response: ([(b"x", b"y")], []))
    request, made_request, exchange, response = made(text("x", headers={"x-a": "1"}))
    assert request.sanic_finish(made_request, exchange, response) == 0
    exchange.respond(response)
    exchange.complete()
    assert exchange.result == (200, b"x", ((b"x", b"y"),))


def test_the_headers_of_any_response_are_encoded_as_processed_headers():
    """encode_headers against the encoder in Python, which subclasses have."""
    choose = random.Random(1)
    names = ["X-A", "x-a", "Content-Type", "content-type", "CONTENT-LENGTH", "Connection", "", "X A", "x:a", "é",
             "x\r\ny", "a" * 50]
    values = ["1", "0", "text/html", "é", "\udcff", "a\r\nb", "", "\x01", "x" * 4000]
    exchange = object.__new__(_BufferedExchange)

    def encoded(cls, *args, later):
        try:
            response = cls(*args)
            if later:
                response.headers["x-later"] = "2"
                response.cookies.add_cookie("a", "b")
            headers, lengths = exchange._encode_headers(response)
            return tuple(headers), list(lengths), [(k, str(v)) for k, v in response.headers.items()]
        except Exception as error:
            return type(error), str(error)

    for _ in range(3000):
        count = choose.choice([126, 129]) if choose.random() < 0.02 else choose.randrange(5)
        pairs = [(choose.choice(names) if count < 5 else f"x-{i}",
                  choose.choice(values) if choose.random() < 0.97 else choose.choice([None, 5, b"x"]))
                 for i in range(count)]
        given = dict(pairs) if choose.random() < 0.6 else pairs
        args = "b", choose.choice([200, 404, 204, 304]), given, choose.choice([None, "text/plain", "é"])
        later = choose.random() < 0.2
        assert encoded(HTTPResponse, *args, later=later) == encoded(TextResponse, *args, later=later), args


class TextResponse(HTTPResponse):
    pass


@pytest.mark.parametrize("case", [
    "responded", "no content", "not modified", "informational",
    "too large", "str body", "no content type", "subclass", "streaming", "other response",
    "a dict as the headers",
    "stage", "result", "failure", "not a response", "other stream",
    "application middleware", "route middleware", "route without middleware", "another application",
])
def test_sanic_finish_changes_nothing_it_does_not_finish(case):
    response = {"no content": empty,
                "a dict as the headers": lambda: assigned({"x-a": "1"}),
                "not modified": lambda: text("", status=304),
                "informational": lambda: text("", status=199),
                "no content type": lambda: raw(b"x", content_type=None),
                "subclass": lambda: TextResponse(b"x")}.get(case, lambda: text("body"))()
    if case == "not a response":
        response = {"not": "a response"}
    request, made_request, exchange, _ = made(response, max_body=2 if case == "too large" else 1 << 20)
    if case == "responded":
        made_request.responded = True
    elif case == "str body":
        response.body = "text"
    elif case == "streaming":
        exchange.streaming = "open"
    elif case == "other response":
        exchange.response = text("earlier")
    elif case == "stage":
        exchange.stage = Stage.RESPONSE
    elif case == "result":
        exchange.result = (200, b"", ())
    elif case == "failure":
        exchange.failure = RuntimeError()
    elif case == "other stream":
        made_request.stream = None
    elif case == "application middleware":
        made_request.app = OldmanServer("finished_with_middleware", configure_logging=False)
        made_request.app.on_response(lambda request, response: None)
    elif case in ("route middleware", "route without middleware"):  # without: nobody has set its attribute
        made_request.route = Route(FINISHED_FOR.router, "/finish", "finish", lambda request: None, ["GET"])
        if case == "route middleware":
            made_request.route.extra.response_middleware = [lambda request, response: None]
    elif case == "another application":
        made_request.app = object()
    before = state(made_request, exchange, response) if case != "not a response" else state(made_request, exchange)
    assert request.sanic_finish(made_request, exchange, response) == 0
    after = state(made_request, exchange, response) if case != "not a response" else state(made_request, exchange)
    assert after == before


class Context(SimpleNamespace):
    def __getattr__(self, name):
        raise RuntimeError("nobody may ask for this")


class Subclass(Middleware):
    __slots__ = ()


class Refuses:
    def __bool__(self):
        raise RuntimeError("neither empty nor not")


@pytest.mark.parametrize("ctx", [
    None, SimpleNamespace(), SimpleNamespace(a=None), SimpleNamespace(b=1), SimpleNamespace(a=1, b=1),
    Context(), Context(a=1), {"a": 1}, object()], ids=repr)
@pytest.mark.parametrize("needs", [
    (), ("a",), ("b", "a"), ("a", "a"), (None,), ("a", None), ("a", "function"), ("a", "subclass")], ids=str)
@pytest.mark.parametrize("where", ["application", "route", "both"])
def test_sanic_finish_asks_which_response_middleware_is_called(ctx, needs, where):
    """As the Python path asks each in turn, with Middleware.finds_ctx."""
    def leave(request, response): ...
    middleware = [leave if name == "function" else Subclass(leave, RESPONSE, needs_ctx="a") if name == "subclass"
                  else Middleware(leave, RESPONSE, needs_ctx=name) for name in needs]
    request, made_request, exchange, response = made(text("body"))
    made_request.app = ASKED
    made_request._ctx = ctx
    ASKED.response_middleware = deque(middleware if where != "route" else ())
    if where != "application":
        made_request.route = Route(FINISHED_FOR.router, "/finish", "finish", lambda request: None, ["GET"])
        made_request.route.extra.response_middleware = deque(middleware)
    if where == "both" and middleware:  # that of the route alone counts, if there is any
        ASKED.response_middleware = deque([leave])

    def called(item):
        return type(item) is not Middleware or item.needs_ctx is None or item.finds_ctx(made_request)
    before = state(made_request, exchange, response)
    finished = request.sanic_finish(made_request, exchange, response)
    assert finished == (not any(map(called, middleware)))
    assert finished or state(made_request, exchange, response) == before


def leaves(request, response): ...


@pytest.mark.parametrize("collection", [5, Refuses(), {leaves}, ()], ids=["no collection", "refuses", "set", "empty"])
def test_sanic_finish_leaves_middleware_it_cannot_read_to_the_python_path(collection):
    request, made_request, exchange, response = made(text("body"))
    made_request.app = ASKED
    ASKED.response_middleware = collection
    assert request.sanic_finish(made_request, exchange, response) == (collection == ())


@pytest.mark.parametrize("change", ["collection", "context", "name"])
def test_sanic_finish_while_python_code_changes_what_it_reads(change):
    """What it looks at can lose its last reference while the names are compared."""
    def needed():
        return "".join(["miss", "ing"])  # a new one each time

    def lose():
        if change == "collection":
            ASKED.response_middleware = None
        elif change == "context":
            made_request._ctx = None
        else:
            middleware.needs_ctx = None
        made_request.stream = [bytes([255] * size) for size in range(8, 72) for _ in range(20)]  # in its place

    class Changing:
        def __len__(self):
            return 20

        def __getitem__(self, index):
            lose()
            return Middleware(leaves, RESPONSE, needs_ctx=needed())

    class Name(str):
        def __hash__(self):
            return hash("missing")

        def __eq__(self, other):
            if finishing:
                compared.append(type(other))
                lose()
            return False
    compared = []
    for _ in range(50):
        finishing = False
        request, made_request, exchange, response = made(text("body"))
        made_request.app = ASKED
        made_request._ctx = SimpleNamespace()
        if change == "collection":
            ASKED.response_middleware = Changing()
        else:
            vars(made_request._ctx).update({Name("a"): 1, Name("b"): 1})
            middleware = Middleware(leaves, RESPONSE, needs_ctx=needed())
            ASKED.response_middleware = deque([middleware] * 5)
        finishing = True
        request.sanic_finish(made_request, exchange, response)
    assert set(compared) <= {str} and bool(compared) == (change != "collection")


def test_sanic_calls_leaves_the_request_middleware_that_is_called():
    """The Python path asks each in turn, with Middleware.finds_cookie. Here those before
    the first that is called are gone, and that one is not asked again."""
    choose = random.Random(20261227)
    names = "a", "session_id", "ession", "日", None
    parts = (b"a", b"session_id", b"ession", "日".encode(), b"=", b"=", b";", b"; ", b" ", b"__Host-", b"\xe6", b"1")

    def leave(request): ...

    def item(name):
        return choose.choice([leave, Subclass(leave, REQUEST, needs_cookie="a")]) if name is None \
            else Middleware(leave, REQUEST, needs_cookie=choose.choice([name] * 9 + [None]))
    seen = {True: 0, False: 0}
    for _ in range(20000):
        headers = [(choose.choice([b"Cookie", b"cookie", b"X-Cookie"]), b"".join(choose.choices(parts, k=choose.randrange(6))))
                   for _ in range(choose.randrange(4))]
        request = native("GET", b"/", headers=tuple(headers))
        made_request, _ = python_prepare(request, FINISHED_FOR, 1 << 20, float("inf"))
        middleware = deque(item(choose.choice(names[:4] * 5 + names)) for _ in range(choose.randrange(3)))
        held = list(middleware)
        left = request.sanic_calls(made_request, middleware)
        assert made_request._headers is host._NATIVE_UNSET  # asked without making anything
        assert list(middleware) == held
        calls = bool(left)

        def told(each):  # whether the cookie of `each` is there; None: Python has to be asked
            if type(each) is not Middleware or each.needs_cookie in (None, "日"):
                return None
            return each.finds_cookie(made_request)
        first = next((i for i, each in enumerate(held) if told(each) is not False), len(held))
        expected = held[first:]
        if expected and told(expected[0]):
            expected[0] = leave
        assert list(left) == expected, headers
        seen[calls] += 1
        # Reading the headers changes nothing; once they are changed, or are those
        # of another request, each is to be asked.
        made_request.headers.get("cookie")
        assert list(request.sanic_calls(made_request, middleware)) == expected
        if choose.random() < .5:
            made_request.headers["x"] = "1"
        else:
            other = native("GET", b"/", headers=())
            made_request.headers = python_prepare(other, FINISHED_FOR, 1 << 20, float("inf"))[0].headers
        left = request.sanic_calls(made_request, middleware)
        assert left is middleware if middleware else not left
    assert min(seen.values()) > 2000
    for collection in (5, None, Refuses(), {leave}):
        assert request.sanic_calls(made_request, collection) is collection
    # Cookies that other middleware has put there, while the headers are unread.
    made_request, _ = python_prepare(request, FINISHED_FOR, 1 << 20, float("inf"))
    needs = [Middleware(leave, REQUEST, needs_cookie="brought")]
    assert not request.sanic_calls(made_request, needs)
    made_request.parsed_cookies = {"brought": "1"}
    assert request.sanic_calls(made_request, needs) is needs
    with pytest.raises(TypeError):
        request.sanic_calls(object(), ())


def test_sanic_calls_leaves_a_middleware_whose_function_cannot_stand_for_it():
    """A Middleware as the function would be asked for its own cookie, and one that is
    missing raises in the Python path."""
    request = native("GET", b"/", headers=((b"Cookie", b"a=1"),))
    made_request, _ = python_prepare(request, FINISHED_FOR, 1 << 20, float("inf"))
    nested = Middleware(Middleware(leaves, REQUEST, needs_cookie="other"), REQUEST, needs_cookie="a")
    without = Middleware(leaves, REQUEST, needs_cookie="a")
    del without.func
    for item in (nested, without):
        assert request.sanic_calls(made_request, (item,)) == (item,)


def assigned(headers):
    response = text("x")
    response.headers = headers
    return response


def finishing_app(name, receiver=False, middleware=None):
    app = OldmanServer(name, configure_logging=False)
    if receiver:
        @app.signal("http.lifecycle.response")
        async def observe(request, response):
            response.headers["x-seen"] = "1"
    if middleware == "app":
        @app.on_response
        async def leave(request, response):
            response.headers["x-left"] = request.path
    if middleware == "another":
        @app.on_response
        def other(request, response):
            if response.body and response.status == 200:
                return text(f"[{response.body.decode()}]", headers={"X-Other": "1"})
    bp = Blueprint("bp", url_prefix="/bp")
    if middleware == "route":
        @bp.on_response
        def bp_leave(request, response):
            response.headers["x-bp"] = "1"

    @bp.get("/text")
    async def bp_text(request):
        return text("bp")
    app.blueprint(bp)

    @app.get("/text")
    async def text_route(request):
        return text("plain")

    @app.get("/json/<value:int>")
    def json_route(request, value):
        return json({"value": value})

    @app.get("/cookie")
    async def cookie(request):
        response = text("c")
        response.add_cookie("k", "v")
        return response

    @app.get("/large")
    async def large(request):
        return raw(b"x" * 4096)

    @app.get("/empty")
    async def nothing(request):
        return empty()

    @app.get("/streamed")
    async def streamed(request):
        await request.respond(text("early"))

    @app.get("/raise")
    async def raises(request):
        raise ValueError("boom")

    @app.post("/echo")
    async def echo(request):
        return raw(request.body)
    return app


FINISHING = [("GET", b"/bp/text", b""), ("GET", b"/text", b""), ("GET", b"/json/3", b""), ("GET", b"/cookie", b""),
             ("GET", b"/large", b""), ("GET", b"/empty", b""), ("GET", b"/streamed", b""),
             ("GET", b"/raise", b""), ("POST", b"/echo", b"body"), ("GET", b"/missing", b""),
             ("POST", b"/text", b""), ("HEAD", b"/text", b"")]


class InPython:
    """A native request whose answers the Python path finishes and sends."""

    def __init__(self, request):
        self.request = request

    def __getattr__(self, name):
        return getattr(self.request, name)

    def sanic_finish(self, *args):
        return 0

    sanic_send = sanic_finish


@pytest.mark.parametrize("receiver, middleware", [
    (False, None), (True, None), (False, "app"), (False, "route"), (False, "another")])
def test_the_flat_path_answers_the_same_natively_and_in_python(receiver, middleware):
    async def scenario(natively):
        app = finishing_app(f"finish_{receiver}_{middleware}_{natively}", receiver, middleware)
        app.state.native_loop = asyncio.get_running_loop()
        await app._startup()
        adapter = NativeApplication(app, 2048)
        assert adapter._flat and adapter._finish_natively is not receiver
        results = []
        for method, target, body in FINISHING * 2:  # the second round with each target cached
            try:
                request = native(method, target, body)
                results.append(await adapter._call_flat(request if natively else InPython(request)))
            except Exception as error:  # Compare escaping failures too.
                results.append(("raised", type(error).__name__, str(error)))
        return results

    natively, in_python = uvloop.run(scenario(True)), uvloop.run(scenario(False))
    for request, left, right in zip(FINISHING * 2, natively, in_python, strict=True):
        assert left == right, request
    statuses = [result[0] if result else None for result in natively[:len(FINISHING)]]
    # /large is over the adapter's 2048-byte limit: the error handler answers.
    # HEAD /text is answered by its GET route (HTTP_AUTO_HEAD).
    assert statuses == [200, 200, 200, 200, 500, 204, 200, 500, 200, 404, 405, 200]
    if middleware == "another":
        assert natively[1][1] == b"[plain]" and dict(natively[1][2])[b"X-Other"] == b"1"
    elif middleware:  # it ran, on the route it applies to
        name = b"x-bp" if middleware == "route" else b"x-left"
        assert dict(natively[0][2]).get(name) and (middleware == "route") != bool(dict(natively[1][2]).get(name))


@pytest.mark.parametrize("make", [
    lambda: text("plain"), lambda: json({"a": 1}, headers={"x-a": "1"}), with_cookie, headers_read,
    lambda: HTTPResponse("x", headers={"content-length": "5"})])
def test_sanic_send_leaves_what_complete_leaves(make):
    left, right = made(make()), made(make())
    for _, made_request, exchange, response in (left, right):
        exchange.respond(response)
        made_request.responded = True
    assert left[0].sanic_send(*left[1:]) == 1
    right[2].complete()
    assert left[2].result == right[2].result and left[2].stage is right[2].stage is Stage.IDLE
    assert left[3].stream is left[2] and left[2].response is left[3]
    assert [(k, str(v)) for k, v in left[3].headers.items()] == [(k, str(v)) for k, v in right[3].headers.items()]


@pytest.mark.parametrize("case", ["not responded", "another response", "another stream", "sent", "streaming", "failed"])
def test_sanic_send_leaves_the_rest_to_the_python_path(case):
    request, made_request, exchange, response = made(text("x"))
    exchange.respond(response)
    made_request.responded = case != "not responded"
    if case == "another response":
        exchange.response = text("y")
    elif case == "another stream":
        response.stream = None
    elif case == "sent":
        exchange.result = (200, b"", ())
    elif case == "streaming":
        exchange.streaming = "open"
    elif case == "failed":
        exchange.failure = RuntimeError()
    before = state(made_request, exchange, response)
    assert request.sanic_send(made_request, exchange, response) == 0
    assert state(made_request, exchange, response) == before


class Settling:
    """The Engine's registries and answer queue, as _application_finished uses them."""

    def __init__(self, case, request_id):
        self._application_tasks = {request_id: "task"} if case == "registered" else {7: "other"}
        self._application_inbound = {request_id: "inbound"} if case == "inbound" else {}
        self._application_timeouts = {request_id} if case == "timed out" else set()
        self._application_lost = {request_id, 7} if case == "lost" else set()
        self._application_terminal = {request_id} if case == "answered" else set()
        self._application_returns = [("earlier",)]
        self._application_flush_scheduled = case != "first"
        self._decision_stats = {"python_application_finished": 3}
        self.scheduled = []
        self._call_soon = self.scheduled.append

    def _flush_application(self):
        pass

    _application_finished = Engine._application_finished

    def state(self):
        return (self._application_tasks, self._application_inbound, self._application_timeouts,
                self._application_lost, self._application_terminal, self._application_returns,
                self._application_flush_scheduled, self._decision_stats, len(self.scheduled))


@pytest.mark.parametrize("case", ["first", "batched", "registered", "inbound", "timed out", "lost", "answered"])
def test_sanic_finish_settles_as_application_finished(case):
    request, made_request, exchange, response = made(text("settled"))
    engine = Settling(case, request.request_id)
    _native.set_application_state(
        engine, engine._application_tasks, engine._application_inbound, engine._application_timeouts,
        engine._application_lost, engine._application_terminal, engine._application_returns,
        engine._decision_stats, engine._call_soon)
    token = Request._current.set(made_request)
    try:
        assert request.sanic_finish(made_request, exchange, response, engine, token) == 2
    finally:
        _native.clear_application_state(engine)
    assert Request._current.get(None) is None  # reset with the request settled
    expected = Settling(case, request.request_id)
    python_finish(*made(text("settled"))[1:])
    expected._application_finished(request.request_id, request.shard, exchange.result)
    assert engine.state() == expected.state()
    if case == "first":
        assert engine.scheduled == [engine._flush_application]


@pytest.mark.parametrize("route, code", [
    ("none", 0), ("default", 0), (3, 3), (0x7FFFFF, 0x7FFFFF),
    ("unset", None), (True, None), ("1", None), (-1, None), (0x800000, None)])
def test_sanic_finish_settles_with_the_policy_of_the_route(monkeypatch, route, code):
    request, made_request, exchange, response = made(text("settled", headers={"x-a": "1"}))
    if route != "none":
        made_request.route = Route(FINISHED_FOR.router, "/finish", "finish", lambda request: None, ["GET"])
        made_request.route.extra.response_middleware = []
        if route != "unset":
            made_request.route.extra.cors_code = 0 if route == "default" else route
    engine = Settling("batched", request.request_id)
    _native.set_application_state(
        engine, engine._application_tasks, engine._application_inbound, engine._application_timeouts,
        engine._application_lost, engine._application_terminal, engine._application_returns,
        engine._decision_stats, engine._call_soon)
    monkeypatch.setattr(host, "_cors_codes", True)
    _native.set_cors_codes(True)
    before = state(made_request, exchange, response)
    try:
        finished = request.sanic_finish(made_request, exchange, response, engine)
        if code is None:  # for the Python path to say
            assert finished == 0 and state(made_request, exchange, response) == before
            return
        assert finished == 2
        expected = Settling("batched", request.request_id)
        expected._application_finished(request.request_id, request.shard,
                                       host._with_cors(made_request, exchange.result))
        assert engine.state() == expected.state()
    finally:
        _native.set_cors_codes(False)
        _native.clear_application_state(engine)


def test_sanic_finish_settles_only_for_the_engine_serving():
    request, made_request, exchange, response = made(text("x"))
    engine, other = Settling("batched", 1), Settling("batched", 1)
    _native.set_application_state(
        engine, engine._application_tasks, engine._application_inbound, engine._application_timeouts,
        engine._application_lost, engine._application_terminal, engine._application_returns,
        engine._decision_stats, engine._call_soon)
    _native.clear_application_state(other)  # not the one set: nothing changes
    token = Request._current.set(made_request)
    try:
        assert request.sanic_finish(made_request, exchange, response, other, token) == 1
        assert engine._application_returns == [("earlier",)]
        assert Request._current.get() is made_request  # not settled: the caller resets it
    finally:
        Request._current.reset(token)
        _native.clear_application_state(engine)
    request, made_request, exchange, response = made(text("x"))
    assert request.sanic_finish(made_request, exchange, response, engine) == 1  # cleared


def test_json_response_without_headers():
    """The fifth argument can be left out: 0.1.5 had four, and oldman-sanic
    calls it with those."""
    made, given = (_native.json_response({"a": 1}, b"{}", 201, "application/json", *more) for more in ((), (None,)))
    assert (made.status, made.body, made.content_type, made.raw_body) == (201, b"{}", "application/json", {"a": 1})
    assert state(made) == state(given) and "x-a" not in made.headers
    with pytest.raises(TypeError):
        _native.json_response({}, b"{}", 200)
    with pytest.raises(TypeError):
        _native.json_response({}, b"{}", 200, "a/b", None, None)


COOKIE_PARTS = ("a", "a", "session_id", "__Host-a", "b c", "=", "=", "=", ";", ";", "; ", " ", '"', '"', '"a"', '""', '"""',
                "\\", '\\"', "\\073", "\\4", ",", "@", "[", "{", "~", "|", "\t", "\n", "\v", "\x0c", "\r", "\x1c", "\x1d",
                "\x1e", "\x1f", "\x00", "\x7f", "é", "\x85", "\xa0", "日", "\udce6")


def python_cookies():
    """oldman_server.cookies.request once more, as it is without the native host."""
    spec = importlib.util.spec_from_file_location("python_cookies", cookies.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_cookie_is_the_one_in_python():
    """The native one leaves to it what is not ASCII and quotes with escapes, and nothing else."""
    python = python_cookies()
    assert cookies.native_parse_cookie is _native.parse_cookie and python.native_parse_cookie is None
    choose = random.Random(20261230)
    characters = [chr(c) for c in range(128)]
    strings = [form.replace("?", c) for c in characters
               for form in ("?", "a?", "?a", "a?=1", "?a=1", "a?b=1", "a=?", "a=?1", "a=1?", "a=1?2", 'a="?"', 'a="1?2"', "a=1;?;b=2")]
    strings += ["".join(choose.choices(COOKIE_PARTS, k=choose.randrange(1, 12))) for _ in range(60000)]
    strings += ["".join(choose.choices(characters, k=choose.randrange(1, 9))) for _ in range(20000)]
    strings += ["", ";" * 1000, "a=1;" * 1000, "=" * 1000, "; ".join(f"n{i}=v{i}" for i in range(500))]
    left = 0
    for raw_cookies in strings:
        expected = python.parse_cookie(raw_cookies)
        found = _native.parse_cookie(raw_cookies, dict)
        if found is None:
            assert not raw_cookies.isascii() or ("\\" in raw_cookies and raw_cookies.count('"') > 1), raw_cookies
            left += 1
        else:
            assert list(found.items()) == list(expected.items()), raw_cookies
            assert type(found) is dict and all(type(values) is list for values in found.values())
            assert all(text.isascii() for name, values in found.items() for text in (name, *values))
        found = cookies.parse_cookie_as(raw_cookies, cookies.CookieRequestParameters)
        assert type(found) is cookies.CookieRequestParameters
        assert list(found.items()) == list(expected.items()), raw_cookies
        found = cookies.parse_cookie(raw_cookies)
        assert type(found) is dict and list(found.items()) == list(expected.items()), raw_cookies
    assert 10000 < left < len(strings) / 2
    for other in (None, b"a=1", 5):
        assert _native.parse_cookie(other, dict) is None
    for wrong in ((), ("a=1",), ("a=1", dict, 1)):
        with pytest.raises(TypeError):
            _native.parse_cookie(*wrong)


def test_parsed_cookies_keep_no_references():
    def counted(found):
        return [(name, sys.getrefcount(name), sys.getrefcount(values), *map(sys.getrefcount, values))
                for name, values in found.items()]
    sent = 'name=value; name=more; quoted="yes"; =bare; a=1'
    expected = counted(python_cookies().parse_cookie(sent))
    for kind in (dict, cookies.CookieRequestParameters):
        before = sys.getrefcount(kind)
        assert counted(_native.parse_cookie(sent, kind)) == expected
        assert sys.getrefcount(kind) == before


class CookiesMade(cookies.CookieRequestParameters):
    def __init__(self, *args):
        super().__init__(*args)
        self["made"] = ["1"]


class CookiesNew(cookies.CookieRequestParameters):
    def __new__(cls, *args):
        made = super().__new__(cls)
        made["made"] = ["1"]
        return made


@pytest.mark.parametrize("kind", [CookiesMade, CookiesNew, OrderedDict, list, 5])
def test_a_class_that_makes_its_cookies_in_its_own_way_is_called(kind):
    assert _native.parse_cookie("a=2", kind) is None
    if kind != 5:
        assert cookies.parse_cookie_as("a=2", kind) == kind({"a": ["2"]})


def test_the_cookies_of_a_request_are_parsed_natively(monkeypatch):
    parsed = []

    def parse(text, kind):
        parsed.append(_native.parse_cookie(text, kind))
        return parsed[-1]
    monkeypatch.setattr(cookies, "native_parse_cookie", parse)
    request = native("GET", b"/", headers=((b"Cookie", b"a=1; __Host-a=2; b=\"x y\""),))
    made_request, _ = python_prepare(request, FINISHED_FOR, 1 << 20, float("inf"))
    assert made_request.cookies.get("a") == "2" and made_request.cookies["b"] == ["x y"]
    assert len(parsed) == 1 and parsed[0] is made_request.cookies


class Name(str):
    __slots__ = ()


class AnyCase(str):
    __slots__ = ()

    def __hash__(self):
        return hash(str(self).lower())

    def __eq__(self, other):
        return str(self).lower() == str(other).lower()


class Broken(str):
    __slots__ = ()
    __hash__ = str.__hash__

    def __eq__(self, other):
        raise ValueError(str(self))


class Values(list):
    def __getitem__(self, index):
        return "the first"


def looked_up(parameters, *args, **keywords):
    try:
        return parameters.get(*args, **keywords)
    except Exception as error:
        return type(error), error.args


def test_the_lookup_of_a_cookie_is_the_one_in_python():
    natively, python = cookies.CookieRequestParameters, python_cookies().CookieRequestParameters
    assert type(natively.__dict__["get"]) is type(str.join) and python.get.__code__.co_filename == cookies.__file__
    choose = random.Random(20261230)
    bare = ["a", "b", "ab", "", "é", "日", "日a", "😀", "\udce6", "_", "__", "__Host", "session_id"]
    names = [prefix + name for name in bare
             for prefix in ("", "__Host-", "__Secure-", "__host-", "x_Host-", "__Host-__Host-", "__Secure")]
    asked = names + [Name("a"), AnyCase("a"), AnyCase("__HOST-A"), None, 5, b"a", ("a",)]
    odd = [Name("a"), Name("__Host-a"), AnyCase("a"), AnyCase("__host-a"), AnyCase("__secure-a"), None, 5, b"a",
           Broken("a"), Broken("__Host-a"), Broken("__Secure-a")]
    values = [["1"], ["2", "3"], ["4"], [5], [None]]
    odd_values = [[], None, ("6",), "78", (), "", 9, {0: "10"}, Values(["11"]), Values()]
    none = object()
    for number in range(20000):
        sent = {name: choose.choice(values) for name in choose.sample(names, 60 if number % 100 == 0 else choose.randrange(6))}
        if number % 5 == 1 and sent:
            sent[choose.choice(list(sent))] = choose.choice(odd_values)
        if number % 3 == 0 and str(key := choose.choice(odd)) not in sent:
            sent[key] = choose.choice(values)
        for name in choose.sample(asked, 8) + [name.removeprefix("__Host-") for name in sent if type(name) is str]:
            for args, keywords in ((name,), {}), ((name, none), {}), ((name,), {"default": none}):
                found = looked_up(natively(sent), *args, **keywords)
                assert found == looked_up(python(sent), *args, **keywords), (sent, name)

    def hidden(base):
        return type("Hidden", (base,), {"__contains__": lambda self, name: False})({"__Host-a": ["1"], "a": ["2"]})
    assert hidden(natively).get("a") == hidden(python).get("a") == "2"  # a subclass has the one in Python
    one = {"a": ["1"]}
    for args, keywords in [((), {}), (("a", 1, 2), {}), (("b", 1, 2), {}), ((), {"name": "a"}), ((), {"default": 1}),
                           ((), {"name": "b", "default": 1}), (("b", 1), {"default": 1}), (("a",), {"other": 1}),
                           (("b",), {"defaults": 1}), (("a",), {"name": "a"}), (([],), {})]:
        assert looked_up(natively(one), *args, **keywords) == looked_up(python(one), *args, **keywords)


def test_the_lookup_of_a_cookie_keeps_no_references():
    value, none, name = object(), object(), "".join(["na", "me"])
    parameters = cookies.CookieRequestParameters({"__Secure-name": [value]})
    parameters.get(name)  # the names with prefixes are remembered
    counted = (value, none, name, parameters, cookies._known_with_prefixes[name])
    before = [sys.getrefcount(each) for each in counted]
    kept = [parameters.get(name) for _ in range(100)] + [parameters.get("other", none) for _ in range(100)]
    assert kept == [value] * 100 + [none] * 100
    assert [sys.getrefcount(each) for each in counted] == [before[0] + 100, before[1] + 100, *before[2:]]
    del kept
    parameters.get(name, default=none), parameters.get("other", default=none), looked_up(parameters, "a", 1, 2)
    assert [sys.getrefcount(each) for each in counted] == before


def test_the_names_remembered_with_prefixes_do_not_grow_without_end():
    for module in (cookies, python_cookies()):
        sent = module.CookieRequestParameters({"__Host-n5": ["1"], "n700": ["2"]})
        assert [n for n in range(1000) if sent.get(f"n{n}")] == [5, 700]
        assert sent.get("n5") == "1" and sent.get("n700") == "2"
        assert 0 < len(module._known_with_prefixes) <= 256


def test_a_get_that_the_program_has_put_in_place_stays():
    subprocess.run([sys.executable, "-W", "ignore", "-c", """if True:
        from oldman_server.cookies.request import CookieRequestParameters
        CookieRequestParameters.get = mine = lambda self, name, default=None: "mine"
        import oldman_server.native.host
        assert CookieRequestParameters.get is mine and CookieRequestParameters({"a": ["1"]}).get("a") == "mine"
        """], check=True)


def encoded(encode, text):
    try:
        return encode(text)
    except UnicodeEncodeError as error:
        return str(error), error.object, error.start, error.end


def test_encode_text_is_str_encode():
    """Each code point; characters of one to three bytes in every order; one among others of each length, at every place
    of a block and of what is left after the last one."""
    choose = random.Random(20261230)
    every = [chr(c) for c in range(0x110000)]
    # Each is in the first block of one, and in what is left of another; surrogates too.
    texts = ["".join(every[i:i + 64]) for i in range(0, len(every), 32)]
    texts += ["abc" + "".join(eight) + "d" * 60 for eight in itertools.product("e\u0430\u4e2d", repeat=8)]
    kinds = [("a", "\xe9"), ("a", "\u4e2d"), ("a", "\U0001f600"), ("\xe9", "\u4e2d"), ("\u4e2d", "a"), ("\u4e2d", "\xe9"),
             ("\u4e2d", "\U0001f600"), ("\U0001f600", "a"), ("a", "\ud800"), ("\u4e2d", "\udfff"), ("\U0001f600", "\ud83d"), ("\U0001f600", "\udfff"),
             ("\xe9", "\U0001f600"), ("\u0430", "\U0001f600")]
    texts += [one * i + other + one * (length - i - 1) for one, other in kinds for length in range(1, 132) for i in range(length)]
    pools = ["a" * 60 + "\u4e2d", "a\xe9", "a\u0430\u4e2d", "a\u4e2d\U0001f600", "\x7f\x80\u07ff\u0800\ud7ff\ue000\uffff\U00010000\U0010ffff\0"]
    texts += ["".join(choose.choices(choose.choice(pools), k=choose.randrange(400))) for _ in range(20000)]
    for text_ in texts:
        assert encoded(_native.encode_text, text_) == encoded(str.encode, text_), ascii(text_)

    class Text(str):
        pass
    kept = "\u4e2d" * 100
    ctypes.pythonapi.PyUnicode_AsUTF8AndSize(ctypes.py_object(kept), None)  # the str keeps its UTF-8 from now on
    for text_ in (kept, Text("\u4e2d" * 100), Text("a")):
        assert _native.encode_text(text_) == text_.encode()
    for other in (None, b"a" * 100, 5):
        with pytest.raises(TypeError):
            _native.encode_text(other)
    with pytest.raises(TypeError):
        _native.plain_response(bytearray(100), 200, "text/plain", None)


def test_the_text_of_a_response_is_encoded_natively(monkeypatch):
    assert response_types.encode_text is _native.encode_text
    calls = []

    def encode(text):
        calls.append(text)
        return _native.encode_text(text)
    monkeypatch.setattr(response_types, "encode_text", encode)

    class Page(HTTPResponse):
        pass
    page = "<p>\u4e2d\u6587 \xe9 \u0430</p>"
    # html(), text() and raw() call the C++ function themselves.
    responses = [html(page), text(page), raw(page), HTTPResponse(page), Page(page), json(None, dumps=lambda value: page)]
    assert [response.body for response in responses] == [page.encode()] * 6
    assert calls == [page] * 3
