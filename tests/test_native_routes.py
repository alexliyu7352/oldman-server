"""The native route matcher (native/routes.hh) answers as the Python router does."""
from functools import partial
import gc
from itertools import count
import random
import time
from uuid import UUID
import weakref

import pytest

from oldman_server import CORS, Blueprint, OldmanServer
from oldman_server.compat import Header
from oldman_server.exceptions import BadURL, NotFound, ServerError
from oldman_server.native.host import native_config
from oldman_server.native.routes import native_routes
from oldman_server.request import Request
from oldman_server.response import text
from oldman_server.router import Router
from oldman_server.routing import Route, patterns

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
        return error


def compare(table, router, path, method="GET", host=None):
    """The table's answer, which is the router's; None where that is an error,
    and for a path that is not ASCII, has a line feed or begins with no slash."""
    found = table.get(path.encode(), method, host, method == "HEAD")  # as the host asks
    expected = outcome(router, path, method, host)
    compare_request(table, router, path, method, host, found)
    if type(found) is str:  # no route
        assert type(expected) is NotFound and str(expected) == f"Requested URL {found} not found", (path, method, host)
        return None
    if found is None:
        assert isinstance(expected, Exception) or not path.isascii() or "\n" in path or path[:1] != "/", (path, method, host)
        return None
    assert found == expected, (path, method, host)
    assert same_parameters(found[2], expected[2]), (path, method, host)
    return found


def same_parameters(one, other):
    return one == other and list(one) == list(other) and \
        list(map(type, one.values())) == list(map(type, other.values()))


def new_request(router, path, method="GET", host=None, rewritten=False):
    """None when there is no such request."""
    headers = Header({"host": host} if host else {})
    try:
        request = Request(b"/" if rewritten else path.encode(), headers, "1.1", method, None, router.ctx.app)
        if rewritten:
            request._set_path(path)
    except (BadURL, ServerError):
        return None
    return request if request.path == path else None  # (or it has a query or a fragment)


def compare_request(table, router, path, method, host, found):
    """What route() makes of such a request is what get() found."""
    for rewritten in False, True:
        request = new_request(router, path, method, host, rewritten)
        if request is None:
            continue
        case, error = (path, method, host, rewritten), None
        try:
            handler = table.route(request)
        except NotFound as raised:
            handler, error = None, str(raised)
        assert error == (f"Requested URL {found} not found" if type(found) is str else None), case
        route, *others = found if type(found) is tuple else (None, None, {})
        assert [request.route, handler] == [route, others[0]] and same_parameters(request.match_info, others[1]), case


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
    r"(?:a|ab)(?:c|bcd)": ["abcd", "abc", "ac"], r"a*+b": ["aab", "b"], r"(?:a|ab){2}+": ["aa", "aab"], r"(?>a+)b": ["aab"], r"(?P<x>a|b)?c": ["ac", "c"],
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


@pytest.mark.parametrize("expression, text", [
    (r"\bcc*\b", "c" * 300),
    # What takes many steps, or calls one inside another, is not taken for no match.
    ("(?:a+)+b|a+c", "a" * 18 + "c"), ("(?:a|aa)+b|a+c", "a" * 18 + "c"), ("(?:a+?)+?b|a+c", "a" * 18 + "c"),
    ("(?:a-)+b", "a-" * 90 + "b"), ("(?:a-)+b", "a-" * 250 + "b"),
])
def test_expressions_that_python_matches(expression, text):
    router = make((f"/<x:{expression}>", {}), ("/<y:path>", {}))
    table = native_routes(router)
    assert compare(table, router, "/" + text)[2] == {"x": text}
    assert compare(table, router, "/" + text + "!")[2] == {"y": text + "!"}


class Asked:
    """A compiled expression that writes down what it is asked."""

    def __init__(self, pattern, texts):
        self.pattern, self.flags, self.groupindex = pattern.pattern, pattern.flags, pattern.groupindex
        self._match, self._texts = pattern.match, texts

    def match(self, text):
        self._texts.append(text)
        return self._match(text)


@pytest.mark.parametrize("expression, texts, python", [
    (r"[a-z]+\d", ["ab1", "a" * 5000, "a" * 5000 + "1"], []),
    ("(?:a+)+b|a+c", ["aab", "a" * 18 + "c"], ["a" * 18 + "c"]),
    ("(?:a-)+b", ["a-" * 90 + "b", "a-" * 250 + "b"], ["a-" * 250 + "b"]),
    (r"\w+\b", ["ab"], ["ab"]),
])
def test_when_python_is_asked_about_an_expression(expression, texts, python):
    router, asked = make((f"/<x:{expression}>", {})), []
    router._matchers = [Asked(pattern, asked) for pattern in router.matchers]
    table = native_routes(router)
    for text in texts:
        table.get(f"/{text}".encode(), "GET", None)
    assert [text.strip("/") for text in asked] == python


def test_a_type_that_does_not_fit_before_a_group_that_is_not_there():
    router = new_app().router
    router.register_pattern("digits", str, r"^\d+$")
    router.register_pattern("path", str, r"^[a-z./]+$")
    for path in "/<n:digits>/<x:(a)|b>/<p:path>", "/<s:str>/<p:path>":
        router.add(path, ["GET"], lambda request, **params: ...)
    router.finalize()
    table = native_routes(router)
    assert compare(table, router, "/s/a/x")[2] == {"s": "s", "p": "a/x"}


def test_a_file_name_that_does_not_fit_before_a_group_that_is_not_there():
    # "|" divides the route's expression: "/a/7.y/a" fits with nothing for <g>.
    router = make(("/<p:path>/<f:ext=js>/<x:(a)|b>/<g=float:ext>", {}), ("/<s:str>/<p:path>", {}))
    table = native_routes(router)
    assert compare(table, router, "/s/7.y/a")[2] == {"s": "s", "p": "7.y/a"}
    assert compare(table, router, "/s/7.js/a") is None


def test_head_of_a_websocket():
    def socket(request, ws): ...

    socket.is_websocket = True
    app = new_app()
    app.router.add("/ws", ["GET"], socket)
    app.router.add("/ws/<n:int>", ["GET"], socket)
    app.router.add("/ws/x", ["GET"], lambda request: ...)
    app.router.finalize()
    table = native_routes(app.router)
    for path in b"/ws", b"/ws/1":
        assert table.get(path, "HEAD", None, True) is None and table.get(path, "GET", None)
    assert table.get(b"/ws/x", "HEAD", None, True)


def test_a_route_with_more_segments_than_a_table_takes():
    router = make(("/a", {}), ("/x" * 33 + "/<n:int>", {}))
    table = native_routes(router)
    for path in "/a", "/x" * 33 + "/1", "/none":
        for method in "GET", "HEAD", "PUT":
            assert table.get(path.encode(), method, None, method == "HEAD") is None


def test_requests_that_the_python_router_answers():
    def app_factory(name):
        app = OldmanServer(name, configure_logging=False)

        async def handler(request, **params):
            return text(f"{request.route.path} {params} {request.match_info}")
        app.add_route(handler, "/x" * 33 + "/<n:int>", name="long")  # so the table takes none
        app.add_route(handler, "/n/<a>", name="short")
        app.add_route(handler, "/f", name="fixed")
        return app

    async def ask(reader, writer):
        answers = []
        for path in "/n/a", "/f", "/x" * 33 + "/3", "/none":
            writer.write(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            answers.append((await read_response(reader))[::2])
        return answers
    answers, = run(f"native_routes_python_{next(numbers)}", ask, app_factory=app_factory)
    assert answers[:3] == [(200, b"n/<a:str> {'a': 'a'} {'a': 'a'}"), (200, b"f {} {}"),
                           (200, b"x/" * 33 + b"<n:int> {'n': 3} {'n': 3}")]
    assert answers[3][0] == 404


def test_a_path_without_a_route():
    router = make(("/a/b", {}), ("/a/<n:int>/c", {}), ("/<p:path>/<n:int>", {"methods": ["POST"]}), ("/end/", {}))
    table = native_routes(router)
    for path, no_route in {"/": "", "/x": "/x", "/x/": "/x", "/x///": "/x", "/a/x/c?y": "/a/x/c"}.items():
        for method in "GET", "POST", "HEAD", "OPTIONS":
            compare(table, router, path.partition("?")[0], method)
        assert table.get(path.encode(), "GET", None) == no_route
        assert table.get(path.encode(), "PUT", None) == no_route  # that no route has
    # The router says which methods there are.
    for path in b"/a/b", b"/a/b/", b"/end/":
        assert table.get(path, "POST", None) is None
    assert table.get(b"/x/1", "GET", None) is None and table.get(b"/x/1", "POST", None)


@pytest.mark.parametrize("route", ["/<x:int>", "/<x:path>/end", r"/<x:[a-z/]+\d>"])
def test_slashes_at_the_end_take_no_time_each(route):
    table = native_routes(make((route, {})))
    started = time.thread_time()
    assert table.get(b"/a" + b"/" * 60000, "GET", None) == "/a"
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


def test_another_handler_in_the_place_of_a_routes():
    router = make(("/a", {}), ("/b/<n:int>", {}))
    table = native_routes(router)
    for path in "/a", "/b/1":
        before = compare(table, router, path)
        before[0].handler = handler = lambda request, **params: ...
        assert compare(table, router, path)[1] is compare(table, router, path)[1] is handler is not before[1]


def test_another_handler_in_the_place_of_a_remembered_routes():
    app, calls = new_app(), []
    app.router.register_pattern("costly", costly(calls), r"^[a-z]+$")
    app.router.add("/<name:costly>", ["GET"], lambda request, name: ...)
    app.router.finalize()
    table = native_routes(app.router)
    compare(table, app.router, "/a")
    app.router.routes[0].handler = handler = lambda request, **params: ...
    calls.clear()
    assert table.route(new_request(app.router, "/a")) is handler and calls == []


def test_a_uuid_with_any_character_at_any_place():
    router = make(("/<u:uuid>", {}))
    table, text = native_routes(router), "12345678-1234-5678-9abc-def012345678"
    for at in range(len(text)):
        for character in "0f9aAF-gG:@`{% ":
            compare(table, router, f"/{text[:at]}{character}{text[at + 1:]}")
    made, again = (table.get(f"/{text}".encode(), "GET", None)[2]["u"] for _ in range(2))
    assert made is not again  # what the class itself has been called for is kept
    assert (made.int, made.is_safe, str(made), hash(made)) == (UUID(text).int, UUID(text).is_safe, text, hash(UUID(text)))


def test_a_text_that_takes_its_name_away_while_it_is_decoded():
    class Text(str):
        def __contains__(self, other):
            held[-1].clear()
            return str.__contains__(self, other)

    class Info(patterns.ParamInfo):
        def process(self, params, value):
            held[:] = [params]
            params["".join(["more", value[0]])] = Text("%41\u00e9")
    held, app = [], new_app()
    app.router.register_pattern("own", lambda value: (value,), r"^[a-z]+$", Info)
    app.router.add("/<name:own>", ["GET"], lambda request, **params: ..., unquote=True)
    app.router.finalize()
    table = native_routes(app.router, 0)
    for name in ("a", "b", "c") * 200:
        assert table.get(f"/{name}".encode(), "GET", None)[2] == {"more" + name: "A\u00e9"}


@pytest.mark.parametrize("path", ["/fixed", "/7", "/own/a"])
def test_what_a_request_gets_is_its_own(path):
    app = new_app()
    app.router.register_pattern("own", str.upper, r"^[a-z]+$")
    for route in "/fixed", "/<n:int>", "/own/<name:own>":
        app.router.add(route, ["GET"], lambda request, **params: ...)
    app.router.finalize()
    table = native_routes(app.router)
    first, second, third = (new_request(app.router, path) for _ in range(3))
    given, third._match_info = first.match_info, {"left": 1}
    assert table.route(first) and given == {}  # someone else has that dict
    expected = dict(first.match_info)
    first.match_info["more"] = 1
    for request in second, third, third:
        assert table.route(request)
        assert request.match_info == expected and request.match_info is not first.match_info
        request.match_info["more"] = 1  # (the one that is kept gave it, for the last)


def test_a_request_of_the_applications_own_type():
    class Own(Request):
        def _get_routing_host(self):
            return "one.example"
    app = new_app()
    app.router.add("/a", ["GET"], lambda request: ..., host="one.example")
    app.router.finalize()
    table = native_routes(app.router)
    request = Own(b"/a", Header({"host": "two.example"}), "1.1", "GET", None, app)
    assert table.route(request) is request.route.handler
    for other in None, app, Request:
        with pytest.raises(TypeError):
            table.route(other)


@pytest.mark.parametrize("automatic", [False, True])
def test_a_head_request_as_the_application_has_it(automatic):
    router = make(("/a", {}), ("/b/<n:int>", {}))
    router.ctx.app.config.HTTP_AUTO_HEAD = automatic
    table = native_routes(router)
    for path in "/a", "/b/1":
        request = new_request(router, path, "HEAD")
        assert (table.route(request) is not None) is automatic is (request.route is not None)


@pytest.mark.parametrize("where", ["cast", "process"])
def test_a_type_that_fails_leaves_the_request_as_it_was(where):
    def fails(value):
        if where == "cast":
            raise KeyError(value)
        return value,

    class Info(patterns.ParamInfo):
        def process(self, params, value):
            params[self.name] = params["more"] = 1
            raise KeyError(value)
    app = new_app()
    app.router.register_pattern("fails", fails, r"^[a-z]+$", Info)
    app.router.add("/<n:int>/<name:fails>", ["GET"], lambda request, **params: ...)
    app.router.finalize()
    request = new_request(app.router, "/1/a")
    assert native_routes(app.router).route(request) is None
    assert request.route is None and request.match_info == {}


@pytest.mark.parametrize("how", ["property", "getattribute", "slot"])
def test_a_route_that_says_itself_what_its_handler_is(how):
    def other(request):
        ...
    if how == "property":
        class Own(Route):
            handler = property(lambda self: other, lambda self, value: None)
    elif how == "getattribute":
        class Own(Route):
            def __getattribute__(self, name):
                return other if name == "handler" else super().__getattribute__(name)
    else:
        class Own(Route):
            ...

        class Another:
            __slots__ = "handler",
    app = new_app()
    app.router.route_class = Own
    app.router.add("/a", ["GET"], lambda request: ...)
    app.router.finalize()
    if how == "slot":  # is none of the route's
        Own.handler = Another.handler
    request = new_request(app.router, "/a")
    assert native_routes(app.router).route(request) is (other if how != "slot" else None)


def test_a_path_with_what_ends_a_parameter():
    # The router makes one part of "b>/c", and so never finds it.
    router = make(("/a/b%3E/c", {}), ("/a/<x>", {}))
    table = native_routes(router)
    for path in "/a/b%3E/c", "/a/b>/c", "/a/b":
        compare(table, router, path)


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
            found = table.get(path.encode(), method, host, method == "HEAD")
            assert type(found) is not tuple or found[2]["name"] == path.split("/")[1].upper()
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
    # Whatever else a client says is one host: none of the routes'.
    app = new_app()
    calls = []
    app.router.register_pattern("costly", costly(calls), r"^[a-z]+$")
    app.router.add("/<name:costly>", ["GET"], lambda request, name: ...)
    app.router.add("/a", ["GET"], lambda request: ..., host="one.example")
    app.router.finalize()
    table = native_routes(app.router)
    assert all(table.get(b"/b", "GET", host) for host in ("x", "y" * 9000, "\udcff", None, "one.example"))
    assert calls == ["b", "b"]


def test_a_head_request_asks_no_more_than_a_get_request():
    asked = table_of_costly(8)
    assert asked("/a", "/a", "/a", method="HEAD") == ["a"]
    assert asked("/no", method="HEAD") == ["no"]


def test_nothing_is_remembered():
    assert table_of_costly(0)("/a", "/a") == ["a", "a"]
    assert table_of_costly(8, cache_match=False)("/a", "/a", "/a/b", "/a/b") == ["a"] * 4


def test_a_route_that_is_not_kept_is_not_hidden_by_one_that_is():
    published, sections = [], []

    def article(value):
        if value not in published:
            raise ValueError(value)
        return value

    def section(value):
        sections.append(value)
        if value == "none":
            raise ValueError(value)
        return value

    app = new_app()
    app.router.register_pattern("published", article, r"^[a-z]+$")
    app.router.register_pattern("section", section, r"^[a-z]+$")
    app.router.add("/<s:section>/<a:published>", ["GET"], lambda request, s, a: ..., cache_match=False)
    app.router.add("/<s:section>/<rest:str>", ["GET"], lambda request, s, rest: ...)
    app.router.add("/<s:section>/<rest:str>/x", ["GET"], lambda request, s, rest: ...)
    app.router.add("/<all:path>", ["GET"], lambda request, all: ...)
    app.router.finalize()
    table = native_routes(app.router)

    def params(path):
        return compare(table, app.router, path)[2]
    assert params("/news/one") == params("/news/one") == {"s": "news", "rest": "one"}
    published.append("one")
    assert params("/news/one") == {"s": "news", "a": "one"}
    # Nor by one found after the first of its types has refused the path.
    assert params("/none/two") == {"all": "none/two"}
    sections.clear()
    assert table.get(b"/none/two", "GET", None)[2] == {"all": "none/two"} and sections


def test_a_route_that_is_not_kept_and_has_another_method():
    drafts = ["x"]

    def draft(value):
        if value not in drafts:
            raise ValueError(value)
        return value

    app = new_app()
    app.router.register_pattern("draft", draft, r"^[a-z]+$")
    app.router.register_pattern("upper", str.upper, r"^[a-z]+$")
    for method in "PUT", "DELETE":
        app.router.add("/<name:draft>/", [method], lambda request, name: ..., strict_slashes=True, cache_match=False)
    app.router.add("/<name:upper>/", ["GET"], lambda request, name: ..., strict_slashes=True)
    app.router.add("/<other:upper>", ["GET"], lambda request, other: ...)
    app.router.finalize()
    table = native_routes(app.router)
    # The draft's routes take the path, without GET: so it is the one without the slash.
    assert compare(table, app.router, "/x/")[2] == {"other": "X"}
    drafts.clear()
    assert compare(table, app.router, "/x/")[2] == {"name": "X"}


@pytest.mark.parametrize("kept", [True, False])
def test_a_route_after_one_that_would_be_kept(kept):
    first, second, app = [], [], new_app()
    app.router.register_pattern("second", costly(second), r"^[a-z]+$")

    def number(value):
        first.append(value)
        return int(value)

    app.router.register_pattern("first", number, r"^[a-z]+$")
    app.router.add("/<a:first>", ["GET"], lambda request, a: ...)
    app.router.add("/<b:second>", ["GET"], lambda request, b: ..., cache_match=kept)
    app.router.finalize()
    table = native_routes(app.router)
    assert [table.get(b"/x", "GET", None)[2] for _ in range(2)] == [{"b": "X"}] * 2
    assert first == second == ["x"] * (1 if kept else 2)


@pytest.mark.parametrize("how", ["route", "add_route", "get", "post", "put", "head", "options", "patch", "delete",
                                 "blueprint", "websocket", "add_websocket_route"])
def test_the_option_of_a_route(how):
    app = new_app()

    async def handler(request, ws=None, x=None):
        return text("x")

    if how == "blueprint":
        blueprint = Blueprint("native_routes")
        blueprint.get("/<x>", cache_match=False)(handler)
        blueprint.get("/a/<x>")(handler)
        app.blueprint(blueprint)
    elif how.startswith("add_"):
        getattr(app, how)(handler, "/<x>", cache_match=False)
        getattr(app, how)(handler, "/a/<x>", name="other")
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


@pytest.mark.parametrize("how", ["int", "a query", "a full URL", "HEAD", "no route", "no route with a slash", "headers read before routing",
                                 "a host", "preflight", "preflight for a host", "preflight for no route"])
def test_ordinary_requests_do_not_ask_the_python_router(monkeypatch, how):
    asked = []

    def app_factory(name):
        app = OldmanServer(name, configure_logging=False)

        @app.get("/<n:int>", host="x" if how.endswith("a host") else None, cors=CORS(origins="*") if "preflight" in how else None)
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
            elif how == "HEAD":
                head = f"HEAD /{n} HTTP/1.1\r\nHost: x\r\n"
            elif how.startswith("no route"):
                head = f"GET /{n}/x{'/' if 'slash' in how else ''} HTTP/1.1\r\nHost: x\r\n"
            elif "preflight" in how:
                path = f"/{n}/x" if "no route" in how else f"/{n}"
                head = f"OPTIONS {path} HTTP/1.1\r\nHost: x\r\nOrigin: http://o\r\nAccess-Control-Request-Method: GET\r\n"
            writer.write((head + "\r\n").encode())
            if how == "HEAD":
                assert b"\r\nContent-Length: 1\r\n" in (line := await reader.readuntil(b"\r\n\r\n"))
                answers.append((int(line.split()[1]), b""))
            else:
                status, headers, body = await read_response(reader)
                allowed = "access-control-allow-methods" in {name.lower() for name, _ in headers}
                answers.append((status, b"allowed" if allowed else body))
        return answers

    answers, = run(f"native_routes_ordinary_{next(numbers)}", ask, app_factory=app_factory)
    if "no route" in how:
        assert [status for status, _ in answers] == [404] * 3 and b"Requested URL /2/x not found" in answers[2][1]
    else:
        assert answers == ([(204, b"allowed")] * 3 if "preflight" in how else
                           [(200, b"" if how == "HEAD" else b"%d" % n) for n in range(3)])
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
