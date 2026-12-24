import uuid
from datetime import date
from itertools import permutations
from time import thread_time

import pytest

from oldman_server.routing import BaseRouter
from oldman_server.routing.exceptions import NoMethod, NotFound, RouteExists


@pytest.fixture
def handler():
    def handler(**kwargs):
        return list(kwargs.values())[0]

    return handler


class Router(BaseRouter):
    def get(self, path, method, extra=None):
        return self.resolve(path=path, method=method, extra=extra)


def test_add_route():
    router = Router()
    router.add("/foo/bar", lambda *args, **kwargs: ...)

    assert len(router.static_routes) == 1

    route = list(router.static_routes.values())[0]
    assert route.parts == ("foo", "bar")


def test_alternatice_delimiter():
    router = Router(delimiter=":")
    router.add("foo:bar", lambda *args, **kwargs: ...)

    assert len(router.static_routes) == 1

    route = list(router.static_routes.values())[0]
    assert route.parts == ("foo", "bar")


def test_add_duplicate_route_fails():
    router = Router()

    router.add("/foo/bar", lambda *args, **kwargs: ...)
    assert len(router.routes) == 1
    with pytest.raises(RouteExists):
        router.add("/foo/bar", lambda *args, **kwargs: ...)
    router.add("/foo/bar", lambda *args, **kwargs: ..., overwrite=True)
    assert len(router.routes) == 1

    router.add("/foo/<bar>", lambda *args, **kwargs: ...)
    assert len(router.routes) == 2
    with pytest.raises(RouteExists):
        router.add("/foo/<bar>", lambda *args, **kwargs: ...)
    router.add("/foo/<bar>", lambda *args, **kwargs: ..., overwrite=True)
    assert len(router.routes) == 2


def test_add_duplicate_route_alt_method():
    router = Router()
    router.add("/foo/bar", lambda *args, **kwargs: ...)
    router.add("/foo/bar", lambda *args, **kwargs: ..., methods=["ALT"])
    router.add("/foo/<bar>", lambda *args, **kwargs: ...)
    router.add("/foo/<bar:int>", lambda *args, **kwargs: ...)

    assert len(router.static_routes) == 1
    assert len(router.dynamic_routes) == 2

    static_handlers = list(router.static_routes.values())[0]
    assert len(static_handlers.routes) == 2

    for group in router.dynamic_routes.values():
        assert len(group.routes) == 1
        assert len(group.routes) == 1


def test_route_does_not_exist():
    router = Router()
    router.add("/foo", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get("/path/to/nothing", "BASE")


def test_method_does_not_exist():
    router = Router()
    router.add("/foo", handler)
    router.finalize()

    with pytest.raises(NoMethod):
        router.get("/foo", "XXXXXXX")


def test_cast_types_at_same_position(handler):
    router = Router()
    router.add("/foo/<bar>", handler)
    router.add("/foo/<bar:int>", handler)

    router.finalize()

    string_bar = router.get("/foo/something", "BASE")
    int_bar = router.get("/foo/111", "BASE")

    string_retval = string_bar[1](**string_bar[2])
    assert isinstance(string_retval, str)
    assert string_retval == "something"

    int_retval = int_bar[1](**int_bar[2])
    assert isinstance(int_retval, int)
    assert int_retval == 111


@pytest.mark.parametrize(
    "label,value,cast_type",
    (
        ("str", "foo_-", str),
        ("int", 11111, int),
        ("alpha", "ABCxyz", str),
        ("ymd", "2021-01-01", date),
        ("uuid", uuid.uuid4(), uuid.UUID),
        ("slug", "foo-bar", str),
    ),
)
def test_casting(handler, label, value, cast_type):
    router = Router()
    router.add("/<str:str>", handler)
    router.add("/<int:int>", handler)
    router.add("/<alpha:alpha>", handler)
    router.add("/<ymd:ymd>", handler)
    router.add("/<uuid:uuid>", handler)
    router.add("/<slug:slug>", handler)

    router.finalize()
    _, handler, params = router.get(f"/{value}", "BASE")
    retval = handler(**params)

    assert isinstance(retval, cast_type)
    assert label in params


def test_conditional_check_proper_compile(handler):
    router = Router()
    router.add("/<foo>/", handler, strict=True)

    with pytest.raises(RouteExists):
        router.add(
            "/<foo>/", handler, strict=True, requirements={"foo": "bar"}
        )
    router.finalize()

    assert router.finalized


@pytest.mark.parametrize(
    "param_name",
    (
        "fooBar",
        "foo_bar",
        "Foobar",
        "foobar1",
    ),
)
def test_use_param_name(handler, param_name):
    router = Router()
    path_part_with_param = f"<{param_name}>"
    path_part_with_param_as_string = f"<{param_name}:str>"
    router.add(f"/path/{path_part_with_param}", handler)
    route = list(router.routes)[0]
    assert ("path", path_part_with_param_as_string) == route.parts


@pytest.mark.parametrize(
    "param_name",
    (
        "fooBar",
        "foo_bar",
        "Foobar",
        "foobar1",
    ),
)
def test_use_param_name_with_casing(handler, param_name):
    router = Router()
    path_part_with_param = f"<{param_name}:str>"
    router.add(f"/path/{path_part_with_param}", handler)
    route = list(router.routes)[0]
    assert ("path", path_part_with_param) == route.parts


def test_use_route_contains_children(handler):
    router = Router()
    router.add("/foo/<foo_id>/bars_ids", handler)
    router.add(
        "/foo/<foo_id>/bars_ids/<bar_id>/settings/<group_id>/groups", handler
    )

    router.finalize()

    bars_ids = router.get("/foo/123/bars_ids", "BASE")
    bars_ids_groups = router.get(
        "/foo/123/bars_ids/321/settings/111/groups", "BASE"
    )

    bars_ids_retval = bars_ids[1](**bars_ids[2])
    assert isinstance(bars_ids_retval, str)
    assert bars_ids_retval == "123"

    bars_ids_group_dict = bars_ids_groups[2]
    assert bars_ids_group_dict == {
        "foo_id": "123",
        "bar_id": "321",
        "group_id": "111",
    }


def test_use_route_with_different_depth(handler):
    router = Router()
    router.add("/foo/<foo_id>", handler)
    router.add("/foo/<foo_id>/settings", handler)
    router.add("/foo/<foo_id>/bars/<bar_id>/settings", handler)
    router.add("/foo/<foo_id>/bars_ids", handler)
    router.add("/foo/<foo_id>/bars_ids/<bar_id>/settings", handler)
    router.add(
        "/foo/<foo_id>/bars_ids/<bar_id>/settings/<group_id>/groups", handler
    )

    router.finalize()

    router.get("/foo/123", "BASE")
    router.get("/foo/123/settings", "BASE")
    router.get("/foo/123/bars/321/settings", "BASE")
    router.get("/foo/123/bars_ids", "BASE")
    router.get("/foo/123/bars_ids/321/settings", "BASE")
    router.get("/foo/123/bars_ids/321/settings/111/groups", "BASE")


def test_use_route_type_coercion(handler):
    router = Router()
    router.add("/test/<foo:int>", handler)
    router.add("/test/<foo:int>/bar", handler)

    router.finalize()

    router.get("/test/123", "BASE")
    router.get("/test/123/bar", "BASE")

    with pytest.raises(NotFound):
        router.get("/test/foo/aaaa", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/aaaa", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/aaaa/bbbb", "BASE")


def test_use_route_type_coercion_deeper(handler):
    router = Router()
    router.add("/test/<foo:int>", handler)
    router.add("/test/<foo:int>/bar", handler)
    router.add("/test/<foo:int>/bar/baz", handler)

    router.finalize()

    router.get("/test/123", "BASE")
    router.get("/test/123/bar", "BASE")
    router.get("/test/123/bar/baz", "BASE")

    with pytest.raises(NotFound):
        router.get("/test/foo/aaaa", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/aaaa", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/aaaa/bbbb", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/aaaa/bbbb/cccc", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/foo/bar", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/bar/bbbb", "BASE")
    with pytest.raises(NotFound):
        router.get("/test/123/bar/bbbb/cccc", "BASE")


def test_route_correct_coercion():
    def handler1():
        ...

    def handler2():
        ...

    def handler3():
        ...

    def handler4():
        ...

    router = Router()
    router.add("/<test:str>", handler1)
    router.add("/<test:int>", handler2)
    router.add("/<test:uuid>", handler3)
    router.add("/<test:ymd>", handler4)

    router.finalize()

    _, h1, __ = router.get("/foo", "BASE")
    _, h2, __ = router.get("/123", "BASE")
    _, h3, __ = router.get("/726a7d33-4bd5-46a3-a02d-37da7b4b029b", "BASE")
    _, h4, __ = router.get("/2021-03-21", "BASE")

    assert h1 is handler1
    assert h2 is handler2
    assert h3 is handler3
    assert h4 is handler4


def test_non_strict_bail_out():
    def handler1():
        return "handler1"

    def handler2():
        return "handler2"

    def handler3():
        return "handler3"

    router = Router()
    router.add("/test", handler1, requirements={"req": "foo"})
    router.add("/test", handler2, requirements={"req": "bar"})
    router.add("/test/ing", handler3, requirements={"req": "bar"})

    router.finalize()

    _, handler, __ = router.get("/test", "BASE", extra={"req": "foo"})
    assert handler() == "handler1"

    _, handler, __ = router.get("/test/", "BASE", extra={"req": "foo"})
    assert handler() == "handler1"

    _, handler, __ = router.get("/test", "BASE", extra={"req": "bar"})
    assert handler() == "handler2"

    _, handler, __ = router.get("/test/", "BASE", extra={"req": "bar"})
    assert handler() == "handler2"

    _, handler, __ = router.get("/test/ing", "BASE", extra={"req": "bar"})
    assert handler() == "handler3"

    _, handler, __ = router.get("/test/ing/", "BASE", extra={"req": "bar"})
    assert handler() == "handler3"


def test_non_strict_with_params():
    def handler1():
        return "handler1"

    def handler2():
        return "handler2"

    router = Router()
    router.add("/<foo>", handler1)
    router.add("/<foo>/ing", handler2)

    router.finalize()

    _, handler, params = router.get("/test", "BASE")
    assert handler() == "handler1"
    assert params == {"foo": "test"}

    _, handler, params = router.get("/test/", "BASE")
    assert handler() == "handler1"
    assert params == {"foo": "test"}

    _, handler, params = router.get("/test/ing", "BASE")
    assert handler() == "handler2"
    assert params == {"foo": "test"}

    _, handler, params = router.get("/test/ing/", "BASE")
    assert handler() == "handler2"
    assert params == {"foo": "test"}


def test_path_with_paamayim_nekudotayim():
    def handler(**kwargs):
        return kwargs

    router = Router()
    router.add(
        r"/path/to/<file_uuid:(?P<file_uuid>[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}"
        r"-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12})(?:\.[A-z]{1,4})?>",
        handler,
    )

    router.finalize()

    _, handler, params = router.get(
        "/path/to/726a7d33-4bd5-46a3-a02d-37da7b4b029b.jpeg", "BASE"
    )
    assert handler(**params) == params
    assert params == {"file_uuid": "726a7d33-4bd5-46a3-a02d-37da7b4b029b"}


def test_multiple_handlers_on_final_regex_segment(handler):
    def handler1():
        return "handler1"

    def handler2():
        return "handler2"

    router = Router()
    router.add("/path/to/<foo:bar>", handler1, methods=("one", "two"))
    router.add("/path/to/<foo:bar>", handler2, methods=("three",))
    router.add("/path/<to>/distraction", handler)
    router.add("/path/<to>", handler)
    router.add("/path", handler)
    router.add("/somehwere/<else>", handler)

    router.finalize()

    _, handler, params = router.get("/path/to/bar", "one")
    assert handler() == "handler1"
    assert params == {"foo": "bar"}

    _, handler, params = router.get("/path/to/bar", "two")
    assert handler() == "handler1"
    assert params == {"foo": "bar"}

    _, handler, params = router.get("/path/to/bar", "three")
    assert handler() == "handler2"
    assert params == {"foo": "bar"}


@pytest.mark.parametrize("uri", ("a-random-path", "a/random/path"))
def test_identical_path_routes_with_different_methods_simple(uri):
    def handler1():
        return "handler1"

    def handler2():
        return "handler2"

    # test root level path with different methods
    router = Router()
    router.add("/<foo:path>", handler1, methods=["GET", "OPTIONS"])
    router.add("/<foo:path>", handler2, methods=["POST"])
    router.finalize()

    _, handler, params = router.get(f"/{uri}", "POST")
    assert handler() == "handler2"
    assert params == {"foo": f"{uri}"}

    _, handler, params = router.get(f"/{uri}", "GET")
    assert handler() == "handler1"
    assert params == {"foo": f"{uri}"}


@pytest.mark.parametrize(
    "uri",
    (
        "a-random-path",
        "a/random/path",
    ),
)
def test_identical_path_routes_with_different_methods_complex(uri):
    def handler1():
        return "handler1"

    def handler2():
        return "handler2"

    router = Router()
    router.add("/<foo:path>", handler1, methods=["OPTIONS"])
    router.add("/api/<version:int>/hello_world", handler2, methods=["POST"])
    router.add(
        "/api/<version:int>/hello_world/<foo:path>", handler2, methods=["GET"]
    )
    router.finalize()

    _, handler, params = router.get(f"/{uri}", "OPTIONS")
    assert handler() == "handler1"
    assert params == {"foo": uri}

    _, handler, params = router.get("/api/3/hello_world", "POST")
    assert handler() == "handler2"
    assert params == {"version": 3}

    _, handler, params = router.get(f"/api/3/hello_world/{uri}", "GET")
    assert handler() == "handler2"
    assert params == {"version": 3, "foo": uri}


@pytest.mark.parametrize("uri", ("a-random-path", "a/random/path"))
def test_identical_path_routes_with_different_methods_similar_urls(uri):
    def handler1():
        return "handler1"

    def handler2():
        return "handler2"

    def handler3():
        return "handler3"

    # test root level path with different methods
    router = Router()
    router.add(
        "/constant/<foo:path>/story", handler1, methods=["GET", "OPTIONS"]
    )
    router.add(
        "/constant/<foo:path>/tracker/events", handler2, methods=["PUT"]
    )
    router.add(
        "/constant/<foo:path>/tracker/events", handler3, methods=["POST"]
    )
    router.finalize()

    route, handler, params = router.get(f"/constant/{uri}/story", "GET")
    assert params == {"foo": f"{uri}"}
    assert handler() == "handler1"

    _, handler, params = router.get(f"/constant/{uri}/tracker/events", "PUT")
    assert params == {"foo": f"{uri}"}
    assert handler() == "handler2"

    _, handler, params = router.get(f"/constant/{uri}/tracker/events", "POST")
    assert params == {"foo": f"{uri}"}
    assert handler() == "handler3"


@pytest.mark.parametrize("paths", permutations(("/<a>/x", "/<a>/y", "/<a>/<b>", "/<a>/<b>/end")))
def test_a_shorter_route_does_not_take_a_longer_path(paths):
    # Beside the literals, which end there, a parameter that goes on.
    router = Router()
    for path in paths:
        router.add(path, lambda: ..., methods=["GET"], name=path)
    router.finalize()

    assert router.get("/1/y", "GET")[0].name == "/<a>/y"
    assert router.get("/1/z", "GET")[0].name == "/<a>/<b>"
    assert router.get("/1/y/end", "GET")[0].name == "/<a>/<b>/end"
    with pytest.raises(NotFound):
        router.get("/1/y/other", "GET")


def test_strict_root_with_another_slash_is_not_found():
    router = Router()
    router.add("/", lambda: ..., methods=["GET"], strict=True)
    router.finalize()

    assert router.get("/", "GET")
    with pytest.raises(NotFound):
        router.get("//", "GET")


# Routes that the tree tries before a <name:path>, up to a segment they lack.
NEIGHBOURS = ("/u/<a:int>/x/y", "/u/<b>/<c>/z", "/<d>/<e:int>/<f>/q")
UUID = "726a7d33-4bd5-46a3-a02d-37da7b4b029b"


@pytest.mark.parametrize("neighbours", ((), NEIGHBOURS), ids=("alone", "with others"))
@pytest.mark.parametrize(
    "path, url, expected",
    (
        ("/u/<id:int>/<rest:path>", "/u/7/a/b", {"id": 7, "rest": "a/b"}),
        ("/u/<id:uuid>/<rest:path>", f"/u/{UUID}/a/b", {"id": uuid.UUID(UUID), "rest": "a/b"}),
        ("/u/<day:ymd>/<rest:path>", "/u/2026-12-23/a/b", {"day": date(2026, 12, 23), "rest": "a/b"}),
        ("/u/<file:ext>/<rest:path>", "/u/x.jpg/a/b", {"file": "x", "ext": "jpg", "rest": "a/b"}),
        ("/u/<file:ext=jpg>/<rest:path>", "/u/x.png/a/b", None),
        ("/u/<name>/<rest:path>", "/u/7/a/b", {"name": "7", "rest": "a/b"}),
        ("/u/<id:[0-9]>/<rest:path>", "/u/7/a/b", {"id": "7", "rest": "a/b"}),
        ("/u/<id:(?P<id>7)?>/<rest:path>", "/u//a/b", {"id": None, "rest": "a/b"}),
    ),
)
def test_the_parameters_beside_a_path_have_their_types(handler, neighbours, path, url, expected):
    # They were strings for the route alone, and with others what the tree
    # had left of those: 7 for a <name>.
    router = Router()
    for each in (*neighbours, path):
        router.add(each, handler)
    router.finalize()

    if expected is None:
        with pytest.raises(NotFound):
            router.get(url, "BASE")
    else:
        assert router.get(url, "BASE")[2] == expected


@pytest.mark.parametrize("label", ("path", "[a-z/]+", "[a-z]+", "int"))
def test_the_routes_of_one_path_name_their_parameters(handler, label):
    # A handler got the names of the route added first.
    router = Router()
    router.add(f"/f/<one:{label}>", handler, methods=["GET"])
    router.add(f"/f/<two:{label}>", handler, methods=["POST"])
    router.finalize()

    url = "/f/7" if label == "int" else "/f/xy"
    assert list(router.get(url, "GET")[2]) == ["one"]
    assert list(router.get(url, "POST")[2]) == ["two"]


def test_a_dot_beside_a_path_is_a_dot(handler):
    # The route's text went into its expression as it was, where a dot is
    # any character.
    router = Router()
    router.add("/v1.0/<rest:path>", handler)
    router.add("/<other>/<rest:path>/end.txt", handler)
    router.finalize()

    assert router.get("/v1.0/a/b", "BASE")[2] == {"rest": "a/b"}
    assert router.get("/x/a/end.txt", "BASE")[2] == {"other": "x", "rest": "a"}
    for url in ("/v1x0/a/b", "/x/a/end_txt"):
        with pytest.raises(NotFound):
            router.get(url, "BASE")


@pytest.mark.parametrize(
    "path, url, expected",
    (
        ("/<a:path>/<b:path>/raw", "/x/y/z/raw", {"a": "x", "b": "y/z"}),
        ("/<a:path>/<b:path>/raw", "//x/raw/raw", {"a": "", "b": "x/raw"}),
        ("/<a:path>/x/<b:path>", "/a/xy/x/b/x/c", {"a": "a/xy", "b": "b/x/c"}),
        ("/<a:path>/<n:int>/<b:path>/raw", "/7a/8/9/raw", {"a": "7a", "n": 8, "b": "9"}),
        ("/<a:path>/<f:ext>/<b:path>", "/a/b.c/d.e/f", {"a": "a", "f": "b", "ext": "c", "b": "d.e/f"}),
        ("/<a:path>/<v:[a-z/]+>/<b:path>/raw", "/a/b/c/d/raw", {"a": "a", "v": "b/c", "b": "d"}),
        ("/<a:path>/<b:path>/<c:path>", "/x/y/z/w", {"a": "x", "b": "y", "c": "z/w"}),
        ("/<a:path>/<b:path>/<c:path>", "/x/y", None),
        ("/<a:path>/<v:own>/<b:path>/raw", "/a/x/7/raw", {"a": "a", "v": "x", "b": "7"}),
    ),
)
def test_each_path_ends_at_the_first_place_that_fits(handler, path, url, expected):
    router = Router()
    router.register_pattern("own", str, r"^x(?:/7)?$")
    router.add(path, handler)
    router.finalize()

    if expected is None:
        with pytest.raises(NotFound):
            router.get(url, "BASE")
    else:
        assert router.get(url, "BASE")[2] == expected


@pytest.mark.parametrize(
    "path, part, size",
    (
        ("/<a:path>/<b:path>/raw", "/x", 8000),
        ("/<a:path>/x/<b:path>/raw", "/x", 8000),
        ("/<a:path>/<v>/<b:path>/raw", "/x", 8000),
        ("/<a:path>/<b:path>/<c:path>/raw", "/x", 600),
    ),
)
def test_a_long_url_that_several_paths_could_share_is_soon_refused(handler, path, part, size):
    # Every way to share it out was tried: half a second here, with three
    # paths half an hour for the longest URL a server takes. Now well under
    # 1 ms.
    router = Router()
    router.add(path, handler)
    router.finalize()

    start = thread_time()
    with pytest.raises(NotFound):
        router.get(part * (size // len(part)), "BASE")
    assert thread_time() - start < 0.1


@pytest.mark.parametrize(
    "path, url, expected",
    (
        ("/x", "/x////", {}),
        ("/", "////", {}),
        ("/x/<a:int>", "/x/7///", {"a": 7}),
        ("/x/<a:strorempty>", "/x////", {"a": ""}),
        ("/x/<a:strorempty>/<b:strorempty>", "/x////", {"a": "", "b": ""}),
        ("/x/<a:own>", "/x////", {"a": ""}),
        ("/<a:path>/raw", "/x/raw///", {"a": "x"}),
        ("/<a:path>/raw/<b:strorempty>", "/x/raw///", {"a": "x", "b": ""}),
        ("/<a:path>", "/x///", {"a": "x///"}),
        ("/<a:[a-z]+>", "/x///", {"a": "x"}),
        ("/<a:[a-z]*>/<b:[a-z]*>", "/x///", {"a": "x", "b": ""}),
        ("/x/<a:int>", "/x///", None),
    ),
)
def test_slashes_at_the_end_are_left_out_one_by_one(handler, path, url, expected):
    router = Router()
    router.register_pattern("own", str, r"^[a-z]*$")
    router.add(path, handler)
    router.finalize()

    if expected is None:
        with pytest.raises(NotFound):
            router.get(url, "BASE")
    else:
        assert router.get(url, "BASE")[2] == expected


@pytest.mark.parametrize("strict", (False, True))
@pytest.mark.parametrize("path", ("/x", "/x/", "/<a:path>/x", "/<a:str>/<b:int>/"))
def test_a_long_row_of_slashes_is_soon_refused(handler, path, strict):
    # Each of them was one more call within the one before: 2000 ended in a
    # RecursionError, a 500, after most of a second.
    router = Router()
    router.add(path, handler, strict=strict)
    router.finalize()

    start = thread_time()
    with pytest.raises(NotFound) as error:
        router.get("/a" + "/" * 8000, "BASE")
    assert thread_time() - start < 0.05
    assert error.value.path == "/a"


def test_paths_of_a_router_with_a_delimiter_of_its_own(handler):
    class Tilde(Router):
        DEFAULT_METHOD = "BASE"

        def __init__(self):
            super().__init__(delimiter="~")

    router = Tilde()
    router.add("<a:path>~<v:str>~<b:path>~raw", handler)
    router.finalize()

    assert router.get("~x~x~x~raw", "BASE")[2] == {"a": "x", "v": "x", "b": "x"}
