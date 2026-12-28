"""A framework's check of who is calling, spared where the answer is plain.

For frameworks that put a check of their own in front of a view (an
authentication decorator). Most requests of programs carry the same few
credentials in one header, so on the native host the comparison, and the
request's context, need no Python: `credential_guard()` calls the view at once
for a request with known credentials, and the framework's check for every other.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import update_wrapper
from inspect import iscoroutinefunction, markcoroutinefunction
from types import MappingProxyType
from typing import Any


@dataclass(frozen=True, slots=True, eq=False)
class KnownCredentials:
    """The credentials an application knows, for `app.known_credentials`.

    For tens of values, as a request's is compared with every one of them, not
    for the credentials of all users.

    Nothing changes in it once it is made. To change what is known, assign
    another: the views guarded by `credential_guard()` go by it from the next
    request on. A framework assigns one each time it sets up authentication,
    and None where the rules below cannot say what its check does.

    Args:
        headers (Mapping): For each header that any way of authenticating
            looks at, the complete values known, and for each value what is
            set on `request.ctx` for it, by name. A header whose values only
            the check can judge (a signed token) has none: `{}`.
        decided (Iterable[str]): Names in `vars(request.ctx)` that mean somebody
            has decided who is calling, whatever they hold. Those that the values
            above set are always among them; name all that the check looks at,
            as there may be no values.
        complete (bool): Whether a request without any of these headers, and
            without these names, has no credentials at all. False where some
            way of authenticating looks at something else (the address of the
            client), or where nobody knows what it looks at.

    Examples:
        ```python
        app.known_credentials = KnownCredentials(
            {"x-api-key": {"kX3...": {"user": anonymous, "auth": Caller("monitor")}}},
            decided=("session",),
            complete=True,
        )
        ```
    """

    headers: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(repr=False)
    decided: Iterable[str] = ()
    complete: bool = False

    def __post_init__(self) -> None:
        # The errors do not show a value: it is a secret.
        headers = {}
        for header, known in self.headers.items():
            if not isinstance(header, str):
                raise TypeError(f"The name of a header, not {header!r}")
            name = header.lower()
            if not name or not name.isascii() or name in headers:
                raise ValueError(f"Not the name of one more header: {header!r}")
            headers[name] = MappingProxyType(
                {_checked(value, name): _names(known[value]) for value in known}
            )
        if isinstance(self.decided, str):
            raise TypeError(f"decided= takes names, not {self.decided!r}")
        object.__setattr__(self, "headers", MappingProxyType(headers))
        object.__setattr__(self, "decided", tuple(_names(dict.fromkeys(self.decided))))
        object.__setattr__(self, "complete", bool(self.complete))

    def _table(self, admits: Callable[[Mapping[str, Any]], Any]) -> tuple:
        """What CredentialGuard (native/bridge.cc) goes by at one view."""
        names = dict.fromkeys(self.decided)
        headers = []
        for header, known in self.headers.items():
            for written in known.values():
                names.update(dict.fromkeys(written))
            headers.append((header.encode(), tuple(
                (value.encode(), tuple(written.items()))
                for value, written in known.items()
                if admits(written)
            )))
        return tuple(headers), tuple(names), self.complete


def _checked(value: Any, header: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{header}: a known value is a str, not {type(value).__name__}")
    try:
        if value and value.encode():
            return value
    except UnicodeEncodeError:
        pass
    raise ValueError(f"{header}: a known value is empty, or not valid text")


def _names(values: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(values, Mapping):
        raise TypeError("What is set on request.ctx for a value is a mapping")
    for name in values:
        if not isinstance(name, str) or not name:
            raise TypeError(f"The name of an attribute of request.ctx, not {name!r}")
    return MappingProxyType(dict(values))


def credential_guard(
    handler: Callable[..., Awaitable[Any]],
    check: Callable[..., Awaitable[Any]],
    *,
    admits: Callable[[Mapping[str, Any]], Any],
    refuse: Callable[[Any], Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """What a framework's decorator returns in place of `check`.

    `check` is the framework's own: it finds out who is calling, and calls
    `handler` or answers itself. It decides everything; the other two only
    save calling it, where `app.known_credentials` says what it would do:

    - one of the headers listed there came, once and alone, with a value known
      there, for which `admits` is true: what belongs to the value is set on
      `request.ctx`, and `handler` is called.
    - none of them came, and the list is complete: `refuse` is called.

    Neither happens where a name listed there is in `vars(request.ctx)`
    already, where the request has a context that is not a
    `types.SimpleNamespace`, after the headers have been changed, or with a
    request passed by keyword. The asyncio server always calls `check`.

    A request class may make contexts of its own, but `make_context()` must
    set none of these names, and `ctx` has to be the one of `Request`.

    Args:
        handler: The view: a coroutine function, or a method that is one. For
            any other, `check` is returned.
        check: Called as the view is; returns an awaitable.
        admits: Whether the view is for the caller for whom these values are
            set on `request.ctx`. Asked once for each known value, and again
            only when `app.known_credentials` is another; what it raises is
            raised by the view.
        refuse: Given the request, an awaitable of the answer to one without
            credentials: the one `check` would give, made anew every time.

    Returns:
        A coroutine function with the name and the attributes of `check`;
        `check` itself where the native host is not installed.

    Examples:
        ```python
        def api_key_required(handler):
            @wraps(handler)
            async def check(request, *args, **kwargs):
                request.ctx.auth = await authenticate(request)
                if not admitted(request.ctx.auth):
                    return await refuse(request)
                return await handler(request, *args, **kwargs)

            return credential_guard(
                handler, check, admits=lambda values: admitted(values["auth"]), refuse=refuse
            )
        ```
    """
    if not iscoroutinefunction(handler):
        return check
    try:
        from oldman_server.native._native import CredentialGuard
    except ImportError:
        return check

    def table(known: Any) -> tuple | None:
        return known._table(admits) if type(known) is KnownCredentials else None

    # The type has the mark, so that a decorator around a view does not get it
    # with what functools.wraps() copies.
    markcoroutinefunction(CredentialGuard)
    return update_wrapper(CredentialGuard(handler, check, table, refuse), check)
