from __future__ import annotations

import logging

from asyncio import AbstractEventLoop
from dataclasses import dataclass, field
from pathlib import Path
from socket import socket
from typing import TYPE_CHECKING, Any

from oldman_server.application.constants import Mode, Server, ServerStage
from oldman_server.log import VerbosityFilter, logger
from oldman_server.server.async_server import AsyncioServer


if TYPE_CHECKING:
    from oldman_server import OldmanServer


@dataclass
class ApplicationServerInfo:
    """Information about a server instance."""

    settings: dict[str, Any]
    stage: ServerStage = field(default=ServerStage.STOPPED)
    server: AsyncioServer | None = field(default=None)


@dataclass
class ApplicationState:
    """Application state.

    This class is used to store the state of the application. It is
    instantiated by the application and is available as `app.state`.
    """

    app: OldmanServer
    native_loop: AbstractEventLoop | None = field(default=None, repr=False)
    # NATIVE_SERVER serves a run that would use the worker manager from this
    # process (OldmanServer.native_single_process); main process listeners run here.
    native_main_process: bool = field(default=False)
    # Worker processes: the shared-memory table with which those sharing one
    # listening socket take turns accepting (oldman_server.native.accept).
    native_accept_counts: Any = field(default=None, repr=False)
    # Server worker processes watched by WORKER_HEALTH_TIMEOUT: the heartbeat
    # table in shared memory and the timeout (oldman_server.worker.health).
    worker_health: Any = field(default=None, repr=False)
    worker_health_timeout: float | None = field(default=None)
    fast: bool = field(default=False)
    host: str = field(default="")
    port: int = field(default=0)
    sock: socket | None = field(default=None)
    unix: str | None = field(default=None)
    mode: Mode = field(default=Mode.PRODUCTION)
    reload_dirs: set[Path] = field(default_factory=set)
    auto_reload: bool = field(default=False)
    server: Server = field(default=Server.OLDMAN_SERVER)
    is_running: bool = field(default=False)
    is_started: bool = field(default=False)
    is_stopping: bool = field(default=False)
    # after_server_start has begun, so before_server_stop is due at the stop.
    after_start_began: bool = field(default=False)
    # The stop has cancelled the WebSocket handlers: no more of them begin.
    # (Those of the whole application: of several create_server() servers, the
    # first that stops ends the WebSockets of all.)
    websockets_ended: bool = field(default=False)
    verbosity: int = field(default=0)
    workers: int = field(default=0)
    primary: bool = field(default=True)
    server_info: list[ApplicationServerInfo] = field(default_factory=list)
    # Of the last create_server(), which has no server_info.
    location: str = field(default="")
    # serve_single(): the applications whose other servers its run starts
    # before the primary serves; None outside such a run.
    run_apps: list[OldmanServer] | None = field(default=None, repr=False)

    # This property relates to the ApplicationState instance and should
    # not be changed except in the __post_init__ method
    _init: bool = field(default=False)

    def __post_init__(self) -> None:
        self._init = True

    def __setattr__(self, name: str, value: Any) -> None:
        if self._init and name == "_init":
            raise RuntimeError(
                "Cannot change the value of _init after instantiation"
            )
        super().__setattr__(name, value)
        if self._init and hasattr(self, f"set_{name}"):
            getattr(self, f"set_{name}")(value)

    def set_mode(self, value: str | Mode):
        if hasattr(self.app, "error_handler"):
            self.app.error_handler.debug = self.app.debug
        if getattr(self.app, "configure_logging", False) and self.app.debug:
            logger.setLevel(logging.DEBUG)

    def set_verbosity(self, value: int) -> None:
        """Set the verbosity level.

        Args:
            value (int): Verbosity level.
        """
        VerbosityFilter.verbosity = value

    @property
    def is_debug(self) -> bool:
        """Check if the application is in debug mode.

        Returns:
            bool: `True` if the application is in debug mode, `False`
                otherwise.
        """
        return self.mode is Mode.DEBUG

    @property
    def stage(self) -> ServerStage:
        """Get the server stage.

        Returns:
            ServerStage: Server stage.
        """
        if not self.server_info:
            return ServerStage.STOPPED

        if all(info.stage is ServerStage.SERVING for info in self.server_info):
            return ServerStage.SERVING
        elif any(
            info.stage is ServerStage.SERVING for info in self.server_info
        ):
            return ServerStage.PARTIAL

        return ServerStage.STOPPED
