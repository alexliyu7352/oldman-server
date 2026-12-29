"""A framework's check of who is calling, spared where the answer is plain.

For frameworks that put a check of their own in front of a view (an
authentication decorator). Most requests of programs carry the same few
credentials in one header, so on the native host the comparison, and the
request's context, need no Python: `credential_guard()` calls the view at once
for a request with known credentials, and the framework's check for every other.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import update_wrapper
from inspect import iscoroutinefunction, markcoroutinefunction
from itertools import count
from time import monotonic
from types import MappingProxyType
from typing import Any


#: For each header, the most values that `KnownCredentials.remember()` keeps.
REMEMBERED = 1024
# Of each call of remember() in this process: the views keep by it whom they admit.
_numbers = count(1)


@dataclass(frozen=True, slots=True, eq=False)
class KnownCredentials:
    """The credentials an application knows, for `app.known_credentials`.

    For tens of values, as a request's is compared with every one of them, not
    for the credentials of all users: a value that the check has found good
    (a signed token) can be remembered for a while, with `remember()`.

    What it lists does not change once it is made. To change that, assign
    another, which remembers nothing yet: the views guarded by
    `credential_guard()` go by it from the next request on. A framework assigns
    one each time it sets up authentication, and None where the rules below
    cannot say what its check does.

    Args:
        headers (Mapping): For each header that any way of authenticating
            looks at, the complete values known, and for each value what is
            set on `request.ctx` for it, by name. A header whose values only
            the check can judge (a signed token) has none: `{}`.
        decided (Iterable[str]): Names in `vars(request.ctx)` that mean somebody
            has decided who is calling, whatever they hold. Those that the values
            above set are always among them; name all that the check looks at,
            as there may be no values, and all that `remember()` is to set.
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
    # What remember() was given, by header: {value: (number, until, values, items of values)}.
    # The views keep these dicts: they are changed, never replaced.
    _remembered: Mapping[str, OrderedDict[bytes, tuple]] = field(init=False, repr=False)
    # All the names that `decided` is about.
    _deciding: frozenset[str] = field(init=False, repr=False)
    # When all was forgotten last; made, it has nothing of what was found before.
    _forgotten: float = field(init=False, repr=False, default_factory=monotonic)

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
        object.__setattr__(self, "_remembered", MappingProxyType({name: OrderedDict() for name in headers}))
        written = (names for known in headers.values() for names in known.values())
        object.__setattr__(self, "_deciding", frozenset(self.decided).union(*written))

    def remember(
        self,
        header: str,
        value: str,
        values: Mapping[str, Any],
        until: float,
        *,
        began: float,
    ) -> None:
        """Take a value that the check has found good as known, for a while.

        For the check to call. Until then, the views guarded by
        `credential_guard()` take the value as one that is listed: a request
        with it gets `values`, the same objects each time, where `admits` is
        true for them. Every worker remembers for itself, for each header the
        1,024 values remembered last. A value that is dropped, or whose time is
        over, is the check's again, which may remember it anew.

        Only where the check goes by this value alone: another request with it
        has perhaps another address, path or tenant, and is not checked. (What
        differs by view is for `admits`.)

        For the thread of the event loop, as `forget()` is.

        Args:
            header (str): One of the headers listed.
            value (str): The complete value of the header.
            values (Mapping): What is set on `request.ctx` for it, by name:
                names that are listed, by `decided` or by a known value.
            until (float): When it is over, by `time.monotonic()` (not
                `time.time()`, by which it would not end). Looked at for each
                request.
            began (float): When the check began, by `time.monotonic()`: before
                it looked whether the value was revoked. Nothing is remembered
                if `forget()` was called since, or this object made: the reason
                for that may have come too late for the check to see it. A time
                to come is refused: by `time.time()`, `forget()` would not count.
        """
        name = header.lower()
        if name not in self._remembered:
            raise ValueError(f"Not one of the headers listed: {header!r}")
        key, written = _checked(value, name).encode(), _names(values)
        if not self._deciding.issuperset(written):
            raise ValueError(f"Names to list in decided=: {sorted(set(written) - self._deciding)}")
        until = float(until)
        if began > monotonic():
            raise ValueError("began= is a time of time.monotonic(), before the check")
        if began <= self._forgotten:
            return
        remembered = self._remembered[name]
        remembered.pop(key, None)  # so that it is the last again
        if len(remembered) >= REMEMBERED:
            remembered.popitem(last=False)
        remembered[key] = next(_numbers), until, written, tuple(written.items())

    def forget(self) -> None:
        """Forget all that `remember()` was given: from the next request on, the
        check decides again. For when a token is revoked, or a user changes.

        Only in this worker. What a check that is under way finds is not
        remembered, by when it `began`.
        """
        object.__setattr__(self, "_forgotten", monotonic())
        for remembered in self._remembered.values():
            remembered.clear()

    def _table(self, admits: Callable[[Mapping[str, Any]], Any]) -> tuple:
        """What CredentialGuard (native/bridge.cc) goes by at one view."""
        headers = []
        for header, known in self.headers.items():
            listed = tuple(
                (value.encode(), tuple(written.items()))
                for value, written in known.items()
                if admits(written)
            )
            headers.append((header.encode(), (listed, self._remembered[header])))
        return tuple(headers), tuple(self._deciding), self.complete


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
            set on `request.ctx`. Not asked at every request: the answer for a
            known value is kept until `app.known_credentials` is another, for
            a remembered one until it is remembered anew. What it raises is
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
    return update_wrapper(CredentialGuard(handler, check, table, admits, refuse), check)
