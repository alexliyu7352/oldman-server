import time

from datetime import datetime, timedelta, timezone
from logging import INFO

import pytest

from oldman_server.compat import Header
from oldman_server.response import file, file_stream
from oldman_server.response.convenience import guess_content_type, validate_file


@pytest.mark.parametrize(
    "ifmod,lastmod,expected",
    (
        ("Sat, 01 Apr 2023 00:00:00 GMT", 1672524000, None),
        (
            "Sat, 01 Apr 2023 00:00:00",
            1672524000,
            "converting if_modified_since",
        ),
        (
            "Sat, 01 Apr 2023 00:00:00 GMT",
            datetime(2023, 1, 1, 0, 0, 0),
            "converting last_modified",
        ),
        (
            "Sat, 01 Apr 2023 00:00:00",
            datetime(2023, 1, 1, 0, 0, 0),
            None,
        ),
        (
            "Sat, 01 Apr 2023 00:00:00 GMT",
            datetime(2023, 1, 1, 0, 0, 0).replace(tzinfo=timezone.utc),
            None,
        ),
        (
            "Sat, 01 Apr 2023 00:00:00",
            datetime(2023, 1, 1, 0, 0, 0).replace(tzinfo=timezone.utc),
            "converting if_modified_since",
        ),
    ),
)
@pytest.mark.asyncio
async def test_file_timestamp_validation(
    lastmod, ifmod, expected, caplog: pytest.LogCaptureFixture
):
    headers = Header([["If-Modified-Since", ifmod]])

    with caplog.at_level(INFO):
        response = await validate_file(headers, lastmod)
    assert response.status == 304
    records = caplog.records
    if not expected:
        assert len(records) == 0
    else:
        record = records[0]
        assert expected in record.message


@pytest.mark.parametrize(
    "file_path,expected",
    (
        ("test.html", "text/html; charset=utf-8"),
        ("test.txt", "text/plain; charset=utf-8"),
        ("test.css", "text/css; charset=utf-8"),
        # Python's own table says text/javascript; mimetypes also reads the
        # system's /etc/mime.types, which on Debian/Ubuntu says
        # application/javascript (no charset added: not a text/ type).
        ("test.js", {"text/javascript; charset=utf-8", "application/javascript"}),
        ("test.csv", "text/csv; charset=utf-8"),
        # Python's table says application/xml; the system's /etc/mime.types on
        # RHEL-family systems (the manylinux image) says text/xml.
        ("test.xml", {"application/xml", "text/xml; charset=utf-8"}),
        # Fallback for unknown types
        ("test.file", "application/octet-stream"),
    ),
)
def test_guess_content_type(file_path, expected):
    """Test that guess_content_type correctly adds charset for text types."""
    result = guess_content_type(file_path)
    assert result in expected if isinstance(expected, set) else result == expected


def test_guess_content_type_with_custom_fallback():
    """Test that guess_content_type uses custom fallback for unknown types."""
    result = guess_content_type("no_extension", fallback="custom/type")
    assert result == "custom/type"


def test_guess_content_type_with_pathlib():
    """Test that guess_content_type works with pathlib Path objects."""
    from pathlib import Path

    result = guess_content_type(Path("test.html"))
    assert result == "text/html; charset=utf-8"


def test_a_file_stream_response_in_response_middleware(app, tmp_path):
    # Before the stream starts, a file_stream() response has no body in
    # memory and its headers are those it will send.
    path = tmp_path / "data.bin"
    path.write_bytes(b"z" * 10)
    seen = {}

    @app.get("/")
    async def index(request):
        return await file_stream(path)

    @app.on_response
    async def inspect(request, response):
        seen["body"] = response.body
        seen["headers"] = dict(response.processed_headers)
        response.headers["x-seen"] = "1"

    _, response = app.test_client.get("/")
    assert response.status == 200
    assert response.body == b"z" * 10
    assert response.headers["x-seen"] == "1"
    assert seen["body"] is None
    assert seen["headers"][b"content-type"] == b"application/octet-stream"


@pytest.mark.parametrize("zone", ("Asia/Taipei", "America/Los_Angeles"))
@pytest.mark.parametrize("naive", ("header", "last modified", "both"))
@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs tzset()")
async def test_times_without_a_zone(zone, naive, monkeypatch, tmp_path):
    """The header's is in UTC, the application's is local time, as file()
    takes it, whose Last-Modified comes back in the header."""
    path = tmp_path / "file.txt"
    path.write_text("x")
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        sent = datetime(2023, 4, 1, 12, tzinfo=timezone.utc)
        since = sent.strftime("%a, %d %b %Y %H:%M:%S GMT")
        if naive != "last modified":
            since = since.removesuffix(" GMT")
        request_headers = Header([["If-Modified-Since", since]])
        for hours, status in ((-1, 304), (0, 304), (1, 200)):
            modified = sent + timedelta(hours=hours)
            if naive != "header":
                modified = datetime.fromtimestamp(modified.timestamp())
            response = await validate_file(request_headers, modified)
            assert (response.status if response else 200) == status, hours
            response = await file(path, last_modified=modified, request_headers=request_headers)
            assert response.status == status, hours
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("zone", (None, timezone.utc))
async def test_a_time_within_a_second(zone, tmp_path):
    """Last-Modified has whole seconds: the file it was sent with has not
    changed when its time comes back."""
    path = tmp_path / "file.txt"
    path.write_text("x")
    modified = datetime(2023, 4, 1, 12, 0, 0, 500_000, zone)
    sent = (await file(path, last_modified=modified)).headers["Last-Modified"]
    for since in (modified, modified.timestamp()):
        response = await validate_file(Header({"If-Modified-Since": sent}), since)
        assert response is not None and response.status == 304
    later = modified + timedelta(seconds=1)
    assert await validate_file(Header({"If-Modified-Since": sent}), later) is None


async def test_a_file_of_the_epoch(tmp_path):
    path = tmp_path / "old.txt"
    path.write_text("old")
    epoch = "Thu, 01 Jan 1970 00:00:00 GMT"

    response = await file(path, last_modified=0)
    assert response.headers["Last-Modified"] == epoch
    response = await file(path, last_modified=0, request_headers=Header({"If-Modified-Since": epoch}))
    assert response.status == 304
    response = await file(path, last_modified=None, request_headers=Header({"If-Modified-Since": epoch}))
    assert response.status == 200
    assert "Last-Modified" not in response.headers


@pytest.mark.parametrize("name", ("a.txt", "a.html", "a.js", "a.csv", "a.png", "a.unknown", "a"))
async def test_file_stream_has_the_content_type_of_file(name, tmp_path):
    (tmp_path / name).write_bytes(b"x")

    streamed = await file_stream(tmp_path / name)
    assert streamed.content_type == (await file(tmp_path / name)).content_type
    assert (await file_stream(tmp_path / name, mime_type="text/x")).content_type == "text/x"
