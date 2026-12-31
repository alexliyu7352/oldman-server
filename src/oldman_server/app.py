from __future__ import annotations

import asyncio
import logging
import logging.config
import re
import sys

from asyncio import (
    AbstractEventLoop,
    CancelledError,
    Task,
    ensure_future,
    get_running_loop,
    wait,
    wait_for,
)
from asyncio.futures import Future
from collections import defaultdict, deque
from collections.abc import Awaitable, Coroutine, Iterable, Iterator
from contextlib import contextmanager, suppress
from enum import Enum
from functools import partial, wraps
from inspect import isawaitable
from os import environ
from pathlib import Path
from socket import socket
from traceback import format_exc
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
    AnyStr,
    Callable,
    ClassVar,
    Generic,
    Literal,
    TypeVar,
    cast,
    overload,
)
from urllib.parse import urlencode, urlunparse

from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from oldman_server.routing.exceptions import FinalizationError, NotFound
from oldman_server.routing.route import Route

from oldman_server import compat
from oldman_server.application.state import ApplicationState, ServerStage
from oldman_server.base.root import BaseApp
from oldman_server.blueprint_group import BlueprintGroup
from oldman_server.blueprints import Blueprint
from oldman_server.compat import OS_IS_WINDOWS, enable_windows_color_support
from oldman_server.config import ENV_PREFIX, Config
from oldman_server.cors import CORS, CorsTable
from oldman_server.cors import compile as cors_compile, given_settings as cors_settings
from oldman_server.exceptions import (
    BadRequest,
    MethodNotAllowed,
    OldmanServerException,
    ServerError,
    ServiceUnavailable,
    URLBuildError,
    WebsocketClosed,
)
from oldman_server.handlers import ErrorHandler
from oldman_server.headers import check_proxies_count, trusted_networks, trusted_sources
from oldman_server.helpers import Default, _default, accepts
from oldman_server.http import Stage
from oldman_server.log import LOGGING_CONFIG_DEFAULTS, error_logger, logger
from oldman_server.logging.deprecation import deprecation
from oldman_server.middleware import Middleware, MiddlewareLocation
from oldman_server.mixins.listeners import ListenerEvent
from oldman_server.mixins.startup import StartupMixin
from oldman_server.mixins.static import StaticHandleMixin
from oldman_server.models.futures import (
    FutureException,
    FutureListener,
    FutureMiddleware,
    FutureRoute,
    FutureSignal,
)
from oldman_server.models.handler_types import ListenerType, MiddlewareType
from oldman_server.models.handler_types import AppVar
from oldman_server.request import Request
from oldman_server.response import BaseHTTPResponse, HTTPResponse, ResponseStream
from oldman_server.router import Router, streams_body
from oldman_server.server.websockets.impl import OPEN
from oldman_server.signals import Event, Signal, SignalRouter
from oldman_server.tasks import TaskManager, cancel_once
from oldman_server.touchup import TouchUp, TouchUpMeta
from oldman_server.types.shared_ctx import SharedContext
from oldman_server.worker.health import timeout as worker_health_timeout
from oldman_server.worker.manager import WorkerManager


if TYPE_CHECKING:
    from oldman_server.credentials import KnownCredentials
    from oldman_server.testing.testing import AsyncTestClient, TestClient


if OS_IS_WINDOWS:  # no cov
    enable_windows_color_support()

ctx_type = TypeVar("ctx_type")
config_type = TypeVar("config_type", bound=Config)


class OldmanServer(
    Generic[config_type, ctx_type],
    StaticHandleMixin,
    BaseApp,
    StartupMixin,
    metaclass=TouchUpMeta,
):
    """The main application instance

    You will create an instance of this class and use it to register
    routes, listeners, middleware, blueprints, error handlers, etc.

    By convention, it is often called `app`. It must be named using
    the `name` parameter and is roughly constrained to the same
    restrictions as a Python module name, however, it can contain
    hyphens (`-`).

    ```python
    # will cause an error because it contains spaces
    OldmanServer("This is not legal")
    ```

    ```python
    # this is legal
    OldmanServer("Hyphens-are-legal_or_also_underscores")
    ```

    Args:
        name (str): The name of the application. Must be a valid
            Python module name (including hyphens).
        config (Optional[config_type]): The configuration to use for
            the application. Defaults to `None`.
        ctx (Optional[ctx_type]): The context to use for the
            application. Defaults to `None`.
        router (Optional[Router]): The router to use for the
            application. Defaults to `None`.
        signal_router (Optional[SignalRouter]): The signal router to
            use for the application. Defaults to `None`.
        error_handler (Optional[ErrorHandler]): The error handler to
            use for the application. Defaults to `None`.
        env_prefix (Optional[str]): The prefix to use for environment
            variables. Defaults to `OLDMAN_SERVER_`.
        request_class (Optional[Type[Request]]): The request class to
            use for the application. Defaults to `Request`.
        strict_slashes (bool): Whether to enforce strict slashes.
            Defaults to `False`.
        log_config (Optional[Dict[str, Any]]): The logging configuration
            to use for the application. Defaults to `None`.
        configure_logging (bool): Whether to configure logging.
            Defaults to `True`.
        dumps (Optional[Callable[..., AnyStr]]): The function to use
            for serializing JSON. Defaults to `None`.
        loads (Optional[Callable[..., Any]]): The function to use
            for deserializing JSON. Defaults to `None`.
    """

    __touchup__ = (
        "handle_request",
        "handle_exception",
        "_run_response_middleware",
        "_run_request_middleware",
    )
    __slots__ = (
        "_blueprint_order",
        "_cors_settings",
        "_cors_table",
        "_delayed_tasks",
        "_fixed_cors",
        "_future_exceptions",
        "_future_listeners",
        "_future_middleware",
        "_future_routes",
        "_future_signals",
        "_future_statics",
        "_manager",
        "_state",
        "_async_test_client",
        "_test_client",
        "_test_manager",
        "blueprints",
        "config",
        "configure_logging",
        "ctx",
        "error_handler",
        "fixed_responses",
        "go_fast",
        "known_credentials",
        "listeners",
        "multiplexer",
        "named_request_middleware",
        "named_response_middleware",
        "path_rewriters",
        "request_class",
        "request_middleware",
        "response_middleware",
        "router",
        "shared_ctx",
        "signal_router",
        "sock",
        "strict_slashes",
        "tasks",
        "websocket_enabled",
        "websocket_tasks",
    )

    _app_registry: ClassVar[dict[str, OldmanServer]] = {}
    test_mode: ClassVar[bool] = False

    @overload
    def __init__(
        self: OldmanServer[Config, SimpleNamespace],
        name: str,
        config: None = None,
        ctx: None = None,
        router: Router | None = None,
        signal_router: SignalRouter | None = None,
        error_handler: ErrorHandler | None = None,
        env_prefix: str | None = ENV_PREFIX,
        request_class: type[Request] | None = None,
        strict_slashes: bool = False,
        log_config: dict[str, Any] | None = None,
        configure_logging: bool = True,
        dumps: Callable[..., AnyStr] | None = None,
        loads: Callable[..., Any] | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self: OldmanServer[config_type, SimpleNamespace],
        name: str,
        config: config_type | None = None,
        ctx: None = None,
        router: Router | None = None,
        signal_router: SignalRouter | None = None,
        error_handler: ErrorHandler | None = None,
        env_prefix: str | None = ENV_PREFIX,
        request_class: type[Request] | None = None,
        strict_slashes: bool = False,
        log_config: dict[str, Any] | None = None,
        configure_logging: bool = True,
        dumps: Callable[..., AnyStr] | None = None,
        loads: Callable[..., Any] | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self: OldmanServer[Config, ctx_type],
        name: str,
        config: None = None,
        ctx: ctx_type | None = None,
        router: Router | None = None,
        signal_router: SignalRouter | None = None,
        error_handler: ErrorHandler | None = None,
        env_prefix: str | None = ENV_PREFIX,
        request_class: type[Request] | None = None,
        strict_slashes: bool = False,
        log_config: dict[str, Any] | None = None,
        configure_logging: bool = True,
        dumps: Callable[..., AnyStr] | None = None,
        loads: Callable[..., Any] | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self: OldmanServer[config_type, ctx_type],
        name: str,
        config: config_type | None = None,
        ctx: ctx_type | None = None,
        router: Router | None = None,
        signal_router: SignalRouter | None = None,
        error_handler: ErrorHandler | None = None,
        env_prefix: str | None = ENV_PREFIX,
        request_class: type[Request] | None = None,
        strict_slashes: bool = False,
        log_config: dict[str, Any] | None = None,
        configure_logging: bool = True,
        dumps: Callable[..., AnyStr] | None = None,
        loads: Callable[..., Any] | None = None,
    ) -> None: ...

    def __init__(
        self,
        name: str,
        config: config_type | None = None,
        ctx: ctx_type | None = None,
        router: Router | None = None,
        signal_router: SignalRouter | None = None,
        error_handler: ErrorHandler | None = None,
        env_prefix: str | None = ENV_PREFIX,
        request_class: type[Request] | None = None,
        strict_slashes: bool = False,
        log_config: dict[str, Any] | None = None,
        configure_logging: bool = True,
        dumps: Callable[..., AnyStr] | None = None,
        loads: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(name=name)
        # logging
        if configure_logging:
            dict_config = log_config or LOGGING_CONFIG_DEFAULTS
            logging.config.dictConfig(dict_config)  # type: ignore

        if config and env_prefix != ENV_PREFIX:
            raise OldmanServerException(
                "When instantiating OldmanServer with config, you cannot also pass "
                "env_prefix"
            )

        # First setup config
        self.config: config_type = cast(
            config_type, config or Config(env_prefix=env_prefix)
        )

        # Then we can do the rest
        self._blueprint_order: list[Blueprint] = []
        # What add_task() got before the application ran; None until then.
        self._delayed_tasks: list[Any] | None = None
        self._manager: WorkerManager | None = None
        self._state: ApplicationState = ApplicationState(app=self)
        self._async_test_client: Any = None
        self._test_client: Any = None
        self._test_manager: Any = None
        self.auto_reload = False
        self.blueprints: dict[str, Blueprint] = {}
        self.configure_logging: bool = configure_logging
        self.ctx: ctx_type = cast(ctx_type, SimpleNamespace() if ctx is None else ctx)
        self.error_handler: ErrorHandler = error_handler or ErrorHandler()
        self.fixed_responses: dict[str, tuple[int, bytes, tuple[tuple[str, str], ...]]] = {}
        # CORS (oldman_server.cors): the fixed responses' cors= options, and
        # the table finalize() compiles (None: CORS off).
        self._fixed_cors: dict[str, Any] = {}
        self._cors_table: CorsTable | None = None
        self._cors_settings: dict[str, Any] | None = None  # those it was made of
        # For the views of oldman_server.credentials.credential_guard().
        self.known_credentials: KnownCredentials | None = None
        self.listeners: dict[str, list[ListenerType[Any]]] = defaultdict(list)
        self.named_request_middleware: dict[str, deque[Middleware]] = {}
        self.named_response_middleware: dict[str, deque[Middleware]] = {}
        self.path_rewriters: list[Callable[[Request], str | None]] = []
        self.request_class = request_class or Request
        self.request_middleware: deque[Middleware] = deque()
        self.response_middleware: deque[Middleware] = deque()
        self.router: Router = router or Router()
        self.shared_ctx: SharedContext = SharedContext()
        self.signal_router: SignalRouter = signal_router or SignalRouter()
        self.sock: socket | None = None
        self.strict_slashes: bool = strict_slashes
        self.tasks: TaskManager = TaskManager(self._report_exception)
        self.websocket_enabled: bool = False
        self.websocket_tasks: set[Future[Any]] = set()

        # Register alternative method names
        self.go_fast = self.run
        self.router.ctx.app = self
        self.signal_router.ctx.app = self
        self.__class__.register_app(self)

        if dumps:
            BaseHTTPResponse._dumps = dumps  # type: ignore
        if loads:
            Request._loads = loads  # type: ignore

    @property
    def loop(self) -> AbstractEventLoop:
        """The event loop on which the application runs.

        Returns:
            AbstractEventLoop: The event loop for the application.

        Raises:
            OldmanServerException: If the application is not running.
        """
        if self.state.native_loop is not None:
            return self.state.native_loop
        if self.state.stage is ServerStage.STOPPED:
            # app.create_server() runs it without a stage.
            if self.tasks._opened is not None:
                with suppress(RuntimeError):
                    return get_running_loop()
            raise OldmanServerException(
                "Loop can only be retrieved after the app has started running"
            )
        try:
            return get_running_loop()
        except RuntimeError:  # no cov
            return asyncio.get_event_loop()

    # -------------------------------------------------------------------- #
    # Registration
    # -------------------------------------------------------------------- #

    def register_listener(
        self,
        listener: ListenerType[AppVar],
        event: str,
        *,
        priority: int = 0,
    ) -> ListenerType[AppVar]:
        """Register the listener for a given event.

        Args:
            listener (Callable): The listener to register.
            event (str): The event to listen for.

        Returns:
            Callable: The listener that was registered.
        """

        try:
            _event = ListenerEvent[event.upper()]
        except (ValueError, AttributeError):
            valid = ", ".join(
                map(lambda x: x.lower(), ListenerEvent.__members__.keys())
            )
            raise BadRequest(f"Invalid event: {event}. Use one of: {valid}")

        if "." in _event:
            self.signal(_event.value, priority=priority)(
                partial(self._listener, listener=listener)
            )
        else:
            if priority:
                error_logger.warning(
                    f"Priority is not supported for {_event.value}"
                )
            self.listeners[_event.value].append(listener)

        return listener

    def rewrite_path(
        self, rewriter: Callable[[Request], str | None]
    ) -> Callable[[Request], str | None]:
        """Give requests a new path before routing (decorator).

        `rewriter(request)` runs for every request, before routing and any
        middleware, and returns the path to route the request by, or None to
        keep it. Rewriters run in registration order, each on the previous
        one's result. The new path is the request's `path` from then on; the
        query string stays and `raw_url` keeps what the client sent. An
        exception from a rewriter goes to the error handler. Rewriters are
        plain functions, not coroutines.

        Examples:
            ```python
            @app.rewrite_path
            def strip_language(request):
                language, _, rest = request.path[1:].partition("/")
                if language in LANGUAGES:
                    request.ctx.language = language
                    return "/" + rest
            ```
        """
        self.path_rewriters.append(rewriter)
        return rewriter

    def _rewrite_request_path(self, request: Request) -> None:
        for rewriter in self.path_rewriters:
            path = rewriter(request)
            if path is not None:
                request._set_path(path)

    def add_fixed_response(
        self,
        path: str,
        body: str | bytes,
        *,
        status: int = 200,
        content_type: str = "text/plain; charset=utf-8",
        headers: dict[str, str] | None = None,
        cors: Any = None,
    ) -> None:
        """Answer GET and HEAD requests for `path` with this response, before
        anything else: no path rewriting, routing, middleware, signal, handler
        or access log, and no Request object. The query string does not matter
        (`/health?probe=1` is `/health`); a route for the same path is not
        reached by those methods. The native host writes it without running
        Python; the asyncio server answers it the same way. Set before the
        server starts.

        Examples:
            ```python
            app.add_fixed_response("/health", "ok")
            ```
        """
        if not isinstance(path, str) or not path.startswith("/") or "?" in path:
            raise ValueError(f"A fixed response's path starts with '/' and has no query: {path!r}")
        if self.state.is_started:
            raise OldmanServerException("Fixed responses are set before the server starts")
        if isinstance(body, str):
            body = body.encode()
        if not isinstance(status, int) or not 200 <= status <= 599:
            raise ValueError(f"A fixed response's status is 200 to 599: {status!r}")
        fields = [("content-type", content_type), *(headers or {}).items()]
        for name, value in fields:
            if any(c in f"{name}{value}" for c in "\r\n\x00") or not name or ":" in name:
                raise ValueError(f"Invalid fixed response header: {name!r}")
        if cors is not None and cors is not False and not isinstance(cors, CORS):
            raise TypeError(f"cors= takes None, False or CORS(...), not {cors!r}")
        self.fixed_responses[path] = (status, bytes(body), tuple(fields))
        if cors is None:
            self._fixed_cors.pop(path, None)
        else:
            self._fixed_cors[path] = cors

    def register_middleware(
        self,
        middleware: MiddlewareType | Middleware,
        attach_to: str = "request",
        *,
        priority: Default | int = _default,
        needs_cookie: str | None = None,
        needs_ctx: str | None = None,
    ) -> MiddlewareType | Middleware:
        """Register a middleware to be called before a request is handled.

        Args:
            middleware (Callable): A callable that takes in a request.
            attach_to (str): Whether to attach to request or response.
                Defaults to `'request'`.
            priority (int): The priority level of the middleware.
                Lower numbers are executed first. Defaults to `0`.
            needs_cookie (str | None): Call request middleware only for
                requests with this cookie (see `on_request`).
            needs_ctx (str | None): Call response middleware only when
                `request.ctx` has this name (see `on_response`).

        Returns:
            Union[Callable, Callable[[Callable], Callable]]: The decorated
                middleware function or a partial function depending on how
                the method was called.
        """
        retval = middleware
        location = MiddlewareLocation[attach_to.upper()]

        middleware = Middleware.of(
            middleware,
            location,
            priority if isinstance(priority, int) else None,
            needs_cookie,
            needs_ctx,
        )

        if location is MiddlewareLocation.REQUEST:
            if middleware not in self.request_middleware:
                self.request_middleware.append(middleware)
        if location is MiddlewareLocation.RESPONSE:
            if middleware not in self.response_middleware:
                self.response_middleware.appendleft(middleware)
        return retval

    def register_named_middleware(
        self,
        middleware: MiddlewareType,
        route_names: Iterable[str],
        attach_to: str = "request",
        *,
        priority: Default | int = _default,
    ):
        """Used to register named middleqare (middleware typically on blueprints)

        Args:
            middleware (Callable): A callable that takes in a request.
            route_names (Iterable[str]): The route names to attach the
                middleware to.
            attach_to (str): Whether to attach to request or response.
                Defaults to `'request'`.
            priority (int): The priority level of the middleware.
                Lower numbers are executed first. Defaults to `0`.

        Returns:
            Union[Callable, Callable[[Callable], Callable]]: The decorated
                middleware function or a partial function depending on how
                the method was called.
        """  # noqa: E501
        retval = middleware
        location = MiddlewareLocation[attach_to.upper()]

        middleware = Middleware.of(
            middleware,
            location,
            priority if isinstance(priority, int) else None,
        )

        if location is MiddlewareLocation.REQUEST:
            for _rn in route_names:
                if _rn not in self.named_request_middleware:
                    self.named_request_middleware[_rn] = deque()
                if middleware not in self.named_request_middleware[_rn]:
                    self.named_request_middleware[_rn].append(middleware)
        if location is MiddlewareLocation.RESPONSE:
            for _rn in route_names:
                if _rn not in self.named_response_middleware:
                    self.named_response_middleware[_rn] = deque()
                if middleware not in self.named_response_middleware[_rn]:
                    self.named_response_middleware[_rn].appendleft(middleware)
        return retval

    def _apply_exception_handler(
        self,
        handler: FutureException,
        route_names: list[str] | None = None,
    ):
        """Decorate a function to be registered as a handler for exceptions

        :param exceptions: exceptions
        :return: decorated function
        """

        for exception in handler.exceptions:
            if isinstance(exception, (tuple, list)):
                for e in exception:
                    self.error_handler.add(e, handler.handler, route_names)
            else:
                self.error_handler.add(exception, handler.handler, route_names)
        return handler.handler

    def _apply_listener(self, listener: FutureListener):
        return self.register_listener(
            listener.listener, listener.event, priority=listener.priority
        )

    def _apply_route(
        self, route: FutureRoute, overwrite: bool = False
    ) -> list[Route]:
        params = route._asdict()
        params["overwrite"] = overwrite
        websocket = params.pop("websocket", False)
        subprotocols = params.pop("subprotocols", None)

        if websocket:
            self.enable_websocket()
            websocket_handler = partial(
                self._websocket_handler,
                route.handler,
                subprotocols=subprotocols,
            )
            websocket_handler.__name__ = route.handler.__name__  # type: ignore
            websocket_handler.is_websocket = True  # type: ignore
            params["handler"] = websocket_handler

        ctx = params.pop("route_context")

        with self.amend():
            routes = self.router.add(**params)
            if isinstance(routes, Route):
                routes = [routes]

            for r in routes:
                r.extra.websocket = websocket
                r.extra.static = params.get("static", False)
                r.ctx.__dict__.update(ctx)

        return routes

    def _apply_middleware(
        self,
        middleware: FutureMiddleware,
        route_names: list[str] | None = None,
    ):
        with self.amend():
            if route_names:
                return self.register_named_middleware(
                    middleware.middleware, route_names, middleware.attach_to
                )
            else:
                return self.register_middleware(
                    middleware.middleware, middleware.attach_to
                )

    def _apply_signal(self, signal: FutureSignal) -> Signal:
        with self.amend():
            return self.signal_router.add(
                handler=signal.handler,
                event=signal.event,
                condition=signal.condition,
                exclusive=signal.exclusive,
                priority=signal.priority,
            )

    @overload
    def dispatch(
        self,
        event: str,
        *,
        condition: dict[str, str] | None = None,
        context: dict[str, Any] | None = None,
        fail_not_found: bool = True,
        inline: Literal[True],
        reverse: bool = False,
    ) -> Coroutine[Any, Any, Awaitable[Any]]: ...

    @overload
    def dispatch(
        self,
        event: str,
        *,
        condition: dict[str, str] | None = None,
        context: dict[str, Any] | None = None,
        fail_not_found: bool = True,
        inline: Literal[False] = False,
        reverse: bool = False,
    ) -> Coroutine[Any, Any, Awaitable[Task]]: ...

    def dispatch(
        self,
        event: str,
        *,
        condition: dict[str, str] | None = None,
        context: dict[str, Any] | None = None,
        fail_not_found: bool = True,
        inline: bool = False,
        reverse: bool = False,
    ) -> Coroutine[Any, Any, Awaitable[Task | Any]]:
        """Dispatches an event to the signal router.

        Args:
            event (str): Name of the event to dispatch.
            condition (Optional[Dict[str, str]]): Condition for the
                event dispatch.
            context (Optional[Dict[str, Any]]): Context for the event dispatch.
            fail_not_found (bool): Whether to fail if the event is not found.
                Default is `True`.
            inline (bool): If `True`, returns the result directly. If `False`,
                returns a `Task`. Default is `False`.
            reverse (bool): Whether to reverse the dispatch order.
                Default is `False`.

        Returns:
            Coroutine[Any, Any, Awaitable[Union[Task, Any]]]: An awaitable
                that returns the result directly if `inline=True`, or a `Task`
                if `inline=False`.

        Examples:
            ```python
            @app.signal("user.registration.created")
            async def send_registration_email(**context):
                await send_email(context["email"], template="registration")

            @app.post("/register")
            async def handle_registration(request):
                await do_registration(request)
                await request.app.dispatch(
                    "user.registration.created",
                    context={"email": request.json.email}
                })
            ```
        """
        return self.signal_router.dispatch(
            event,
            context=context,
            condition=condition,
            inline=inline,
            reverse=reverse,
            fail_not_found=fail_not_found,
        )

    async def event(
        self,
        event: str | Enum,
        timeout: int | float | None = None,
        *,
        condition: dict[str, Any] | None = None,
        exclusive: bool = True,
    ) -> None:
        """Wait for a specific event to be triggered.

        This method waits for a named event to be triggered and can be used
        in conjunction with the signal system to wait for specific signals.
        If the event is not found and auto-registration of events is enabled,
        the event will be registered and then waited on. If the event is not
        found and auto-registration is not enabled, a `NotFound` exception
        is raised.

        Auto-registration can be handled by setting the `EVENT_AUTOREGISTER`
        config value to `True`.

        ```python
        app.config.EVENT_AUTOREGISTER = True
        ```

        Args:
            event (str): The name of the event to wait for.
            timeout (Optional[Union[int, float]]): An optional timeout value
                in seconds. If provided, the wait will be terminated if the
                timeout is reached. Defaults to `None`, meaning no timeout.
            condition: If provided, method will only return when the signal
                is dispatched with the given condition.
            exclusive: When true (default), the signal can only be dispatched
                when the condition has been met. When ``False``, the signal can
                be dispatched either with or without it.

        Raises:
            NotFound: If the event is not found and auto-registration of
                events is not enabled.

        Returns:
            The context dict of the dispatched signal.

        Examples:
            ```python
            async def wait_for_event(app):
                while True:
                    print("> waiting")
                    await app.event("foo.bar.baz")
                    print("> event found")

            @app.after_server_start
            async def after_server_start(app, loop):
                app.add_task(wait_for_event(app))
            ```
        """

        waiter = self.signal_router.get_waiter(event, condition, exclusive)

        if not waiter and self.config.EVENT_AUTOREGISTER:
            self.signal_router.reset()
            self.add_signal(None, event)
            waiter = self.signal_router.get_waiter(event, condition, exclusive)
            self.signal_router.finalize()

        if not waiter:
            raise NotFound(f"Could not find signal {event}")

        return await wait_for(waiter.wait(), timeout=timeout)

    def report_exception(
        self, handler: Callable[[OldmanServer, Exception], Coroutine[Any, Any, None]]
    ) -> Callable[[Exception], Coroutine[Any, Any, None]]:
        """Register a handler to report exceptions.

        A convenience method to register a handler for the signal that
        is emitted when an exception occurs. It is typically used to
        report exceptions to an external service.

        It is equivalent to:

        ```python
        @app.signal(Event.SERVER_EXCEPTION_REPORT)
        async def report(exception):
            await do_something_with_error(exception)
        ```

        Args:
            handler (Callable[[OldmanServer, Exception], Coroutine[Any, Any, None]]):
                The handler to register.

        Returns:
            Callable[[OldmanServer, Exception], Coroutine[Any, Any, None]]: The
                handler that was registered.
        """

        @wraps(handler)
        async def report(exception: Exception) -> None:
            await handler(self, exception)

        self.add_signal(
            handler=report, event=Event.SERVER_EXCEPTION_REPORT.value
        )

        return report

    def enable_websocket(self, enable: bool = True) -> None:
        """Enable or disable the support for websocket.

        Websocket is enabled automatically if websocket routes are
        added to the application. This typically will not need to be
        called manually.

        Args:
            enable (bool, optional): If set to `True`, enables websocket
                support. If set to `False`, disables websocket support.
                Defaults to `True`.

        Returns:
            None
        """

        if not self.websocket_enabled:
            # if the server is stopped, we want to cancel any ongoing
            # websocket tasks, to allow the server to exit promptly
            self.listener("before_server_stop")(self._cancel_websocket_tasks)

        self.websocket_enabled = enable

    def blueprint(
        self,
        blueprint: Blueprint | Iterable[Blueprint] | BlueprintGroup,
        *,
        url_prefix: str | None = None,
        version: int | float | str | None = None,
        strict_slashes: bool | None = None,
        version_prefix: str | None = None,
        name_prefix: str | None = None,
        cors: Any = None,
    ) -> None:
        """Register a blueprint on the application.

        Args:
            blueprint (Union[Blueprint, Iterable[Blueprint], BlueprintGroup]): Blueprint object or (list, tuple) thereof.
            url_prefix (Optional[str]): Prefix for all URLs bound to the blueprint. Defaults to `None`.
            version (Optional[Union[int, float, str]]): Version prefix for URLs. Defaults to `None`.
            strict_slashes (Optional[bool]): Enforce the trailing slashes. Defaults to `None`.
            version_prefix (Optional[str]): Prefix for version. Defaults to `None`.
            name_prefix (Optional[str]): Prefix for the blueprint name. Defaults to `None`.
            cors (Optional[Union[bool, CORS]]): The CORS policy of its routes that set none themselves (oldman_server.cors). Defaults to `None`.

        Example:
            ```python
            app = OldmanServer("TestApp")
            bp = Blueprint('TestBP')

            @bp.route('/route')
            def handler(request):
                return text('Hello, Blueprint!')

            app.blueprint(bp, url_prefix='/blueprint')
            ```
        """  # noqa: E501
        options: dict[str, Any] = {}
        if url_prefix is not None:
            options["url_prefix"] = url_prefix
        if version is not None:
            options["version"] = version
        if strict_slashes is not None:
            options["strict_slashes"] = strict_slashes
        if version_prefix is not None:
            options["version_prefix"] = version_prefix
        if name_prefix is not None:
            options["name_prefix"] = name_prefix
        if cors is not None:
            options["cors"] = cors
        if isinstance(blueprint, (Iterable, BlueprintGroup)):
            for item in blueprint:
                params: dict[str, Any] = {**options}
                if isinstance(blueprint, BlueprintGroup):
                    merge_from = [
                        options.get("url_prefix", ""),
                        blueprint.url_prefix or "",
                    ]
                    if not isinstance(item, BlueprintGroup):
                        merge_from.append(item.url_prefix or "")
                    merged_prefix = "/".join(
                        str(u).strip("/") for u in merge_from if u
                    ).rstrip("/")
                    params["url_prefix"] = f"/{merged_prefix}"

                    for _attr in ["version", "strict_slashes"]:
                        if getattr(item, _attr) is None:
                            params[_attr] = getattr(
                                blueprint, _attr
                            ) or options.get(_attr)
                    # False (no CORS) is a value here, unlike above.
                    if item.cors is None:
                        group_cors = (
                            blueprint.cors
                            if blueprint.cors is not None
                            else options.get("cors")
                        )
                        if group_cors is not None:
                            params["cors"] = group_cors
                    if item.version_prefix == "/v":
                        if blueprint.version_prefix == "/v":
                            params["version_prefix"] = options.get(
                                "version_prefix"
                            )
                        else:
                            params["version_prefix"] = blueprint.version_prefix
                    name_prefix = getattr(blueprint, "name_prefix", None)
                    if name_prefix and "name_prefix" not in params:
                        params["name_prefix"] = name_prefix
                self.blueprint(item, **params)
            return
        if blueprint.name in self.blueprints:
            # The same blueprint again (a second group, say) is fine; another
            # one with its name is a registration error, raised as such even
            # under python -O, where an assert would vanish.
            if self.blueprints[blueprint.name] is not blueprint:
                raise OldmanServerException(
                    f'A blueprint named "{blueprint.name}" is already registered; '
                    "blueprint names must be unique."
                )
        else:
            self.blueprints[blueprint.name] = blueprint
            self._blueprint_order.append(blueprint)

        if (
            self.strict_slashes is not None
            and blueprint.strict_slashes is None
        ):
            blueprint.strict_slashes = self.strict_slashes
        blueprint.register(self, options)

    def url_for(self, view_name: str, **kwargs):
        """Build a URL based on a view name and the values provided.

        This method constructs URLs for a given view name, taking into account
        various special keyword arguments that can be used to modify the resulting
        URL. It can handle internal routing as well as external URLs with different
        schemes.

        There are several special keyword arguments that can be used to modify
        the URL that is built. They each begin with an underscore. They are:

        - `_anchor`
        - `_external`
        - `_host`
        - `_server`
        - `_scheme`

        Args:
            view_name (str): String referencing the view name.
            _anchor (str): Adds an "#anchor" to the end.
            _scheme (str): Should be either "http" or "https", default is "http".
            _external (bool): Whether to return the path or a full URL with scheme and host.
            _host (str): Used when one or more hosts are defined for a route to tell the router which to use.
            _server (str): If not using "_host", this will be used for defining the hostname of the URL.
            **kwargs: Keys and values that are used to build request parameters and
                    query string arguments.

        Raises:
            URLBuildError: If there are issues with constructing the URL.

        Returns:
            str: The built URL.

        Examples:
            Building a URL for a specific view with parameters:
            ```python
            url_for('view_name', param1='value1', param2='value2')
            # /view-name?param1=value1&param2=value2
            ```

            Creating an external URL with a specific scheme and anchor:
            ```python
            url_for('view_name', _scheme='https', _external=True, _anchor='section1')
            # https://example.com/view-name#section1
            ```

            Creating a URL with a specific host:
            ```python
            url_for('view_name', _host='subdomain.example.com')
            # http://subdomain.example.com/view-name
        """  # noqa: E501
        # find the route by the supplied view name
        kw: dict[str, str] = {}
        # special static files url_for

        if "." not in view_name:
            view_name = f"{self.name}.{view_name}"

        if view_name.endswith(".static"):
            name = kwargs.pop("name", None)
            if name:
                view_name = view_name.removesuffix("static") + name
            kw.update(name=view_name)

        route = self.router.find_route_by_view_name(view_name, **kw)
        if not route:
            raise URLBuildError(
                f"Endpoint with name `{view_name}` was not found"
            )

        uri = route.path

        if getattr(route.extra, "static", None):
            filename = kwargs.pop("filename", "")
            # it's static folder
            if "__file_uri__" in uri:
                folder_ = uri.split("<__file_uri__:", 1)[0]
                if folder_.endswith("/"):
                    folder_ = folder_[:-1]

                if filename.startswith("/"):
                    filename = filename[1:]

                kwargs["__file_uri__"] = filename

        if (
            uri != "/"
            and uri.endswith("/")
            and not route.strict
            and not route.raw_path[:-1]
        ):
            uri = uri[:-1]

        if not uri.startswith("/"):
            uri = f"/{uri}"

        out = uri

        # _method is only a placeholder now, don't know how to support it
        kwargs.pop("_method", None)
        anchor = kwargs.pop("_anchor", "")
        # _external need SERVER_NAME in config or pass _server arg
        host = kwargs.pop("_host", None)
        external = kwargs.pop("_external", False) or bool(host)
        scheme = kwargs.pop("_scheme", "")
        if route.extra.hosts and external:
            if not host and len(route.extra.hosts) > 1:
                raise ValueError(
                    f"Host is ambiguous: {', '.join(route.extra.hosts)}"
                )
            elif host and host not in route.extra.hosts:
                raise ValueError(
                    f"Requested host ({host}) is not available for this "
                    f"route: {route.extra.hosts}"
                )
            elif not host:
                host = list(route.extra.hosts)[0]

        if scheme and not external:
            raise ValueError("When specifying _scheme, _external must be True")

        netloc = kwargs.pop("_server", None)
        if netloc is None and external:
            netloc = host or self.config.get("SERVER_NAME", "")

        if external:
            if not scheme:
                if ":" in netloc[:8]:
                    scheme = netloc[:8].split(":", 1)[0]
                else:
                    scheme = "http"
                # Replace http/https with ws/wss for WebSocket handlers
                if route.extra.websocket:
                    scheme = scheme.replace("http", "ws")

            if "://" in netloc[:8]:
                netloc = netloc.split("://", 1)[-1]

        # find all the parameters we will need to build in the URL
        # matched_params = re.findall(self.router.parameter_pattern, uri)
        route.finalize()
        for param_info in route.params.values():
            # name, _type, pattern = self.router.parse_parameter_string(match)
            # we only want to match against each individual parameter

            try:
                supplied_param = str(kwargs.pop(param_info.name))
            except KeyError:
                raise URLBuildError(
                    f"Required parameter `{param_info.name}` was not "
                    "passed to url_for"
                )

            # determine if the parameter supplied by the caller
            # passes the test in the URL
            if param_info.pattern:
                pattern = (
                    param_info.pattern[1]
                    if isinstance(param_info.pattern, tuple)
                    else param_info.pattern
                )
                passes_pattern = pattern.match(supplied_param)
                if not passes_pattern:
                    if param_info.cast is not str:
                        msg = (
                            f'Value "{supplied_param}" '
                            f"for parameter `{param_info.name}` does "
                            "not match pattern for type "
                            f"`{param_info.cast.__name__}`: "
                            f"{pattern.pattern}"
                        )
                    else:
                        msg = (
                            f'Value "{supplied_param}" for parameter '
                            f"`{param_info.name}` does not satisfy "
                            f"pattern {pattern.pattern}"
                        )
                    raise URLBuildError(msg)

            # A value does not end the path: these two would. Anything else
            # stands as given (it may be encoded already), and so does the
            # name of a static file, which may have a query.
            if not getattr(route.extra, "static", None):
                supplied_param = supplied_param.replace("?", "%3F").replace(
                    "#", "%23"
                )

            # replace the parameter in the URL with the supplied value
            out = re.sub(
                f"<{param_info.name}(?=[:>]).*?>",
                lambda _, value=supplied_param: value,
                out,
            )

        # parse the remainder of the keyword arguments into a querystring
        query_string = urlencode(kwargs, doseq=True) if kwargs else ""
        # scheme://netloc/path;parameters?query#fragment
        out = urlunparse((scheme, netloc, out, "", query_string, anchor))

        return out

    # -------------------------------------------------------------------- #
    # Request Handling
    # -------------------------------------------------------------------- #

    async def handle_exception(
        self,
        request: Request,
        exception: BaseException,
        run_middleware: bool = True,
    ) -> None:  # no cov
        """A handler that catches specific exceptions and outputs a response.

        .. note::
            This method is typically used internally, and you should not need
            to call it directly.

        Args:
            request (Request): The current request object.
            exception (BaseException): The exception that was raised.
            run_middleware (bool): Whether to run middleware. Defaults
                to `True`.

        Raises:
            ServerError: response 500.
        """
        if getattr(exception, "answer_options", False):
            # Not an error: an OPTIONS request for a path with no OPTIONS
            # route (HTTP_AUTO_OPTIONS, Router._automatic).
            return await self._answer_options(request, exception, run_middleware)
        response = None
        if not getattr(exception, "__dispatched__", False):
            ...  # DO NOT REMOVE THIS LINE. IT IS NEEDED FOR TOUCHUP.
            await self.dispatch(
                "server.exception.report",
                context={"exception": exception},
            )
        await self.dispatch(
            "http.lifecycle.exception",
            inline=True,
            context={"request": request, "exception": exception},
        )

        if (
            request.stream is not None
            and request.stream.stage is not Stage.HANDLER
        ):
            error_logger.exception(exception, exc_info=True)
            logger.error(
                "The error response will not be sent to the client for "
                f'the following exception:"{exception}". A previous response '
                "has at least partially been sent."
            )

            handler = self.error_handler._lookup(
                exception, request.name if request else None
            )
            if handler:
                logger.warning(
                    "An error occurred while handling the request after at "
                    "least some part of the response was sent to the client. "
                    "The response from your custom exception handler "
                    f"{handler.__name__} will not be sent to the client."
                    "Exception handlers should only be used to generate the "
                    "exception responses. If you would like to perform any "
                    "other action on a raised exception, consider using a "
                    "signal handler like "
                    '`@app.signal("http.lifecycle.exception")`.',
                )
            return

        # -------------------------------------------- #
        # Request Middleware
        # -------------------------------------------- #
        if run_middleware:
            try:
                middleware = (
                    request.route and request.route.extra.request_middleware
                ) or self.request_middleware
                response = await self._run_request_middleware(
                    request, middleware
                )
            except Exception as e:
                return await self.handle_exception(request, e, False)
        # No middleware results
        if not response:
            # From here on this is the error response, also when the error
            # handler sends it itself (request.respond): a failing response
            # middleware is then only logged.
            request._handling_exception = True
            try:
                # ErrorHandler.response applies the whole contract (None,
                # exceptions, a coroutine handler or default); this except
                # only serves a subclass whose own response() raised.
                response = self.error_handler.response(request, exception)
                if isawaitable(response):
                    response = await response
            except Exception as e:
                if isinstance(e, OldmanServerException):
                    response = self.error_handler.default(request, e)
                    if isawaitable(response):
                        response = await response
                elif self.debug:
                    response = HTTPResponse(
                        (
                            f"Error while handling error: {e}\n"
                            f"Stack: {format_exc()}"
                        ),
                        status=500,
                    )
                else:
                    response = HTTPResponse(
                        "An error occurred while handling an error", status=500
                    )
        if response is not None:
            try:
                request.reset_response()
                request._handling_exception = True
                response = await request.respond(response)
            except BaseException:
                # Skip response middleware
                if request.stream:
                    request.stream.respond(response)
                await response.send(end_stream=True)
                raise
        else:
            if request.stream:
                response = request.stream.response

        # Marked for cleanup and DRY with handle_request/handle_exception
        # when ResponseStream is no longer supporder
        if isinstance(response, BaseHTTPResponse):
            await self.dispatch(
                "http.lifecycle.response",
                inline=True,
                context={
                    "request": request,
                    "response": response,
                },
            )
            await response.send(end_stream=True)
        elif isinstance(response, ResponseStream):
            resp = await response(request)
            await self.dispatch(
                "http.lifecycle.response",
                inline=True,
                context={
                    "request": request,
                    "response": resp,
                },
            )
            await response.eof()
        else:
            raise ServerError(
                f"Invalid response type {response!r} (need HTTPResponse)"
            )

    async def _answer_options(
        self,
        request: Request,
        exception: MethodNotAllowed,
        run_middleware: bool,
    ) -> None:
        """204 with the path's Allow for an OPTIONS request no route has,
        handled as a 405 is (the application's request and response
        middleware, no handler) but without the error handler or the
        exception signals."""
        response = None
        if run_middleware:
            try:
                response = await self._run_request_middleware(
                    request, self.request_middleware
                )
            except Exception as e:
                return await self.handle_exception(request, e, False)
        if not response:
            response = HTTPResponse(
                status=204, headers={"Allow": ", ".join(exception.allowed_methods)}
            )
        try:
            response = await request.respond(response)
        except Exception as e:
            return await self.handle_exception(request, e, False)
        if isinstance(response, BaseHTTPResponse):
            await self.dispatch(
                "http.lifecycle.response",
                inline=True,
                context={"request": request, "response": response},
                fail_not_found=False,
            )
            await response.send(end_stream=True)
        elif isinstance(response, ResponseStream):
            resp = await response(request)
            await self.dispatch(
                "http.lifecycle.response",
                inline=True,
                context={"request": request, "response": resp},
                fail_not_found=False,
            )
            await response.eof()
        else:
            raise ServerError(
                f"Invalid response type {response!r} (need HTTPResponse)"
            )

    async def handle_request(self, request: Request) -> None:  # no cov
        """Handles a request by dispatching it to the appropriate handler.

        .. note::
            This method is typically used internally, and you should not need
            to call it directly.

        Args:
            request (Request): The current request object.

        Raises:
            ServerError: response 500.
        """
        __tracebackhide__ = True

        await self.dispatch(
            "http.lifecycle.handle",
            inline=True,
            context={"request": request},
        )

        # Define `response` var here to remove warnings about
        # allocation before assignment below.
        response: (
            BaseHTTPResponse
            | Awaitable[BaseHTTPResponse | None]
            | ResponseStream
            | None
        ) = None
        run_middleware = True
        try:
            await self.dispatch(
                "http.routing.before",
                inline=True,
                context={"request": request},
            )
            if self.path_rewriters:
                self._rewrite_request_path(request)
            # A CORS preflight is answered here, before routing: no middleware
            # or handler (oldman_server.cors).
            if (
                self._cors_table is not None
                and request.method == "OPTIONS"
                and await self._cors_table.preflight(self, request)
            ):
                return
            # Fetch handler from router
            route, handler, kwargs = self.router.get(
                request.path,
                request.method,
                # Only routes of a host ask for it.
                None
                if (
                    type(request) is Request
                    and getattr(self.router, "_native_routing_host_optional", False)
                )
                else request._get_routing_host(),
            )

            request._match_info = {**kwargs}
            request.route = route

            await self.dispatch(
                "http.routing.after",
                inline=True,
                context={
                    "request": request,
                    "route": route,
                    "kwargs": kwargs,
                    "handler": handler,
                },
            )

            if (
                request.stream
                and request.stream.request_body
                and not route.extra.ignore_body
            ):
                if streams_body(route, handler, request.method):
                    # Streaming handler: lift the size limit
                    request.stream.request_max_size = float("inf")
                else:
                    # Non-streaming handler: preload body
                    await request.receive_body()

            # -------------------------------------------- #
            # Request Middleware
            # -------------------------------------------- #
            run_middleware = False
            if request.route.extra.request_middleware:
                response = await self._run_request_middleware(
                    request, request.route.extra.request_middleware
                )

            # No middleware results
            if not response:
                # -------------------------------------------- #
                # Execute Handler
                # -------------------------------------------- #

                if handler is None:
                    raise ServerError(
                        "'None' was returned while requesting a "
                        "handler from the router"
                    )

                # Run response handler
                await self.dispatch(
                    "http.handler.before",
                    inline=True,
                    context={"request": request},
                )
                response = handler(request, **request.match_info)
                if isawaitable(response):
                    response = await response
                await self.dispatch(
                    "http.handler.after",
                    inline=True,
                    context={"request": request},
                )

            if request.responded:
                if response is not None:
                    error_logger.error(
                        "The response object returned by the route handler "
                        "will not be sent to client. The request has already "
                        "been responded to."
                    )
                if request.stream is not None:
                    response = request.stream.response
            elif response is not None:
                response = await request.respond(response)  # type: ignore
            elif not hasattr(handler, "is_websocket"):
                response = request.stream.response  # type: ignore

            # Marked for cleanup and DRY with handle_request/handle_exception
            # when ResponseStream is no longer supporder
            if isinstance(response, BaseHTTPResponse):
                await self.dispatch(
                    "http.lifecycle.response",
                    inline=True,
                    context={
                        "request": request,
                        "response": response,
                    },
                )
                ...
                await response.send(end_stream=True)
            elif isinstance(response, ResponseStream):
                resp = await response(request)
                await self.dispatch(
                    "http.lifecycle.response",
                    inline=True,
                    context={
                        "request": request,
                        "response": resp,
                    },
                )
                await response.eof()
            else:
                if not hasattr(handler, "is_websocket"):
                    raise ServerError(
                        f"Invalid response type {response!r} "
                        "(need HTTPResponse)"
                    )

        except CancelledError:  # type: ignore
            raise
        except Exception as e:
            # Response Generation Failed
            await self.handle_exception(
                request, e, run_middleware=run_middleware
            )

    async def _websocket_handler(
        self, handler, request, *args, subprotocols=None, **kwargs
    ):
        if self.state.websockets_ended:
            # The client connects again, to a process that goes on.
            raise ServiceUnavailable("The server is stopping")
        protocol = request.transport.get_protocol()
        ws = await protocol.websocket_handshake(request, subprotocols)

        await self.dispatch(
            "websocket.handler.before",
            inline=True,
            context={"request": request, "websocket": ws},
            fail_not_found=False,
        )
        # schedule the application handler
        # its future is kept in self.websocket_tasks in case it
        # needs to be cancelled due to the server being stopped
        fut = ensure_future(handler(request, ws, *args, **kwargs))
        self.websocket_tasks.add(fut)
        if self.state.websockets_ended:  # since the handshake
            fut.cancel()
        # The WebSocket ends it when the client leaves.
        ws.handler_started(fut, self.config.WEBSOCKET_HANDLER_GRACE)
        cancelled = False
        code = 1000
        try:
            try:
                await fut
            except ConnectionClosedOK:
                pass  # recv() reached the end of a normal closure: an end
            await self.dispatch(
                "websocket.handler.after",
                inline=True,
                context={"request": request, "websocket": ws},
                reverse=True,
                fail_not_found=False,
            )
        except CancelledError:  # the server stops, the connection was lost
            cancelled = True
        except Exception as e:
            # The peer left: a recv() after an abnormal closure, a send() after
            # any closure. With this connection open it is another one's, such
            # as that of a proxy to its upstream: an error like any other.
            cancelled = (
                isinstance(e, (ConnectionClosed, WebsocketClosed))
                and ws.ws_proto.state is not OPEN
            )
            if not cancelled:
                code = 1011  # internal error
                self.error_handler.log(request, e)
                await self.dispatch(
                    "websocket.handler.exception",
                    inline=True,
                    context={"request": request, "websocket": ws, "exception": e},
                    reverse=True,
                    fail_not_found=False,
                )
        finally:
            self.websocket_tasks.remove(fut)
            if cancelled:
                ws.end_connection(1000)
            else:
                await ws.close(code)

    # -------------------------------------------------------------------- #
    # Testing
    # -------------------------------------------------------------------- #

    @property
    def test_client(self) -> TestClient:
        """A testing client that uses httpx and a live running server to reach into the application to execute handlers.

        It needs httpx, which oldman_server.testing (sanic-testing) uses.

        Returns:
            TestClient: oldman_server.testing's client.
        """  # noqa: E501
        if self._test_client:
            return self._test_client
        elif self._test_manager:
            return self._test_manager.test_client
        from oldman_server.testing.testing import TestClient

        self._test_client = TestClient(self)
        return self._test_client

    @property
    def async_test_client(self) -> AsyncTestClient:
        """A test client to await inside a running event loop (async tests),
        where test_client, which runs its own loop, cannot be called. It
        serves the app with this package's own server in the current loop and
        sends real HTTP requests with httpx; see
        oldman_server.testing.AsyncTestClient.

        Returns:
            AsyncTestClient: oldman_server.testing's async client.
        """
        if self._async_test_client is None:
            from oldman_server.testing.testing import AsyncTestClient

            self._async_test_client = AsyncTestClient(self)
        return self._async_test_client

    # -------------------------------------------------------------------- #
    # Execution
    # -------------------------------------------------------------------- #

    async def _run_request_middleware(
        self, request, middleware_collection
    ):  # no cov
        request._request_middleware_started = True

        for middleware in middleware_collection:
            if (
                type(middleware) is Middleware
                and middleware.needs_cookie is not None
                and not middleware.finds_cookie(request)
            ):
                continue

            await self.dispatch(
                "http.middleware.before",
                inline=True,
                context={
                    "request": request,
                    "response": None,
                },
                condition={"attach_to": "request"},
            )

            response = middleware(request)
            if isawaitable(response):
                response = await response

            await self.dispatch(
                "http.middleware.after",
                inline=True,
                context={
                    "request": request,
                    "response": None,
                },
                condition={"attach_to": "request"},
            )

            if response:
                return response
        return None

    async def _run_response_middleware(
        self, request, response, middleware_collection
    ):  # no cov
        for middleware in middleware_collection:
            if (
                type(middleware) is Middleware
                and middleware.needs_ctx is not None
                and not middleware.finds_ctx(request)
            ):
                continue

            await self.dispatch(
                "http.middleware.before",
                inline=True,
                context={
                    "request": request,
                    "response": response,
                },
                condition={"attach_to": "response"},
            )

            _response = middleware(request, response)
            if isawaitable(_response):
                _response = await _response

            await self.dispatch(
                "http.middleware.after",
                inline=True,
                context={
                    "request": request,
                    "response": _response if _response else response,
                },
                condition={"attach_to": "response"},
            )

            if _response:
                response = _response
                if isinstance(response, BaseHTTPResponse):
                    response = request.stream.respond(response)
                break
        return response

    def _build_endpoint_name(self, *parts):
        parts = [self.name, *parts]
        return ".".join(parts)

    @classmethod
    def _cancel_websocket_tasks(cls, app):
        app.state.websockets_ended = True
        for task in app.websocket_tasks:
            task.cancel()

    @staticmethod
    async def _listener(
        app: OldmanServer, loop: AbstractEventLoop, listener: ListenerType
    ):
        # Decided by the signature: a TypeError the listener raises is its own.
        if accepts(listener, app) or not accepts(listener, app, loop):
            maybe_coro = listener(app)  # type: ignore
        else:
            name = getattr(
                listener,
                "__qualname__",
                getattr(getattr(listener, "func", None), "__qualname__", None),
            )
            deprecation(
                f"Passing the loop argument to listeners is deprecated. "
                f"Your listener{f' {name!r}' if name else ''} should only "
                "accept the app argument.",
                26.6,
            )
            maybe_coro = listener(app, loop)  # type: ignore
        if maybe_coro and isawaitable(maybe_coro):
            await maybe_coro

    # -------------------------------------------------------------------- #
    # Task management
    # -------------------------------------------------------------------- #

    async def _run_task(self, task) -> Any:
        try:
            if callable(task):
                # The app when it takes an argument, by its signature: a
                # TypeError raised inside the task is its own.
                if accepts(task, self) or not accepts(task):
                    task = task(self)
                else:
                    task = task()
            if isawaitable(task):
                return await task
        except CancelledError:
            error_logger.warning(
                f"Task {task} was cancelled before it completed."
            )
            raise
        except Exception as e:
            await self._report_exception(e)
            raise

    async def _report_exception(self, exception: BaseException) -> None:
        await self.dispatch(
            "server.exception.report", context={"exception": exception}
        )

    @staticmethod
    async def _start_delayed_tasks(app: OldmanServer) -> None:
        """The after_server_start listener for the tasks that add_task() got
        before the application ran."""
        delayed, app._delayed_tasks = app._delayed_tasks, []
        for task in delayed or ():
            app.add_task(task)

    def add_task(
        self,
        task: Future[Any] | Coroutine[Any, Any, Any] | Awaitable[Any],
        *,
        name: str | None = None,
        register: bool = True,
    ) -> Task[Any] | None:
        """Run a coroutine in the background: Sanic's interface. For new code
        see `app.tasks`.

        Before the application runs it is kept, and started by an
        `after_server_start` listener. When the server stops the task is
        cancelled: a named one at once, the others after the last request.

        Args:
            task (Union[Future[Any], Coroutine[Any, Any, Any], Awaitable[Any]]):
                The future, coroutine, or awaitable to schedule.
            name (Optional[str], optional): The name of the task, for
                `get_task()` and `cancel_task()`; only while the application
                runs. Defaults to `None`.
            register (bool, optional): Whether the application holds the task,
                and cancels it when the server stops. Defaults to `True`.

        Returns:
            Optional[Task[Any]]: The task that was scheduled, if applicable.
        """  # noqa: E501
        try:
            loop = self.loop
        except OldmanServerException:
            if name:
                raise RuntimeError(
                    "Cannot name task outside of a running application"
                ) from None
            if self._delayed_tasks is None:
                self.after_server_start(self._start_delayed_tasks)
                self._delayed_tasks = []
            self._delayed_tasks.append(task)
            return None
        if not isinstance(task, Task):
            # A Future too (asyncio.gather(), say): what is registered has a
            # name and is cancelled by it when the app stops.
            task = loop.create_task(self._run_task(task), name=name)
        if register:
            self.tasks._hold(task, name)
        return task

    @overload
    def get_task(
        self, name: str, *, raise_exception: Literal[True]
    ) -> Task: ...

    @overload
    def get_task(
        self, name: str, *, raise_exception: Literal[False]
    ) -> Task | None: ...

    @overload
    def get_task(self, name: str, *, raise_exception: bool) -> Task | None: ...

    def get_task(
        self, name: str, *, raise_exception: bool = True
    ) -> Task | None:
        """Get a named task.

        This method is used to get a task by its name. Optionally, you can
        control whether an exception should be raised if the task is not found.

        Args:
            name (str): The name of the task to be retrieved.
            raise_exception (bool): If `True`, an exception will be raised if
                the task is not found. Defaults to `True`.

        Returns:
            Optional[Task]: The task, if found.
        """
        try:
            return self._task_registry[name]
        except KeyError:
            if raise_exception:
                raise OldmanServerException(
                    f'Registered task named "{name}" not found.'
                )
            return None

    async def cancel_task(
        self,
        name: str,
        msg: str | None = None,
        *,
        raise_exception: bool = True,
    ) -> None:
        """Cancel a named task.

        This method is used to cancel a task by its name. Optionally, you can
        provide a message that describes why the task was canceled, and control
        whether an exception should be raised if the task is not found.

        Args:
            name (str): The name of the task to be canceled.
            msg (Optional[str]): Optional message describing why the task was canceled. Defaults to None.
            raise_exception (bool): If True, an exception will be raised if the task is not found. Defaults to True.

        Example:
            ```python
            async def my_task():
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError as e:
                    current_task = asyncio.current_task()
                    print(f"Task {current_task.get_name()} was cancelled. {e}")
                    # Task sleepy_task was cancelled. No more sleeping!


            @app.before_server_start
            async def before_start(app):
                app.add_task(my_task, name="sleepy_task")
                await asyncio.sleep(1)
                await app.cancel_task("sleepy_task", msg="No more sleeping!")
            ```
        """  # noqa: E501
        task = self.get_task(name, raise_exception=raise_exception)
        if task and not task.cancelled():
            if msg and sys.version_info < (3, 14):
                task.cancel(msg)
            else:
                task.cancel()
            try:
                await task
            except CancelledError:
                ...

    def purge_tasks(self) -> None:
        """Purges completed and cancelled tasks from the task registry.

        This method iterates through the task registry, identifying any tasks
        that are either done or cancelled, and then removes those tasks,
        leaving only the pending tasks in the registry.
        """
        self.tasks._purge()

    def shutdown_tasks(
        self, timeout: float | None = None, increment: float = 0.1
    ) -> None:
        """Cancel the tasks that add_task() registered by name, except those of
        the servers.

        It does not wait for them to end: the server does, when it stops. The
        arguments are Sanic's, for that wait, and have no effect.
        """
        for task in self._task_registry.values():
            if task.get_name() != "RunServer":
                cancel_once(task)

    async def _end_tasks(
        self,
        timeout: float,
        finish: float | None = None,
        keep: Task | None = None,
    ) -> None:
        """End the background tasks: the app stops, or its start has failed
        (TaskManager._end)."""
        await self.tasks._end(timeout, finish, keep)

    def _stop_servers(self, loop: AbstractEventLoop) -> list[Task]:
        """Cancel the servers of further addresses and applications, as
        app.stop() does (a start that failed or was interrupted has not).
        Their tasks."""
        servers = [
            task
            for task in self.tasks
            if task.get_name() == "RunServer" and task.get_loop() is loop
        ]
        for task in servers:
            cancel_once(task)
        return servers

    async def _end_run(
        self, timeout: float, finish: float | None = None
    ) -> None:
        """End what runs beside the server that stops: the tasks, and the
        servers of further addresses and applications (_run_server). These wait
        for their own tasks as long as this one does, and for their listeners,
        as this one, without a limit."""
        servers = self._stop_servers(get_running_loop())
        await self._end_tasks(timeout, finish)
        if servers:
            await wait(servers)
        self.purge_tasks()

    @property
    def _task_registry(self) -> dict[str, Task]:
        """add_task()'s tasks by name."""
        return self.tasks._named

    # -------------------------------------------------------------------- #
    # Configuration
    # -------------------------------------------------------------------- #

    def update_config(self, config: bytes | str | dict | Any) -> None:
        """Update the application configuration.

        This method is used to update the application configuration. It can
        accept a configuration object, a dictionary, or a path to a file that
        contains a configuration object or dictionary.

        Args:
            config (Union[bytes, str, dict, Any]): The configuration object,
                dictionary, or path to a configuration file.
        """

        self.config.update_config(config)

    @property
    def debug(self) -> bool:
        """Whether the app is running in debug mode."""
        return self.state.is_debug

    @property
    def auto_reload(self) -> bool:
        """Whether the app is running in auto-reload mode."""
        return self.config.AUTO_RELOAD

    @auto_reload.setter
    def auto_reload(self, value: bool):
        self.config.AUTO_RELOAD = value
        self.state.auto_reload = value

    @property
    def state(self) -> ApplicationState:  # type: ignore
        """The application state.

        Returns:
            ApplicationState: The current state of the application.
        """
        return self._state

    @property
    def reload_dirs(self) -> set[Path]:
        """The directories that are monitored for auto-reload.

        Returns:
            Set[str]: The set of directories that are monitored for
                auto-reload.
        """
        return self.state.reload_dirs

    # -------------------------------------------------------------------- #
    # Class methods
    # -------------------------------------------------------------------- #

    @classmethod
    def register_app(cls, app: OldmanServer) -> None:
        """Register an OldmanServer instance with the class registry.

        This method adds an application instance to the class registry,
        which is used for tracking all instances of the application. It is
        usually used internally, but can be used to register an application
        that may have otherwise been created outside of the class registry.

        Args:
            app (OldmanServer): The instance to be registered.

        Raises:
            OldmanServerException: If the app is not an instance of OldmanServer or if the
                name of the app is already in use (unless in test mode).

        Examples:
            ```python
            OldmanServer.register_app(my_app)
            ```
        """
        if not isinstance(app, cls):
            raise OldmanServerException("Registered app must be an instance of OldmanServer")

        name = app.name
        if name in cls._app_registry and not cls.test_mode:
            raise OldmanServerException(f'App name "{name}" already in use.')

        cls._app_registry[name] = app

    @classmethod
    def unregister_app(cls, app: OldmanServer) -> None:
        """Unregister an OldmanServer instance from the class registry.

        This method removes a previously registered application instance
        from the class registry. This can be useful for cleanup purposes,
        especially in testing or when an app instance is no longer needed. But,
        it is typically used internally and should not be needed in most cases.

        Args:
            app (OldmanServer): The instance to be unregistered.

        Raises:
            OldmanServerException: If the app is not an instance of OldmanServer.

        Examples:
            ```python
            OldmanServer.unregister_app(my_app)
            ```
        """
        if not isinstance(app, cls):
            raise OldmanServerException("Registered app must be an instance of OldmanServer")

        name = app.name
        if name in cls._app_registry:
            del cls._app_registry[name]

    @classmethod
    def get_app(
        cls, name: str | None = None, *, force_create: bool = False
    ) -> OldmanServer:
        """Retrieve an instantiated OldmanServer instance by name.

        This method is best used when needing to get access to an already
        defined application instance in another part of an app.

        .. warning::
            Be careful when using this method in the global scope as it is
            possible that the import path running will cause it to error if
            the imported global scope runs before the application instance
            is created.

            It is typically best used in a function or method that is called
            after the application instance has been created.

            ```python
            def setup_routes():
                app = OldmanServer.get_app()
                app.add_route(handler_1, '/route1')
                app.add_route(handler_2, '/route2')
            ```

        Args:
            name (Optional[str], optional): Name of the application instance
                to retrieve. When not specified, it will return the only
                application instance if there is only one. If not specified
                and there are multiple application instances, it will raise
                an exception. Defaults to `None`.
            force_create (bool, optional): If `True` and the named app does
                not exist, a new instance will be created. Defaults to `False`.

        Returns:
            OldmanServer: The requested app instance.

        Raises:
            OldmanServerException: If there are multiple or no apps found, or
                if the specified name is not found.


        Example:
            ```python
            app1 = OldmanServer("app1")
            app2 = OldmanServer.get_app("app1")  # app2 is the same instance as app1
            ```
        """
        if name is None:
            if len(cls._app_registry) > 1:
                raise OldmanServerException(
                    'Multiple apps found, use OldmanServer.get_app("app_name")'
                )
            elif len(cls._app_registry) == 0:
                raise OldmanServerException("No apps have been registered.")
            else:
                return list(cls._app_registry.values())[0]
        try:
            return cls._app_registry[name]
        except KeyError:
            if name == "__main__":
                return cls.get_app("__mp_main__", force_create=force_create)
            if force_create:
                return cls(name)
            raise OldmanServerException(
                f"App name '{name}' not found.\n"
                "App instantiation must occur outside "
                "if __name__ == '__main__' "
                "block or by using an AppLoader "
                "(oldman_server.worker.loader.AppLoader)."
            )

    @classmethod
    def _check_uvloop_conflict(cls) -> None:
        values = {app.config.USE_UVLOOP for app in cls._app_registry.values()}
        if len(values) > 1:
            error_logger.warning(
                "It looks like you're running several apps with different "
                "uvloop settings. This is not supported and may lead to "
                "unintended behaviour."
            )

    # -------------------------------------------------------------------- #
    # Lifecycle
    # -------------------------------------------------------------------- #

    @contextmanager
    def amend(self) -> Iterator[None]:
        """Context manager to allow changes to the app after it has started.

        Typically, once an application has started and is running, you cannot
        make certain changes, like adding routes, middleware, or signals. This
        context manager allows you to make those changes, and then finalizes
        the app again when the context manager exits. If the body raises, what
        it has changed until then stays, and the app goes on serving. A path
        that is only refused at that end, such as ``/<x>/<x>``, is different:
        every request is answered with a 500 from then on.

        The ``CORS_*`` settings stay those of the start: changing them here
        once ``after_server_start`` has begun has no effect and raises a
        ``ValueError`` at the end. A new route can have ``cors=CORS(...)``.

        Yields:
            None

        Example:
            ```python
            with app.amend():
                app.add_route(handler, '/new_route')
            ```
        """
        if not self.state.is_started:
            yield
        else:
            do_router = self.router.finalized
            do_signal_router = self.signal_router.finalized
            cors = cors_settings(self.config)
            if do_router:
                self.router.reset()
            if do_signal_router:
                self.signal_router.reset()
            try:
                yield
            finally:
                # Neither router finds anything until it is final again.
                try:
                    if do_signal_router:
                        self.signalize(cast(bool, self.config.TOUCHUP))
                finally:
                    if do_router:
                        self.finalize()
            if self.state.after_start_began and cors != cors_settings(self.config):
                raise ValueError(
                    "The CORS_* settings are read when the application starts and stay the "
                    "same while it serves: set them before, or give a route cors=CORS(...)")

    def finalize(self) -> None:
        """Finalize the routing configuration for the application.

        This method completes the routing setup by calling the router's
        finalize method, and it also finalizes any middleware that has been
        added to the application. If the application is not in test mode,
        any finalization errors will be raised.

        Finalization consists of identifying defined routes and optimizing
        performance to meet the application's specific needs. If
        you are manually adding routes, after the server has started, you will
        typically want to use the  `amend` context manager rather than
        calling this method directly.

        .. note::
            This method is usually called internally during the server setup
            process and does not typically need to be invoked manually.

        Raises:
            FinalizationError: If there is an error during the finalization
                process, and the application is not in test mode.

        Example:
            ```python
            app.finalize()
            ```
        """
        try:
            self.router.finalize()
        except FinalizationError as e:
            if not OldmanServer.test_mode:
                raise e
        self.finalize_middleware()
        # Every route's CORS policy, collected now the routes are final.
        try:
            cors_compile(self)
        finally:
            if compat.native_cors is not None:
                compat.native_cors(self)

    def signalize(self, allow_fail_builtin: bool = True) -> None:
        """Finalize the signal handling configuration for the application.

        This method completes the signal handling setup by calling the signal
        router's finalize method. If the application is not in test mode,
        any finalization errors will be raised.

        Finalization consists of identifying defined signaliz and optimizing
        performance to meet the application's specific needs. If
        you are manually adding signals, after the server has started, you will
        typically want to use the  `amend` context manager rather than
        calling this method directly.

        .. note::
            This method is usually called internally during the server setup
            process and does not typically need to be invoked manually.

        Args:
            allow_fail_builtin (bool, optional): If set to `True`, will allow
                built-in signals to fail during the finalization process.
                Defaults to `True`.

        Raises:
            FinalizationError: If there is an error during the signal
                finalization process, and the application is not in test mode.

        Example:
            ```python
            app.signalize(allow_fail_builtin=False)
            ```
        """  # noqa: E501
        self.signal_router.allow_fail_builtin = allow_fail_builtin
        try:
            self.signal_router.finalize()
        except FinalizationError as e:
            if not OldmanServer.test_mode:
                raise e

    async def _startup(self):
        self.state.after_start_began = False  # of an earlier run
        trusted = self.config.TRUSTED_PROXIES
        if trusted is not None:  # a malformed entry fails here, not per request
            trusted_networks(trusted_sources(trusted))
        check_proxies_count(self.config)
        worker_health_timeout(self.config)  # malformed: fails here as well

        if self.state.is_debug and self.config.TOUCHUP is not True:
            self.config.TOUCHUP = False
        elif isinstance(self.config.TOUCHUP, Default):
            self.config.TOUCHUP = True

        # Setup routers
        self.signalize(self.config.TOUCHUP)
        self.finalize()

        route_names = [route.extra.ident for route in self.router.routes]
        duplicates = {
            name for name in route_names if route_names.count(name) > 1
        }
        if duplicates:
            names = ", ".join(duplicates)
            message = (
                f"Duplicate route names detected: {names}. You should rename "
                "one or more of them explicitly by using the `name` param, "
                "or changing the implicit name derived from the class and "
                "function name."
            )
            raise ServerError(message)

        OldmanServer._check_uvloop_conflict()

        # Startup time optimizations
        if self.state.primary:
            # TODO:
            # - Raise warning if secondary apps have error handler config
            if self.config.TOUCHUP:
                TouchUp.run(self)

        self.tasks._open()
        self.state.is_started = True

    def ack(self) -> None:
        """Shorthand to send an ack message to the Server Manager.

        In general, this should usually not need to be called manually.
        It is used to tell the Manager that a process is operational and
        ready to begin operation.
        """
        if hasattr(self, "multiplexer"):
            self.multiplexer.ack()

    def set_serving(self, serving: bool) -> None:
        """Set the serving state of the application.

        This method is used to set the serving state of the application.
        It is used internally and should not typically be called
        manually.

        Args:
            serving (bool): Whether the application is serving.
        """
        self.state.is_running = serving
        if hasattr(self, "multiplexer"):
            self.multiplexer.set_serving(serving)

    async def _server_event(
        self,
        concern: str,
        action: str,
        loop: AbstractEventLoop | None = None,
    ) -> None:
        event = f"server.{concern}.{action}"
        if action not in ("before", "after") or concern not in (
            "init",
            "shutdown",
        ):
            raise OldmanServerException(f"Invalid server event: {event}")
        logger.debug(
            f"Triggering server events: {event}", extra={"verbosity": 1}
        )
        reverse = concern == "shutdown"
        if concern == "init":
            self.state.after_start_began = action == "after"
            # Of an earlier run, or of an earlier create_server() (_startup()
            # runs once for all of them).
            self.state.websockets_ended = False
            if action == "after":
                self.tasks._serve()
        elif action == "after":
            self.state.after_start_began = False
        if loop is None:
            loop = self.loop
        await self.dispatch(
            event,
            fail_not_found=False,
            reverse=reverse,
            inline=True,
            context={
                "app": self,
                "loop": loop,
            },
        )

    # -------------------------------------------------------------------- #
    # Process Management
    # -------------------------------------------------------------------- #

    def refresh(
        self,
        passthru: dict[str, Any] | None = None,
    ) -> OldmanServer:
        """Refresh the application instance. **This is used internally by the framework**.

        .. warning::
            This method is intended for internal use only and should not be
            called directly.

        Args:
            passthru (Optional[Dict[str, Any]], optional): Optional dictionary
                of attributes to pass through to the new instance. Defaults to
                `None`.

        Returns:
            OldmanServer: The refreshed application instance.
        """  # noqa: E501
        registered = self.__class__.get_app(self.name)
        if self is not registered:
            if not registered.state.server_info:
                registered.state.server_info = self.state.server_info
            self = registered
        if passthru:
            for attr, info in passthru.items():
                if isinstance(info, dict):
                    for key, value in info.items():
                        setattr(getattr(self, attr), key, value)
                else:
                    setattr(self, attr, info)
        return self

    @property
    def manager(self) -> WorkerManager:
        """
        Property to access the WorkerManager instance.

        This property provides access to the WorkerManager object controlling
        the worker processes. It can only be accessed from the main process.

        .. note::
            Make sure to only access this property from the main process,
            as attempting to do so from a worker process will result
            in an exception.

        Returns:
            WorkerManager: The manager responsible for managing
                worker processes.

        Raises:
            OldmanServerException: If an attempt is made to access the manager
                from a worker process or if the manager is not initialized.

        Example:
            ```python
            app.manager.manage(...)
            ```
        """

        if environ.get("OLDMAN_SERVER_WORKER_PROCESS") or not self._manager:
            raise OldmanServerException(
                "Can only access the manager from the main process "
                "after main_process_start has run. For example, you most "
                "likely want to use it inside the @app.main_process_ready "
                "event listener."
            )
        return self._manager
