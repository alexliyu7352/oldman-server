"""The native route matcher (native/routes.hh) answers as the Python router does."""
from functools import partial
import gc
from itertools import count
import random
import time
import weakref

import pytest

from oldman_server import CORS, Blueprint, OldmanServer
from oldman_server.native.host import native_config
from oldman_server.native.routes import native_routes
from oldman_server.response import text
from oldman_server.router import Router
from oldman_server.routing import patterns

from test_sanic_http1 import read_response, run

numbers = count()


def new_app():
    return OldmanServer(f"native_routes_{next(numbers)}", configure_logging=False)


def make(*routes):
    app = new_app()
    for path, options in routes:
        app.router.add(path, handler=lambda request, **params: ...,
                       **{"methods": ["GET"], "name": path + str(options.get("methods")), **options})
    app.router.finalize()
    return app.router


def outcome(router, path, method, host=None):
    try:
        return router._get(path, method, host)
    except Exception as error:
        return type(error)


def compare(table, router, path, method="GET", host=None):
    """The table's answer, which is the router's; None where that is an error,
    and for a path that is not ASCII, has a line feed or begins with no slash."""
    found, expected = table.get(path.encode(), method, host), outcome(router, path, method, host)
    if found is None and method == "HEAD":  # as the host asks
        found = table.get(path.encode(), "GET", host)
    if found is None:
        assert isinstance(expected, type) or not path.isascii() or "\n" in path or path[:1] != "/", (path, method, host)
        return None
    assert found == expected, (path, method, host)
    assert list(found[2]) == list(expected[2]) and \
        list(map(type, found[2].values())) == list(map(type, expected[2].values())), (path, method, host)
    return found


def test_what_it_finds_and_what_it_leaves_to_python():
    router = make(("/", {}), ("/user/me", {}), ("/user/<id>", {}), ("/user/<id>", {"methods": ["POST"]}),
                  ("/user/<id>/posts", {}), ("/n/<n:int>", {}), ("/n/<n:str>", {}), ("/f/<f:float>/<u:uuid>", {}),
                  ("/file/<path:path>", {}), ("/x/<name:ext>", {}), ("/x/<name:ext=min.js|min.css>", {}),
                  ("/q/<text>", {"unquote": True}), ("/any/<text:strorempty>", {}), ("/r/<code:[a-z]+>", {}),
                  ("/r/<a:path>/<b:path>", {}), ("/v1.0/<n:int>/<path:path>/<name:ext>", {}), ("/x/<name:ext=js>/y", {}))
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
        "/user/7/": {"id": "7"}, "/file/a/": {"path": "a/"}, "/q/a%20b%zz%E4%B8%AD": {"text": "a b%zz\u4e2d"},
        "/q/%ffa%E4": {"text": "\ufffda\ufffd"},
        "/r/ab": {"code": "ab"}, "/r/A/b/c": {"a": "A", "b": "b/c"},
    }.items():
        assert compare(table, router, path)[2] == params, path
    assert str(compare(table, router, f"/f/1.5/{uuid}")[2]["u"]) == uuid
    assert compare(table, router, "/user/7", "POST")[0] is not compare(table, router, "/user/7")[0]
    for path, method in (("/user/7", "PUT"), ("/user//posts", "GET"), ("/file", "GET"), ("/file/a", "POST"),
                         ("/file/\u00e9", "GET"), ("/file/a\nb", "GET"), ("/user/\u00e9", "GET"), ("/r/", "GET"),
                         ("/v1x0/7/a/b.js", "GET"), ("/v1.0/7/b.js", "GET"), ("/v1.0/1_0/a/b.js", "GET"), ("/v1.0/7/a/b.JS", "GET"),
                         ("/none", "GET"), ("", "GET"), ("*", "OPTIONS"), ("/" + "a/" * 40, "GET")):
        assert compare(table, router, path, method) is None, path


def test_a_fixed_text_is_not_always_before_a_type():
    # Of the segments after <a>, those that no route ends with are first.
    router = make(("/<a>/b", {}), ("/<a>/b/<c>", {}), ("/<a>/<b:int>", {}), ("/<a>/<d>/c", {}))
    table = native_routes(router)
    assert compare(table, router, "/a/b/c")[2] == {"a": "a", "d": "b"}
    assert compare(table, router, "/a/b/x")[2] == {"a": "a", "c": "x"}
    assert compare(table, router, "/a/b")[2] == {"a": "a"}


def test_an_error_of_a_parameter_type_is_raised_as_in_python():
    def broken(value):
        raise RuntimeError(value)

    app = new_app()
    app.router.register_pattern("broken", broken, r"^.*$")
    app.router.add("/<a:broken>", ["GET"], lambda request, a: ...)
    app.router.finalize()
    # The router, asked next, raises it.
    assert native_routes(app.router).get(b"/x", "GET", None) is None
    with pytest.raises(RuntimeError, match="^x$"):
        app.router.get("/x", "GET", None)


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
    assert compare(table, app.router, "/small")[2] == {"a": "small"} and compare(table, app.router, "/other") is None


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
            compare(table, router, path, method)


def test_routes_of_a_host():
    router = make(("/a", {"host": "one.example"}), ("/a", {"host": "two.example", "methods": ["POST"]}), ("/b", {}),
                  ("/<x:int>", {"host": "one.example"}), ("/<x:path>/end", {"host": ["one.example", "two.example"]}),
                  ("/c/<x>", {"host": "two.example"}), ("/c/<x:path>", {}))
    table = native_routes(router)
    answered = [(path, method, host) for path in ("/a", "/b", "/7", "/7/", "/x/y/end", "/c/d", "/a/")
                for method in ("GET", "POST") for host in ("one.example", "two.example", "x", None)
                if compare(table, router, path, method, host)]
    assert ("/a", "GET", "one.example") in answered and ("/a", "GET", "two.example") not in answered
    assert ("/7/", "GET", "one.example") in answered and ("/7", "GET", None) not in answered
    assert ("/x/y/end", "GET", "two.example") in answered and ("/b", "GET", "x") in answered
    assert len(answered) == 13


EXPRESSIONS = {  # and what they match
    r"[a-z]+\d+": ["ab12", "x1"], r"[a-z]+\d": ["ab1", "z9"], r"(?P<x>\d+)-\w+": ["12-ab", "1-_"], r"\w+(?:-\w+)*": ["how-to-1", "a"],
    r"[^/]{2,4}": ["ab", "a.b!"], r"(?i:ab|cd)\d?": ["aB1", "CD"], r"(?!ab)\w+": ["ba", "aab"], r"\S*?1": ["1", "a11"],
    r"(?:a|ab)(?:c|bcd)": ["abcd", "abc", "ac"], r"a*+b": ["aab", "b"], r"(?>a+)b": ["aab"], r"(?P<x>a|b)?c": ["ac", "c"],
    r"[\w.-]+@[\w.]+": ["a.b@c.d"], r"(?:a?b?){2}": ["abab", "ba", "a"], r"\d{4}-\d{2}": ["2024-05"], r"(?s:.)": ["x", "!"],
    r"[^\W\d]+": ["ab_"], r"x|yy|z*": ["x", "yy", "zz"], r"(a)\1": ["aa"], r"\bab\b": ["ab"], r"(?:\w*x*)*!": ["axx!", "!"],
    r"(?a:\w)\W": ["a!"], r"\x41[\x42-\x44]": ["AB", "AD"], r"ab$": ["ab"], r"(?x: a b )": ["ab"], r"a{,2}?b{2,}": ["aabbb", "bb"],
}


@pytest.mark.parametrize("expression", EXPRESSIONS)
def test_expressions_mean_what_they_mean_in_python(expression):
    choose = random.Random(expression)
    pieces = [*EXPRESSIONS[expression], *"abcxyz1290-_.@! ABCD%", "/", ""]
    answered = 0
    for route in "/r/<x:EXPR>", "/r/<x:EXPR>/7", "/r/a/<p:path>/<x:EXPR>", "/r/<x:EXPR>/<p:path>/<q:path>":
        router = make((route.replace("EXPR", expression), {}))
        table = native_routes(router)
        before, after = route[1:].replace("<p:path>", "b").replace("<q:path>", "c").split("<x:EXPR>")
        for _ in range(300):
            text = choose.choice(EXPRESSIONS[expression])
            if choose.random() < .6:
                at = choose.randint(0, len(text))
                text = text[:at] + choose.choice(pieces) + text[at + choose.randint(0, 1):]
            answered += compare(table, router, f"/{before}{text}{after}") is not None
    assert answered > 200


def test_what_takes_an_expression_long_is_left_to_python():
    router = make((r"/<x:(?:a+)+b>", {}), (r"/<x:\bcc*\b>", {}), ("/<x:path>/d", {}))
    table = native_routes(router)
    assert compare(table, router, "/aab") and compare(table, router, "/cc") and compare(table, router, "/aa/d")
    for path in "/" + "a" * 18 + "!b", "/" + "c" * 300:
        assert table.get(path.encode(), "GET", None) is None
    assert outcome(router, "/" + "c" * 300, "GET")[2] == {"x": "c" * 300}


@pytest.mark.parametrize("long", ["(?:a+)+b", "(?:a|aa)+b", "(?:a+?)+?b"])
def test_what_was_left_is_not_taken_for_no_match(long):
    router = make((f"/<x:{long}|a+c>", {}), ("/<y:path>", {}))
    path = "/" + "a" * 18 + "c"
    assert native_routes(router).get(path.encode(), "GET", None) is None
    assert outcome(router, path, "GET")[2] == {"x": path[1:]}


def test_what_is_too_deep_is_not_taken_for_no_match():
    router = make((r"/<x:(?:a-)+b>", {}), ("/<y:path>", {}))
    table = native_routes(router)
    assert compare(table, router, "/" + "a-" * 90 + "b")[2].keys() == {"x"}
    path = "/" + "a-" * 250 + "b"
    assert table.get(path.encode(), "GET", None) is None
    assert outcome(router, path, "GET")[2] == {"x": path[1:]}


@pytest.mark.parametrize("route", ["/<x:int>", "/<x:path>/end", r"/<x:[a-z/]+\d>"])
def test_slashes_at_the_end_take_no_time_each(route):
    table = native_routes(make((route, {})))
    started = time.thread_time()
    assert table.get(b"/a" + b"/" * 60000, "GET", None) is None
    assert time.thread_time() - started < .1


def test_a_long_path_stays_in_the_table():
    router = make((r"/a/<p:path>/<x:\d+-\w+>", {}), ("/b/<p:path>/<n:int>/<q:path>", {}))
    table = native_routes(router)
    for path in "/a" + "/b" * 3000 + "/1-a", "/a" + "/1-a" * 2000, "/b" + "/b" * 3000 + "/7/a":
        assert compare(table, router, path)


@pytest.mark.parametrize("seed", range(4))
def test_random_tables(seed):
    choose = random.Random(seed)
    literals = ["a", "b", "me", "1"]
    types = ["", "", "", ":int", ":int", ":float", ":slug", ":alpha", ":strorempty", ":ext", ":ext=js|css",
             ":ext=min.js", "=int:ext", ":path", ":path", ":path", ":[a-z]{2}", ":[a-z/]+", ":(?P<N>\\d+)-[a-z]+",
             ":a|b", ":upper"]
    segments = [*literals, "0", "-1", "1_0", "", "x.js", "x.min.js", "1.css", ".js", "X.JS", "1.5", "ab", "\u00e9",
                "%31", "2020-01-02", "7-ab"]
    hosts = [None, None, "one.example", "two.example"]
    answered = spanning = 0
    for _ in range(60):
        app = new_app()
        app.router.register_pattern("upper", str.upper, r"^[a-z]+$|^1$")
        hosted = choose.random() < .2
        for index in range(choose.randint(1, 12)):
            path = "/".join(choose.choice(literals) if choose.random() < .5
                            else f"<p{part}{choose.choice(types).replace('N', f'p{part}')}>"
                            for part in range(choose.randint(0, 4)))
            try:
                app.router.add("/" + path + choose.choice(["", "", "/"]), choose.sample(["GET", "POST", "HEAD"], 2),
                               lambda request, **params: ..., name=str(index), strict_slashes=choose.random() < .2,
                               unquote=choose.random() < .3, host=choose.choice(hosts) if hosted else None)
            except Exception:
                pass  # the same route twice
        try:
            app.router.finalize()
        except Exception:
            continue  # two parameters of one name in a route
        table = native_routes(app.router, choose.choice([0, 2, 4096]))
        paths = [route.path.split("/") for route in app.router.routes]
        for _ in range(60):
            path = "/" + "/".join(choose.choice(segments) if part.startswith("<") or choose.random() < .1 else part
                                  for part in choose.choice(paths)) + choose.choice(["", "", "/", "/a"])
            found = compare(table, app.router, path, choose.choice(["GET", "POST", "HEAD", "OPTIONS"]),
                            choose.choice(hosts) if hosted else None)
            if found:
                answered += 1
                spanning += ":path>" in found[0].path
    assert answered > 600 and spanning > 120


def test_a_table_goes_with_its_router():
    router = make(("/a/<b>", {}))
    router._native_table = native_routes(router)
    gone = weakref.ref(router)
    router.ctx.app.router = None
    del router
    gc.collect()
    assert gone() is None


def costly(calls):
    def costly(value):
        calls.append(value)
        if value == "no":
            raise ValueError(value)
        return value.upper()
    return costly


def table_of_costly(size, **options):
    calls, app = [], new_app()
    app.router.register_pattern("costly", costly(calls), r"^[a-z]+$")
    app.router.add("/<name:costly>", ["GET", "POST"], lambda request, name: ..., **options)
    app.router.add("/<name:costly>/<rest:path>", ["GET"], lambda request, name, rest: ..., **options)
    app.router.finalize()
    table = native_routes(app.router, size)

    def asked(*paths, method="GET", host=None):
        calls.clear()
        for path in paths:
            found = table.get(path.encode(), method, host)
            assert found is None or found[2]["name"] == path.split("/")[1].upper()
        return calls[:]
    return asked


def test_the_paths_asked_for_last_are_remembered():
    asked = table_of_costly(2)
    assert asked("/a", "/a", "/b", "/a", "/b") == ["a", "b"]
    assert asked("/c", "/c", "/b", "/a", "/c") == ["c", "a", "c"]  # each the third of two
    assert asked("/no", "/no") == ["no", "no"]  # an answer only
    assert asked("/c/x", "/c/x", "/c/y") == ["c", "c"]


def test_a_path_is_remembered_for_its_method_and_host():
    asked = table_of_costly(8, host=["one.example", "two.example"])
    assert asked("/a", "/a", host="one.example") == ["a"]
    assert asked("/a", "/a", host="two.example") == ["a"]
    assert asked("/a", "/a", host="one.example", method="POST") == ["a"]
    assert asked("/a", host="one.example") == asked("/a", host="two.example") == []


def test_nothing_is_remembered():
    assert table_of_costly(0)("/a", "/a") == ["a", "a"]
    assert table_of_costly(8, cache_match=False)("/a", "/a", "/a/b", "/a/b") == ["a"] * 4


def test_a_route_that_is_not_kept_after_one_that_would_be():
    first, second, app = [], [], new_app()
    app.router.register_pattern("second", costly(second), r"^[a-z]+$")

    def number(value):
        first.append(value)
        return int(value)

    app.router.register_pattern("first", number, r"^[a-z]+$")
    app.router.add("/<a:first>", ["GET"], lambda request, a: ...)
    app.router.add("/<b:second>", ["GET"], lambda request, b: ..., cache_match=False)
    app.router.finalize()
    table = native_routes(app.router)
    assert [table.get(b"/x", "GET", None)[2] for _ in range(2)] == [{"b": "X"}] * 2
    assert first == second == ["x", "x"]


@pytest.mark.parametrize("how", ["route", "add_route", "get", "blueprint", "websocket"])
def test_the_option_of_a_route(how):
    app = new_app()

    async def handler(request, ws=None, x=None):
        return text("x")

    if how == "blueprint":
        blueprint = Blueprint("native_routes")
        blueprint.get("/<x>", cache_match=False)(handler)
        blueprint.get("/a/<x>")(handler)
        app.blueprint(blueprint)
    elif how == "add_route":
        app.add_route(handler, "/<x>", cache_match=False)
        app.add_route(handler, "/a/<x>", name="other")
    else:
        getattr(app, how)("/<x>", cache_match=False)(handler)
        getattr(app, how)("/a/<x>", name="other")(handler)
    app.router.finalize()
    assert {route.path: route.extra.cache_match for route in app.router.routes} == {"<x:str>": False, "a/<x:str>": True}


def test_a_long_path_is_not_remembered():
    asked = table_of_costly(8)
    assert asked("/a/" + "b" * 1100, "/a/" + "b" * 1100) == ["a", "a"]


def test_an_expression_for_python_is_not_remembered():
    # A cached answer would be the very same tuple.
    router = make((r"/<x:\bab\b>", {}))
    table = native_routes(router)
    assert table.get(b"/ab", "GET", None) is not table.get(b"/ab", "GET", None)


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("routes", [["/"], ["/<x:strorempty>"], ["/a/"], ["/", "/a//"], ["/<x:path>"],
                                    ["/<x:strorempty>/b"], [r"/<x:\w*>"]])
def test_paths_of_slashes(routes, strict):
    router = make(*((route, {"strict_slashes": strict}) for route in routes))
    table = native_routes(router)
    assert any([compare(table, router, path) for path in ("/", "//", "///", "////", "/a/", "/a//", "/a///", "//b", "///b")])


def test_what_the_types_do_while_a_path_is_looked_for():
    """They run Python, which may ask the table itself."""
    def again(value):
        if value == "a":
            for path in (b"/b", b"/c", b"/d", b"/a/x"):
                table.get(path, "GET", None)
        return value

    app = new_app()
    app.router.register_pattern("again", again, r"^[a-z]+$")
    app.router.add("/<name:again>", ["GET"], lambda request, name: ...)
    app.router.finalize()
    table = native_routes(app.router, 1)
    for path in ("/a", "/b", "/a", "/a", "/d"):
        assert table.get(path.encode(), "GET", None)[2] == {"name": path[1:]}


def test_a_url_asked_for_again_is_not_matched_again():
    calls = []

    def app_factory(name, **settings):
        app = OldmanServer(name, configure_logging=False)
        app.config.update(settings)
        app.router.register_pattern("costly", costly(calls), r"^[a-z]+$")

        @app.get("/<name:costly>")
        async def handler(request, name):
            return text(name)
        return app

    async def ask(reader, writer):
        answers = []
        for path in ["/a"] * 5 + ["/b"] * 5 + ["/a"]:
            writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            answers.append((await read_response(reader))[2])
        return answers

    expected = [[b"A"] * 5 + [b"B"] * 5 + [b"A"]]
    assert run("native_routes_again", ask, app_factory=app_factory) == expected
    assert calls == ["a", "b"]
    calls.clear()
    assert run("native_routes_each", ask, app_factory=partial(app_factory, NATIVE_ROUTE_CACHE_SIZE=0)) == expected
    assert calls == ["a"] * 5 + ["b"] * 5 + ["a"]


@pytest.mark.parametrize("size", [-1, None, "many", 1.5])
def test_a_cache_size_that_is_none(size):
    def app_factory(name):
        app = OldmanServer(name, configure_logging=False)
        app.config.NATIVE_ROUTE_CACHE_SIZE = size
        app.get("/")(lambda request: text("x"))
        return app

    with pytest.raises(ValueError, match="NATIVE_ROUTE_CACHE_SIZE"):
        run(f"native_routes_size_{next(numbers)}", app_factory=app_factory)
    # Before anything listens: create_server() makes the table when it is asked.
    with pytest.raises(ValueError, match="NATIVE_ROUTE_CACHE_SIZE"):
        native_config(app_factory(f"native_routes_size_{next(numbers)}"))


@pytest.mark.parametrize("how", ["int", "a query", "a full URL", "headers read before routing", "a host", "preflight"])
def test_ordinary_requests_do_not_ask_the_python_router(monkeypatch, how):
    asked = []

    def app_factory(name):
        app = OldmanServer(name, configure_logging=False)

        @app.get("/<n:int>", host="x" if how == "a host" else None, cors=CORS(origins="*") if how == "preflight" else None)
        async def handler(request, n):
            return text(str(n))
        if how == "headers read before routing":
            @app.on_request
            async def read(request):
                request.headers.get("x-id")

            @app.rewrite_path
            def rewrite(request):
                assert request.headers["host"] == "x"
        return app

    async def ask(reader, writer):
        # (Replaced before the start, the router would not be the standard one.)
        monkeypatch.setattr(Router, "resolve", lambda *args, **kwargs: asked.append(kwargs))
        answers = []
        for n in range(3):
            head = f"GET /{n} HTTP/1.1\r\nHost: x\r\n"
            if how == "a query":
                head = f"GET /{n}?a=/x?y HTTP/1.1\r\nHost: x\r\n"
            elif how == "a full URL":
                head = f"GET http://x/{n}?a HTTP/1.1\r\nHost: x\r\n"
            elif how == "preflight":
                head = f"OPTIONS /{n} HTTP/1.1\r\nHost: x\r\nOrigin: http://o\r\nAccess-Control-Request-Method: GET\r\n"
            writer.write((head + "\r\n").encode())
            answers.append((await read_response(reader))[::2])
        return answers

    expected = [(204, b"")] * 3 if how == "preflight" else [(200, b"%d" % n) for n in range(3)]
    assert run(f"native_routes_ordinary_{next(numbers)}", ask, app_factory=app_factory) == [expected]
    assert not asked


def test_a_preflight_for_a_method_that_is_no_text():
    def app_factory(name):
        app = OldmanServer(name, configure_logging=False)
        app.get("/<n:int>", cors=CORS(origins="*"))(lambda request, n: text("x"))
        return app

    async def ask(reader, writer):
        writer.write(b"OPTIONS /1 HTTP/1.1\r\nHost: x\r\nOrigin: http://o\r\nAccess-Control-Request-Method: G\xffT\r\n\r\n")
        status, headers, _ = await read_response(reader)
        return status, "access-control-allow-methods" in {name.lower() for name, _ in headers}

    # Not answered as a preflight: as any OPTIONS request.
    assert run("native_routes_no_method", ask, app_factory=app_factory) == [(204, False)]
