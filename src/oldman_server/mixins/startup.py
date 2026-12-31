from __future__ import annotations

import os
import sys

from asyncio import (
    AbstractEventLoop,
    CancelledError,
    Protocol,
    Server,
    all_tasks,
    current_task,
    get_event_loop,
    get_running_loop,
    new_event_loop,
    sleep as async_sleep,
    wait_for,
)
from collections.abc import Mapping
from contextlib import suppress
from functools import partial, wraps
from multiprocessing import (
    Pipe,
    get_context,
    get_start_method,
    set_start_method,
)
from multiprocessing.context import BaseContext
from pathlib import Path
from signal import SIGINT, SIGTERM, getsignal
from signal import signal as signal_func
import socket as socket_module
import threading

from socket import SHUT_RDWR, socket
from time import sleep
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
)

from oldman_server.__version__ import __version__
from oldman_server.application.state import ApplicationServerInfo, Mode, ServerStage
from oldman_server.base.meta import AppMeta
from oldman_server.compat import OS_IS_WINDOWS, StartMethod
from oldman_server.constants import DEFAULT_BACKLOG
from oldman_server.exceptions import ServerError, ServerKilled
from oldman_server.headers import check_proxies_count
from oldman_server.helpers import Default, _default, is_atty
from oldman_server.log import Colors, deprecation, error_logger, logger
from oldman_server.logging.setup import setup_logging
from oldman_server.models.handler_types import ListenerType
from oldman_server.native import native_server
from oldman_server.native.accept import counts as accept_counts
from oldman_server.native.cpus import fast_workers, worker_settings
from oldman_server.native.listen import address as listen_address
from oldman_server.server import Signal as ServerSignal
from oldman_server.server import try_use_uvloop
from oldman_server.server.loop import try_windows_loop
from oldman_server.server.async_server import AsyncioServer
from oldman_server.server.events import trigger_events, trigger_stop_events
from oldman_server.server.goodbye import get_goodbye
from oldman_server.server.protocols.http_protocol import HttpProtocol
from oldman_server.server.protocols.websocket_protocol import WebSocketProtocol
from oldman_server.server.runners import cut_connections, serve, stop_loop
from oldman_server.server.socket import (
    configure_socket,
    remove_unix_socket,
    unix_socket_mode,
)
from oldman_server.tasks import _cancelled, cancel_once
from oldman_server.worker import health as worker_health
from oldman_server.worker.loader import AppLoader
from oldman_server.worker.manager import WorkerManager
from oldman_server.worker.multiplexer import WorkerMultiplexer
from oldman_server.worker.reloader import Reloader
from oldman_server.worker.serve import worker_serve
from oldman_server.worker.state import signal_taken, start_shared_state


if TYPE_CHECKING:
    from oldman_server import OldmanServer
    from oldman_server.application.state import ApplicationState
    from oldman_server.config import Config


# The settings prepare() and create_server() write from their arguments
# (ACCESS_LOG: access_log, on in debug mode unless given; AUTO_RELOAD;
# NOISY_EXCEPTIONS). The test clients restore them after a run they make.
RUN_CONFIG_KEYS = ("ACCESS_LOG", "AUTO_RELOAD", "NOISY_EXCEPTIONS")


def _main_process_stop(app: OldmanServer) -> list:
    """The main_process_stop listeners in the reverse of their registration,
    as every stop event runs: what was set up first is released last."""
    return list(reversed(app.listeners.get("main_process_stop", ())))


def _restores_signal_handlers(serve):
    """A run (serve, serve_single) hands SIGINT and SIGTERM back as it found
    them when it ends, however it ends.

    While it runs they are the run's: the server's stop (_setup_system_signals
    in server.runners), ignored during the stop phases, or the worker
    manager's shutdown. A process that goes on after app.run() returns (a
    test session, a program that serves again, one with handlers of its own)
    otherwise kept them: a later SIGTERM was ignored, or went to a manager
    that no longer ran, and Ctrl+C did nothing. Only the main thread can set
    a handler, and one not set from Python (getsignal None) cannot be put
    back."""

    @wraps(serve)
    def run(*args, **kwargs):
        saved = (
            [(number, getsignal(number)) for number in (SIGINT, SIGTERM)]
            if threading.current_thread() is threading.main_thread()
            else []
        )
        try:
            return serve(*args, **kwargs)
        finally:
            for number, handler in saved:
                if handler is not None:
                    signal_func(number, handler)

    return run


class StartupMixin(metaclass=AppMeta):
    _app_registry: ClassVar[dict[str, OldmanServer]]
    name: str
    config: Config
    listeners: dict[str, list[ListenerType[Any]]]
    state: ApplicationState
    websocket_enabled: bool
    multiplexer: WorkerMultiplexer

    test_mode: ClassVar[bool]
    start_method: ClassVar[StartMethod] = _default
    START_METHOD_SET: ClassVar[bool] = False

    def setup_loop(self) -> None:
        """Set up the event loop.

        An internal method that sets up the event loop to uvloop if
        possible, or a Windows selector loop if on Windows.

        Returns:
            None
        """
        if self.config.USE_UVLOOP is True or (
            isinstance(self.config.USE_UVLOOP, Default) and not OS_IS_WINDOWS
        ):
            try_use_uvloop()
        elif OS_IS_WINDOWS:
            try_windows_loop()

    @property
    def m(self) -> WorkerMultiplexer:
        """Interface for interacting with the worker processes

        This is a shortcut for `app.multiplexer`. It is available only in a
        worker process of the server. It allows you to interact with
        the worker processes, such as sending messages and commands.

        Returns:
            WorkerMultiplexer: The worker multiplexer instance

        Examples:
            ```python
            app.m.restart()    # restarts the worker
            app.m.terminate()  # terminates the worker
            app.m.scale(4)     # scales the number of workers to 4
        ```
        """  # noqa: E501
        return self.multiplexer

    def run(
        self,
        host: str | None = None,
        port: int | None = None,
        *,
        dev: bool = False,
        debug: bool = False,
        auto_reload: bool | None = None,
        sock: socket | None = None,
        workers: int = 1,
        protocol: type[Protocol] | None = None,
        backlog: int = DEFAULT_BACKLOG,
        register_sys_signals: bool = True,
        access_log: bool | None = None,
        unix: str | None = None,
        loop: AbstractEventLoop | None = None,
        reload_dir: list[str] | str | None = None,
        noisy_exceptions: bool | None = None,
        fast: bool = False,
        verbosity: int = 0,
        single_process: bool = False,
    ) -> None:
        """Run the HTTP Server and listen until keyboard interrupt or term signal. On termination, drain connections before closing.

        .. note::
            When you need control over running the OldmanServer instance, this is the method to use.

        If you are using this method to run the application, make sure you do the following:

        1. Use `if __name__ == "__main__"` to guard the code.
        2. Do **NOT** define the app instance inside the `if` block.

        Args:
            host (Optional[str]): Address to host on.
            port (Optional[int]): Port to host on.
            dev (bool): Run the server in development mode.
            debug (bool): Enables debug output (slows server).
            auto_reload (Optional[bool]): Reload app whenever its source code is changed.
                Enabled by default in debug mode.
            sock (Optional[socket]): Socket for the server to accept connections from.
            workers (int): Number of processes received before it is respected.
            protocol (Optional[Type[Protocol]]): Subclass of asyncio Protocol class.
            backlog (int): A number of unaccepted connections that the system will allow
                before refusing new connections.
            register_sys_signals (bool): Handle SIGINT and SIGTERM. `False` (single process only) leaves them as the program has them: without a handler of its own, Ctrl+C stops the server and raises `KeyboardInterrupt`, and SIGTERM ends the process at once.
            access_log (Optional[bool]): Enables writing access logs (slows server).
            unix (Optional[str]): Unix socket to listen on instead of TCP port.
            loop (Optional[AbstractEventLoop]): AsyncIO event loop.
            reload_dir (Optional[Union[List[str], str]]): Directory to watch for code changes, if auto_reload is True.
            noisy_exceptions (Optional[bool]): Log exceptions that are normally considered to be quiet/silent.
            fast (bool): Enable fast mode.
            verbosity (int): Verbosity level.
            single_process (bool): Enable single process mode.

        Returns:
            None

        Raises:
            RuntimeError: Raised when attempting to use both `fast` and `workers`.
            RuntimeError: Raised when attempting to use `single_process` with `fast`, `workers`, or `auto_reload`.
            TypeError: Raised when attempting to use `loop` with `create_server`.
            ValueError: Raised when `PROXIES_COUNT` is negative.

        Examples:
            ```python
            from oldman_server import OldmanServer, Request, json

            app = OldmanServer("TestApp")


            @app.get("/")
            async def handler(request: Request):
                return json({"foo": "bar"})


            if __name__ == "__main__":
                app.run(port=9999, dev=True)
            ```
        """  # noqa: E501
        if not single_process and self.native_single_process(
            workers, fast, dev, auto_reload
        ):
            # The native host runs its own threads in this process; the
            # worker manager (and the sockets it pre-binds) is not used.
            single_process = self.state.native_main_process = True
        self.prepare(
            host=host,
            port=port,
            dev=dev,
            debug=debug,
            auto_reload=auto_reload,
            sock=sock,
            workers=workers,
            protocol=protocol,
            backlog=backlog,
            register_sys_signals=register_sys_signals,
            access_log=access_log,
            unix=unix,
            loop=loop,
            reload_dir=reload_dir,
            noisy_exceptions=noisy_exceptions,
            fast=fast,
            verbosity=verbosity,
            single_process=single_process,
        )

        if single_process:
            serve = self.__class__.serve_single
        else:
            serve = self.__class__.serve
        serve(primary=self)  # type: ignore

    def native_single_process(
        self,
        workers: int = 1,
        fast: bool = False,
        dev: bool = False,
        auto_reload: bool | None = None,
    ) -> bool:
        """Whether NATIVE_SERVER serves this run from the current process.

        The native host serves HTTP/1.1 over TCP or a unix socket in this
        process. Otherwise the run goes through the worker manager as
        usual: for workers, fast or auto-reload each worker process serves
        through its own native host on its own CPUs (see native/cpus.py).
        """
        return native_server(self.config) and not (
            fast or dev or auto_reload or workers != 1
        )

    def prepare(
        self,
        host: str | None = None,
        port: int | None = None,
        *,
        dev: bool = False,
        debug: bool = False,
        auto_reload: bool | None = None,
        sock: socket | None = None,
        workers: int = 1,
        protocol: type[Protocol] | None = None,
        backlog: int = DEFAULT_BACKLOG,
        register_sys_signals: bool = True,
        access_log: bool | None = None,
        unix: str | None = None,
        loop: AbstractEventLoop | None = None,
        reload_dir: list[str] | str | None = None,
        noisy_exceptions: bool | None = None,
        fast: bool = False,
        verbosity: int = 0,
        single_process: bool = False,
    ) -> None:
        """Prepares one or more applications to be served simultaneously.

        This low-level API is typically used when you need to run multiple applications at the same time. Once prepared, `OldmanServer.serve()` should be called in the `if __name__ == "__main__"` block.

        .. note::
            "Preparing" and "serving" with this function is equivalent to using `app.run` for a single instance. This should only be used when running multiple applications at the same time.

        Args:
            host (Optional[str], optional): Hostname to listen on. Defaults to `None`.
            port (Optional[int], optional): Port to listen on. Defaults to `None`.
            dev (bool, optional): Development mode. Defaults to `False`.
            debug (bool, optional): Debug mode. Defaults to `False`.
            auto_reload (Optional[bool], optional): Auto reload feature. Defaults to `None`.
            sock (Optional[socket], optional): Socket to bind to. Defaults to `None`.
            workers (int, optional): Number of worker processes. Defaults to `1`.
            protocol (Optional[Type[Protocol]], optional): Custom protocol class. Defaults to `None`.
            backlog (int, optional): Maximum number of pending connections. Defaults to `DEFAULT_BACKLOG` (2048).
            register_sys_signals (bool, optional): Register system signals. Defaults to `True`.
            access_log (Optional[bool], optional): Access log. Defaults to `None`.
            unix (Optional[str], optional): Unix socket. Defaults to `None`.
            loop (Optional[AbstractEventLoop], optional): Event loop. Defaults to `None`.
            reload_dir (Optional[Union[List[str], str]], optional): Reload directory. Defaults to `None`.
            noisy_exceptions (Optional[bool], optional): Display exceptions. Defaults to `None`.
            fast (bool, optional): Fast mode. Defaults to `False`.
            verbosity (int, optional): Verbosity level. Defaults to `0`.
            single_process (bool, optional): Single process mode. Defaults to `False`.

        Raises:
            RuntimeError: Raised when attempting to use both `fast` and `workers`.
            RuntimeError: Raised when attempting to use `single_process` with `fast`, `workers`, or `auto_reload`.
            TypeError: Raised when attempting to use `loop` with `create_server`.
            ValueError: Raised when `PROXIES_COUNT` is negative.

        Examples:
            ```python
            if __name__ == "__main__":
                app.prepare()
                app.serve()
            ```
        """  # noqa: E501
        if self.config.PRELOAD:
            _preload(self.config.PRELOAD)

        if dev:
            debug = True
            auto_reload = True

        if debug and access_log is None:
            access_log = True

        self.state.verbosity = verbosity
        self._set_run_mode(debug, auto_reload, not self.state.server_info)

        if fast and workers != 1:
            raise RuntimeError("You cannot use both fast=True and workers=X")

        if single_process and (fast or (workers > 1) or auto_reload):
            raise RuntimeError(
                "Single process cannot be run with multiple workers "
                "or auto-reload"
            )

        if register_sys_signals is False and not single_process:
            raise RuntimeError(
                "Cannot run OldmanServer.serve with register_sys_signals=False. "
                "Use OldmanServer.serve_single."
            )

        if reload_dir:
            if isinstance(reload_dir, str):
                reload_dir = [reload_dir]

            for directory in reload_dir:
                direc = Path(directory)
                if not direc.is_dir():
                    logger.warning(
                        f"Directory {directory} could not be located"
                    )
                self.state.reload_dirs.add(Path(directory))

        if loop is not None:
            raise TypeError(
                "loop is not a valid argument. To use an existing loop, "
                "change to create_server()."
            )

        if sock is None:
            host, port = self.get_address(host, port)

        if protocol is None:
            protocol = (
                WebSocketProtocol if self.websocket_enabled else HttpProtocol
            )

        # Set explicitly passed configuration values
        for attribute, value in zip(
            RUN_CONFIG_KEYS, (access_log, auto_reload, noisy_exceptions)
        ):
            if value is not None:
                setattr(self.config, attribute, value)

        if fast:
            self.state.fast = True
            if native_server(self.config):
                # Each native worker runs Python and its shards on own CPUs.
                workers = fast_workers(self.config)
            else:
                try:
                    workers = len(os.sched_getaffinity(0))
                except AttributeError:  # no cov
                    workers = os.cpu_count() or 1

        server_settings = self._helper(
            host=host,
            port=port,
            debug=debug,
            sock=sock,
            unix=unix,
            workers=workers,
            protocol=protocol,
            backlog=backlog,
            register_sys_signals=register_sys_signals,
        )
        self.state.server_info.append(
            ApplicationServerInfo(settings=server_settings)
        )

    async def create_server(
        self,
        host: str | None = None,
        port: int | None = None,
        *,
        debug: bool = False,
        sock: socket | None = None,
        protocol: type[Protocol] | None = None,
        backlog: int = DEFAULT_BACKLOG,
        access_log: bool | None = None,
        unix: str | None = None,
        return_asyncio_server: bool = True,
        asyncio_server_kwargs: dict[str, Any] | None = None,
        noisy_exceptions: bool | None = None,
    ) -> AsyncioServer | None:
        """
        Low level API for creating a server instance.

        This method will create a server instance, but will not start
        it. This is useful for integrating it into other systems. But, you
        should take caution when using it as it is a low level API and does
        not perform any of the lifecycle events.

        .. note::
            This does not support multiprocessing and is not the preferred
            way to run an application. Proceed with caution.

        You will need to start the server yourself as shown in the example
        below. You are responsible for the lifecycle of the server, including
        app startup using `await app.startup()`. No events will be triggered
        for you, so you will need to trigger them yourself if wanted.

        Args:
            host (Optional[str]): Address to host on.
            port (Optional[int]): Port to host on.
            debug (bool): Enables debug output (slows server).
            sock (Optional[socket]): Socket for the server to accept
                connections from.
            protocol (Optional[Type[Protocol]]): Subclass of
                `asyncio.Protocol` class.
            backlog (int): Number of unaccepted connections that the system
                will allow before refusing new connections.
            access_log (Optional[bool]): Enables writing access logs
                (slows server).
            return_asyncio_server (bool): _DEPRECATED_
            asyncio_server_kwargs (Optional[Dict[str, Any]]): Key-value
                arguments for asyncio/uvloop `create_server` method.
            noisy_exceptions (Optional[bool]): Log exceptions that are normally
                considered to be quiet/silent.

        Returns:
            Optional[AsyncioServer]: AsyncioServer if `return_asyncio_server`
                is `True` else `None`.

        Examples:
            ```python
            import asyncio
            import uvloop
            from oldman_server import OldmanServer, response


            app = OldmanServer("Example")


            @app.route("/")
            async def test(request):
                return response.json({"answer": "42"})


            async def main():
                server = await app.create_server()
                await server.startup()
                await server.serve_forever()


            if __name__ == "__main__":
                asyncio.set_event_loop(uvloop.new_event_loop())
                asyncio.run(main())
            ```
        """

        if sock is None:
            host, port = host, port = self.get_address(host, port)

        if protocol is None:
            protocol = (
                WebSocketProtocol if self.websocket_enabled else HttpProtocol
            )

        # Set explicitly passed configuration values
        for attribute, value in zip(
            RUN_CONFIG_KEYS, (access_log, None, noisy_exceptions)
        ):
            if value is not None:
                setattr(self.config, attribute, value)

        # A server of its own: create_server() starts a run every time.
        self._set_run_mode(debug, False, True)

        if not return_asyncio_server:
            return_asyncio_server = True
            deprecation(
                "The `return_asyncio_server` argument is deprecated and "
                "ignored. It will be removed in v24.3.",
                24.3,
            )

        server_settings = self._helper(
            host=host,
            port=port,
            debug=debug,
            sock=sock,
            unix=unix,
            loop=get_event_loop(),
            protocol=protocol,
            backlog=backlog,
            run_async=return_asyncio_server,
        )

        if not isinstance(self.config.USE_UVLOOP, Default):
            error_logger.warning(
                "You are trying to change the uvloop configuration, but "
                "this is only effective when using the run(...) method. "
                "When using the create_server(...) method oldman-server will use "
                "the already existing loop."
            )

        if self.listeners["main_process_start"] or self.listeners["main_process_stop"]:
            logger.warning(
                "Listener events for the main process are not available "
                "with create_server()"
            )

        server = await serve(
            asyncio_server_kwargs=asyncio_server_kwargs, **server_settings
        )
        self._note_picked_port(server_settings, server)
        self.state.location = self.get_server_location(server_settings)
        return server

    def stop(self, terminate: bool = True, unregister: bool = False) -> None:
        """This kills the server, cleaning up after itself.

        Args:
            terminate (bool): Force kill all requests immediately without
                allowing them to finish processing.
            unregister (bool): Unregister the app from the global registry.

        Returns:
            None
        """
        if terminate and hasattr(self, "multiplexer"):
            self.multiplexer.terminate()
        if self.state.stage is not ServerStage.STOPPED:
            self.shutdown_tasks()  # type: ignore
            for task in all_tasks():
                with suppress(AttributeError):
                    if task.get_name() == "RunServer":
                        cancel_once(task)
            stop_loop(get_event_loop())

        if unregister:
            self.__class__.unregister_app(self)  # type: ignore

    def _set_run_mode(
        self, debug: bool, auto_reload: bool | None, starts_run: bool
    ) -> None:
        """Debug mode and auto-reload of the run prepare() or create_server()
        sets up. The call that starts a run (prepare() with no server_info
        yet, as a run ends by clearing them; every create_server()) sets both
        from its arguments, so a run does not inherit the last one's: a
        process may run an app several times, as the test clients do. A later
        prepare() of the same run, adding another address to serve, can only
        turn them on."""
        if starts_run:
            self.state.mode = Mode.DEBUG if debug else Mode.PRODUCTION
            self.state.auto_reload = bool(auto_reload)
        else:
            if debug:
                self.state.mode = Mode.DEBUG
            if auto_reload:
                self.state.auto_reload = True

    def _helper(
        self,
        host: str | None = None,
        port: int | None = None,
        debug: bool = False,
        sock: socket | None = None,
        unix: str | None = None,
        workers: int = 1,
        loop: AbstractEventLoop | None = None,
        protocol: type[Protocol] = HttpProtocol,
        backlog: int = DEFAULT_BACKLOG,
        register_sys_signals: bool = True,
        run_async: bool = False,
    ) -> dict[str, Any]:
        """Helper function used by `run` and `create_server`."""
        check_proxies_count(self.config)

        setup_logging(
            self.state.is_debug, self.config.NO_COLOR, self.config.LOG_EXTRA
        )

        self.state.host = host or ""
        self.state.port = port or 0
        self.state.workers = workers
        self.state.unix = unix
        self.state.sock = sock

        server_settings = {
            "protocol": protocol,
            "host": host,
            "port": port,
            "sock": sock,
            "unix": unix,
            "app": self,
            "signal": ServerSignal(),
            "loop": loop,
            "register_sys_signals": register_sys_signals,
            "backlog": backlog,
        }

        self._log_serving(server_settings)

        if (
            is_atty()
            and not self.state.is_debug
            and not os.environ.get("OLDMAN_SERVER_IGNORE_PRODUCTION_WARNING")
        ):
            error_logger.warning(
                f"{Colors.YELLOW}oldman-server is running in PRODUCTION mode. "
                "Consider using debug=True or dev=True while actively "
                f"developing your application.{Colors.END}"
            )

        if run_async:
            server_settings["run_async"] = True

        return server_settings

    def _log_serving(self, server_settings: dict[str, Any]) -> None:
        """Logs where the service listens, once, in the process that
        starts it (not in its workers or after a reload)."""
        if (
            os.environ.get("OLDMAN_SERVER_WORKER_NAME")
            or os.environ.get("OLDMAN_SERVER_STARTUP_LOGGED")
            or os.environ.get("OLDMAN_SERVER_WORKER_PROCESS")
            or os.environ.get("OLDMAN_SERVER_SERVER_RUNNING")
        ):
            return
        workers = self.state.workers
        logger.info(
            f"oldman-server {__version__}: {self.name} on "
            f"{self.get_server_location(server_settings)} "
            f"({self.state.mode} mode, {workers} worker{'s' if workers != 1 else ''})"
        )

    @staticmethod
    def _system_picks_port(server_settings: dict[str, Any]) -> bool:
        """port=0: the address is known when the socket is bound."""
        return (
            server_settings["port"] == 0
            and not server_settings["sock"]
            and not server_settings["unix"]
        )

    def _log_picked_port(self, server_settings: dict[str, Any]) -> None:
        logger.info(
            f"{self.name} listens on {self.get_server_location(server_settings)}"
        )

    def _note_picked_port(
        self, server_settings: dict[str, Any], server: AsyncioServer
    ) -> None:
        """With port=0: the port that the server got, into its settings."""
        if self._system_picks_port(server_settings):
            [sock, *_] = server.server.sockets
            server_settings["port"] = sock.getsockname()[1]
            self._log_picked_port(server_settings)

    @property
    def serve_location(self) -> str:
        """Retrieve the server location.

        Returns:
            str: The server location: of the first address that the
                application serves, or of its last `create_server()`.
        """
        if self.state.server_info:
            server_settings = self.state.server_info[0].settings
            return self.get_server_location(server_settings)
        return self.state.location or "http://<unknown>"

    @staticmethod
    def get_server_location(
        server_settings: dict[str, Any] | None = None,
    ) -> str:
        """Using the server settings, retrieve the server location.

        Args:
            server_settings (Optional[Dict[str, Any]], optional): Settings for
                the server. Defaults to `None`.

        Returns:
            str: The server location.
        """
        serve_location = ""
        proto = "http"
        if not server_settings:
            return serve_location

        host = server_settings["host"]
        port = server_settings["port"]

        if server_settings.get("unix"):
            serve_location = f"{server_settings['unix']} {proto}://..."
        elif server_settings.get("sock"):
            host, port, *_ = server_settings["sock"].getsockname()

        if not serve_location and host and port is not None:
            # colon(:) is legal for a host only in an ipv6 address
            display_host = f"[{host}]" if ":" in host else host
            serve_location = f"{proto}://{display_host}:{port}"

        return serve_location

    @staticmethod
    def get_address(
        host: str | None,
        port: int | None,
    ) -> tuple[str, int]:
        """Retrieve the host address and port, with default values based on the given parameters.

        Args:
            host (Optional[str]): Host IP or FQDN for the service to use. Defaults to `"127.0.0.1"`.
            port (Optional[int]): Port number; 0 is one that the system picks. Defaults to `8000`.

        Returns:
            Tuple[str, int]: Tuple containing the host and port
        """  # noqa: E501
        host = host or "127.0.0.1"
        port = 8000 if port is None else port
        return host, port

    @classmethod
    def should_auto_reload(cls) -> bool:
        """Check if any applications have auto-reload enabled.

        Returns:
            bool: `True` if any applications have auto-reload enabled, else
                `False`.
        """
        return any(app.state.auto_reload for app in cls._app_registry.values())

    @classmethod
    def _native_worker_state(cls, app) -> dict[str, Any]:
        """The table with which native worker processes sharing a listening
        socket take turns accepting (oldman_server.native.accept)."""
        if not native_server(app.config):
            return {}
        return {"native_accept_counts": accept_counts(cls._get_context())}

    @staticmethod
    def _prepared(app) -> dict[str, Any]:
        """What the main process set on `app` for its run, for the same
        application in a worker process, which may have imported it anew
        (app.refresh())."""
        return {
            "auto_reload": app.auto_reload,
            "state": {"mode": app.state.mode},
            "config": {
                "ACCESS_LOG": app.config.ACCESS_LOG,
                "NOISY_EXCEPTIONS": app.config.NOISY_EXCEPTIONS,
            },
            "shared_ctx": app.shared_ctx.__dict__,
        }

    @staticmethod
    def _native_worker_config(app) -> dict[str, Any]:
        """The settings that give the worker processes their CPUs."""
        if not native_server(app.config):
            return {}
        if app.config.NATIVE_WORKER_LISTEN:
            # Every worker's address: a malformed one fails here, not in the
            # worker it would be bound by.
            for number in range(max(1, app.state.workers)):
                listen_address(app.config.NATIVE_WORKER_LISTEN, number)
        # No workers is the worker manager's error to report.
        return worker_settings(app.config, max(1, app.state.workers))

    @classmethod
    def _get_startup_method(cls) -> str:
        return (
            cls.start_method
            if not isinstance(cls.start_method, Default)
            else "spawn"
        )

    @classmethod
    def _set_startup_method(cls) -> None:
        if cls.START_METHOD_SET and not cls.test_mode:
            return

        method = cls._get_startup_method()
        try:
            set_start_method(method, force=cls.test_mode)
        except RuntimeError:
            ctx = get_context()
            actual = ctx.get_start_method()
            if actual != method:
                raise RuntimeError(
                    f"Start method '{method}' was requested, but '{actual}' "
                    "was already set.\nSet OldmanServer.start_method = "
                    f"'{actual}' (or OldmanServer.START_METHOD_SET = True) "
                    "before anything else sets it, or create multiprocessing "
                    "objects in a main_process_start listener rather than at "
                    "import time."
                ) from None
            # Already the method wanted (set by the application or a library).
        cls.START_METHOD_SET = True

    @classmethod
    def _get_context(cls) -> BaseContext:
        method = cls._get_startup_method()
        logger.debug("Creating multiprocessing context using '%s'", method)
        actual = get_start_method()
        if method != actual:
            raise RuntimeError(
                f"Start method '{method}' was requested, but '{actual}' "
                "was already set.\nSet OldmanServer.start_method = "
                f"'{actual}' (or OldmanServer.START_METHOD_SET = True) "
                "before anything else sets it, or create multiprocessing "
                "objects in a main_process_start listener rather than at "
                "import time."
            ) from None
        return get_context()

    @classmethod
    @_restores_signal_handlers
    def serve(
        cls,
        primary: OldmanServer | None = None,
        *,
        app_loader: AppLoader | None = None,
        factory: Callable[[], OldmanServer] | None = None,
    ) -> None:
        """Serve one or more applications.

        This is the main entry point for running applications. It
        should be called in the `if __name__ == "__main__"` block.

        Args:
            primary (Optional[OldmanServer], optional): The primary application
                to serve. Defaults to `None`.
            app_loader (Optional[AppLoader], optional): An AppLoader instance
                to use for loading applications. Defaults to `None`.
            factory (Optional[Callable[[], OldmanServer]], optional): A factory
                function to use for loading applications. Defaults to `None`.

        Raises:
            RuntimeError: Raised when no applications are found.
            RuntimeError: Raised when no server information is found for the
                primary application.
            RuntimeError: Raised when attempting to use `loop` with
                `create_server`.
            RuntimeError: Raised when attempting to use `single_process` with
                `fast`, `workers`, or `auto_reload`.
            RuntimeError: Raised when attempting to use both `fast` and
                `workers`.
            TypeError: Raised when attempting to use `loop` with
                `create_server`.
            ValueError: Raised when `PROXIES_COUNT` is negative.

        Examples:
            ```python
            if __name__ == "__main__":
                app.prepare()
                OldmanServer.serve()
            ```
        """
        cls._set_startup_method()
        os.environ["OLDMAN_SERVER_STARTUP_LOGGED"] = "true"
        if factory:
            primary = factory()
        else:
            if not primary:
                if app_loader:
                    primary = app_loader.load()
                if not primary:
                    primary = next(iter(cls._app_registry.values()), None)
                    if primary is None:
                        raise RuntimeError("Did not find any applications.")

            # This exists primarily for unit testing
            if not primary.state.server_info:  # no cov
                for app in cls._app_registry.values():
                    app.state.server_info.clear()
                return

        # Those that the factory or the loader has just made as well.
        apps = list(cls._app_registry.values())
        try:
            primary_server_info = primary.state.server_info[0]
        except IndexError:
            raise RuntimeError(
                f"No server information found for {primary.name}. Perhaps you "
                "need to run app.prepare(...)?"
            ) from None

        # WORKER_HEALTH_TIMEOUT: refused here if malformed, before anything
        # starts.
        health_timeout = worker_health.timeout(primary.config)

        socks = []
        try:
            sync_manager = start_shared_state()
        except EOFError:
            message = (
                "The server could not start: worker process failed.\n\n"
                "This may have happened if you are running the server in the "
                "global scope and not inside of a "
                '`if __name__ == "__main__"` block.\n'
            )
            if not OS_IS_WINDOWS:
                message += (
                    "\nAlternatively, you can set "
                    '`OldmanServer.start_method = "fork"` at the start of your '
                    "application to avoid this issue (Unix only).\n"
                )
            raise ServerError(message, quiet=True) from None
        worker_state: Mapping[str, Any] = {"state": "NONE"}
        exit_code = 0
        workers_started = False
        try:
            main_start = primary.listeners.get("main_process_start")
            main_stop = _main_process_stop(primary)
            app = primary_server_info.settings.pop("app")
            app.setup_loop()
            loop = new_event_loop()
            trigger_events(main_start, loop, primary)

            picked = [
                (app, server_info.settings)
                for app in apps
                for server_info in app.state.server_info
                if cls._system_picks_port(server_info.settings)
            ]
            socks = [
                sock
                for sock in [
                    configure_socket(
                        server_info.settings,
                        shared=native_server(app.config),
                        mode=unix_socket_mode(app.config),
                    )
                    for app in apps
                    for server_info in app.state.server_info
                ]
                if sock
            ]
            for each, settings in picked:
                each._log_picked_port(settings)
            primary_server_info.settings["run_multiple"] = True
            monitor_sub, monitor_pub = Pipe(True)
            worker_state = sync_manager.dict()
            kwargs: dict[str, Any] = {
                **primary_server_info.settings,
                "monitor_publisher": monitor_pub,
                "worker_state": worker_state,
            }

            if not app_loader:
                if factory:
                    app_loader = AppLoader(factory=factory)
                else:
                    app_loader = AppLoader(
                        factory=partial(cls.get_app, app.name)  # type: ignore
                    )
            kwargs["app_name"] = app.name
            kwargs["app_loader"] = app_loader
            kwargs["server_info"] = {}
            health_slots = (
                worker_health.table(cls._get_context())
                if health_timeout
                else None
            )
            passthru = kwargs["passthru"] = cls._prepared(app)
            passthru["state"] |= {
                # One value of the process, whose applications share it.
                "verbosity": app.state.verbosity,
                "worker_health": health_slots,
                "worker_health_timeout": health_timeout,
                **cls._native_worker_state(app),
            }
            passthru["config"] |= cls._native_worker_config(app)
            kwargs["passthru_others"] = {
                other.name: cls._prepared(other)
                for other in apps
                if other is not app and other.state.server_info
            }
            for app in apps:
                kwargs["server_info"][app.name] = []
                for server_info in app.state.server_info:
                    server_info.settings = {
                        k: v
                        for k, v in server_info.settings.items()
                        if k != "app"
                    }
                    kwargs["server_info"][app.name].append(server_info)

            manager = WorkerManager(
                primary.state.workers,
                worker_serve,
                kwargs,
                cls._get_context(),
                (monitor_pub, monitor_sub),
                worker_state,
                # As long as a worker's graceful stop can take: its requests,
                # then its background tasks, each up to
                # GRACEFUL_SHUTDOWN_TIMEOUT, and its stop listeners.
                stop_timeout=2 * max(
                    float(each.config.GRACEFUL_SHUTDOWN_TIMEOUT)
                    for each in (primary, *apps)
                ) + 5,
                health=(
                    worker_health.Watch(health_slots, health_timeout)
                    if health_slots is not None
                    else None
                ),
            )
            if cls.should_auto_reload():
                reload_dirs: set[Path] = primary.state.reload_dirs.union(
                    *(app.state.reload_dirs for app in apps)
                )
                reloader = Reloader(monitor_pub, 0, reload_dirs, app_loader)
                manager.manage("Reloader", reloader, {}, transient=False)

            primary._manager = manager

            ready = primary.listeners["main_process_ready"]
            trigger_events(ready, loop, primary)

            workers_started = True
            manager.run()
        except ServerKilled:
            exit_code = 1
        except BaseException:
            kwargs = primary_server_info.settings
            error_logger.error("Experienced exception while trying to serve")
            raise
        finally:
            logger.info("Server Stopped")
            for app in apps:
                app.state.server_info.clear()
                app.router.reset()
                app.signal_router.reset()

            for sock in socks:
                try:
                    sock.shutdown(SHUT_RDWR)
                except OSError:
                    ...
                sock.close()
            socks = []

            signal_taken()
            try:
                trigger_stop_events(
                    "main_process_stop", main_stop, loop, primary
                )
            finally:
                loop.close()
                cls._cleanup_env_vars()
                cls._cleanup_apps()

                # Killed workers (ServerKilled) never report a final state.
                if workers_started and not exit_code:
                    limit = 100
                    while cls._get_process_states(worker_state):
                        sleep(0.1)
                        limit -= 1
                        if limit <= 0:
                            error_logger.warning(
                                "Worker shutdown timed out. "
                                "Some processes may still be running."
                            )
                            break
                sync_manager.shutdown()
                unix = kwargs.get("unix")
                if unix:
                    remove_unix_socket(unix)
                logger.debug(get_goodbye())
        if exit_code:
            os._exit(exit_code)

    @staticmethod
    def _get_process_states(worker_state) -> list[str]:
        try:
            return [
                state
                for s in worker_state.values()
                if (
                    (state := s.get("state"))
                    and state
                    not in ("TERMINATED", "FAILED", "COMPLETED", "NONE")
                )
            ]
        except (BrokenPipeError, ConnectionResetError, EOFError):
            return []

    @classmethod
    @_restores_signal_handlers
    def serve_single(cls, primary: OldmanServer | None = None) -> None:
        """Serve a single process of an application.

        Similar to `serve`, but only serves a single process. When used,
        certain features are disabled, such as `fast`, `workers`,
        `multiplexer` and `auto_reload`. It is almost
        never needed to use this method directly. Instead, you should use
        the `single_process` argument of `run`:

        ```python
        app.run(single_process=True)
        ```

        Args:
            primary (Optional[OldmanServer], optional): The primary application
                to serve. Defaults to `None`.

        Raises:
            RuntimeError: Raised when no applications are found.
            RuntimeError: Raised when no server information is found for the
                primary application.
            RuntimeError: Raised when attempting to use both `fast` and
                `workers`.
            ValueError: Raised when `PROXIES_COUNT` is negative.
        """
        os.environ["OLDMAN_SERVER_STARTUP_LOGGED"] = "true"
        apps = list(cls._app_registry.values())

        if not primary:
            try:
                primary = apps[0]
            except IndexError:
                raise RuntimeError("Did not find any applications.")

        # This exists primarily for unit testing
        if not primary.state.server_info:  # no cov
            for app in apps:
                app.state.server_info.clear()
            return

        primary_server_info = primary.state.server_info[0]
        # The other applications' servers start with this run only: one
        # listener per application, which acts while run_apps names them (a
        # listener added on every run would keep starting servers in later
        # runs, those of create_server() included).
        starter = primary._start_run_servers
        if not any(
            future.listener == starter for future in primary._future_listeners
        ):
            primary.before_server_start(starter)
        primary.state.run_apps = apps
        kwargs = {
            k: v
            for k, v in primary_server_info.settings.items()
            if k != "app"
        }
        kwargs["app_name"] = primary.name
        kwargs["app_loader"] = None

        sock = None
        main_loop = None
        try:
            if primary.state.native_main_process:
                # This process is also the main process the worker manager
                # would have run: its listeners run as in OldmanServer.serve (the
                # registered functions, with the application and a loop of the
                # configured kind, before the socket is bound), and
                # main_process_stop runs below even when they fail.
                primary.setup_loop()
                main_loop = new_event_loop()
                trigger_events(
                    primary.listeners.get("main_process_start"),
                    main_loop,
                    primary,
                )
            picks_port = cls._system_picks_port(kwargs)
            sock = configure_socket(
                kwargs,
                shared=native_server(primary.config),
                mode=unix_socket_mode(primary.config),
            )
            if picks_port:
                settings = primary_server_info.settings
                settings["port"] = sock.getsockname()[1]
                primary._log_picked_port(settings)
            if main_loop is not None:
                trigger_events(
                    primary.listeners["main_process_ready"], main_loop, primary
                )

            kwargs["server_info"] = {}
            kwargs["server_info"][primary.name] = []
            for server_info in primary.state.server_info:
                server_info.settings = {
                    k: v
                    for k, v in server_info.settings.items()
                    if k != "app"
                }
                kwargs["server_info"][primary.name].append(server_info)

            # As in a worker process: shared_ctx is set by main_process_start
            # (run above when this process is also the main one), then
            # locked while the server runs, the same code behaving alike in a
            # single process and with workers.
            for app in apps:
                app.shared_ctx.lock()
            worker_serve(monitor_publisher=None, **kwargs)
        except KeyboardInterrupt:  # register_sys_signals=False: not a failure
            raise
        except BaseException:
            error_logger.exception(
                "Experienced exception while trying to serve"
            )
            raise
        finally:
            logger.info("Server Stopped")
            primary.state.run_apps = None
            for app in apps:
                app.state.server_info.clear()
                app.router.reset()
                app.signal_router.reset()
                app.shared_ctx.unlock()

            if sock:
                sock.close()
            if sock and kwargs.get("sock") is sock and sock.family == getattr(socket_module, "AF_UNIX", None):
                # The unix socket was passed to the native host (configure_socket
                # with shared): bound here, so removed here.
                remove_unix_socket(kwargs.get("unix"))

            try:
                if main_loop is not None:
                    primary.state.native_main_process = False
                    trigger_stop_events(
                        "main_process_stop",
                        _main_process_stop(primary),
                        main_loop,
                        primary,
                    )
            finally:
                if main_loop is not None:
                    main_loop.close()
                cls._cleanup_env_vars()
                cls._cleanup_apps()

    async def _start_run_servers(self, primary: OldmanServer) -> None:
        """before_server_start of a serve_single() run: the servers of the
        applications it runs beside the primary (_start_servers); nothing
        outside such a run."""
        if self.state.run_apps:
            await self._start_servers(primary, self.state.run_apps)

    async def _start_servers(
        self,
        primary: OldmanServer,
        apps: list[OldmanServer],
    ) -> None:
        for app in apps:
            if (
                app.name is not primary.name
                and app.state.workers != primary.state.workers
                and app.state.server_info
            ):
                message = (
                    f"The primary application {repr(primary)} is running "
                    f"with {primary.state.workers} worker(s). All "
                    "application instances will run with the same number. "
                    f"You requested {repr(app)} to run with "
                    f"{app.state.workers} worker(s), which will be ignored "
                    "in favor of the primary application."
                )
                if is_atty():
                    message = "".join(
                        [
                            Colors.YELLOW,
                            message,
                            Colors.END,
                        ]
                    )
                error_logger.warning(message, exc_info=True)
            for server_info in app.state.server_info:
                if server_info.stage is not ServerStage.SERVING:
                    app.state.primary = False
                    handlers = [
                        *app.listeners["main_process_start"],
                        *app.listeners["main_process_stop"],
                    ]
                    if handlers:  # no cov
                        error_logger.warning(
                            f"Found {len(handlers)} listener(s) on "
                            "secondary applications attached to the main "
                            "process. These will be ignored since main "
                            "process listeners can only be attached to your "
                            "primary application: "
                            f"{repr(primary)}"
                        )

                    if not server_info.settings["loop"]:
                        server_info.settings["loop"] = get_running_loop()

                    serve_args: dict[str, Any] = {
                        **server_info.settings,
                        "run_async": True,
                        "reuse_port": bool(primary.state.workers - 1),
                    }
                    if "app" not in serve_args:
                        serve_args["app"] = app
                    try:
                        server_info.server = await serve(**serve_args)
                    except OSError as e:  # no cov
                        first_message = (
                            "An OSError was detected on startup. "
                            "The encountered error was: "
                        )
                        second_message = str(e)
                        if is_atty():
                            message_parts = [
                                Colors.YELLOW,
                                first_message,
                                Colors.RED,
                                second_message,
                                Colors.END,
                            ]
                        else:
                            message_parts = [first_message, second_message]
                        message = "".join(message_parts)
                        error_logger.warning(message, exc_info=True)
                        continue
                    app._note_picked_port(server_info.settings, server_info.server)
                    # All of one name, by which stop() finds them; each is
                    # registered, for the primary to wait for it as it stops.
                    primary._task_registry[f"RunServer {id(server_info)}"] = (
                        primary.add_task(
                            self._run_server(app, server_info),
                            name="RunServer",
                            register=False,
                        )
                    )

    async def _run_server(
        self,
        app: OldmanServer,
        server_info: ApplicationServerInfo,
    ) -> None:
        """The server of a further address or application, in a task that a
        stop cancels. It stops in the steps of the primary's
        (runners._run_server_forever): before_server_stop if
        after_server_start began, the server, the application's tasks,
        after_server_stop; each runs even if an earlier one failed.

        An application starts with the first of its servers, whose stop ends
        its tasks, once the requests of all of them have ended. Its stop
        listeners run with each of them (as Sanic's do), after that, but only
        once it has served."""
        server = server_info.server
        starts = False
        first = app.state.stage is ServerStage.STOPPED
        leave = None if first else app.tasks._share()

        async def stopping():
            # Whether the stop has cancelled this task. It does so once, and a
            # start listener may have taken that: caught it, or raised an error
            # of its own instead. One still to come is raised here. (Taken by
            # one of several listeners of an event, it does not reach the next
            # of them, as with those of the primary: one that waits for ever
            # then holds the stop.)
            if current_task() in _cancelled:
                await async_sleep(0)
                return True
            return False

        with suppress(CancelledError):
            try:
                if first:
                    server_info.stage = ServerStage.SERVING
                    await server.startup()
                    starts = True
                    await server.before_start()
                    if not await stopping():
                        await server.after_start()
            except Exception:  # it serves all the same, as with Sanic
                error_logger.exception("Exception while %s starts", app.name)
            # It serves since it was made. (serve_forever(), cancelled, would
            # close it before the listeners run and, without uvloop, wait for
            # the connections without a limit, in Python 3.12 and 3.13.)
            if not await stopping():
                await get_running_loop().create_future()
        # Taken above. While it counts, a TaskGroup in a stop listener whose
        # task fails cancels this one once more.
        if (this := current_task()).cancelling():
            this.uncancel()
        timeout = app.config.GRACEFUL_SHUTDOWN_TIMEOUT
        served = app.state.after_start_began

        loop = get_running_loop()
        begin = loop.time()

        async def close():
            nonlocal begin
            begin = loop.time()
            closing = server.close()
            # As the primary's: the requests in progress may finish. (The
            # native host, which has no connections here, waits for its own.)
            while server.connections:
                for connection in tuple(server.connections):
                    connection.close_if_idle()
                if loop.time() >= begin + timeout:
                    await cut_connections(server.connections)
                    break
                await async_sleep(0.05)
            # asyncio's own server waits until they are closed; a transport
            # that does not close holds it without a limit.
            limited = isinstance(server.server, Server)
            with suppress(TimeoutError):
                await wait_for(closing, timeout if limited else None)

        async def end_tasks():
            if leave is None:
                await app._end_tasks(timeout, begin + timeout - loop.time())
            else:
                await leave()

        for step in (
            server.before_stop if served else None,
            close,
            end_tasks,
            partial(server._server_event, "shutdown", "after")
            if served or starts
            else None,
        ):
            try:
                if step:
                    await step()
            except (Exception, CancelledError):
                error_logger.exception("Exception while %s stops", app.name)
        server_info.stage = ServerStage.STOPPED
        server_info.server = None

    @staticmethod
    def _cleanup_env_vars():
        variables = (
            "OLDMAN_SERVER_RELOADER_PROCESS",
            "OLDMAN_SERVER_IGNORE_PRODUCTION_WARNING",
            "OLDMAN_SERVER_WORKER_NAME",
            "OLDMAN_SERVER_STARTUP_LOGGED",
            "OLDMAN_SERVER_WORKER_PROCESS",
            "OLDMAN_SERVER_SERVER_RUNNING",
        )
        for var in variables:
            try:
                del os.environ[var]
            except KeyError:
                ...

    @classmethod
    def _cleanup_apps(cls):
        for app in cls._app_registry.values():
            app.state.server_info.clear()
            app.router.reset()
            app.signal_router.reset()


# Set in the program PRELOAD ran again (not OLDMAN_SERVER_*: those are settings).
_PRELOADED = "_OLDMAN_SERVER_PRELOADED"


def _preload(libraries: str) -> None:
    """PRELOAD: unless LD_PRELOAD has `libraries` already (as LD_PRELOAD
    takes them: separated by spaces or colons), run this program again, with
    the same interpreter, options and arguments, with them added to it. The
    worker processes inherit it. Linux only: elsewhere noted and ignored."""
    if not sys.platform.startswith("linux"):
        error_logger.warning(
            "PRELOAD: preloading libraries is supported on Linux only; "
            "ignored on %s", sys.platform)
        return
    present = os.environ.get("LD_PRELOAD", "").replace(":", " ").split()
    missing = [library for library in libraries.replace(":", " ").split()
               if library not in present]
    if not missing:
        os.environ.pop(_PRELOADED, None)  # not for the programs this one runs
        return
    for library in missing:
        if "/" in library and not os.path.isfile(library):
            raise ServerError(f"PRELOAD: no such library: {library}")
    if os.environ.get(_PRELOADED):
        raise ServerError(
            "PRELOAD: LD_PRELOAD lost the libraries after the program ran again")
    if sys.argv[0] in ("", "-"):
        raise ServerError(
            "PRELOAD runs the program again, which an interactive session or a "
            "program read from standard input cannot be: set LD_PRELOAD in "
            "its environment instead")
    environment = {**os.environ, "LD_PRELOAD": " ".join([*present, *missing]),
                   _PRELOADED: "1"}
    logger.info("PRELOAD: running again with LD_PRELOAD=%s", environment["LD_PRELOAD"])
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(sys.executable, sys.orig_argv, environment)
