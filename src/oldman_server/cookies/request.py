import re

from typing import Any

from oldman_server.cookies.response import Cookie
from oldman_server.request.parameters import RequestParameters


COOKIE_NAME_RESERVED_CHARS = re.compile(
    '[\x00-\x1f\x7f-\xff()<>@,;:\\\\"/[\\]?={} \x09]'
)
ESCAPE_PATTERN = re.compile(r"\\(?:([0-3][0-7][0-7])|(.))")
_HOST_PREFIX, _SECURE_PREFIX = Cookie.HOST_PREFIX, Cookie.SECURE_PREFIX


def _with_prefixes(name: str) -> tuple[str, str]:
    return f"{_HOST_PREFIX}{name}", f"{_SECURE_PREFIX}{name}"


class _KnownWithPrefixes(dict):
    """_with_prefixes() of the names that were asked for before: programs ask
    for few, again and again. The native host reads it too: with an lru_cache,
    which it would have to call, a lookup takes a quarter longer."""

    def __missing__(self, name: str) -> tuple[str, str]:
        if len(self) >= 256:
            self.clear()
        made = self[name] = _with_prefixes(name)
        return made


_known_with_prefixes = _KnownWithPrefixes()


def sent_name(cookies: dict, name: str) -> str:
    """The name that a cookie was sent with: with a prefix, if it was."""
    # Names that are equal may be written differently, as members of enums are.
    host, secure = (
        _known_with_prefixes[name] if type(name) is str
        else _with_prefixes(name)
    )
    return host if host in cookies else secure if secure in cookies else name


def _unescape(escape: re.Match) -> str:
    return chr(int(escape[1], 8)) if escape[1] else escape[2]


# Set by the native host (oldman_server.native.host): native_parse_cookie(raw, kind)
# returns parse_cookie_as()'s result for the strings it parses natively, or None
# to parse them there.
native_parse_cookie = None


def parse_cookie(raw: str) -> dict[str, list[str]]:
    """Parses a raw cookie string into a dictionary.

    The function takes a raw cookie string (usually from HTTP headers) and
    returns a dictionary where each key is a cookie name and the value is a
    list of values for that cookie. The function handles quoted values and
    skips invalid cookie names.

    Args:
        raw (str): The raw cookie string to be parsed.

    Returns:
        Dict[str, List[str]]: A dictionary containing the cookie names as keys
        and a list of values for each cookie.

    Example:
        ```python
        raw = 'name1=value1; name2="value2"; name3=value3'
        cookies = parse_cookie(raw)
        # cookies will be {'name1': ['value1'], 'name2': ['value2'], 'name3': ['value3']}
        ```
    """  # noqa: E501
    return parse_cookie_as(raw, dict)


def parse_cookie_as(raw: str, kind: type[dict]) -> dict[str, list[str]]:
    """parse_cookie(), with the cookies in a `kind`, a class of dict."""
    if native_parse_cookie is not None:
        parsed = native_parse_cookie(raw, kind)
        if parsed is not None:
            return parsed

    cookies: dict[str, list[str]] = {}

    for token in raw.split(";"):
        name, sep, value = token.partition("=")
        name = name.strip()
        value = value.strip()

        # Support cookies =value or plain value with no name
        # https://github.com/httpwg/http-extensions/issues/159
        if not sep:
            if not name:
                # Empty value like ;; or a cookie header with no value
                continue
            name, value = "", name

        if COOKIE_NAME_RESERVED_CHARS.search(name):  # no cov
            continue

        if len(value) > 2 and value[0] == '"' and value[-1] == '"':
            value = ESCAPE_PATTERN.sub(_unescape, value[1:-1])

        if name in cookies:
            cookies[name].append(value)
        else:
            cookies[name] = [value]

    return cookies if kind is dict else kind(cookies)


class CookieRequestParameters(RequestParameters):
    """A container for accessing single and multiple cookie values.

    Because the HTTP standard allows for multiple cookies with the same name,
    a standard dictionary cannot be used to access cookie values. This class
    provides a way to access cookie values in a way that is similar to a
    dictionary, but also allows for accessing multiple values for a single
    cookie name when necessary.

    Args:
        cookies (Dict[str, List[str]]): A dictionary containing the cookie
            names as keys and a list of values for each cookie.

    Example:
        ```python
        raw = 'name1=value1; name2="value2"; name3=value3'
        cookies = parse_cookie(raw)
        # cookies will be {'name1': ['value1'], 'name2': ['value2'], 'name3': ['value3']}

        request_cookies = CookieRequestParameters(cookies)
        request_cookies['name1']  # ['value1']
        request_cookies.get('name1')  # 'value1'
        request_cookies.getlist('name1')  # ['value1']
        ```
    """  # noqa: E501

    def __getitem__(self, key: str) -> list[str]:
        return super().__getitem__(sent_name(self, key))

    def __getattr__(self, key: str) -> str:
        if key.startswith("_"):
            return self.__getattribute__(key)
        key = key.rstrip("_").replace("_", "-")
        return str(self.get(key, ""))

    # The native host answers most of these itself (cookies_get in
    # native/bridge.cc) and calls this for the rest.
    def get(self, name: str, default: Any | None = None) -> Any | None:
        # Without cookies, as most requests are, nothing is looked for.
        values = dict.get(self, sent_name(self, name)) if self else None
        return default if values is None else values[0]

    def getlist(
        self, name: str, default: list[Any] | None = None
    ) -> list[Any]:
        return super().getlist(sent_name(self, name), default)


# By which the native host knows that the program has put no other in its place.
get_in_python = CookieRequestParameters.get
