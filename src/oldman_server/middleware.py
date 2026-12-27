from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from enum import IntEnum, auto
from itertools import count
from types import SimpleNamespace

from oldman_server.cookies.request import (
    COOKIE_NAME_RESERVED_CHARS,
    CookieRequestParameters,
)
from oldman_server.models.handler_types import MiddlewareType


class MiddlewareLocation(IntEnum):
    REQUEST = auto()
    RESPONSE = auto()


class Middleware:
    """Middleware object that is used to encapsulate middleware functions.

    This should generally not be instantiated directly, but rather through
    the `oldman_server.OldmanServer.middleware` decorator and its variants.

    Args:
        func (MiddlewareType): The middleware function to be called.
        location (MiddlewareLocation): The location of the middleware.
        priority (int): The priority of the middleware.
        needs_cookie (str | None): Request middleware only: the name of a
            cookie without which the function is not called.
        needs_ctx (str | None): Response middleware only: the name of an
            attribute of `request.ctx` without which it is not called.
    """

    _counter = count()
    count: int

    __slots__ = (
        "func",
        "priority",
        "location",
        "definition",
        "needs_cookie",
        "needs_ctx",
    )

    def __init__(
        self,
        func: MiddlewareType,
        location: MiddlewareLocation,
        priority: int = 0,
        needs_cookie: str | None = None,
        needs_ctx: str | None = None,
    ) -> None:
        for argument, name, where in (
            ("needs_cookie", needs_cookie, MiddlewareLocation.REQUEST),
            ("needs_ctx", needs_ctx, MiddlewareLocation.RESPONSE),
        ):
            if name is None:
                continue
            if location is not where:
                raise TypeError(
                    f"{argument}= is for {where.name.lower()} middleware"
                )
            if not isinstance(name, str):
                raise TypeError(f"{argument}= takes a name, not {name!r}")
            if not name:
                raise ValueError(f"{argument}= takes a name")
        if needs_cookie and COOKIE_NAME_RESERVED_CHARS.search(needs_cookie):
            raise ValueError(f"No cookie can have the name {needs_cookie!r}")
        self.func = func
        self.priority = priority
        self.location = location
        self.definition = next(Middleware._counter)
        self.needs_cookie = needs_cookie
        self.needs_ctx = needs_ctx

    def __call__(self, *args, **kwargs):
        return self.func(*args, **kwargs)

    def __hash__(self) -> int:
        return hash(self.func)

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}("
            f"func=<function {getattr(self.func, '__name__', self.func)}>, "
            f"priority={self.priority}, "
            f"location={self.location.name})"
        )

    def finds_cookie(self, request) -> bool:
        """Whether the request may have the cookie `needs_cookie`.
        (request_sanic_calls in native/bridge.cc asks the same.)

        True for every cookie that `request.cookies` has: once those were
        read, other middleware may have changed them, so they are looked at,
        whatever the values are. Until then the name is looked for in what they
        are read from: the name alone, as spaces may surround it and a prefix
        (`__Host-`) precede it. It may also be found in another name or in a
        value.
        """
        if (cookies := request.parsed_cookies) is not None:
            # (Called this way, as it may have become an ordinary dict.)
            sent = CookieRequestParameters._sent_name(cookies, self.needs_cookie)
            return sent in cookies
        return self.needs_cookie in request.headers.get("cookie", "")

    def finds_ctx(self, request) -> bool:
        """Whether something has put the name `needs_ctx` on `request.ctx`.

        Asked of its `__dict__`: a context can make up values when they are
        read. Contexts of other types than the default's may keep them
        elsewhere, so there it is always True. (has_response_middleware in
        native/bridge.cc asks the same.)
        """
        ctx = request._ctx
        return ctx is not None and (
            not isinstance(ctx, SimpleNamespace) or self.needs_ctx in vars(ctx)
        )

    @property
    def order(self) -> tuple[int, int]:
        """Return a tuple of the priority and definition order.

        This is used to sort the middleware.

        Returns:
            tuple[int, int]: The priority and definition order.
        """
        return (self.priority, -self.definition)

    @classmethod
    def of(
        cls,
        middleware: Middleware | MiddlewareType,
        location: MiddlewareLocation,
        priority: int | None = None,
        needs_cookie: str | None = None,
        needs_ctx: str | None = None,
    ) -> Middleware:
        """The Middleware of a function. A Middleware stays the one it is, or
        is made again when something else is asked for than it has."""
        if not isinstance(middleware, Middleware):
            return cls(
                middleware, location, priority or 0, needs_cookie, needs_ctx
            )
        had = middleware.priority, middleware.needs_cookie, middleware.needs_ctx
        given = tuple(
            old if new is None else new
            for old, new in zip(had, (priority, needs_cookie, needs_ctx))
        )
        if given == had:
            return middleware
        return cls(middleware.func, location, *given)

    @classmethod
    def convert(
        cls,
        *middleware_collections: Sequence[Middleware | MiddlewareType],
        location: MiddlewareLocation,
    ) -> deque[Middleware]:
        """Convert middleware collections to a deque of Middleware objects.

        Args:
            *middleware_collections (Sequence[Union[Middleware, MiddlewareType]]):
                The middleware collections to convert.
            location (MiddlewareLocation): The location of the middleware.

        Returns:
            Deque[Middleware]: The converted middleware.
        """  # noqa: E501
        return deque(
            [
                middleware
                if isinstance(middleware, Middleware)
                else Middleware(middleware, location)
                for collection in middleware_collections
                for middleware in collection
            ]
        )

    @classmethod
    def reset_count(cls) -> None:
        """Reset the counter for the middleware definition order.

        This is used for testing.

        Returns:
            None
        """
        cls._counter = count()
        cls.count = next(cls._counter)
