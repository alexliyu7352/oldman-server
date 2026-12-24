from time import thread_time
from unittest.mock import Mock

import pytest

from oldman_server.routing import BaseRouter
from oldman_server.routing.exceptions import InvalidUsage, NoMethod, NotFound


@pytest.fixture
def handler():
    def handler(**kwargs):
        return list(kwargs.values())[0]

    return handler


class Router(BaseRouter):
    def get(self, path, method, extra=None):
        return self.resolve(path=path, method=method, extra=extra)


def test_alpha_does_cast(handler):
    router = Router()

    router.add("/<alphaonly:alpha>", handler)
    router.finalize()

    _, handler, params = router.get("/foobar", "BASE")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == "foobar"


def test_alpha_does_not_cast(handler):
    router = Router()

    router.add("/<alphaonly:alpha>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get("/notfound123", "BASE")


def test_correct_alpha_v_string(handler):
    router = Router()

    router.add("/<alphaonly:alpha>", handler, methods=["alpha"])
    router.add("/<anystring:str>", handler, methods=["str"])
    router.finalize()

    _, handler, params = router.get("/foobar", "alpha")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == "foobar"

    _, handler, params = router.get("/foobar123", "str")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == "foobar123"


def test_use_string_raises_deprecation_warning(handler):
    router = Router()

    with pytest.warns(DeprecationWarning) as record:
        router.add("/<foo:string>", handler)

    assert len(record) == 1
    assert record[0].message.args[0] == (
        "Use of 'string' as a path parameter type is deprected, and will be "
        "removed in Sanic v21.12. Instead, use <foo:str>."
    )


def test_use_number_raises_deprecation_warning(handler):
    router = Router()

    with pytest.warns(DeprecationWarning) as record:
        router.add("/<foo:number>", handler)

    assert len(record) == 1
    assert record[0].message.args[0] == (
        "Use of 'number' as a path parameter type is deprected, and will be "
        "removed in Sanic v21.12. Instead, use <foo:float>."
    )


@pytest.mark.parametrize(
    "value", ("foo-bar", "foobar", "foo-bar-thing123", "foobar123", "123")
)
def test_slug_does_cast(handler, value):
    router = Router()

    router.add("/<slug:slug>", handler)
    router.finalize()

    _, handler, params = router.get(f"/{value}", "BASE")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == value


@pytest.mark.parametrize("value", ("-aaa", "FooBar", "Foo-Bar"))
def test_slug_does_not_cast(handler, value):
    router = Router()

    router.add("/<slug:slug>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get(f"/{value}", "BASE")


def test_correct_slug_v_string(handler):
    router = Router()

    router.add("/<slug:slug>", handler, methods=["slug"])
    router.add("/<anystring:str>", handler, methods=["str"])
    router.finalize()

    _, handler, params = router.get("/foo-bar", "slug")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == "foo-bar"

    _, handler, params = router.get("/FooBar", "str")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == "FooBar"


@pytest.mark.parametrize(
    "value", ("somefile.txt", "SomeFile.mp3", "some.thing", "with.extra.dot")
)
def test_ext_not_defined_matches(value):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add("/<filename:ext>", handler)
    router.finalize()

    _, handler, params = router.get(f"/{value}", "BASE")
    retval = handler(**params)

    filename, ext = value.rsplit(".", 1)
    assert retval["filename"] == filename
    assert retval["ext"] == ext


@pytest.mark.parametrize("value", ("somefile.mp3", "with.extra.mp3"))
def test_ext_single_defined_matches(value):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add("/<filename:ext=mp3>", handler)
    router.finalize()

    _, handler, params = router.get(f"/{value}", "BASE")
    retval = handler(**params)

    filename, ext = value.rsplit(".", 1)
    assert retval["filename"] == filename
    assert retval["ext"] == ext


@pytest.mark.parametrize(
    "value",
    ("somefile.png", "with.extra.png", "somefile.jpg", "with.extra.jpg"),
)
def test_ext_multiple_defined_matches(value):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add("/<filename:ext=jpg|png|gif>", handler)
    router.finalize()

    _, handler, params = router.get(f"/{value}", "BASE")
    retval = handler(**params)

    filename, ext = value.rsplit(".", 1)
    assert retval["filename"] == filename
    assert retval["ext"] == ext


@pytest.mark.parametrize(
    "path",
    (
        "/<filename=int:ext>",
        "/<filename=int:ext=txt>",
        "/<filename=int:ext=txt|csv>",
    ),
)
def test_ext_multiple_defined_filename_types(path):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add(path, handler)
    router.finalize()

    _, handler, params = router.get("/123.txt", "BASE")
    retval = handler(**params)

    assert retval["filename"] == 123
    assert retval["ext"] == "txt"


@pytest.mark.parametrize(
    "value,matches",
    (
        ("foo", True),
        ("FooBar", True),
        ("with123456789", True),
        ("", False),
    ),
)
def test_nonempty_string(handler, value, matches):
    def test(path):
        nonlocal handler
        router = Router()

        router.add(path, handler)
        router.finalize()

        if matches:
            _, handler, params = router.get(f"/{value}", "BASE")
            retval = handler(**params)

            assert isinstance(retval, str)
            assert retval == value
        else:
            with pytest.raises(NotFound):
                router.get(f"/{value}", "BASE")

    for path in ("/<foo>", "/<foo:str>"):
        test(path)


@pytest.mark.parametrize(
    "value",
    ("somefile", "SomeFile."),
)
def test_ext_not_defined_no_matches(handler, value):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add("/<filename:ext>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get(f"/{value}", "BASE")


@pytest.mark.parametrize(
    "value",
    ("somefile", "SomeFile.", "somefile.jpg"),
)
def test_ext_single_defined_no_matches(handler, value):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add("/<filename:ext=txt>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get(f"/{value}", "BASE")


@pytest.mark.parametrize(
    "value",
    ("somefile", "SomeFile.", "somefile.txt"),
)
def test_ext_multiple_defined_no_matches(handler, value):
    def handler(**kwargs):
        return kwargs

    router = Router()

    router.add("/<filename:ext=jpg|png|gif>", handler)
    router.finalize()

    with pytest.raises(NotFound):
        router.get(f"/{value}", "BASE")


@pytest.mark.parametrize(
    "definition",
    (
        "<filename:ext=and:more>",
        "<filename:ext=and=more>",
        "<filename:int:ext",
        "<filename=int|alpha:ext>",
        "<filename=int=alpha:ext",
        "<filename:ext=bad#>",
    ),
)
def test_bad_ext_definition(handler, definition):
    router = Router()

    with pytest.raises(InvalidUsage):
        router.add(f"/{definition}", handler)


@pytest.mark.parametrize(
    "value",
    (
        "foo",
        "FooBar",
        "with123456789",
        "",
    ),
)
def test_empty_string(handler, value):
    router = Router()

    router.add("/<foo:strorempty>", handler)
    router.finalize()

    _, handler, params = router.get(f"/{value}", "BASE")
    retval = handler(**params)

    assert isinstance(retval, str)
    assert retval == value


def test_nonempty_hierarchy():
    handler1 = Mock()
    handler2 = Mock()
    router = Router()

    router.add("/one/<foo>", handler1)
    router.add("/one/<foo>/<bar>", handler2)
    router.finalize()

    _, handler, params = router.get("/one/two/", "BASE")
    expected = {"foo": "two"}
    handler(**params)

    assert params == expected
    handler1.assert_called_once_with(**expected)
    handler2.assert_not_called()

    handler1.reset_mock()
    handler2.reset_mock()

    _, handler, params = router.get("/one/two/three/", "BASE")
    expected = {"foo": "two", "bar": "three"}
    handler(**params)

    assert params == expected
    handler1.assert_not_called()
    handler2.assert_called_once_with(**expected)


def test_empty_hierarchy():
    handler1 = Mock()
    handler2 = Mock()
    router = Router()

    router.add("/one/<foo>", handler1)
    router.add("/one/<foo>/<bar:strorempty>", handler2)
    router.finalize()

    _, handler, params = router.get("/one/two/", "BASE")
    expected = {"foo": "two", "bar": ""}
    handler(**params)

    assert params == expected
    handler1.assert_not_called()
    handler2.assert_called_once_with(**expected)


def test_invalid_def(handler):
    router = Router()
    router.add("/one/<foo>/<bar:str:int>", handler)

    with pytest.raises(InvalidUsage):
        router.finalize()


def test_ext_constraints_take_part_in_matching():
    # A segment that does not meet a route's ext constraints is not that
    # route: the router goes on to the others, and a miss names the path.
    router = Router()
    router.add("/docs/<file:ext=pdf>", Mock(return_value="pdf"))
    router.add("/docs/<file:ext=txt|md>", Mock(return_value="text"))
    router.add("/docs/<name>", Mock(return_value="name"))
    router.add("/num/<file=int:ext>", Mock(return_value="int"))
    router.add("/num/<file:ext>", Mock(return_value="any"))
    router.finalize()

    route, _, params = router.get("/docs/a.pdf", "BASE")
    assert route.handler() == "pdf" and params == {"file": "a", "ext": "pdf"}
    route, _, params = router.get("/docs/a.md", "BASE")
    assert route.handler() == "text" and params == {"file": "a", "ext": "md"}
    route, _, params = router.get("/docs/a.zip", "BASE")
    assert route.handler() == "name" and params == {"name": "a.zip"}
    route, _, params = router.get("/num/12.txt", "BASE")
    assert route.handler() == "int" and params == {"file": 12, "ext": "txt"}
    route, _, params = router.get("/num/ab.txt", "BASE")
    assert route.handler() == "any" and params == {"file": "ab", "ext": "txt"}


def test_each_ext_parameter_has_its_own_limits():
    # Those of the first were the second's too.
    router = Router()
    router.add("/<one:ext=jpg>/<two:ext>", Mock())
    router.add("/n/<one:ext>/<two=int:ext=txt|md>", Mock())
    router.finalize()

    assert router.get("/a.jpg/b.png", "BASE")[2] == {"one": "a", "two": "b", "ext": "png"}
    assert router.get("/n/a.jpg/7.md", "BASE")[2] == {"one": "a", "two": 7, "ext": "md"}
    for path in ("/a.png/b.jpg", "/n/a.md/7.jpg", "/n/7.txt/a.txt"):
        with pytest.raises(NotFound):
            router.get(path, "BASE")


def test_an_ext_route_after_a_limited_one_of_two_methods():
    # It took the variable for the method's route from the one before it,
    # which had not set it: the request ended in an UnboundLocalError.
    router = Router()
    router.add("/<file:ext=js>", Mock(return_value="js"), methods=["GET"])
    router.add("/<file:ext=js>", Mock(return_value="new js"), methods=["POST"])
    router.add("/<file:ext>", Mock(return_value="any"), methods=["GET"])
    router.finalize()

    for path, method, expected in (
        ("/a.js", "GET", "js"),
        ("/a.js", "POST", "new js"),
        ("/a.css", "GET", "any"),
    ):
        assert router.get(path, method)[1]() == expected
    with pytest.raises(NoMethod):
        router.get("/a.css", "POST")


def test_ext_miss_names_the_path():
    router = Router()
    router.add("/images/<file:ext=png>", Mock())
    router.finalize()

    with pytest.raises(NotFound) as error:
        router.get("/images/cat.jpg", "BASE")
    assert error.value.path == "/images/cat.jpg"


@pytest.mark.parametrize(
    "path, url",
    (
        ("/<folder:path>/<file:ext>", "/a/" + "x." * 3990 + "!"),
        ("/<folder:path>/<file:ext=js>", "/a/" + "x." * 3990 + "!"),
        ("/<file:ext>/<rest:path>", "/" + "x." * 3990 + "!/a"),
    ),
)
def test_a_long_name_with_many_dots_is_soon_refused(handler, path, url):
    # Each dot was tried with all that follows it: 0.2 to 0.5 seconds. Now
    # well under 1 ms.
    router = Router()
    router.add(path, handler)
    router.finalize()

    start = thread_time()
    with pytest.raises(NotFound):
        router.get(url, "BASE")
    assert thread_time() - start < 0.1


@pytest.mark.parametrize(
    "name, expected",
    (
        ("a.js", ("a", "js")),
        ("a.min.js", ("a.min", "js")),
        ("a..js", None),
        ("a.Js", None),
        ("a.js.", None),
        (".js", None),
    ),
)
def test_a_file_name_beside_a_path(handler, name, expected):
    router = Router()
    router.add("/<folder:path>/<file:ext>", handler)
    router.finalize()

    if expected is None:
        with pytest.raises(NotFound):
            router.get(f"/a/b/{name}", "BASE")
    else:
        params = router.get(f"/a/b/{name}", "BASE")[2]
        assert (params["file"], params["ext"]) == expected
