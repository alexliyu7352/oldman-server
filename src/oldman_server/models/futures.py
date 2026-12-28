from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

from oldman_server.handlers.directory import DirectoryHandler
from oldman_server.models.handler_types import (
    ErrorMiddlewareType,
    ListenerType,
    MiddlewareType,
    SignalHandler,
)
from oldman_server.types import HashableDict


class FutureRoute(NamedTuple):
    handler: str
    uri: str
    methods: Iterable[str] | None
    host: str | list[str]
    strict_slashes: bool
    stream: bool | frozenset[str]
    version: int | None
    name: str
    ignore_body: bool
    websocket: bool
    subprotocols: list[str] | None
    unquote: bool
    static: bool
    version_prefix: str
    error_format: str | None
    route_context: HashableDict
    # The route's CORS policy (oldman_server.cors): None inherits, False none.
    cors: Any = None
    # Whether the native host may keep what it found for a path.
    cache_match: bool = True


class FutureListener(NamedTuple):
    listener: ListenerType
    event: str
    priority: int

    # Each registration counts, as on an application: also of the same
    # listener, of one that equals another, and of one without a hash.
    __eq__ = object.__eq__
    __hash__ = object.__hash__


class FutureMiddleware(NamedTuple):
    middleware: MiddlewareType
    attach_to: str


class FutureException(NamedTuple):
    handler: ErrorMiddlewareType
    exceptions: list[BaseException]


class FutureStatic(NamedTuple):
    uri: str
    file_or_directory: Path
    pattern: str
    use_modified_since: bool
    use_content_range: bool
    stream_large_files: bool | int
    name: str
    host: str | None
    strict_slashes: bool | None
    content_type: str | None
    resource_type: str | None
    directory_handler: DirectoryHandler
    follow_external_symlink_files: bool
    follow_external_symlink_dirs: bool
    cors: Any = None  # as FutureRoute.cors


class FutureSignal(NamedTuple):
    handler: SignalHandler
    event: str
    condition: dict[str, str] | None
    exclusive: bool
    priority: int
