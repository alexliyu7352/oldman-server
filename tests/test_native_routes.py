"""The native route matcher (native/routes.hh) answers as the Python router does."""
import gc
from itertools import count
import random
import weakref

import pytest

from oldman_server import OldmanServer
from oldman_server.exceptions import NotFound
from oldman_server.native.routes import native_routes
from oldman_server.response import text
from oldman_server.routing import patterns

from test_sanic_http1 import read_response, run

numbers = count()


def new_app():
    return OldmanServer(f"native_routes_{next(numbers)}", configure_logging=False)


def make(*routes):
    app = new_app()
    for path, options in routes:
        app.router.add(path, handler=lambda request, **params: ..., name=path + str(options.get("methods")),
                       **{"methods": ["GET"], **options})
    app.router.finalize()
    return app.router


def outcome(router, path, method):
    try:
        return router._get(path, method, None)
    except Exception as error:
        return type(error)


def test_what_it_finds_and_what_it_leaves_to_python():
    router = make(("/", {}), ("/user/me", {}), ("/user/<id>", {}), ("/user/<id>", {"methods": ["POST"]}),
                  ("/user/<id>/posts", {}), ("/n/<n:int>", {}), ("/n/<n:str>", {}), ("/f/<f:float>/<u:uuid>", {}),
                  ("/file/<path:path>", {}), ("/x/<name:ext>", {}), ("/x/<name:ext=min.js|min.css>", {}),
                  ("/q/<text>", {"unquote": True}), ("/any/<text:strorempty>", {}), ("/r/<code:[a-z]+>", {}),
                  ("/r/<a:path>/<b:path>", {}), ("/v1.0/<n:int>/<path:path>/<name:ext>", {}))
    table = native_routes(router)
    uuid = "12345678-1234-5678-1234-567812345678"
    for path, params in {
        "/": {}, "/user/me": {}, "/user/7": {"id": "7"}, "/user/a%20b": {"id": "a%20b"}, "/user/7/posts": {"id": "7"},
        "/n/12": {"n": 12}, "/n/-5": {"n": -5}, "/n/1_0": {"n": 10}, "/n/" + "9" * 25: {"n": int("9" * 25)},
        "/n/x1": {"n": "x1"}, "/q/plain": {"text": "plain"}, "/any/": {"text": ""},
        "/file/a/b": {"path": "a/b"}, "/file/": {"path": ""}, "/file//a/": {"path": "/a/"},
        "/x/a.min.js": {"name": "a", "ext": "min.js"}, "/x/a.b.js": {"name": "a.b", "ext": "js"},
        "/x/min.js": {"name": "min", "ext": "js"}, "/x/A.JS": {"name": "A", "ext": "JS"},
        "/v1.0/-7/a/b/c.d.js": {"n": -7, "path": "a/b", "name": "c.d", "ext": "js"},
    }.items():
        found = table.get(path.encode(), "GET")
        assert found[2] == params and found == outcome(router, path, "GET"), path
    found = table.get(f"/f/1.5/{uuid}".encode(), "GET")
    assert found == outcome(router, f"/f/1.5/{uuid}", "GET") and str(found[2]["u"]) == uuid
    assert table.get(b"/user/7", "POST")[0] is not table.get(b"/user/7", "GET")[0]
    for path, method in (("/user/7/", "GET"), ("/user/7", "PUT"), ("/user/me", "HEAD"), ("/user//posts", "GET"),
                         ("/file", "GET"), ("/file/a", "POST"), ("/file/\u00e9", "GET"), ("/file/a\nb", "GET"),
                         ("/x/a", "GET"), ("/x/.js", "GET"), ("/x/a..js", "GET"), ("/q/a%20b", "GET"),
                         ("/user/\u00e9", "GET"), ("/r/ab", "GET"), ("/r/a/b", "GET"), ("/v1x0/7/a/b.js", "GET"),
                         ("/v1.0/7/b.js", "GET"), ("/v1.0/1_0/a/b.js", "GET"), ("/v1.0/7/a/b.JS", "GET"),
                         ("/none", "GET"), ("", "GET"), ("*", "OPTIONS"), ("/" + "a/" * 40, "GET")):
        assert table.get(path.encode(), method) is None, path


def test_an_error_of_a_parameter_type_is_raised_as_in_python():
    def broken(value):
        raise RuntimeError(value)

    app = new_app()
    app.router.register_pattern("broken", broken, r"^.*$")
    app.router.add("/<a:broken>", ["GET"], lambda request, a: ...)
    app.router.finalize()
    with pytest.raises(RuntimeError, match="^x$"):
        native_routes(app.router).get(b"/x", "GET")


def test_a_parameter_type_that_cannot_be_hashed():
    class OneOf:
        __name__ = "one_of"

        def __init__(self, *names):
            self.names = names

        def __eq__(self, other):
            return self.names == other.names

        def __call__(self, value):
            if value not in self.names:
                raise ValueError(value)
            return value

    app = new_app()
    app.router.register_pattern("size", OneOf("small", "large"), r"^[a-z]+$")
    app.router.add("/<a:size>", ["GET"], lambda request, a: ...)
    app.router.finalize()
    table = native_routes(app.router)
    assert table.get(b"/small", "GET")[2] == {"a": "small"} and table.get(b"/other", "GET") is None


@pytest.mark.parametrize("types", ["a function called ext", "the ext function under another name", "ext for one method",
                                   "int after the route", "int with another function", "path and back",
                                   "an expression with a choice", "another kind of parameter for one method"])
def test_types_of_the_application_beside_the_built_in_ones(types):
    def ext(value):
        if not value.isalpha():
            raise ValueError(value)
        return value

    def add(path, method="GET"):
        router.add(path, [method], lambda request, **params: ..., name=path + method)

    router = new_app().router
    if types == "a function called ext":  # the generated source calls it for <name:ext> too
        router.register_pattern("word", ext, r"^[a-z]+$")
        add("/a/<b:ext>")
    elif types == "the ext function under another name":
        router.register_pattern("file", patterns.ext, r"^.+[.].+$")
        add("/a/<b:file>")
    elif types == "ext for one method":
        add("/a/<b:ext>", "POST")
        router.register_pattern("ext", str.upper, r"^.+$")
        add("/a/<b:ext>")
    elif types == "int after the route":
        add("/a/<b:int>/<c:path>")
        router.register_pattern("int", int, r"^[1-5]$")
    elif types == "int with another function":
        router.register_pattern("int", str, patterns.REGEX_TYPES["int"][1])
        add("/a/<b:int>/<c:path>")
    elif types == "another kind of parameter for one method":
        class Twice(patterns.ParamInfo):
            def process(self, params, value):
                params[self.name] = params[self.name + "2"] = value

        def split(value):
            return tuple(value.split("."))

        router.register_pattern("words", split, r"^.+$", Twice)
        add("/a/<b:words>")
        router.register_pattern("words", split, r"^.+$")
        add("/a/<b:words>", "POST")
    elif types == "path and back":  # the group keeps the first expression
        add("/a/<b:path>")
        router.register_pattern("path", str, r"^[a-z/]*$")
        router.finalize()
        router.reset()
        router.register_pattern("path", *patterns.REGEX_TYPES["path"])
    else:
        add("/c/<a:(d)|/a>/<b:path>")  # /c/d..., or /a/<b:path>
    add("/<all:path>")
    router.finalize()
    table = native_routes(router)
    for path in ("/a/b", "/a/b.c", "/a/7/b", "/a/5/b", "/a/", "/x/a"):
        for method in ("GET", "POST"):
            assert table.get(path.encode(), method) in (None, outcome(router, path, method)), (path, method)


def test_a_router_that_reads_the_host_has_no_native_routes():
    router = make(("/a", {"host": "one.example"}), ("/b", {}))
    assert native_routes(router).get(b"/b", "GET") is None


@pytest.mark.parametrize("seed", range(4))
def test_random_tables(seed):
    choose = random.Random(seed)
    literals = ["a", "b", "me", "1"]
    types = ["", "", "", ":int", ":int", ":float", ":slug", ":alpha", ":strorempty", ":ext", ":ext=js|css",
             ":ext=min.js", "=int:ext", ":path", ":path", ":path", ":[a-z]{2}", ":[a-z/]+"]
    segments = [*literals, "0", "-1", "1_0", "", "x.js", "x.min.js", "1.css", ".js", "X.JS", "1.5", "ab", "\u00e9",
                "%31", "2020-01-02"]
    answered = spanning = 0
    for _ in range(60):
        app = new_app()
        for index in range(choose.randint(1, 12)):
            path = "/".join(choose.choice(literals) if choose.random() < .5 else f"<p{part}{choose.choice(types)}>"
                            for part in range(choose.randint(0, 4)))
            try:
                app.router.add("/" + path + choose.choice(["", "", "/"]), choose.sample(["GET", "POST", "HEAD"], 2),
                               lambda request, **params: ..., name=str(index), strict_slashes=choose.random() < .2,
                               unquote=choose.random() < .3)
            except Exception:
                pass  # the same route twice
        try:
            app.router.finalize()
        except Exception:
            continue  # two parameters of one name in a route
        table = native_routes(app.router)
        paths = [route.path.split("/") for route in app.router.routes]
        for _ in range(60):
            path = "/" + "/".join(choose.choice(segments) if part.startswith("<") or choose.random() < .1 else part
                                  for part in choose.choice(paths)) + choose.choice(["", "", "/", "/a"])
            method = choose.choice(["GET", "POST", "HEAD", "OPTIONS"])
            found = table.get(path.encode(), method)
            if found is not None:
                expected = outcome(app.router, path, method)
                assert found == expected and list(map(type, found[2].values())) == \
                    list(map(type, expected[2].values())), (path, app.router.routes)
                assert list(found[2]) == list(expected[2])
                answered += 1
                spanning += ":path>" in found[0].path
    assert answered > 400 and spanning > 80


def test_a_table_goes_with_its_router():
    router = make(("/a/<b>", {}))
    router._native_table = native_routes(router)
    gone = weakref.ref(router)
    router.ctx.app.router = None
    del router
    gc.collect()
    assert gone() is None


def test_a_url_asked_for_again_is_not_matched_again():
    calls = []

    def costly(value):
        calls.append(value)
        return value.upper()

    def app_factory(name):
        app = OldmanServer(name, configure_logging=False)
        app.router.register_pattern("costly", costly, r"^[a-z]+$")

        @app.get("/<name:costly>")
        async def get(request, name):
            return text(name)
        return app

    async def ask(reader, writer):
        answers = []
        for path in ["/a"] * 5 + ["/b"] * 5 + ["/a"]:
            writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            answers.append((await read_response(reader))[2])
        return answers

    assert run("native_routes_again", ask, app_factory=app_factory) == [[b"A"] * 5 + [b"B"] * 5 + [b"A"]]
    assert calls == ["a", "b"]
