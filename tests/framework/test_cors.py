"""CORS (oldman_server.cors): settings for the default, cors= on routes,
blueprints, groups, static routes and fixed responses, collected at startup
and applied by the server to every response, without middleware. The same
tests run on the asyncio server and the native host (three modes)."""

import asyncio
import pickle

from collections import deque
from copy import deepcopy
from pathlib import Path

import pytest

from oldman_server import Blueprint, OldmanServer
from oldman_server.cors import CORS
from oldman_server.exceptions import Unauthorized
from oldman_server.native import native_cache, native_server
from oldman_server.response import text
from oldman_server.testing.reusable import ReusableClient

from .conftest import get_port


A = "https://a.example"
B = "https://b.example"
PREFLIGHT = {"Access-Control-Request-Method": "POST"}


def origin(value, **more):
    return {"Origin": value, **more}


def allow_origin(response):
    return response.headers.get("access-control-allow-origin")


class Starting(ReusableClient):
    """The application answers, but after_server_start is still to come, as
    with create_server(): its settings may still change."""

    def run(self):
        super().run()
        self.app.state.after_start_began = False


def vary(response):
    return [v.strip() for v in response.headers.get_list("vary") for v in v.split(",")]


@pytest.fixture
def cors_app(app: OldmanServer):
    app.config.CORS_ORIGINS = f"{A}, https://*.c.example"
    calls = []

    @app.on_request
    async def record(request):
        calls.append(("middleware", request.method, request.path))

    @app.get("/plain")
    async def plain(request):
        calls.append(("handler", request.path))
        return text("plain")

    @app.post("/plain")
    async def plain_post(request):
        calls.append(("handler", request.path))
        return text("posted")

    @app.get("/auth")
    async def auth(request):
        raise Unauthorized("sign in")

    @app.get("/varies")
    async def varies(request):
        return text("varies", headers={"Vary": "Accept-Encoding"})

    app.ctx.calls = calls
    return app


def test_off_by_default_adds_nothing(app: OldmanServer):
    @app.get("/")
    async def index(request):
        return text("x")

    _, response = app.test_client.get("/", headers=origin(A))
    assert allow_origin(response) is None
    assert "vary" not in response.headers
    assert app._cors_table is None


def test_settings_apply_to_routes_errors_and_unknown_paths(cors_app):
    for path, status in (("/plain", 200), ("/auth", 401), ("/missing", 404)):
        _, response = cors_app.test_client.get(path, headers=origin(A))
        assert response.status == status
        assert allow_origin(response) == A
        assert "Origin" in vary(response)


def test_a_disallowed_origin_gets_no_allow_origin(cors_app):
    _, response = cors_app.test_client.get("/plain", headers=origin("https://evil.example"))
    assert response.status == 200
    assert allow_origin(response) is None
    assert "Origin" in vary(response)


def test_an_echoing_policy_varies_by_origin_without_one(cors_app):
    _, response = cors_app.test_client.get("/plain")
    assert allow_origin(response) is None
    assert vary(response) == ["Origin"]


def test_vary_joins_the_response_s_own(cors_app):
    _, response = cors_app.test_client.get("/varies", headers=origin(A))
    assert allow_origin(response) == A
    assert set(vary(response)) == {"Accept-Encoding", "Origin"}


def test_a_subdomain_wildcard(cors_app):
    _, response = cors_app.test_client.get("/plain", headers=origin("https://api.c.example"))
    assert allow_origin(response) == "https://api.c.example"
    for other in ("https://c.example", "http://api.c.example", "https://api.c.example.evil"):
        _, response = cors_app.test_client.get("/plain", headers=origin(other))
        assert allow_origin(response) is None, other


def test_any_origin_without_credentials(app: OldmanServer):
    app.config.CORS_ORIGINS = "*"
    app.config.CORS_ALLOW_HEADERS = "*"

    @app.get("/")
    async def index(request):
        return text("x")

    _, response = app.test_client.get("/")
    assert allow_origin(response) == "*"
    assert "vary" not in response.headers
    _, response = app.test_client.options("/", headers=origin(A, **PREFLIGHT))
    assert response.status == 204
    assert allow_origin(response) == "*"
    assert response.headers["access-control-allow-headers"] == "*"


def test_credentials(app: OldmanServer):
    app.config.CORS_ORIGINS = A
    app.config.CORS_ALLOW_CREDENTIALS = True
    app.config.CORS_EXPOSE_HEADERS = "X-Total, X-Page"

    @app.get("/")
    async def index(request):
        return text("x")

    _, response = app.test_client.get("/", headers=origin(A))
    assert allow_origin(response) == A
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["access-control-expose-headers"] == "X-Total, X-Page"


@pytest.mark.parametrize("allow_headers", [None, "*"])
def test_a_credentialed_preflight_never_answers_with_a_star(app: OldmanServer, allow_headers):
    app.config.CORS_ORIGINS = A
    app.config.CORS_ALLOW_CREDENTIALS = True
    app.config.CORS_ALLOW_HEADERS = allow_headers

    @app.post("/")
    async def index(request):
        return text("x")

    _, response = app.test_client.options(
        "/", headers=origin(A, **PREFLIGHT, **{"Access-Control-Request-Headers": "x-csrf-token"}))
    assert response.status == 204
    assert allow_origin(response) == A
    assert response.headers["access-control-allow-headers"] == "x-csrf-token"
    assert response.headers["access-control-allow-methods"] == "GET, HEAD, POST, PUT, PATCH, DELETE"
    assert response.headers["access-control-allow-credentials"] == "true"
    assert not any("*" in value for name, value in response.headers.items()
                   if name.lower().startswith("access-control-"))


@pytest.mark.parametrize("settings", [
    {"CORS_ORIGINS": "*", "CORS_ALLOW_CREDENTIALS": True},
    {"CORS_ORIGINS": A, "CORS_ALLOW_CREDENTIALS": True, "CORS_EXPOSE_HEADERS": "*"},
    {"CORS_ORIGINS": A, "CORS_ALLOW_CREDENTIALS": True, "CORS_ALLOW_METHODS": "*"},
    {"CORS_ORIGINS": "a.example"},
    {"CORS_ORIGINS": "https://a.example/path"},
])
def test_invalid_settings_fail_at_startup(app: OldmanServer, settings):
    app.config.update(settings)

    @app.get("/")
    async def index(request):
        return text("x")

    with pytest.raises(ValueError):
        app.finalize()


def test_a_route_policy_needs_origins(app: OldmanServer):
    @app.get("/", cors=CORS(credentials=True))
    async def index(request):
        return text("x")

    with pytest.raises(ValueError, match="no origins"):
        app.finalize()


def test_cors_option_types_are_checked(app: OldmanServer):
    with pytest.raises(TypeError):
        app.get("/", cors="yes")
    with pytest.raises(TypeError, match="WebSocket"):
        app.websocket("/ws", cors=CORS(A))
    with pytest.raises(TypeError):
        app.add_fixed_response("/health", "ok", cors="yes")


def test_route_policies(app: OldmanServer):
    app.config.CORS_ORIGINS = A

    @app.get("/off", cors=False)
    async def off(request):
        return text("off")

    @app.get("/credentialed", cors=CORS(credentials=True))
    async def credentialed(request):
        return text("credentialed")

    @app.get("/other", cors=CORS(B))
    async def other(request):
        return text("other")

    _, response = app.test_client.get("/off", headers=origin(A))
    assert allow_origin(response) is None
    assert "vary" not in response.headers
    _, response = app.test_client.get("/credentialed", headers=origin(A))
    assert allow_origin(response) == A  # origins from the settings
    assert response.headers["access-control-allow-credentials"] == "true"
    _, response = app.test_client.get("/other", headers=origin(A))
    assert allow_origin(response) is None
    _, response = app.test_client.get("/other", headers=origin(B))
    assert allow_origin(response) == B


def test_a_route_policy_without_settings(app: OldmanServer):
    @app.get("/open", cors=CORS("*"))
    async def opened(request):
        return text("open")

    @app.get("/closed")
    async def closed(request):
        return text("closed")

    _, response = app.test_client.get("/open", headers=origin(A))
    assert allow_origin(response) == "*"
    _, response = app.test_client.get("/closed", headers=origin(A))
    assert allow_origin(response) is None
    assert "vary" not in response.headers


def test_blueprint_group_and_route_precedence(app: OldmanServer):
    app.config.CORS_ORIGINS = A
    inherits = Blueprint("inherits", url_prefix="/inherits")
    own = Blueprint("own", url_prefix="/own", cors=CORS(B))
    group = Blueprint.group(inherits, own, url_prefix="/g", cors=False)
    direct = Blueprint("direct", url_prefix="/direct")

    @inherits.get("/")
    async def from_group(request):
        return text("group")

    @inherits.get("/route", cors=CORS(credentials=True))
    async def route_wins(request):
        return text("route")

    @own.get("/")
    async def from_blueprint(request):
        return text("blueprint")

    @direct.get("/")
    async def from_registration(request):
        return text("registration")

    app.blueprint(group)
    app.blueprint(direct, cors=CORS(B))

    def allowed(path, who):
        _, response = app.test_client.get(path, headers=origin(who))
        return allow_origin(response)

    assert allowed("/g/inherits/", A) is None  # the group's False
    assert allowed("/g/inherits/route", A) == A  # the route's own, origins from the settings
    assert allowed("/g/own/", B) == B  # the blueprint's own over the group's
    assert allowed("/direct/", B) == B  # the registration's
    assert allowed("/direct/", A) is None


def test_a_static_route_and_a_fixed_response(app: OldmanServer, tmp_path: Path):
    app.config.CORS_ORIGINS = A
    (tmp_path / "a.txt").write_text("file")
    app.static("/files", tmp_path, cors=CORS(B), name="files")
    app.add_fixed_response("/health", "ok")
    app.add_fixed_response("/private", "no", cors=False)

    _, response = app.test_client.get("/files/a.txt", headers=origin(B))
    assert response.text == "file"
    assert allow_origin(response) == B
    _, response = app.test_client.get("/health", headers=origin(A))
    assert response.text == "ok"
    assert allow_origin(response) == A
    _, response = app.test_client.get("/private", headers=origin(A))
    assert allow_origin(response) is None


def test_preflight_runs_no_middleware_or_handler(cors_app):
    _, response = cors_app.test_client.options(
        "/plain", headers=origin(A, **PREFLIGHT, **{"Access-Control-Request-Headers": "content-type"}))
    assert response.status == 204
    assert allow_origin(response) == A
    assert response.headers["access-control-allow-methods"] == "GET, HEAD, POST, PUT, PATCH, DELETE"
    assert response.headers["access-control-allow-headers"] == "content-type"
    assert response.headers["access-control-max-age"] == "600"
    assert cors_app.ctx.calls == []


def test_preflight_through_python_with_route_policies(cors_app):
    @cors_app.put("/strict", cors=CORS(methods=["PUT"], max_age=0))
    async def strict(request):
        return text("strict")

    _, response = cors_app.test_client.options(
        "/strict", headers=origin(A, **{"Access-Control-Request-Method": "PUT"}))
    assert response.status == 204
    assert allow_origin(response) == A
    assert response.headers["access-control-allow-methods"] == "PUT"
    assert "access-control-max-age" not in response.headers
    assert cors_app.ctx.calls == []


def test_a_disallowed_preflight_is_an_ordinary_options_request(cors_app):
    @cors_app.options("/plain")
    async def options(request):
        return text("own options")

    _, response = cors_app.test_client.options(
        "/plain", headers=origin("https://evil.example", **PREFLIGHT))
    assert response.text == "own options"
    assert allow_origin(response) is None
    assert ("middleware", "OPTIONS", "/plain") in cors_app.ctx.calls


def test_a_rewritten_path_is_matched(cors_app):
    @cors_app.rewrite_path
    def strip_language(request):
        if request.path.startswith("/zh/"):
            return request.path[3:]
        return None

    _, response = cors_app.test_client.options("/zh/plain", headers=origin(A, **PREFLIGHT))
    assert response.status == 204
    assert allow_origin(response) == A


def test_a_full_path_request_class(app: OldmanServer):
    from oldman_server import Request

    class Custom(Request):
        pass

    app = OldmanServer(app.name + "-custom", request_class=Custom)
    app.config.CORS_ORIGINS = A

    @app.get("/", cors=CORS(credentials=True))
    async def index(request):
        return text("x")

    @app.get("/stream")
    async def stream(request):
        response = await request.respond(content_type="text/plain")
        await response.send("a")
        await response.eof()

    _, response = app.test_client.get("/", headers=origin(A))
    assert allow_origin(response) == A
    assert response.headers["access-control-allow-credentials"] == "true"
    _, response = app.test_client.get("/stream", headers=origin(A))
    assert response.text == "a"
    assert allow_origin(response) == A


def test_a_streamed_response_of_a_route_policy(app: OldmanServer):
    app.config.CORS_ORIGINS = A

    @app.get("/stream", cors=CORS(credentials=True))
    async def stream(request):
        response = await request.respond(content_type="text/plain")
        await response.send("a")
        await response.eof()

    _, response = app.test_client.get("/stream", headers=origin(A))
    assert response.text == "a"
    assert allow_origin(response) == A
    assert response.headers["access-control-allow-credentials"] == "true"


@pytest.mark.parametrize("factory", [None, "wraps"])
@pytest.mark.parametrize("responds", [True, False], ids=["responds", ""])
@pytest.mark.parametrize("by", ["task", "request"])
def test_a_stream_that_others_send_has_the_policy_of_its_route(app: OldmanServer, by, responds, factory):
    """A task without a request, or the handler of another one, such as those
    that hand on messages, sends the first piece."""
    app.config.CORS_ORIGINS = "*"
    waiting = []

    async def give():
        while waiting:
            request, response, done = waiting.pop()
            if response is None:
                response = await request.respond(content_type="text/plain")
            await response.send("given")
            await response.eof()
            done.set()

    async def wait(request):
        response = None if responds else await request.respond(content_type="text/plain")
        done = asyncio.Event()
        waiting.append((request, response, done))
        await done.wait()

    @app.before_server_start
    async def others(app):
        async def send():
            while True:
                await asyncio.sleep(0.01)
                if waiting and by == "task":
                    await give()
                elif waiting:
                    reader, writer = await asyncio.open_connection("127.0.0.1", app.ctx.port)
                    writer.write(b"GET /give HTTP/1.1\r\nhost: a\r\norigin: null\r\nconnection: close\r\n\r\n")
                    assert b"access-control-allow-origin: *" in (await reader.read()).lower()
                    writer.close()

        app.ctx.others = asyncio.create_task(send())
        if factory:  # the request is only known in the inner task
            loop = asyncio.get_running_loop()

            async def inside(coro):
                return await asyncio.Task(coro, loop=loop)

            loop.set_task_factory(lambda loop, coro, **kwargs: asyncio.Task(inside(coro), loop=loop, **kwargs))

    @app.get("/give")
    async def give_now(request):
        await give()
        return text("")

    app.add_route(wait, "/its-own", name="own", cors=CORS(origins=A))
    app.add_route(wait, "/closed", name="closed", cors=False)
    app.add_route(wait, "/default", name="default")
    with ReusableClient(app) as client:
        app.ctx.port = client.port
        for path, expected in {"/its-own": (A, None), "/closed": (None, None), "/default": ("*", "*")}.items():
            found = []
            for who in (A, B):
                _, response = client.get(path, headers=origin(who))
                assert response.text == "given"
                found.append(allow_origin(response))
            if factory and native_server(app.config):
                # No policy rather than one that allows more.
                assert found in ([*expected], [None, None])
            else:
                assert found == [*expected]


def test_cached_responses_get_each_origin_its_own(app: OldmanServer):
    app.config.CORS_ORIGINS = f"{A}, {B}"
    calls = []

    @app.get("/news")
    @native_cache(30)
    async def news(request):
        calls.append(request.headers.get("origin"))
        return text("news", headers={"Cache-Control": "public"})

    seen = {}
    with ReusableClient(app) as client:  # one server: the cache lives in it
        for who in (A, B, None, A):
            _, response = client.get("/news", headers=origin(who) if who else {})
            seen.setdefault(who, []).append(allow_origin(response))
            assert "Origin" in vary(response)
    assert seen == {A: [A, A], B: [B], None: [None]}
    # The native host keeps the response without CORS headers: the Vary it
    # appends does not stop it caching (the asyncio server has no cache).
    assert len(calls) == (1 if native_server(app.config) else 4)


@pytest.mark.parametrize("by", ["setting", "route"])
def test_a_second_application_has_its_own(app: OldmanServer, by):
    """The primary application starts first, and compiles the methods that all
    of the process use."""
    second = OldmanServer("second", configure_logging=False)
    if by == "setting":
        second.config.CORS_ORIGINS = A
    seen = {}

    async def handler(request):
        return text("ok")

    app.add_route(handler, "/")
    second.add_route(handler, "/", methods=["GET", "PUT"],
                     cors=CORS(origins=A) if by == "route" else None)

    async def ask(port, method):
        while True:  # until it listens
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                break
            except OSError:
                await asyncio.sleep(0.02)
        writer.write((f"{method} / HTTP/1.1\r\nhost: a\r\norigin: {A}\r\n"
                      "access-control-request-method: PUT\r\nconnection: close\r\n\r\n").encode())
        answer = (await reader.read()).decode().lower()
        writer.close()
        return "access-control-allow-origin: " + A in answer

    async def client():
        try:
            async with asyncio.timeout(10):
                for name, port in ports.items():
                    seen[name] = [await ask(port, "GET"), await ask(port, "OPTIONS")]
        finally:
            app.stop(terminate=False)

    @app.after_server_start
    async def start(app):
        app.ctx.client = asyncio.create_task(client())

    ports = {"first": get_port(), "second": get_port()}
    app.prepare(host="127.0.0.1", port=ports["first"], single_process=True)
    second.prepare(host="127.0.0.1", port=ports["second"], single_process=True)
    OldmanServer.serve_single(primary=app)
    assert seen == {"first": [False, False], "second": [True, True]}


@pytest.mark.parametrize("when", ["before_server_start", "serving"])
@pytest.mark.parametrize("own", [False, True], ids=["", "another has its own"])
@pytest.mark.parametrize("default", [None, "*"])
def test_a_route_added_after_the_start_has_its_own(app: OldmanServer, default, own, when):
    """And no other route gets that: their policies keep their numbers."""
    if default:
        app.config.CORS_ORIGINS = default

    async def handler(request):
        return text("ok")

    def add():
        # Before and after the others, whichever way the router sorts them.
        for path in ("/a", "/z", "/a/b/c", "/<name:str>/x"):
            app.add_route(handler, path, name=f"late{path.count('/')}{path[1]}",
                          methods=["GET", "PUT"], cors=CORS(origins=B, credentials=True))
        app.add_route(handler, "/closed", name="closed", cors=False)

    @app.get("/add")
    async def add_now(request):
        with app.amend():
            add()
        return text("added")

    app.add_route(handler, "/plain", methods=["GET", "PUT"])
    if own:
        app.add_route(handler, "/m/own", name="own", methods=["GET", "PUT"], cors=CORS(origins=A))
    if when == "before_server_start":
        @app.before_server_start
        async def start(app):
            with app.amend():
                add()

    preflight = {"access-control-request-method": "PUT"}

    def allowed(client, path, who):
        _, response = client.get(path, headers=origin(who))
        _, asked = client.options(path, headers=origin(who, **preflight))
        # A preflight that is not answered as one is an ordinary OPTIONS request.
        return allow_origin(response), asked.headers.get("access-control-allow-methods") and allow_origin(asked)

    def check_others(client):
        assert allowed(client, "/plain", B) == (default, default)
        if own:
            assert allowed(client, "/m/own", A) == (A, A)
            assert allowed(client, "/m/own", B) == (None, None)

    with ReusableClient(app) as client:
        if when == "serving":
            check_others(client)
            client.get("/add")
        for path in ("/a", "/z", "/a/b/c", "/n/x"):
            assert allowed(client, path, B) == (B, B)
            assert allowed(client, path, A) == (None, None)
        _, response = client.get("/closed", headers=origin(B))
        assert allow_origin(response) is None
        check_others(client)


def test_a_route_added_after_create_server(app: OldmanServer):
    """The server listens before the application starts."""
    async def handler(request):
        return text("ok")

    async def allowed(port, path):
        found = []
        for who in (A, B):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"GET {path} HTTP/1.1\r\nhost: a\r\norigin: {who}\r\nconnection: close\r\n\r\n".encode())
            answer = (await reader.read()).decode()
            writer.close()
            assert answer.startswith("HTTP/1.1 200")
            found.append(f"access-control-allow-origin: {who}" in answer.lower())
        return found

    async def main():
        port = get_port()
        server = await app.create_server(host="127.0.0.1", port=port, return_asyncio_server=True)
        app.add_route(handler, "/a", name="b", cors=CORS(origins=B))
        await server.startup()
        await server.before_start()
        await server.after_start()
        try:
            return await allowed(port, "/m"), await allowed(port, "/a")
        finally:
            server.close()
            await server.wait_closed()

    app.add_route(handler, "/m", name="a", cors=CORS(origins=A))
    assert asyncio.run(main()) == ([True, False], [False, True])


def test_the_settings_change_after_create_server_without_its_stop_events(app: OldmanServer):
    """Whoever closes the server alone, without after_stop(), can start again."""
    async def run(who):
        app.config.CORS_ORIGINS = who
        port = get_port()
        server = await app.create_server(host="127.0.0.1", port=port, return_asyncio_server=True)
        await server.startup()
        await server.before_start()
        await server.after_start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"GET / HTTP/1.1\r\nhost: a\r\norigin: {who}\r\nconnection: close\r\n\r\n".encode())
            answer = (await reader.read()).decode()
            writer.close()
            return f"access-control-allow-origin: {who}" in answer.lower()
        finally:
            server.close()
            await server.wait_closed()

    app.get("/")(lambda request: text("ok"))
    assert asyncio.run(run(A)) and asyncio.run(run(B))


@pytest.mark.parametrize("invalid", ["route", "settings"])
def test_an_invalid_policy_added_after_the_start_allows_nothing(app: OldmanServer, invalid):
    """app.amend() raises, but the routes serve already."""
    app.config.CORS_ORIGINS = B

    async def handler(request):
        return text("ok")

    @app.get("/add")
    async def add(request):
        if invalid == "settings":
            app.config.CORS_ORIGINS = "*"
            app.config.CORS_ALLOW_CREDENTIALS = True
        with pytest.raises(ValueError):
            with app.amend():
                app.add_route(handler, "/late", name="late",
                              cors=CORS(origins=A) if invalid == "settings" else CORS(credentials=True, expose="*"))
                app.add_route(handler, "/late-default", name="late_default")
        return text("added")

    app.add_route(handler, "/plain", name="plain")
    app.add_route(handler, "/same", name="same", cors=CORS(origins=B))
    app.add_route(handler, "/own", name="own", cors=CORS(origins=A))
    with (Starting if invalid == "settings" else ReusableClient)(app) as client:
        client.get("/add")
        for path, allowed in {"/late": None, "/late-default": B, "/plain": B, "/same": B, "/own": A}.items():
            for who in (A, B, "https://evil.example"):
                _, response = client.get(path, headers=origin(who))
                assert response.status == 200
                assert allow_origin(response) == (who if who == allowed else None), path


@pytest.mark.parametrize("way", ["plain", "stream", "kept"])
def test_the_default_changes_before_the_answer_is_written(app: OldmanServer, way):
    """The route has a policy that is the same as the default of then."""
    app.config.CORS_ORIGINS = A

    def change():
        with app.amend():
            app.config.CORS_ORIGINS = "*"

    async def handler(request):
        asyncio.get_running_loop().call_soon(change)
        if way != "stream":
            return text("ok")
        response = await request.respond(content_type="text/plain")
        await response.send("ok")
        await response.eof()

    app.add_route(native_cache(30)(handler) if way == "kept" else handler, "/", cors=CORS(origins=A))
    with Starting(app) as client:
        for who in (B, B, A):
            _, response = client.get("/", headers=origin(who))
            assert response.text == "ok"
            assert allow_origin(response) == (A if who == A else None)


def test_a_kept_answer_has_the_policy_of_its_route(app: OldmanServer):
    """That changes before the answer is written, which the host keeps."""
    app.config.CORS_ORIGINS = "*"

    def change():
        with app.amend():
            app.config.CORS_ORIGINS = A

    @app.get("/", cors=CORS(expose="x-one"))
    @native_cache(30)
    async def handler(request):
        asyncio.get_running_loop().call_soon(change)
        return text("ok")

    with Starting(app) as client:
        client.get("/", headers=origin(B))
        for who in (B, A):
            _, response = client.get("/", headers=origin(who))
            assert response.text == "ok"
            assert allow_origin(response) == (A if who == A else None)


def test_a_kept_answer_when_a_route_has_its_former_policy_again(app: OldmanServer):
    """The table has that policy still, and is the same as before."""
    app.config.CORS_ALLOW_CREDENTIALS = True

    @app.get("/change")
    async def change(request):
        with app.amend():
            app.config.CORS_ALLOW_CREDENTIALS = request.args.get("to") == "1"
        return text("changed")

    @app.get("/", cors=CORS(origins=A))
    @native_cache(30)
    async def handler(request):
        return text("ok")

    with Starting(app) as client:
        for to in "10101":
            client.get(f"/change?to={to}")
            for _ in range(2):
                _, response = client.get("/", headers=origin(A))
                assert allow_origin(response) == A
                assert ("access-control-allow-credentials" in response.headers) == (to == "1")


def test_a_fixed_response_with_the_settings_of_the_application(app: OldmanServer):
    """What its cors= leaves out is that of the settings of now."""
    app.config.CORS_ORIGINS = "*"

    @app.get("/change")
    async def change(request):
        try:
            with app.amend():
                app.config.CORS_ORIGINS = request.args.get("to")
        except ValueError:
            return text("invalid")
        return text("changed")

    @app.get("/route", cors=CORS(expose="x-one"))
    async def route(request):
        return text("ok")

    app.add_fixed_response("/fixed", "ok", cors=CORS(expose="x-one"))
    app.add_fixed_response("/none", "ok", cors=False)
    with Starting(app) as client:
        for to, allowed in ((A, A), ("nonsense", A), (B, B), ("*", "*"), (A, A)):
            _, response = client.get(f"/change?to={to}")
            assert response.text == ("invalid" if to == "nonsense" else "changed")
            for path in ("/fixed", "/route", "/none"):
                for who in (A, B):
                    _, response = client.get(path, headers=origin(who))
                    assert allow_origin(response) == (
                        allowed if path != "/none" and allowed in (who, "*") else None), (path, to)


@pytest.mark.parametrize("before", [A, None])
def test_a_policy_that_was_the_default_when_that_changes(app: OldmanServer, before):
    """Those of fixed responses and of responses that the host keeps too."""
    if before:
        app.config.CORS_ORIGINS = before

    @app.get("/change")
    async def change(request):
        with app.amend():
            app.config.CORS_ORIGINS = "*"
        return text("changed")

    @app.get("/kept", cors=CORS(origins=A) if before else False)
    @native_cache(30)
    async def kept(request):
        return text("kept")

    app.add_fixed_response("/fixed", "fixed", cors=CORS(origins=A) if before else False)
    app.add_fixed_response("/fixed-default", "fixed")
    with Starting(app) as client:
        for default in (before, "*"):
            for path in ("/kept", "/kept", "/fixed"):
                for who in (A, B):
                    _, response = client.get(path, headers=origin(who))
                    assert allow_origin(response) == (A if before and who == A else None), path
            _, response = client.get("/fixed-default", headers=origin(A))
            assert allow_origin(response) == default
            client.get("/change")


@pytest.mark.parametrize("how", ["replaced", "in place", "in place, a deque", "in place, a dict"])
def test_the_settings_stay_while_the_application_serves(app: OldmanServer, how):
    """app.amend() raises once it is done: what else it has changed serves."""
    app.config.CORS_ORIGINS = deque([A]) if "deque" in how else {A: "partner"} if "dict" in how else [A]

    async def handler(request):
        return text("ok")

    @app.get("/change")
    async def change(request):
        with pytest.raises(ValueError, match="CORS_"):
            with app.amend():
                if how == "replaced":
                    app.config.CORS_ORIGINS = "*"
                elif "dict" in how:
                    app.config.CORS_ORIGINS[B] = "partner"
                else:
                    app.config.CORS_ORIGINS.append(B)
                app.add_route(handler, "/late", name="late")
                app.add_route(handler, "/late-own", name="late_own", cors=CORS(expose="x-one"))
        return text("changed")

    @app.get("/add")
    async def add(request):  # the settings differ from those of the start already
        with app.amend():
            app.add_route(handler, "/later", name="later")
        return text("added")

    app.add_route(handler, "/", name="first")
    with ReusableClient(app) as client:
        for before, paths in (("/", ("/",)), ("/change", ("/", "/late", "/late-own")), ("/add", ("/", "/late", "/later"))):
            _, response = client.get(before)
            assert response.status == 200
            for path in paths:
                for who in (A, B):
                    _, response = client.get(path, headers=origin(who))
                    assert response.text == "ok"
                    assert allow_origin(response) == (who if who == A else None), (before, path)


@pytest.mark.parametrize("event", ["before_server_start", "after_server_start"])
def test_a_listener_changes_the_settings(app: OldmanServer, event):
    app.config.CORS_ORIGINS = A
    raised = []

    @app.listener(event)
    async def change(app):
        try:
            with app.amend():
                app.config.CORS_ORIGINS = B
        except ValueError as error:
            raised.append(error)

    @app.get("/")
    async def handler(request):
        return text("ok")

    _, response = app.test_client.get("/", headers=origin(B))
    assert allow_origin(response) == (B if event == "before_server_start" else None)
    assert len(raised) == (event == "after_server_start")


def test_a_listener_that_does_not_amend_does_not_end_the_start(app: OldmanServer):
    """Its value has no effect, and a route added later is no change of it."""
    app.config.CORS_ORIGINS = A

    @app.before_server_start
    async def change(app):
        app.config.CORS_ORIGINS = B

    @app.after_server_start
    async def add(app):
        app.add_route(lambda request: text("late"), "/late", name="late")

    @app.get("/")
    async def handler(request):
        return text("ok")

    with ReusableClient(app) as client:
        for path in ("/", "/late"):
            for who in (A, B):
                _, response = client.get(path, headers=origin(who))
                assert allow_origin(response) == (who if who == A else None)


def test_an_invalid_setting_that_is_put_right_before_the_start(app: OldmanServer):
    app.config.CORS_ORIGINS = A

    @app.before_server_start
    async def change(app):
        with pytest.raises(ValueError):
            with app.amend():
                app.config.CORS_ORIGINS = "nonsense"
        app.config.CORS_ORIGINS = A

    @app.after_server_start
    async def add(app):
        app.add_route(lambda request: text("late"), "/late", name="late")

    @app.get("/")
    async def handler(request):
        return text("ok")

    with ReusableClient(app) as client:
        for path in ("/", "/late"):
            _, response = client.get(path, headers=origin(A))
            assert response.status == 200 and allow_origin(response) == A


def test_the_settings_change_between_two_runs(app: OldmanServer):
    app.config.CORS_ORIGINS = A

    @app.get("/")
    async def handler(request):
        return text("ok")

    async def change(who):
        with app.amend():
            app.config.CORS_ORIGINS = who

    for who in (A, B, "*"):
        asyncio.run(change(who))
        with ReusableClient(app) as client:
            _, response = client.get("/", headers=origin(A))
            assert allow_origin(response) == {A: A, B: None, "*": "*"}[who]


@pytest.mark.parametrize("answer", ["plain", "headers", "stream"])
def test_an_answer_under_way_when_the_last_policy_of_a_route_goes(app: OldmanServer, answer):
    """It has that of its route, not the default, which allows more."""
    app.config.CORS_ORIGINS = "*"

    async def own(request):
        with app.amend():
            app.blueprint(later.copy("later", allow_route_overwrite=True))
        await asyncio.sleep(0.01)
        if answer != "stream":
            return text("own", headers={"x-a": "1"} if answer == "headers" else None)
        response = await request.respond(content_type="text/plain")
        await response.send("own")

    later = Blueprint("open")

    @later.get("/")
    async def plain(request):
        return text("open")

    app.add_route(own, "/", name="own", cors=False)
    with ReusableClient(app) as client:
        for expected in (("own", None), ("open", "*"), ("open", "*")):
            _, response = client.get("/", headers=origin(A))
            assert (response.text, allow_origin(response)) == expected


@pytest.mark.parametrize("copied", [deepcopy, lambda policy: pickle.loads(pickle.dumps(policy)),
                                    lambda policy: Blueprint("first", cors=policy).copy("second").cors])
def test_a_copied_policy_leaves_out_the_same(copied):
    policy = CORS(A)
    assert copied(policy) == policy
    assert repr(copied(policy)) == "CORS(origins=('https://a.example',))"


def test_a_copied_blueprint(app: OldmanServer):
    app.config.CORS_ALLOW_METHODS = ["GET", "PUT"]
    first = Blueprint("first", version=1)

    @first.get("/", cors=CORS(A))
    async def left_out(request):
        return text("ok")

    @first.get("/all", cors=CORS(A, methods=["GET"], headers=None, expose=(), max_age=0))
    async def all_but_credentials(request):
        return text("ok")

    @first.get("/none", cors=False)
    async def none(request):
        return text("ok")

    app.blueprint(first)
    app.blueprint(first.copy("second", version=2))
    with ReusableClient(app) as client:
        for version in ("v1", "v2"):
            for path in ("", "/all", "/none"):
                for who in (A, B):
                    _, response = client.get(f"/{version}{path}", headers=origin(who))
                    assert response.status == 200
                    assert allow_origin(response) == (A if who == A and path != "/none" else None)
                    assert "access-control-allow-credentials" not in response.headers
