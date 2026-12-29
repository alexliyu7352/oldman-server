from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote

from oldman_server.exceptions import NotFound
from oldman_server.request import Request
from oldman_server.response import file


def may_leave_root(path: Path, target: Path, follow_files: bool, follow_dirs: bool) -> bool:
    """Whether `path`, which leads to `target` outside the static root, may be
    served: by follow_external_symlink_files when it is a link to a file
    itself, by follow_external_symlink_dirs when it lies in a linked
    directory."""
    return follow_files if path.is_symlink() and not target.is_dir() else follow_dirs


class DirectoryHandler:
    """Serve a directory's index file.

    Args:
        uri (str): The URI to serve the files at.
        directory (Path): The directory to serve files from.
        index (str | Sequence[str] | None): The index file(s) to
            serve if the directory is requested. Defaults to None.
        follow_external_symlink_files (bool): Whether an index file may be a
            symlink to a file outside the directory. Defaults to False; an
            index file that may not be served counts as missing.
        follow_external_symlink_dirs (bool): Whether an index file may lie
            outside the directory otherwise: in a directory that is a symlink,
            or where a name with `..` leads. Defaults to False.
        use_modified_since (bool): Whether a client that has the index file,
            by its time, is answered 304. Defaults to True.
    """

    def __init__(
        self,
        uri: str,
        directory: Path,
        index: str | Sequence[str] | None = None,
        follow_external_symlink_files: bool = False,
        follow_external_symlink_dirs: bool = False,
        use_modified_since: bool = True,
    ) -> None:
        if isinstance(index, str):
            index = [index]
        elif index is None:
            index = []
        self.base = uri.strip("/")
        self.directory = directory
        self.index = tuple(index)
        self.follow_external_symlink_files = follow_external_symlink_files
        self.follow_external_symlink_dirs = follow_external_symlink_dirs
        self.use_modified_since = use_modified_since

    async def handle(self, request: Request, path: str):
        """Handle the request.

        Args:
            request (Request): The incoming request object.
            path (str): The path to the file to serve.

        Raises:
            NotFound: If the directory has none of the index files, or no
                index is set.

        Returns:
            Response: The response object.
        """  # noqa: E501
        route = request.route
        if path == request.path and route is not None and route.extra.static:
            # As the route found it: before it the path has the prefix of a
            # blueprint too, which `uri` does not tell.
            current = unquote(request.match_info.get("__file_uri__", "")).strip("/")
        else:
            current = unquote(path).strip("/")[len(self.base) :].strip("/")  # noqa: E203
        for file_name in self.index:
            index_file = self.directory / current / file_name
            if index_file.is_file() and self._may_serve(index_file):
                return await file(
                    index_file,
                    request_headers=request.headers,
                    validate_when_requested=self.use_modified_since,
                )

        # A directory is not a resource the static route serves.
        raise NotFound("File not found")

    def _may_serve(self, index_file: Path) -> bool:
        """The rule of the static route for a file asked for by its own URL."""
        target = index_file.resolve()
        return target.is_relative_to(self.directory.resolve()) or may_leave_root(
            index_file,
            target,
            self.follow_external_symlink_files,
            self.follow_external_symlink_dirs,
        )
