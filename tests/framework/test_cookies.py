from datetime import datetime, timedelta, timezone
from enum import Enum, StrEnum
from http.cookies import SimpleCookie
from time import process_time
from unittest.mock import Mock

import pytest

from oldman_server import Request, OldmanServer
from oldman_server.compat import Header
from oldman_server.cookies import Cookie, CookieJar
from oldman_server.cookies.request import CookieRequestParameters, parse_cookie
from oldman_server.exceptions import ServerError
from oldman_server.response import text
from oldman_server.response.convenience import json


def test_request_cookies():
    cdict = parse_cookie("foo=one; foo=two; abc = xyz;;bare;=bare2")
    assert cdict == {
        "foo": ["one", "two"],
        "abc": ["xyz"],
        "": ["bare", "bare2"],
    }
    c = CookieRequestParameters(cdict)
    assert c.getlist("foo") == ["one", "two"]
    assert c.getlist("abc") == ["xyz"]
    assert c.getlist("") == ["bare", "bare2"]
    assert c.getlist("bare") == []


@pytest.mark.parametrize("sent, value", [
    ('"a b"', "a b"), ('"a\\073b\\054"', "a;b,"), (r'"\"x\""', '"x"'), (r'"\\"', "\\"),
    (r'"\377\400\08"', "\xff40008"), (r'"\"', "\\"), ('"\\\n"', "\\\n"), (r'"\\073"', r"\073"),
    ('""', '""'), ('"', '"'), (r'a\073', r"a\073"), (r'"a\073', r'"a\073')])
def test_the_escapes_of_a_value_in_quotes(sent, value):
    assert parse_cookie(f"a={sent}") == {"a": [value]}


def test_a_value_of_many_escapes_takes_time_by_its_length():
    """Not by the square of it: this took half a minute of CPU."""
    started = process_time()
    parse_cookie('a="' + "\\" * 100_000 + '"')
    assert process_time() - started < 5


# ------------------------------------------------------------ #
#  GET
# ------------------------------------------------------------ #


def test_cookies(app):
    @app.route("/")
    def handler(request):
        cookie_value = request.cookies["test"]
        response = text(f"Cookies are: {cookie_value}")
        response.add_cookie("right_back", "at you")
        return response

    request, response = app.test_client.get("/", cookies={"test": "working!"})
    response_cookies = SimpleCookie()
    response_cookies.load(response.headers.get("Set-Cookie", {}))

    assert response.text == "Cookies are: ['working!']"
    assert response_cookies["right_back"].value == "at you"


@pytest.mark.parametrize(
    "httponly,expected", [(False, "False"), (True, "True")]
)
def test_false_cookies_encoded(app, httponly, expected):
    @app.route("/")
    def handler(request):
        response = text("hello cookies")
        response.add_cookie("hello", "world", httponly=httponly)
        return text(str(response.cookies.get_cookie("hello").httponly))

    request, response = app.test_client.get("/")

    assert response.text == expected


@pytest.mark.parametrize("httponly,expected", [(False, False), (True, True)])
def test_false_cookies(app, httponly, expected):
    @app.route("/")
    def handler(request):
        response = text("hello cookies")
        response.add_cookie("right_back", "at you", httponly=httponly)
        return response

    request, response = app.test_client.get("/")
    response_cookies = SimpleCookie()
    response_cookies.load(response.headers.get("Set-Cookie", {}))

    assert ("HttpOnly" in response_cookies["right_back"].output()) == expected


def test_http2_cookies(app):
    @app.route("/")
    async def handler(request):
        cookie_value = request.cookies["test"]
        response = text(f"Cookies are: {cookie_value}")
        return response

    headers = {"cookie": "test=working!"}
    request, response = app.test_client.get("/", headers=headers)

    assert response.text == "Cookies are: ['working!']"


def test_cookie_options(app):
    @app.route("/")
    def handler(request):
        response = text("OK")
        response.add_cookie(
            "test",
            "at you",
            httponly=True,
            expires=datetime.now() + timedelta(seconds=10),
        )
        return response

    request, response = app.test_client.get("/")
    response_cookies = SimpleCookie()
    response_cookies.load(response.headers.get("Set-Cookie", {}))

    assert response_cookies["test"].value == "at you"
    assert response_cookies["test"]["httponly"] is True


def test_cookie_deletion(app):
    cookie_jar = None

    @app.route("/")
    def handler(request):
        nonlocal cookie_jar
        response = text("OK")
        response.delete_cookie("one")
        response.add_cookie("two", "testing")
        response.delete_cookie("two")
        cookie_jar = response.cookies
        return response

    _, response = app.test_client.get("/")

    assert cookie_jar.get_cookie("one").max_age == 0
    assert cookie_jar.get_cookie("two").max_age == 0
    assert len(response.cookies) == 0


def test_cookie_reserved_cookie():
    with pytest.raises(expected_exception=KeyError) as e:
        Cookie("domain", "testdomain.com")
        assert e.message == "Cookie name is a reserved word"


def test_cookie_illegal_key_format():
    with pytest.raises(expected_exception=KeyError) as e:
        Cookie("testå", "test")
        assert e.message == "Cookie key contains illegal characters"


def test_cookie_set_same_key(app):
    cookies = {"test": "wait"}

    @app.get("/")
    def handler(request):
        response = text("pass")
        response.add_cookie("test", "modified")
        response.add_cookie("test", "pass")
        return response

    request, response = app.test_client.get("/", cookies=cookies)
    assert response.status == 200
    assert response.cookies["test"] == "pass"


@pytest.mark.parametrize("max_age", ["0", 30, "30"])
def test_cookie_max_age(app, max_age):
    cookies = {"test": "wait"}

    @app.get("/")
    def handler(request):
        response = text("pass")
        response.add_cookie("test", "pass", max_age=max_age)
        return response

    request, response = app.test_client.get(
        "/", cookies=cookies, raw_cookies=True
    )
    assert response.status == 200

    cookie = response.cookies.get("test")
    if (
        str(max_age).isdigit()
        and int(max_age) == float(max_age)
        and int(max_age) != 0
    ):
        cookie_expires = datetime.utcfromtimestamp(
            response.raw_cookies["test"].expires
        ).replace(microsecond=0)

        # Grabbing utcnow after the response may lead to it being off slightly.
        # Therefore, we 0 out the microseconds, and accept the test if there
        # is a 1 second difference.
        expires = datetime.utcnow().replace(microsecond=0) + timedelta(
            seconds=int(max_age)
        )

        assert cookie == "pass"
        assert (
            cookie_expires == expires
            or cookie_expires == expires + timedelta(seconds=-1)
        )
    else:
        assert cookie is None


@pytest.mark.parametrize("max_age", [30.0, 30.1, "test"])
def test_cookie_bad_max_age(app, max_age):
    cookies = {"test": "wait"}

    @app.get("/")
    def handler(request):
        response = text("pass")
        response.add_cookie("test", "pass", max_age=max_age)
        return response

    request, response = app.test_client.get(
        "/", cookies=cookies, raw_cookies=True
    )
    assert response.status == 500


@pytest.mark.parametrize("expires", [timedelta(seconds=60)])
def test_cookie_expires(app: OldmanServer, expires: timedelta):
    expires_time = datetime.utcnow().replace(microsecond=0) + expires
    cookies = {"test": "wait"}

    @app.get("/")
    def handler(request):
        response = text("pass")
        response.add_cookie("test", "pass", expires=expires_time)
        return response

    request, response = app.test_client.get(
        "/", cookies=cookies, raw_cookies=True
    )

    cookie_expires = datetime.utcfromtimestamp(
        response.raw_cookies["test"].expires
    ).replace(microsecond=0)

    assert response.status == 200
    assert response.cookies["test"] == "pass"
    assert cookie_expires == expires_time


@pytest.mark.parametrize("expires", ["Fri, 21-Dec-2018 15:30:00 GMT"])
def test_cookie_expires_illegal_instance_type(expires):
    c = Cookie("test_cookie", "value")
    with pytest.raises(expected_exception=TypeError) as e:
        c["expires"] = expires
        assert e.message == "Cookie 'expires' property must be a datetime"


@pytest.mark.parametrize("value", ("foo=one; foo=two", "foo=one;foo=two"))
def test_request_with_duplicate_cookie_key(value):
    headers = Header({"Cookie": value})
    request = Request(b"/", headers, "1.1", "GET", Mock(), Mock())

    assert request.cookies["foo"] == ["one", "two"]
    assert request.cookies.get("foo") == "one"
    assert request.cookies.getlist("foo") == ["one", "two"]
    assert request.cookies.get("bar") is None


def test_cookie_jar_cookies():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie("foo", "one")
    jar.add_cookie("foo", "two", domain="example.com")

    assert len(jar.cookies) == 2
    assert len(headers) == 2


def test_cookie_jar_has_cookie():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie("foo", "one")
    jar.add_cookie("foo", "two", domain="example.com")

    assert jar.has_cookie("foo")
    assert jar.has_cookie("foo", domain="example.com")
    assert not jar.has_cookie("foo", path="/unknown")
    assert not jar.has_cookie("bar")


def test_cookie_jar_get_cookie():
    headers = Header()
    jar = CookieJar(headers)
    cookie1 = jar.add_cookie("foo", "one")
    cookie2 = jar.add_cookie("foo", "two", domain="example.com")

    assert jar.get_cookie("foo") is cookie1
    assert jar.get_cookie("foo", domain="example.com") is cookie2
    assert jar.get_cookie("foo", path="/unknown") is None
    assert jar.get_cookie("bar") is None


def test_cookie_jar_add_cookie_encode():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie("foo", "one")
    jar.add_cookie(
        "foo",
        "two",
        domain="example.com",
        path="/something",
        secure=True,
        max_age=999,
        httponly=True,
        samesite="strict",
    )
    jar.add_cookie("foo", "three", secure_prefix=True)
    jar.add_cookie("foo", "four", host_prefix=True)
    jar.add_cookie("foo", "five", host_prefix=True, partitioned=True)

    encoded = [str(cookie) for cookie in jar.cookies]
    assert encoded == [
        "foo=one; Path=/; SameSite=Lax; Secure",
        "foo=two; Path=/something; Domain=example.com; Max-Age=999; SameSite=Strict; Secure; HttpOnly",  # noqa
        "__Secure-foo=three; Path=/; SameSite=Lax; Secure",
        "__Host-foo=four; Path=/; SameSite=Lax; Secure",
        "__Host-foo=five; Path=/; SameSite=Lax; Secure; Partitioned",
    ]


def test_cookie_jar_old_school_cookie_encode():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie("foo", "one")
    jar.add_cookie(
        "bar",
        "two",
        domain="example.com",
        path="/something",
        secure=True,
        max_age=999,
        httponly=True,
        samesite="strict",
    )

    assert [str(cookie) for cookie in jar.cookies] == [
        "foo=one; Path=/; SameSite=Lax; Secure",
        "bar=two; Path=/something; Domain=example.com; Max-Age=999; SameSite=Strict; Secure; HttpOnly",  # noqa
    ]


def test_cookie_jar_delete_cookie_encode():
    headers = Header()
    jar = CookieJar(headers)
    jar.delete_cookie("foo")
    jar.delete_cookie("foo", domain="example.com")

    encoded = [str(cookie) for cookie in jar.cookies]
    assert encoded == [
        'foo=""; Path=/; Max-Age=0; Secure',
        'foo=""; Path=/; Domain=example.com; Max-Age=0; Secure',
    ]


def test_cookie_jar_delete_nonsecure_cookie():
    headers = Header()
    jar = CookieJar(headers)
    jar.delete_cookie("foo", domain="example.com", secure=False)

    encoded = [str(cookie) for cookie in jar.cookies]
    assert encoded == [
        'foo=""; Path=/; Domain=example.com; Max-Age=0',
    ]


@pytest.mark.parametrize(
    "arguments, attributes",
    [
        ({}, "; Secure"),
        ({"secure": False}, ""),
        ({"samesite": "None"}, "; SameSite=None; Secure"),
        ({"secure": False, "samesite": "Lax"}, "; SameSite=Lax"),
    ],
)
def test_delete_cookie_with_the_attributes_it_was_set_with(arguments, attributes):
    response, jar = text(""), CookieJar(Header())
    response.delete_cookie("foo", **arguments)
    jar.delete_cookie("foo", **arguments)
    for cookies in (response.cookies.cookies, jar.cookies):
        assert [str(cookie) for cookie in cookies] == [f'foo=""; Path=/; Max-Age=0{attributes}']


def test_cookie_jar_delete_existing_cookie():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie(
        "foo", "test", secure=True, domain="example.com", samesite="Strict"
    )
    jar.delete_cookie("foo", domain="example.com", secure=True)

    encoded = [str(cookie) for cookie in jar.cookies]
    # deletion cookie contains samesite=Strict as was in original cookie
    assert encoded == [
        'foo=""; Path=/; Domain=example.com; '
        "Max-Age=0; SameSite=Strict; Secure"
    ]


def test_cookie_jar_delete_existing_nonsecure_cookie():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie(
        "foo", "test", secure=False, domain="example.com", samesite="Strict"
    )
    jar.delete_cookie("foo", domain="example.com", secure=False)

    encoded = [str(cookie) for cookie in jar.cookies]
    # deletion cookie contains samesite=Strict as was in original cookie
    assert encoded == [
        'foo=""; Path=/; Domain=example.com; Max-Age=0; SameSite=Strict',
    ]


def test_cookie_jar_delete_existing_nonsecure_cookie_bad_prefix():
    headers = Header()
    jar = CookieJar(headers)
    jar.add_cookie(
        "foo", "test", secure=False, domain="example.com", samesite="Strict"
    )
    message = (
        "Cannot set host_prefix on a cookie without "
        "path='/', domain=None, and secure=True"
    )
    with pytest.raises(ServerError, match=message):
        jar.delete_cookie(
            "foo",
            domain="example.com",
            secure=False,
            secure_prefix=True,
            host_prefix=True,
        )


def test_cookie_jar_old_school_delete_encode():
    headers = Header()
    jar = CookieJar(headers)
    jar.delete_cookie("foo")

    encoded = [str(cookie) for cookie in jar.cookies]
    assert encoded == [
        'foo=""; Path=/; Max-Age=0; Secure',
    ]


def test_bad_cookie_prarms():
    headers = Header()
    jar = CookieJar(headers)

    with pytest.raises(
        ServerError,
        match=(
            "Both host_prefix and secure_prefix were requested. "
            "A cookie should have only one prefix."
        ),
    ):
        jar.add_cookie("foo", "bar", host_prefix=True, secure_prefix=True)

    with pytest.raises(
        ServerError,
        match="Cannot set host_prefix on a cookie without secure=True",
    ):
        jar.add_cookie("foo", "bar", host_prefix=True, secure=False)

    with pytest.raises(
        ServerError,
        match="Cannot set host_prefix on a cookie unless path='/'",
    ):
        jar.add_cookie(
            "foo", "bar", host_prefix=True, secure=True, path="/foo"
        )

    with pytest.raises(
        ServerError,
        match="Cannot set host_prefix on a cookie with a defined domain",
    ):
        jar.add_cookie(
            "foo", "bar", host_prefix=True, secure=True, domain="foo.bar"
        )

    with pytest.raises(
        ServerError,
        match="Cannot set secure_prefix on a cookie without secure=True",
    ):
        jar.add_cookie("foo", "bar", secure_prefix=True, secure=False)

    with pytest.raises(
        ServerError,
        match=(
            "Cannot create a partitioned cookie without "
            "also setting host_prefix=True"
        ),
    ):
        jar.add_cookie("foo", "bar", partitioned=True)


def test_cookie_accessors(app: OldmanServer):
    @app.get("/")
    async def handler(request: Request):
        return json(
            {
                "getitem": {
                    "one": request.cookies["one"],
                    "two": request.cookies["two"],
                    "three": request.cookies["three"],
                },
                "get": {
                    "one": request.cookies.get("one", "fallback"),
                    "two": request.cookies.get("two", "fallback"),
                    "three": request.cookies.get("three", "fallback"),
                    "four": request.cookies.get("four", "fallback"),
                },
                "getlist": {
                    "one": request.cookies.getlist("one"),
                    "two": request.cookies.getlist("two"),
                    "three": request.cookies.getlist("three"),
                    "four": request.cookies.getlist("four"),
                    "five": request.cookies.getlist("five", ["fallback"]),
                },
                "getattr": {
                    "one": request.cookies.one,
                    "two": request.cookies.two,
                    "three": request.cookies.three,
                    "four": request.cookies.four,
                },
            }
        )

    _, response = app.test_client.get(
        "/",
        cookies={
            "__Host-one": "1",
            "__Secure-two": "2",
            "three": "3",
        },
    )

    assert response.json == {
        "getitem": {
            "one": ["1"],
            "two": ["2"],
            "three": ["3"],
        },
        "get": {
            "one": "1",
            "two": "2",
            "three": "3",
            "four": "fallback",
        },
        "getlist": {
            "one": ["1"],
            "two": ["2"],
            "three": ["3"],
            "four": [],
            "five": ["fallback"],
        },
        "getattr": {
            "one": "1",
            "two": "2",
            "three": "3",
            "four": "",
        },
    }


def test_a_cookie_sent_with_a_prefix_comes_first():
    sent = {"a": ["1"], "__Secure-a": ["2"], "__Host-a": ["3", "4"]}
    for values in (["3", "4"], ["2"], ["1"]):
        cookies = CookieRequestParameters(sent)
        assert cookies["a"] == cookies.getlist("a") == values
        assert cookies.get("a", "none") == cookies.a == values[0]
        del sent[next(name for name in reversed(sent))]
    for cookies in (CookieRequestParameters(sent), CookieRequestParameters({"b": ["1"]})):
        assert cookies.get("a") is None and cookies.get("a", "none") == "none"
        assert cookies.getlist("a") == [] and cookies.getlist("a", ["none"]) == ["none"]
        with pytest.raises(KeyError, match="^'a'$"):
            cookies["a"]


class Written(str, Enum):  # as "Written.A"
    A = "a"


class Value(StrEnum):  # as "a"
    A = "a"


@pytest.mark.parametrize("names", [
    [(Written.A, None), (Value.A, "1"), ("a", "1")], [("a", "1"), (Value.A, "1"), (Written.A, None)],
    [(1, "2"), (1.0, None), (True, "3")], [(True, "3"), (1.0, None), (1, "2")]])
def test_names_that_are_equal_and_written_differently(names):
    cookies = CookieRequestParameters({"__Host-a": ["1"], "__Host-1": ["2"], "__Host-True": ["3"]})
    for name, value in names:
        assert cookies.get(name) == value


@pytest.mark.parametrize("quoted", ["x", '"x"', '"\\x"'])  # the last is parsed in Python on every server
def test_a_cookie_sent_with_and_without_a_prefix(app, quoted):
    @app.get("/")
    def handler(request):
        cookies = request.cookies
        assert type(cookies) is CookieRequestParameters
        assert dict(cookies) == {"__Host-a": ["1", "2"], "a": ["3", "4"], "b": ["x"]}
        del cookies["__Host-a"]
        after = cookies.get("a")
        cookies["__Secure-a"] = ["5"]
        return json([after, cookies.get("a"), cookies.getlist("a"), cookies.get("b")])

    _, response = app.test_client.get("/", headers={"cookie": f"__Host-a=1; a=3; __Host-a=2; a=4; b={quoted}"})
    assert response.json == ["3", "5", ["5"], "x"]


@pytest.mark.parametrize("headers", [{}, {"cookie": ""}, {"cookie": ";"}])
def test_a_request_without_cookies(app, headers):
    @app.get("/")
    def handler(request):
        cookies = request.cookies
        assert type(cookies) is CookieRequestParameters
        assert request.cookies is cookies
        return json([cookies, cookies.get("a"), cookies.a, "a" in cookies])

    _, response = app.test_client.get("/", headers=headers)
    assert response.json == [{}, None, "", False]


def test_a_name_that_is_not_a_str_is_not_found():
    cookies = CookieRequestParameters(parse_cookie("a=1"))
    assert cookies.get(None) is None and cookies.get(5, "x") == "x" and cookies.getlist(None) == []


def test_cookie_accessor_hyphens():
    cookies = CookieRequestParameters({"session-token": ["abc123"]})

    assert cookies.get("session-token") == cookies.session_token


def test_cookie_passthru(app):
    cookie_jar = None

    @app.route("/")
    def handler(request):
        nonlocal cookie_jar
        response = text("OK")
        response.add_cookie("one", "1", host_prefix=True)
        response.delete_cookie("two", secure_prefix=True)
        cookie_jar = response.cookies
        return response

    _, response = app.test_client.get("/")

    assert cookie_jar.get_cookie("two", secure_prefix=True).max_age == 0
    assert len(response.cookies) == 1
    assert response.cookies["__Host-one"] == "1"


def test_get_cookies_of_a_request_class_that_returns_nothing(app):
    """Setting parsed_cookies is enough, as Request.cookies always took it."""
    class Own(Request):
        def get_cookies(self):
            self.parsed_cookies = {"mine": 1}

    app.request_class = Own

    @app.get("/")
    async def handler(request):
        return json([request.cookies, request.cookies])

    _, response = app.test_client.get("/")
    assert response.json == [{"mine": 1}, {"mine": 1}]


@pytest.mark.parametrize(
    "expires",
    (
        datetime(2030, 1, 1, 18, 30),
        datetime(2030, 1, 1, 18, 30, tzinfo=timezone.utc),
        datetime(2030, 1, 2, 2, 30, tzinfo=timezone(timedelta(hours=8))),
        datetime(2030, 1, 1, 10, 30, tzinfo=timezone(timedelta(hours=-8))),
    ),
)
def test_the_expiry_is_sent_in_utc(expires):
    cookie = Cookie("a", "b", expires=expires)
    assert "expires=Tue, 01-Jan-2030 18:30:00 GMT" in str(cookie)
    assert cookie.expires is expires


def test_an_expiry_that_utc_cannot_express_is_sent_as_it_stands():
    never = datetime.max.replace(tzinfo=timezone(timedelta(hours=-8)))
    assert "expires=Fri, 31-Dec-9999 23:59:59 GMT" in str(Cookie("a", "b", expires=never))
