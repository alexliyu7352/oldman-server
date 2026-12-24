import functools
import ipaddress
import re
import time

import pytest

from oldman_server.routing import BaseRouter
from oldman_server.routing.exceptions import InvalidUsage, NotFound


@pytest.fixture
def handler():
    def handler(**kwargs):
        return list(kwargs.values())[0]

    return handler


class Router(BaseRouter):
    def get(self, path, method, extra=None):
        return self.resolve(path=path, method=method, extra=extra)


def test_does_cast(handler):
    router = Router()
    router.register_pattern(
        "ipv4",
        ipaddress.ip_address,
        r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|"
        r"2[0-4][0-9]|[01]?[0-9][0-9]?)$",
    )

    router.add("/<ip:ipv4>", handler)
    router.finalize()

    _, handler, params = router.get("/1.2.3.4", "BASE")
    retval = handler(**params)

    assert isinstance(retval, ipaddress.IPv4Address)


def test_does_not_cast(handler):
    router = Router()
    router.register_pattern(
        "ipv4",
        ipaddress.ip_address,
        r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|"
        r"2[0-4][0-9]|[01]?[0-9][0-9]?)$",
    )

    router.add("/<ip:ipv4>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get("/notfound", "BASE")


def test_works_with_patterns(handler):
    router = Router()
    router.register_pattern(
        "ipv4",
        ipaddress.ip_address,
        re.compile(
            r"^(?:(?:25[0-5]|2[0-4][0-9]|"
            r"[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|"
            r"2[0-4][0-9]|[01]?[0-9][0-9]?)$"
        ),
    )

    router.add("/<ip:ipv4>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get("/notfound", "BASE")


def test_bad_registries():
    router = Router()

    with pytest.raises(InvalidUsage):
        router.register_pattern(None, None, None)

    with pytest.raises(InvalidUsage):
        router.register_pattern("ipv4", None, None)

    with pytest.raises(InvalidUsage):
        router.register_pattern("ipv4", ipaddress.ip_address, None)


def in_base(base):
    def number(value):
        return int(value, base)

    return number


def test_types_whose_functions_have_one_name():
    # Every route got the function registered last under the name.
    router = Router()
    router.register_pattern("binary", in_base(2), r"^[01]+$")
    router.register_pattern("hexadecimal", in_base(16), r"^[0-9a-f]+$")
    router.register_pattern("upper", lambda value: value.upper(), r"^[a-z]+$")
    router.register_pattern("title", lambda value: value.title(), r"^[a-z]+$")
    router.add("/b/<n:binary>", lambda n: ...)
    router.add("/h/<n:hexadecimal>", lambda n: ...)
    router.add("/both/<n:binary>/<m:hexadecimal>", lambda n, m: ...)
    router.add("/u/<n:upper>", lambda n: ...)
    router.add("/t/<n:title>", lambda n: ...)
    router.finalize()

    for url, expected in {
        "/b/11": {"n": 3},
        "/h/11": {"n": 17},
        "/both/11/11": {"n": 3, "m": 17},
        "/u/ab": {"n": "AB"},
        "/t/ab": {"n": "Ab"},
    }.items():
        assert router.get(url, "BASE")[2] == expected


def test_a_type_whose_function_has_no_name():
    router = Router()
    router.register_pattern("binary", functools.partial(int, base=2), "^[01]+$")
    router.add("/<n:binary>", lambda n: ...)
    router.finalize()
    assert router.get("/11", "BASE")[2] == {"n": 3}


def test_a_type_does_not_replace_a_name_of_the_router():
    def unquote(value):
        return value

    router = Router()
    router.register_pattern("raw", unquote, "^[^/]+$")
    router.add("/<n:raw>", lambda n: ...)
    router.add("/a/<n:str>", lambda n: ..., unquote=True)
    router.finalize()
    assert router.get("/a/%41", "BASE")[2] == {"n": "A"}


def version(value):
    return tuple(value[1:].split("."))


@pytest.mark.parametrize(
    "pattern",
    (
        r"^v(\d+)\.(\d+)$",
        r"^v(?P<major>\d+)\.(?P<minor>\d+)$",
        r"^v(\d+)\.(\d+)(?<!x)",  # the whole segment, though it does not say so
        re.compile(r"^v(\d)?\d*\.(\d+)$"),
    ),
)
def test_a_type_with_groups_beside_a_path(pattern):
    # The route's expression took them in: the application did not start (two
    # groups, names twice), or the type got what was in the one group.
    router = Router()
    router.register_pattern("version", version, pattern)
    router.add("/<old:version>/<new:version>/<rest:path>", lambda **kwargs: ...)
    router.finalize()

    _, _, params = router.get("/v1.2/v13.4/a/b", "BASE")
    assert params == {"old": ("1", "2"), "new": ("13", "4"), "rest": "a/b"}
    for url in ("/1.2/v13.4/a", "/v1.2/v13.4x/a", "/v1.2/13/a"):
        with pytest.raises(NotFound):
            router.get(url, "BASE")


@pytest.mark.parametrize(
    "pattern, value",
    (
        (r"^v(\d+)$", "v1"),
        (r"^([ab])/([ab])$", "a/b"),
        (r"^(?P<value>v\d+)$", "v1"),  # named as the parameter is
        (re.compile(r"^(v\d+)$", re.I), "V1"),
        (re.compile(r"^v \d+ $", re.I | re.X), "V1"),
        (r"(?i)^(v\d+)$", "V1"),
        (r"^(\d+)\$$", "7$"),
        (r"^(?!admin$)([a-z]+)$", "word"),
        (None, "2026-12-23"),  # ymd
    ),
)
def test_a_type_between_two_paths(pattern, value):
    # The first path ends where the type's own expression begins to match.
    router = Router()
    if pattern:
        router.register_pattern("own", str, pattern)
    router.add(f"/<a:path>/<value:{'own' if pattern else 'ymd'}>/<b:path>", lambda **kwargs: ...)
    router.finalize()

    params = router.get(f"/7/8/{value}/9/0", "BASE")[2]
    assert (params["a"], str(params["value"]), params["b"]) == ("7/8", value, "9/0")
    with pytest.raises(NotFound):
        router.get("/7/8/9/0", "BASE")


def test_types_with_comments_beside_a_path():
    # The first one's took in the second parameter, up to a line's end.
    router = Router()
    router.register_pattern("one", str, re.compile(r"^v (\d+)  # the number", re.X))
    router.register_pattern("two", str, re.compile("^r (\\d+)  # the revision\n", re.X))
    router.add("/<a:one>/<b:two>/<rest:path>", lambda **kwargs: ...)
    router.add("/<p:path>/<a:one>/<rest:path>", lambda **kwargs: ...)
    router.finalize()

    assert router.get("/v1/r2/x", "BASE")[2] == {"a": "v1", "b": "r2", "rest": "x"}
    assert router.get("/x/y/v1/z", "BASE")[2] == {"p": "x/y", "a": "v1", "rest": "z"}
    with pytest.raises(NotFound):
        router.get("/v1/x", "BASE")


def test_a_type_that_cannot_be_beside_two_paths():
    router = Router()
    router.register_pattern("twice", str, r"^([a-z])\1$")
    router.add("/<value:twice>/<a:path>/<b:path>", lambda **kwargs: ...)
    with pytest.raises(InvalidUsage, match="<value:twice>.*as a part of the route's"):
        router.finalize()


def test_a_long_path_that_no_route_takes():
    # Each path ended at every slash in turn, whatever the type is: seconds.
    router = Router()
    router.register_pattern("release", str, r"^v\d+$")
    router.add("/<a:path>/<v:release>/<b:path>/<w:release>/<c:path>/raw", lambda **kwargs: ...)
    router.finalize()

    start = time.perf_counter()
    with pytest.raises(NotFound):
        router.get("/a" * 400 + "/x", "BASE")
    assert time.perf_counter() - start < 0.2


@pytest.mark.parametrize(
    "pattern, value, refused",
    (
        (r"^([a-z])\1$", "bb", "bc"),
        (r"^(\d+)$|^(latest)$", "latest", "late"),
        (r"\A(\d+)-(\d+)\Z", "1-2", "12"),
        (r"^(?=.{3,8}$)([a-z]+)$", "word", "ab"),
        (r"^(?!.*more)([a-z]+)$", "word", "wordmore"),
        (r"^(?!admin$)[a-z]+$", "word", "admin"),
        (r"^(\d+)\$$", "7$", "7"),
        (r"^(?P<x>[a-z])'(?P=x)$", "b'b", "b'c"),
        (re.compile(r"^(v\d+)$  # comment", re.X), "v1", "v"),
    ),
)
def test_a_type_whose_expression_is_not_part_of_another(pattern, value, refused):
    # Beside a path it means what it does alone, where $ is the value's end.
    router = Router()
    router.register_pattern("own", str.upper, pattern)
    router.add("/<n:int>/<value:own>/<rest:path>", lambda **kwargs: ...)
    router.finalize()

    for rest in ("a", "some/more"):
        assert router.get(f"/7/{value}/{rest}", "BASE")[2] == {"n": 7, "value": value.upper(), "rest": rest}
        with pytest.raises(NotFound):
            router.get(f"/7/{refused}/{rest}", "BASE")
