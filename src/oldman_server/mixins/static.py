from __future__ import annotations

from collections.abc import Sequence
from email.utils import formatdate
from functools import partial, wraps
import os
from os import PathLike, path
from pathlib import Path, PurePath
from stat import S_ISDIR, S_ISLNK
from typing import Any
from urllib.parse import unquote

from oldman_server.routing.route import Route

from oldman_server.base.meta import AppMeta
from oldman_server.compat import clear_function_annotate, stat_async
from oldman_server.exceptions import FileNotFound, Forbidden, HeaderNotFound, RangeNotSatisfiable
from oldman_server.handlers import ContentRangeHandler
from oldman_server.handlers.directory import DirectoryHandler, may_leave_root
from oldman_server.log import error_logger
from oldman_server.mixins.base import BaseMixin
from oldman_server.models.futures import FutureStatic
from oldman_server.request import Request
from oldman_server.response import file, file_stream, validate_file
from oldman_server.response.convenience import guess_content_type


class StaticMixin(BaseMixin, metaclass=AppMeta):
    def __init__(self, *args, **kwargs) -> None:
        self._future_statics: dict[FutureStatic, None] = {}

    def _apply_static(self, static: FutureStatic) -> Route:
        raise NotImplementedError  # noqa

    def static(
        self,
        uri: str,
        file_or_directory: PathLike | str,
        pattern: str = r"/?.+",
        use_modified_since: bool = True,
        use_content_range: bool = False,
        stream_large_files: bool | int = False,
        name: str = "static",
        host: str | None = None,
        strict_slashes: bool | None = None,
        content_type: str | None = None,
        apply: bool = True,
        resource_type: str | None = None,
        index: str | Sequence[str] | None = None,
        directory_handler: DirectoryHandler | None = None,
        follow_external_symlink_files: bool = False,
        follow_external_symlink_dirs: bool = False,
        cors: Any = None,
    ):
        """Register a root to serve files from. The input can either be a file or a directory.

        This method provides an easy and simple way to set up the route necessary to serve static files.

        Args:
            uri (str): URL path to be used for serving static content.
            file_or_directory (Union[PathLike, str]): Path to the static file
                or directory with static files.
            pattern (str, optional): Regex pattern identifying the valid
                static files. Defaults to `r"/?.+"`.
            use_modified_since (bool, optional): If true, send file modified
                time, and return not modified if the browser's matches the
                server's. Defaults to `True`.
            use_content_range (bool, optional): If true, process header for
                range requests and sends  the file part that is requested.
                Defaults to `False`.
            stream_large_files (Union[bool, int], optional): If `True`, use
                the `StreamingHTTPResponse.file_stream` handler rather than
                the `HTTPResponse.file handler` to send the file. If this
                is an integer, it represents the threshold size to switch
                to `StreamingHTTPResponse.file_stream`. Defaults to `False`,
                which means that the response will not be streamed.
            name (str, optional): User-defined name used for url_for.
                Defaults to `"static"`.
            host (Optional[str], optional): Host IP or FQDN for the
                service to use.
            strict_slashes (Optional[bool], optional): Instruct the router to
                check if the request URLs need to terminate with a slash.
            content_type (Optional[str], optional): User-defined content type
                for header.
            apply (bool, optional): If true, will register the route
                immediately. Defaults to `True`.
            resource_type (Optional[str], optional): Explicitly declare a
                resource to be a `"file"` or a `"dir"`.
            index (Optional[Union[str, Sequence[str]]], optional): When
                exposing against a directory, index is  the name that will
                be served as the default file. When multiple file names are
                passed, then they will be tried in order.
            directory_handler (Optional[DirectoryHandler], optional): An
                instance of DirectoryHandler that can be used for explicitly
                controlling and subclassing the behavior of the default
                directory handler.
            follow_external_symlink_files (bool, optional): Whether to serve
                files that are symlinks pointing outside the static root.
                Defaults to `False` for security.
            follow_external_symlink_dirs (bool, optional): Whether to serve
                files from directories that are symlinks pointing outside
                the static root. Defaults to `False` for security.
            cors (Optional[Union[bool, CORS]]): The CORS policy of these
                files (oldman_server.cors): None takes the blueprint's or the
                application's, False none. Defaults to `None`.

        Returns:
            List[oldman_server.router.Route]: Routes registered on the router.

        Examples:
            Serving a single file:
            ```python
            app.static('/foo', 'path/to/static/file.txt')
            ```

            Serving all files from a directory:
            ```python
            app.static('/static', 'path/to/static/directory')
            ```

            Serving large files with a specific threshold:
            ```python
            app.static('/static', 'path/to/large/files', stream_large_files=1000000)
            ```
        """  # noqa: E501

        name = self.generate_name(name)

        if strict_slashes is None and self.strict_slashes is not None:
            strict_slashes = self.strict_slashes

        if not isinstance(file_or_directory, (str, bytes, PurePath)):
            raise ValueError(
                f"Static route must be a valid path, not {file_or_directory}"
            )

        try:
            file_or_directory = Path(file_or_directory).resolve()
        except TypeError:
            raise TypeError(
                "Static file or directory must be a path-like object or string"
            )

        if directory_handler and index:
            raise ValueError(
                "When explicitly setting directory_handler, you cannot set "
                "index. Instead, pass it to your DirectoryHandler instance."
            )

        if not directory_handler:
            directory_handler = DirectoryHandler(
                uri=uri,
                directory=file_or_directory,
                index=index,
                follow_external_symlink_files=follow_external_symlink_files,
                follow_external_symlink_dirs=follow_external_symlink_dirs,
                use_modified_since=use_modified_since,
            )

        static = FutureStatic(
            uri,
            file_or_directory,
            pattern,
            use_modified_since,
            use_content_range,
            stream_large_files,
            name,
            host,
            strict_slashes,
            content_type,
            resource_type,
            directory_handler,
            follow_external_symlink_files,
            follow_external_symlink_dirs,
            cors,
        )
        self._future_statics[static] = None

        if apply:
            self._apply_static(static)


class StaticHandleMixin(metaclass=AppMeta):
    def _apply_static(self, static: FutureStatic) -> Route:
        return self._register_static(static)

    def _register_static(
        self,
        static: FutureStatic,
    ):
        # TODO: Though this is not a file server, I feel like we should
        # at least make a good effort here.  Modified-since is nice, but
        # we could also look into etags, expires, and caching
        """
        Register a static directory handler with the application by adding a route to the
        router and registering a handler.
        """
        file_or_directory: PathLike

        if isinstance(static.file_or_directory, bytes):
            file_or_directory = Path(static.file_or_directory.decode("utf-8"))
        elif isinstance(static.file_or_directory, PurePath):
            file_or_directory = static.file_or_directory
        elif isinstance(static.file_or_directory, str):
            file_or_directory = Path(static.file_or_directory)
        else:
            raise ValueError("Invalid file path string.")

        uri = static.uri
        name = static.name
        # If we're not trying to match a file directly,
        # serve from the folder
        if not static.resource_type:
            if not path.isfile(file_or_directory):
                uri = uri.rstrip("/")
                uri += "/<__file_uri__:path>"
        elif static.resource_type == "dir":
            if path.isfile(file_or_directory):
                raise TypeError(
                    "Resource type improperly identified as directory. "
                    f"'{file_or_directory}'"
                )
            uri = uri.rstrip("/")
            uri += "/<__file_uri__:path>"
        elif static.resource_type == "file" and not path.isfile(
            file_or_directory
        ):
            raise TypeError(
                "Resource type improperly identified as file. "
                f"'{file_or_directory}'"
            )
        elif static.resource_type != "file":
            raise ValueError(
                "The resource_type should be set to 'file' or 'dir'"
            )

        # special prefix for static files
        # if not static.name.startswith("_static_"):
        #     name = f"_static_{static.name}"

        # By position: a parameter of the path may have the name of a setting.
        _handler = wraps(self._static_request_handler)(
            partial(
                self._static_request_handler,
                str(file_or_directory),
                static.use_modified_since,
                static.use_content_range,
                static.stream_large_files,
                static.directory_handler,
                static.follow_external_symlink_files,
                static.follow_external_symlink_dirs,
                static.content_type,
            )
        )

        route, _ = self.route(  # type: ignore
            uri=uri,
            methods=["GET", "HEAD"],
            name=name,
            host=static.host,
            strict_slashes=static.strict_slashes,
            static=True,
            cors=static.cors,
        )(_handler)

        return route

    async def _static_request_handler(
        self,
        file_or_directory: str,
        use_modified_since: bool,
        use_content_range: bool,
        stream_large_files: bool | int,
        directory_handler: DirectoryHandler,
        follow_external_symlink_files: bool,
        follow_external_symlink_dirs: bool,
        content_type: str | None,
        request: Request,
        /,
        __file_uri__: str | None = None,
        **_parameters: Any,
    ):
        """`_parameters`: of a prefix such as /<tenant>, whose files are the
        same for every value."""
        not_found = FileNotFound(
            "File not found",
            path=Path(file_or_directory),
            relative_url=__file_uri__,
        )

        # Merge served directory and requested file if provided
        file_path, stats = await self._get_file_path(
            file_or_directory,
            __file_uri__,
            not_found,
            follow_external_symlink_files,
            follow_external_symlink_dirs,
        )

        # What the path is decides the answer, for GET and HEAD alike: nothing
        # there is a 404, a directory goes to the directory handler (its index
        # file, or a 404), and a file is served.
        try:
            if stats is None:
                stats = await stat_async(file_path)
        except (FileNotFoundError, NotADirectoryError):
            raise not_found
        except PermissionError:
            raise self._unreadable(file_path)
        if S_ISDIR(stats.st_mode):
            return await directory_handler.handle(request, request.path)

        try:
            headers = {}
            # Check if the client has been sent this file before
            # and it has not been modified since
            if use_modified_since:
                modified_since = stats.st_mtime
                response = await validate_file(request.headers, modified_since)
                if response:
                    return response
                headers["Last-Modified"] = formatdate(
                    modified_since, usegmt=True
                )
            _range = None
            if use_content_range:
                _range = None
                headers["Accept-Ranges"] = "bytes"
                headers["Content-Length"] = str(stats.st_size)
                if request.method != "HEAD":
                    try:
                        _range = ContentRangeHandler(request, stats)
                    except HeaderNotFound:
                        pass
                    else:
                        del headers["Content-Length"]
                        headers.update(_range.headers)

            if "content-type" not in headers:
                content_type = content_type or guess_content_type(file_path)

                if "charset=" not in content_type and (
                    content_type.startswith("text/")
                    or content_type == "application/javascript"
                ):
                    content_type += "; charset=utf-8"

                headers["Content-Type"] = content_type

            # HEAD gets the very response GET would (RFC 9110 9.3.2: the same
            # header fields); the server sends it without the body.
            if stream_large_files:
                if isinstance(stream_large_files, bool):
                    threshold = 1024 * 1024
                else:
                    threshold = stream_large_files

                if stats.st_size >= threshold:
                    return await file_stream(
                        file_path, headers=headers, _range=_range
                    )
            # The stat above, instead of another stat.
            return await file(
                file_path,
                headers=headers,
                _range=_range,
                last_modified=stats.st_mtime,
                _stat=stats,
            )
        except RangeNotSatisfiable:
            raise
        except FileNotFoundError:
            raise not_found
        except PermissionError:
            raise self._unreadable(file_path)
        except Exception:
            error_logger.exception(
                "Exception in static request handler: "
                f"path={file_or_directory}, "
                f"relative_url={__file_uri__}"
            )
            raise

    @staticmethod
    def _unreadable(file_path) -> Forbidden:
        """A file the server may not read: a configuration problem on the
        server, answered 403 and logged once (no traceback), not taken for a
        directory or a missing file."""
        error_logger.warning(f"Static file not readable (permission denied): {file_path}")
        return Forbidden("Access denied")

    async def _get_file_path(
        self,
        file_or_directory,
        __file_uri__,
        not_found,
        follow_external_symlink_files: bool,
        follow_external_symlink_dirs: bool,
    ):
        """
        Resolve a filesystem path safely.

        Security goals:
        - Prevent path traversal via `..`
        - Prevent escaping the root via symlinks unless explicitly allowed
        - Treat file URIs as relative paths even if they look absolute

        Returns the path and, when finding it needed no more than that, its
        stat (else None).
        """

        def reject():
            error_logger.exception(
                f"File not found: path={file_or_directory}, "
                f"relative_url={__file_uri__}"
            )
            raise not_found

        root_raw = Path(unquote(file_or_directory))
        root_path = root_raw.resolve()
        file_path_raw = root_raw

        if __file_uri__:
            # URLs may start with `/`, Path() interprets as absolute
            rel_uri = unquote(__file_uri__).lstrip("/")
            file_path_raw = Path(root_raw, rel_uri)

            if ".." in file_path_raw.parts:
                reject()

        # Most files are below the root by their names alone. Anything else (a
        # symbolic link, no such file) is resolved as a whole and checked.
        names = file_path_raw.parts[len(root_raw.parts):]
        stats = _stat_unless_linked(root_path, names)
        if stats is not None:
            return Path(root_path, *names), stats

        file_path = file_path_raw.resolve()

        if not file_path.is_relative_to(root_path) and not may_leave_root(
            file_path_raw,
            file_path,
            follow_external_symlink_files,
            follow_external_symlink_dirs,
        ):
            reject()

        return file_path, None


def _stat_unless_linked(root: Path, names: Sequence[str]) -> os.stat_result | None:
    """The stat of `names` below `root`, a resolved path, if that is where they
    lead: None if one of them is a symbolic link or cannot be examined."""
    if os.name != "posix":  # links of other kinds, names that stand for others
        return None
    location = str(root)
    try:
        stats = None if names else os.lstat(location)
        for name in names:
            location = f"{location}/{name}"
            stats = os.lstat(location)
            if S_ISLNK(stats.st_mode):
                return None
    except (OSError, ValueError):
        return None
    # A root that is a link still: one that leads to itself.
    return None if S_ISLNK(stats.st_mode) else stats


# Clear __annotate__ on methods that may be pickled via functools.partial
# to avoid PicklingError in Python 3.14+ (PEP 649)
clear_function_annotate(
    StaticHandleMixin._static_request_handler,
    StaticHandleMixin._get_file_path,
    StaticHandleMixin._register_static,
)
