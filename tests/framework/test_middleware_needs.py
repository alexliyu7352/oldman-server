"""Middleware that is called only when it finds what it needs (needs_cookie,
needs_ctx): perhaps once too often, never once too few."""

import random

from functools import partial
from types import SimpleNamespace

import pytest

from oldman_server import Blueprint, OldmanServer
from oldman_server.exceptions import NotFound
from oldman_server.middleware import Middleware, MiddlewareLocation
from oldman_server.request import Request
from oldman_server.response import text


REQUEST, RESPONSE = MiddlewareLocation


def ways(on, needs):
    """How the middleware `f` of a blueprint's route can be registered."""
    where = on.removeprefix("on_")
    return {
        "app": lambda app, bp, f: getattr(app, on)(**needs)(f),
        "called": lambda app, bp, f: getattr(app, on)(f, **needs),
        "middleware": lambda app, bp, f: app.middleware(where, **needs)(f),
        "register": lambda app, bp, f: app.register_middleware(
            f, where, priority=0, **needs
        ),
        "blueprint": lambda app, bp, f: getattr(bp, on)(**needs)(f),
        "blueprint called": lambda app, bp, f: getattr(bp, on)(f, **needs),
        "group": lambda app, bp, f: getattr(Blueprint.group(bp), on)(
            **needs, priority=1
        )(f),
        "group called": lambda app, bp, f: getattr(Blueprint.group(bp), on)(
            f, **needs, priority=1
        ),
    }


def serve(app, way, on, needs, handler=lambda request: text("")):
    calls = []
    bp = Blueprint("bp")
    ways(on, needs)[way](app, bp, lambda *args: calls.append(args[0].path))
    bp.get("/")(handler)
    app.blueprint(bp)
    return calls


@pytest.mark.parametrize("way", ways("on_request", {}))
def test_request_middleware_needs_a_cookie(app: OldmanServer, way):
    calls = serve(app, way, "on_request", {"needs_cookie": "session_id"})
    client = app.test_client
    client.get("/")
    client.get("/", headers={"cookie": "a=1; session=2; SESSION_ID=3"})
    assert calls == []
    for cookie in (
        "session_id=1",
        "a=1; session_id=",
        "a=1;session_id =1",
        "__Host-session_id=1",
        "__Secure-session_id=1",
        "a=session_id",  # it only looks like it
    ):
        client.get("/", headers={"cookie": cookie})
        assert calls.pop() == "/" and not calls, cookie


def test_every_cookie_that_can_be_read_is_found():
    choose = random.Random(20261227)
    names = "a", "session_id", "ession", "id", "日", ""
    parts = (*names, "=", "=", ";", "; ", " ", "\t", '"', "__Host-", "__Secure-", "1")
    needs = [
        Middleware(print, REQUEST, needs_cookie=name) for name in names if name
    ]
    found = 0
    for _ in range(20000):
        cookie = "".join(choose.choices(parts, k=choose.randrange(1, 9)))
        for middleware in needs:
            request = Request(b"/", {"cookie": cookie}, "1.1", "GET", None, None)
            looked = middleware.finds_cookie(request)
            has = request.cookies.get(middleware.needs_cookie) is not None
            assert looked or not has, cookie
            assert middleware.finds_cookie(request) is has  # now they are read
            found += has
    assert found > 1000


@pytest.mark.parametrize(
    "change", (["1"], "1", "", [], None, "read, then removed", "header")
)
@pytest.mark.parametrize("name", ("session_id", "__Host-session_id"))
def test_a_cookie_that_other_middleware_brings_is_found(app, change, name):
    @app.on_request
    def bring(request):
        if change not in ("header", "read, then removed"):
            request.cookies[name] = change
        elif change == "header":
            request.headers["cookie"] = "session_id=1"
        else:
            assert request.cookies
            del request.headers["cookie"]

    calls = serve(app, "app", "on_request", {"needs_cookie": "session_id"})
    has = change == "read, then removed"
    app.test_client.get("/", headers={"cookie": "session_id=1"} if has else {})
    assert calls == ["/"]


@pytest.mark.parametrize("key", (1, None, b"session_id"))
def test_cookies_of_other_middleware_with_other_keys(app, key):
    app.on_request(lambda request: request.cookies.update({key: ["1"]}))
    calls = serve(app, "app", "on_request", {"needs_cookie": "session_id"})
    _, response = app.test_client.get("/")
    assert response.status == 200 and calls == []


def test_a_cookie_that_other_middleware_removes_is_not_found(app):
    @app.on_request
    def remove(request):
        del request.cookies["session_id"]

    calls = serve(app, "app", "on_request", {"needs_cookie": "session_id"})
    app.test_client.get("/", headers={"cookie": "session_id=1"})
    assert calls == []


def test_what_the_first_that_is_called_does_with_the_cookies_counts(app):
    calls = []

    @app.on_request(needs_cookie="missing", priority=9)
    def skipped(request):
        calls.append("skipped")

    @app.on_request(needs_cookie="first", priority=8)
    def first(request):
        calls.append("first")
        del request.cookies["removed"]
        request.cookies["brought"] = ["1"]

    for name in ("removed", "brought", "kept", "missing"):
        app.on_request(lambda request, name=name: calls.append(name), needs_cookie=name)
    app.get("/")(lambda request: text(""))
    app.test_client.get("/", headers={"cookie": "removed=1; first=1; kept=1"})
    assert calls == ["first", "brought", "kept"]


@pytest.mark.parametrize("on", ("on_request", "on_response"))
def test_those_that_need_nothing_are_called_after_one_that_is_not(app, on):
    needs = {"on_request": "needs_cookie", "on_response": "needs_ctx"}[on]
    register, calls = getattr(app, on), []

    def named(name):
        return lambda *args: calls.append(name)

    register(named("first"), priority=3)
    register(named("not called"), priority=2, **{needs: "session"})
    register(named("second"), priority=1)
    register(named("not called"), priority=0, **{needs: "session"})
    app.get("/")(lambda request: text(""))
    app.test_client.get("/", gather_request=False)
    # (Response middleware runs from the lowest priority up.)
    order = 1 if on == "on_request" else -1
    assert calls == ["first", "second"][::order]


def test_a_middleware_of_another_type_is_always_called(app: OldmanServer):
    class Own(Middleware):
        def __call__(self, request, *response):
            calls.append(self.location)

    calls = []
    app.register_middleware(Own(print, REQUEST, needs_cookie="a"), "request")
    app.register_middleware(Own(print, RESPONSE, needs_ctx="a"), "response")
    app.get("/")(lambda request: text(""))
    app.test_client.get("/")
    assert calls == [REQUEST, RESPONSE]


def test_a_route_knows_whether_middleware_needs_a_cookie(app: OldmanServer):
    app.on_request(lambda request: None)
    app.get("/a")(lambda request: text(""))
    bp = Blueprint("bp")
    bp.on_request(lambda request: None, needs_cookie="a")
    bp.get("/b")(lambda request: text(""))
    app.blueprint(bp)
    app.test_client.get("/a")
    needs = {route.path: route.extra.needs_cookie for route in app.router.routes}
    assert needs == {"a": False, "b": True}


@pytest.mark.parametrize("on", ("on_request", "on_response"))
def test_a_middleware_says_what_it_calls(on):
    bp = Blueprint("bp")

    def check(*args): ...

    register = getattr(bp, on)
    assert "check" in repr(register(check))
    assert "partial" in repr(register(partial(check)))
    assert "check" in repr(register(register(check)))


@pytest.mark.parametrize("way", ways("on_response", {}))
def test_response_middleware_needs_a_name_on_the_context(app, way):
    def handler(request):
        if value := request.args.get("other"):
            request.ctx.other = value
        if "session" in request.args:
            request.ctx.session = None
        return text("")

    calls = serve(app, way, "on_response", {"needs_ctx": "session"}, handler)
    app.test_client.get("/")
    app.test_client.get("/?other=1")
    assert calls == []
    app.test_client.get("/?session=1")
    app.test_client.get("/?session=1&other=1")
    assert calls == ["/", "/"]


class Lazy(SimpleNamespace):
    def __getattr__(self, name):
        self.__dict__[name] = "worked out"
        return self.__dict__[name]


class Items(dict):
    __getattr__, __setattr__ = dict.__getitem__, dict.__setitem__


class Slots:
    __slots__ = ("session",)


@pytest.mark.parametrize(
    "context, action, called",
    (
        (Lazy, lambda ctx: None, False),
        (Lazy, lambda ctx: ctx.session, True),
        (Items, lambda ctx: setattr(ctx, "session", 1), True),
        (Slots, lambda ctx: setattr(ctx, "session", 1), True),
        (Items, lambda ctx: None, True),  # nobody can tell
    ),
)
def test_contexts_of_other_types(context, action, called):
    class Own(Request):
        __slots__ = ()

        def make_context(self):
            return context()

    app = OldmanServer("contexts", request_class=Own)
    calls = serve(
        app,
        "app",
        "on_response",
        {"needs_ctx": "session"},
        lambda request: action(request.ctx) or text(""),
    )
    app.test_client.get("/")
    assert calls == (["/"] if called else [])


def test_it_is_asked_when_its_turn_comes(app: OldmanServer):
    calls = []

    @app.on_response(needs_ctx="session")
    def last(request, response):
        calls.append("last")

    @app.on_response(needs_ctx="user")
    def brings(request, response):
        calls.append("brings")
        request.ctx.session = 1

    @app.on_response(needs_ctx="session")
    def first(request, response):
        calls.append("first")

    @app.get("/")
    def handler(request):
        request.ctx.user = 1
        return text("")

    app.test_client.get("/")
    assert calls == ["brings", "last"]


@pytest.mark.parametrize("ending", ("respond", "error", "missing"))
def test_answers_that_no_handler_returns(app: OldmanServer, ending):
    calls = []

    @app.on_request(needs_cookie="session_id")
    def load(request):
        calls.append("load")
        request.ctx.session = 1

    @app.on_response(needs_ctx="session")
    async def save(request, response):
        calls.append("save")
        response.headers["x-saved"] = "1"

    @app.get("/")
    async def handler(request):
        if ending == "error":
            raise NotFound("nothing")
        await request.respond(text("early"))

    path = "/none" if ending == "missing" else "/"
    _, response = app.test_client.get(path)
    assert calls == [] and "x-saved" not in response.headers
    _, response = app.test_client.get(path, headers={"cookie": "session_id=1"})
    assert calls == ["load", "save"] and response.headers["x-saved"] == "1"


def test_what_is_not_called_sends_no_signals(app: OldmanServer):
    sent = []

    def record(*event):
        async def receive(**context):
            sent.append(event)

        return receive

    for event in ("before", "after"):
        for attach_to in ("request", "response"):
            app.signal(
                f"http.middleware.{event}", condition={"attach_to": attach_to}
            )(record(attach_to, event))

    @app.on_request(needs_cookie="session_id")
    def load(request):
        request.ctx.session = 1

    app.on_response(lambda request, response: None, needs_ctx="session")
    app.get("/")(lambda request: text(""))

    # (gather_request is a request middleware of the client's.)
    app.test_client.get("/", gather_request=False)
    assert sent == []
    app.test_client.get(
        "/", gather_request=False, headers={"cookie": "session_id=1"}
    )
    assert sent == [
        ("request", "before"),
        ("request", "after"),
        ("response", "before"),
        ("response", "after"),
    ]


@pytest.mark.parametrize("named", (False, True))
def test_a_middleware_registered_again_keeps_what_it_needs(app, named):
    def register(middleware, attach_to, **changes):
        if named:
            app.register_named_middleware(
                middleware, ["r"], attach_to, **changes
            )
            where = getattr(app, f"named_{attach_to}_middleware")["r"]
        else:
            app.register_middleware(middleware, attach_to, **changes)
            where = getattr(app, f"{attach_to}_middleware")
        return where.pop()

    load = Middleware(print, REQUEST, 1, needs_cookie="session_id")
    save = Middleware(print, RESPONSE, 1, needs_ctx="session")
    assert register(load, "request") is load
    assert register(load, "request", priority=1) is load
    assert register(save, "response") is save
    again = register(load, "request", priority=2)
    assert (again.priority, again.needs_cookie) == (2, "session_id")
    again = register(save, "response", priority=0)
    assert (again.priority, again.needs_ctx) == (0, "session")
    again = register(Middleware(print, REQUEST), "response", priority=1)
    assert again.location is RESPONSE


def test_a_middleware_registered_again_with_another_condition(app):
    plain = Middleware(print, REQUEST, 3)
    app.register_middleware(plain, needs_cookie="a")
    (again,) = app.request_middleware
    assert (again.func, again.priority) == (print, 3)
    assert (again.needs_cookie, plain.needs_cookie) == ("a", None)


@pytest.mark.parametrize(
    "on, needs, error, message",
    (
        ("request", {"needs_ctx": "a"}, TypeError, "for response middleware"),
        ("response", {"needs_cookie": "a"}, TypeError, "for request"),
        ("REQUEST", {"needs_ctx": "a"}, TypeError, "for response middleware"),
        ("request", {"needs_cookie": True}, TypeError, "takes a name"),
        ("response", {"needs_ctx": ("a", "b")}, TypeError, "takes a name"),
        ("request", {"needs_cookie": ""}, ValueError, "takes a name"),
        ("response", {"needs_ctx": ""}, ValueError, "takes a name"),
        ("request", {"needs_cookie": "a=b"}, ValueError, "No cookie can"),
        ("request", {"needs_cookie": "a b"}, ValueError, "No cookie can"),
    ),
)
def test_arguments_that_are_refused(app: OldmanServer, on, needs, error, message):
    with pytest.raises(error, match=message):
        app.middleware(on, **needs)(print)
    with pytest.raises(error, match=message):
        app.register_middleware(print, on, **needs)
    with pytest.raises(error, match=message):
        Blueprint("bp").middleware(on, **needs)(print)
    assert not app.request_middleware and not app.response_middleware


def test_a_blueprint_copy_keeps_what_its_middleware_needs(app: OldmanServer):
    calls = []
    bp = Blueprint("bp")
    bp.on_request(lambda request: calls.append(request.path), needs_cookie="a")
    bp.get("/")(lambda request: text(""))
    app.blueprint(bp.copy("copy", url_prefix="/copy"))
    app.test_client.get("/copy/")
    assert calls == []
    app.test_client.get("/copy/", headers={"cookie": "a=1"})
    assert calls == ["/copy/"]
