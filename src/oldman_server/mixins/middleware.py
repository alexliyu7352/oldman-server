from __future__ import annotations

from collections import deque
from functools import partial
from operator import attrgetter
from typing import Callable, overload

from oldman_server.base.meta import AppMeta
from oldman_server.middleware import Middleware, MiddlewareLocation
from oldman_server.models.futures import FutureMiddleware, MiddlewareType
from oldman_server.router import Router


class MiddlewareMixin(metaclass=AppMeta):
    router: Router

    def __init__(self, *args, **kwargs) -> None:
        self._future_middleware: list[FutureMiddleware] = []

    def _apply_middleware(self, middleware: FutureMiddleware):
        raise NotImplementedError  # noqa

    @overload
    def middleware(
        self,
        middleware_or_request: MiddlewareType,
        attach_to: str = "request",
        apply: bool = True,
        *,
        priority: int = 0,
        needs_cookie: str | None = None,
        needs_ctx: str | None = None,
    ) -> MiddlewareType: ...

    @overload
    def middleware(
        self,
        middleware_or_request: str,
        attach_to: str = "request",
        apply: bool = True,
        *,
        priority: int = 0,
        needs_cookie: str | None = None,
        needs_ctx: str | None = None,
    ) -> Callable[[MiddlewareType], MiddlewareType]: ...

    def middleware(
        self,
        middleware_or_request: MiddlewareType | str,
        attach_to: str = "request",
        apply: bool = True,
        *,
        priority: int = 0,
        needs_cookie: str | None = None,
        needs_ctx: str | None = None,
    ) -> MiddlewareType | Callable[[MiddlewareType], MiddlewareType]:
        """Decorator for registering middleware.

        Decorate and register middleware to be called before a request is
        handled or after a response is created. Can either be called as
        *@app.middleware* or *@app.middleware('request')*. Although, it is
        recommended to use *@app.on_request* or *@app.on_response* instead
        for clarity and convenience.

        Args:
            middleware_or_request (Union[Callable, str]): Middleware function
                or the keyword 'request' or 'response'.
            attach_to (str, optional): When to apply the middleware;
                either 'request' (before the request is handled) or 'response'
                (after the response is created). Defaults to `'request'`.
            apply (bool, optional): Whether the middleware should be applied.
                Defaults to `True`.
            priority (int, optional): The priority level of the middleware.
                Higher priority runs earlier among request middleware and
                later among response middleware (the outer layer). Equal
                priorities keep registration order for request middleware
                and the reverse for response middleware. Defaults to `0`.
            needs_cookie (str | None): Call request middleware only for
                requests with this cookie (see `on_request`).
            needs_ctx (str | None): Call response middleware only when
                `request.ctx` has this name (see `on_response`).

        Returns:
            Union[Callable, Callable[[Callable], Callable]]: The decorated
                middleware function or a partial function depending on how
                the method was called.

        Example:
            ```python
            @app.middleware('request')
            async def custom_middleware(request):
                ...
            ```
        """

        def register_middleware(middleware, attach_to="request"):
            nonlocal apply

            middleware = Middleware(
                middleware,
                MiddlewareLocation[attach_to.upper()],
                priority,
                needs_cookie,
                needs_ctx,
            )
            future_middleware = FutureMiddleware(middleware, attach_to)
            self._future_middleware.append(future_middleware)
            if apply:
                self._apply_middleware(future_middleware)
            return middleware

        # Detect which way this was called, @middleware or @middleware('AT')
        if callable(middleware_or_request):
            return register_middleware(
                middleware_or_request, attach_to=attach_to
            )
        else:
            return partial(
                register_middleware, attach_to=middleware_or_request
            )

    def on_request(
        self, middleware=None, *, priority=0, needs_cookie: str | None = None
    ) -> MiddlewareType:
        """Register a middleware to be called before a request is handled.

        This is the same as *@app.middleware('request')*.

        Args:
            middleware (Callable, optional): A callable that takes in a
                request. Defaults to `None`.
            priority (int, optional): See `middleware`. Defaults to `0`.
            needs_cookie (str | None): The name of a cookie, as the client
                sends it (`request.cookies.session_id` reads `session-id`).
                The middleware is not called for a request without it, which
                costs next to nothing. It may still be called when the `Cookie`
                header only contains the name elsewhere, so it has to look for
                itself.

        Returns:
            Callable: The decorated middleware function or a partial function
                depending on how the method was called.

        Examples:
            ```python
            @app.on_request
            async def custom_middleware(request):
                request.ctx.custom = 'value'

            @app.on_request(needs_cookie="session_id")
            async def load_session(request):
                if session_id := request.cookies.get("session_id"):
                    request.ctx.session = await load(session_id)
            ```
        """
        if callable(middleware):
            return self.middleware(
                middleware,
                "request",
                priority=priority,
                needs_cookie=needs_cookie,
            )
        else:
            return partial(  # type: ignore
                self.middleware,
                attach_to="request",
                priority=priority,
                needs_cookie=needs_cookie,
            )

    def on_response(
        self, middleware=None, *, priority=0, needs_ctx: str | None = None
    ):
        """Register a middleware to be called after a response is created.

        This is the same as *@app.middleware('response')*.

        Args:
            middleware (Callable, optional): A callable that takes in a
                request and response. Defaults to `None`.
            priority (int, optional): See `middleware`. Defaults to `0`.
            needs_ctx (str | None): The name of an attribute of `request.ctx`.
                The middleware is not called when nothing has set it by the
                time it would run, which costs next to nothing; values that a
                context works out when they are read do not count until then.
                With a context that is not a `types.SimpleNamespace`, as the
                default one is, it is called whenever there is a context.

        Returns:
            Callable: The decorated middleware function or a partial function
                depending on how the method was called.

        Examples:
            ```python
            @app.on_response
            async def custom_middleware(request, response):
                response.headers['X-Server'] = 'oldman-server'

            @app.on_response(needs_ctx="session")
            async def save_session(request, response):
                await save(request.ctx.session)
            ```
        """
        if callable(middleware):
            return self.middleware(
                middleware, "response", priority=priority, needs_ctx=needs_ctx
            )
        else:
            return partial(
                self.middleware,
                attach_to="response",
                priority=priority,
                needs_ctx=needs_ctx,
            )

    def finalize_middleware(self) -> None:
        """Finalize the middleware configuration for the application.

        This method completes the middleware setup for the application.
        Middleware is used to process requests globally before they
        reach individual routes or after routes have been processed.

        Finalization consists of identifying defined routes and optimizing
        performance to meet the application's specific needs. If
        you are manually adding routes, after the server has started, you will
        typically want to use the `amend` context manager rather than
        calling this method directly.

        .. note::
            This method is usually called internally during the server setup
            process and does not typically need to be invoked manually.

        Example:
            ```python
            app.finalize_middleware()
            ```
        """
        for route in self.router.routes:
            request_middleware = Middleware.convert(
                self.request_middleware,  # type: ignore
                self.named_request_middleware.get(route.name, deque()),  # type: ignore  # noqa: E501
                location=MiddlewareLocation.REQUEST,
            )
            response_middleware = Middleware.convert(
                self.response_middleware,  # type: ignore
                self.named_response_middleware.get(route.name, deque()),  # type: ignore  # noqa: E501
                location=MiddlewareLocation.RESPONSE,
            )
            # Whether the native host is to look for cookies before any of them.
            route.extra.needs_cookie = any(
                middleware.needs_cookie is not None
                for middleware in request_middleware
            )
            route.extra.request_middleware = deque(
                sorted(
                    request_middleware,
                    key=attrgetter("order"),
                    reverse=True,
                )
            )
            route.extra.response_middleware = deque(
                sorted(
                    response_middleware,
                    key=attrgetter("order"),
                    reverse=True,
                )[::-1]
            )
        request_middleware = Middleware.convert(
            self.request_middleware,  # type: ignore
            location=MiddlewareLocation.REQUEST,
        )
        response_middleware = Middleware.convert(
            self.response_middleware,  # type: ignore
            location=MiddlewareLocation.RESPONSE,
        )
        self.request_middleware = deque(
            sorted(
                request_middleware,
                key=attrgetter("order"),
                reverse=True,
            )
        )
        self.response_middleware = deque(
            sorted(
                response_middleware,
                key=attrgetter("order"),
                reverse=True,
            )[::-1]
        )
