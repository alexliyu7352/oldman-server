import asyncio
import os
import tempfile

from pathlib import Path

import pytest

from oldman_server import Blueprint, OldmanServer
from oldman_server.handlers.directory import DirectoryHandler
from oldman_server.mixins import static
from oldman_server.mixins.static import StaticHandleMixin
from oldman_server.response import text


pytestmark = pytest.mark.xdist_group(name="static_files")


def get_file_path(static_file_directory, file_name):
    return os.path.join(static_file_directory, file_name)


def get_file_content(static_file_directory, file_name):
    """The content of the static file to check"""
    with open(get_file_path(static_file_directory, file_name), "rb") as file:
        return file.read()


def test_static_index_single(app: OldmanServer, static_file_directory: str):
    app.static("/static", static_file_directory, index="test.html")

    _, response = app.test_client.get("/static/")
    assert response.status == 200
    assert response.body == get_file_content(
        static_file_directory, "test.html"
    )
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"


def test_static_index_single_not_found(app: OldmanServer, static_file_directory: str):
    app.static("/static", static_file_directory, index="index.html")

    _, response = app.test_client.get("/static/")
    assert response.status == 404


def test_static_index_multiple(app: OldmanServer, static_file_directory: str):
    app.static(
        "/static",
        static_file_directory,
        index=["index.html", "test.html"],
    )

    _, response = app.test_client.get("/static/")
    assert response.status == 200
    assert response.body == get_file_content(
        static_file_directory, "test.html"
    )
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"


def test_static_index_in_a_nested_directory(app: OldmanServer, static_file_directory: str):
    app.static("/static", static_file_directory, index="foo.txt")

    _, response = app.test_client.get("/static/nested/")
    assert response.status == 404

    _, response = app.test_client.get("/static/nested/dir/")
    assert response.status == 200
    assert response.body == get_file_content(
        f"{static_file_directory}/nested/dir", "foo.txt"
    )
    assert response.content_type == "text/plain; charset=utf-8"


@pytest.mark.parametrize("own_handler", (False, True))
@pytest.mark.parametrize("use_modified_since", (True, False))
def test_an_index_file_the_client_has(app: OldmanServer, tmp_path, use_modified_since, own_handler):
    # As the same file asked for by its own URL, by its own time: that of the
    # directory does not change with it.
    index = tmp_path / "index.html"
    index.write_text("first")
    how = (
        {
            "directory_handler": DirectoryHandler(
                "/static", tmp_path, "index.html", use_modified_since=use_modified_since
            )
        }
        if own_handler
        else {"index": "index.html"}
    )
    app.static("/static", tmp_path, use_modified_since=use_modified_since, **how)

    for url in ("/static/", "/static/index.html"):
        _, response = app.test_client.get(url)
        headers = {"If-Modified-Since": response.headers["Last-Modified"]}
        _, response = app.test_client.get(url, headers=headers)
        assert (response.status, response.text) == ((304, "") if use_modified_since else (200, "first")), url

        _, response = app.test_client.head(url, headers=headers)
        assert response.status == (304 if use_modified_since else 200), url

        changed = index.stat().st_mtime + 2
        os.utime(index, (changed, changed))
        _, response = app.test_client.get(url, headers=headers)
        assert (response.status, response.text) == (200, "first"), url


def test_a_directory_handler_that_takes_no_attributes(app: OldmanServer, static_file_directory: str):
    class Own:
        __slots__ = ()

        async def handle(self, request, path):
            return text(path)

    app.static("/static", static_file_directory, directory_handler=Own())
    _, response = app.test_client.get("/static/")
    assert (response.status, response.text) == (200, "/static/")


def test_static_directory_handler(app: OldmanServer, static_file_directory: str):
    dh = DirectoryHandler("/static", Path(static_file_directory), index="foo.txt")
    app.static("/static", static_file_directory, directory_handler=dh)

    _, response = app.test_client.get("/static/nested/")
    assert response.status == 404

    _, response = app.test_client.get("/static/nested/dir/")
    assert response.status == 200
    assert response.body == get_file_content(
        f"{static_file_directory}/nested/dir", "foo.txt"
    )
    assert response.content_type == "text/plain; charset=utf-8"


def test_static_directory_handler_fails(app: OldmanServer):
    dh = DirectoryHandler("/static", Path(""), index="foo.txt")
    message = (
        "When explicitly setting directory_handler, you cannot set index. "
        "Instead, pass it to your DirectoryHandler instance."
    )
    with pytest.raises(ValueError, match=message):
        app.static("/static", "", directory_handler=dh, index="index.html")


@pytest.fixture
def symlink_test_directory(tmp_path):
    static_root = tmp_path / "static"
    static_root.mkdir()

    (static_root / "normal_file.txt").write_text("normal content")

    subdir = static_root / "subdir"
    subdir.mkdir()
    (subdir / "sub_file.txt").write_text("sub content")

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("secret content")

    symlink_to_outside_file = static_root / "link_to_secret"
    symlink_to_outside_file.symlink_to(secret_file)

    symlink_to_outside_dir = static_root / "link_to_outside_dir"
    symlink_to_outside_dir.symlink_to(outside_dir)

    symlink_to_inside = static_root / "link_to_subdir"
    symlink_to_inside.symlink_to(subdir)

    broken_symlink = static_root / "broken_link"
    broken_symlink.symlink_to(tmp_path / "nonexistent")

    return static_root


def test_symlink_to_outside_file_returns_404(
    app: OldmanServer, symlink_test_directory: Path
):
    app.static("/static", symlink_test_directory)

    _, response = app.test_client.get("/static/link_to_secret")
    assert response.status == 404


def test_symlink_to_outside_dir_returns_404(
    app: OldmanServer, symlink_test_directory: Path
):
    app.static("/static", symlink_test_directory)

    _, response = app.test_client.get("/static/link_to_outside_dir/secret.txt")
    assert response.status == 404


@pytest.mark.parametrize(
    "follow_files,follow_dirs,path,expected_status",
    [
        # Normal file - always accessible
        (False, False, "/static/normal_file.txt", 200),
        (True, False, "/static/normal_file.txt", 200),
        (False, True, "/static/normal_file.txt", 200),
        (True, True, "/static/normal_file.txt", 200),
        # Symlink to file inside root - always accessible
        (False, False, "/static/link_to_subdir/sub_file.txt", 200),
        (True, False, "/static/link_to_subdir/sub_file.txt", 200),
        (False, True, "/static/link_to_subdir/sub_file.txt", 200),
        (True, True, "/static/link_to_subdir/sub_file.txt", 200),
        # Symlink to file outside root - only with follow_files=True
        (False, False, "/static/link_to_secret", 404),
        (True, False, "/static/link_to_secret", 200),
        (False, True, "/static/link_to_secret", 404),
        (True, True, "/static/link_to_secret", 200),
        # File in symlinked dir outside root - only with follow_dirs=True
        (False, False, "/static/link_to_outside_dir/secret.txt", 404),
        (True, False, "/static/link_to_outside_dir/secret.txt", 404),
        (False, True, "/static/link_to_outside_dir/secret.txt", 200),
        (True, True, "/static/link_to_outside_dir/secret.txt", 200),
        # Broken symlink - always 404
        (False, False, "/static/broken_link", 404),
        (True, False, "/static/broken_link", 404),
        (False, True, "/static/broken_link", 404),
        (True, True, "/static/broken_link", 404),
    ],
)
def test_symlink_serving_permutations(
    app: OldmanServer,
    symlink_test_directory: Path,
    follow_files: bool,
    follow_dirs: bool,
    path: str,
    expected_status: int,
):
    app.static(
        "/static",
        symlink_test_directory,
        follow_external_symlink_files=follow_files,
        follow_external_symlink_dirs=follow_dirs,
    )

    _, response = app.test_client.get(path)
    assert response.status == expected_status


@pytest.mark.parametrize(
    "dir_name",
    [
        "你好",  # Chinese
        "こんにちは",  # Japanese
        "안녕하세요",  # Korean
        "hello 世界",  # Mixed ASCII and CJK
    ],
)
def test_static_index_with_cjk_directory_name(app: OldmanServer, dir_name: str):
    """Test static file serving with CJK characters in directory names."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create directory with CJK name containing an index file
        cjk_dir = Path(tmpdir) / dir_name
        cjk_dir.mkdir()
        index_file = cjk_dir / "index.html"
        index_content = b"<html>Hello from CJK directory</html>"
        index_file.write_bytes(index_content)

        app.static("/static", tmpdir, index="index.html")

        # Access the CJK directory - should serve index.html
        _, response = app.test_client.get(f"/static/{dir_name}/")
        assert response.status == 200
        assert response.body == index_content


def test_a_path_leads_where_resolving_all_of_it_leads(tmp_path, monkeypatch):
    """A file below the root by its names alone is found without resolving the
    whole path: with the same answer, for every kind of path."""
    outside, root = tmp_path / "outside", tmp_path / "root"
    (root / "dir" / "deep").mkdir(parents=True)
    outside.mkdir()
    for file in (outside / "secret", root / "file", root / "dir" / "file", root / "dir" / "deep" / "a b"):
        file.write_text(str(file))
    (root / "to_file").symlink_to(root / "dir" / "file")
    (root / "to_dir").symlink_to("dir")
    (root / "to_secret").symlink_to(outside / "secret")
    (root / "to_outside").symlink_to(outside)
    (root / "nowhere").symlink_to("missing")
    (root / "loop").symlink_to("loop")
    (tmp_path / "to_root").symlink_to("root")
    monkeypatch.chdir(tmp_path)
    uris = [
        None, "", "/", ".", "file", "/file", "file/", "//file", "./file", "dir//file", "dir/./file", "dir",
        "dir/", "dir/file", "dir/deep/a b", "dir/deep/a%20b", "dir/deep", "file/below", "missing", "missing/x",
        "to_file", "to_dir", "to_dir/file", "to_dir/deep/a b", "to_secret", "to_outside", "to_outside/secret",
        "to_outside/missing", "nowhere", "nowhere/x", "loop", "loop/x", "..", "../outside/secret", "dir/../file",
        "%2e%2e/outside/secret", "dir/%2e%2e/file", "file%00", "\0", "x" * 300, str(outside / "secret"),
    ]
    roots = [root, "root", "./root", "to_root", tmp_path / "to_root", "to_root/dir", root / "file",
             root / "to_file", root / "loop", "to_root/../root", ".", "missing"]
    without_links = static._stat_unless_linked
    found = 0

    def look(directory, uri, follow_files, follow_dirs):
        not_found = LookupError()
        try:
            return asyncio.run(StaticHandleMixin()._get_file_path(
                str(directory), uri, not_found, follow_files, follow_dirs))
        except Exception as error:
            return (LookupError if error is not_found else repr(error)), None

    for directory in roots:
        for uri in uris:
            for follow in ((False, False), (True, False), (False, True), (True, True)):
                monkeypatch.setattr(static, "_stat_unless_linked", lambda root, names: None)
                expected, _ = look(directory, uri, *follow)
                monkeypatch.setattr(static, "_stat_unless_linked", without_links)
                got, stats = look(directory, uri, *follow)
                assert got == expected, (directory, uri, follow)
                if stats is not None:
                    found += 1
                    assert os.path.samestat(stats, os.stat(got)), (directory, uri)
    assert found or os.name != "posix"


@pytest.fixture
def linked_indexes(tmp_path):
    """Directories whose index file is a link, or that are links."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    for directory in (root / "to_file", root / "to_inside", root / "both", root / "real", outside):
        directory.mkdir(parents=True)
    (outside / "index.html").write_text("outside")
    (root / "real" / "index.html").write_text("real")
    (root / "to_file" / "index.html").symlink_to(outside / "index.html")
    (root / "to_inside" / "index.html").symlink_to(root / "real" / "index.html")
    (root / "both" / "index.html").symlink_to(outside / "index.html")
    (root / "both" / "other.html").write_text("other")
    (root / "to_dir").symlink_to(outside)
    return root


@pytest.mark.parametrize("follow_dirs", (False, True))
@pytest.mark.parametrize("follow_files", (False, True))
@pytest.mark.parametrize("own_handler", (False, True))
def test_an_index_file_is_a_link_as_any_file(app, linked_indexes, own_handler, follow_files, follow_dirs):
    follow = {"follow_external_symlink_files": follow_files, "follow_external_symlink_dirs": follow_dirs}
    index = ["index.html", "other.html"]
    if own_handler:
        handler = DirectoryHandler("/static", linked_indexes, index=index, **follow)
        app.static("/static", linked_indexes, directory_handler=handler, **follow)
    else:
        app.static("/static", linked_indexes, index=index, **follow)

    def get(path):
        _, response = app.test_client.get(f"/static/{path}")
        return response.text if response.status == 200 else response.status

    for name in ("real", "to_inside", "to_file", "to_dir"):
        assert get(f"{name}/") == get(f"{name}/index.html"), name
    assert get("real/") == get("to_inside/") == "real"
    assert get("to_file/") == ("outside" if follow_files else 404)
    assert get("to_dir/") == ("outside" if follow_dirs else 404)
    # One that may not be served is as one that is not there.
    assert get("both/") == ("outside" if follow_files else "other")


def test_the_index_of_a_blueprint_with_a_prefix(app, linked_indexes):
    single, grouped = Blueprint("single", url_prefix="/pre/fix"), Blueprint("grouped", url_prefix="/in")
    for blueprint in (single, grouped):
        blueprint.static("/static", linked_indexes, index="index.html", name="files")
    app.blueprint(single)
    app.blueprint(Blueprint.group(grouped, url_prefix="/group"))

    for prefix in ("/pre/fix", "/group/in"):
        _, response = app.test_client.get(f"{prefix}/static/real/")
        assert (response.status, response.text) == (200, "real"), prefix
        _, response = app.test_client.get(f"{prefix}/static/")
        assert response.status == 404, prefix
    (linked_indexes / "index.html").write_text("root")
    for prefix in ("/pre/fix", "/group/in"):
        _, response = app.test_client.get(f"{prefix}/static/")
        assert (response.status, response.text) == (200, "root"), prefix


@pytest.mark.parametrize("name", ("tenant", "content_type", "file_or_directory", "request"))
def test_a_prefix_with_a_parameter(app, tmp_path, name):
    # The files are the same for every value, whatever the parameter's name.
    (tmp_path / "index.html").write_text("index")
    (tmp_path / "a.txt").write_text("text")
    bp = Blueprint("pages", url_prefix=f"/<{name}>")
    bp.static("/files", tmp_path, index="index.html")
    bp.static("/one", tmp_path / "a.txt", name="one")
    app.blueprint(bp)

    for url, status, body in (
        ("/x/files/a.txt", 200, "text"),
        ("/y/files/", 200, "index"),
        ("/x/one", 200, "text"),
        ("/x/files/b.txt", 404, None),
    ):
        _, response = app.test_client.get(url)
        assert response.status == status, url
        if body:
            assert response.text == body
            assert response.content_type.startswith("text/")
    assert app.url_for("pages.static", filename="a.txt", **{name: "x"}) == "/x/files/a.txt"


def test_a_directory_handler_called_with_a_path_of_ones_own(app, linked_indexes):
    # From a route of the application, and from a subclass that changes the
    # path: below `uri`, as the path says.
    handler = DirectoryHandler("/mine", linked_indexes, index="index.html")

    @app.get("/mine/<rest:path>", unquote=True)
    async def mine(request, rest):
        return await handler.handle(request, request.path)

    class Moved(DirectoryHandler):
        async def handle(self, request, path):
            return await super().handle(request, path.replace("old", "real"))

    app.static("/moved", linked_indexes, directory_handler=Moved("/moved", linked_indexes, index="index.html"))
    (linked_indexes / "old").mkdir()

    for path in ("/mine/real/", "/moved/old/", "/moved/real/", "/moved//real/", "/moved/re%61l/"):
        _, response = app.test_client.get(path)
        assert (response.status, response.text) == (200, "real"), path
