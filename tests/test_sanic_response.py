"""The buffered send boundary freezes encoded headers before application completion."""
import pytest
import uvloop
from oldman_server.response import HTTPResponse

from oldman_server.native.host import _BufferedExchange


def test_send_keeps_encoded_bytes_and_freezes_response():
    async def scenario():
        exchange = _BufferedExchange(b"", 64)
        response = HTTPResponse(b"before", status=201,
            headers={"X-Value": "café\udcff", "Content-Length": "6"}, content_type="text/plain")
        exchange.respond(response)
        await response.send()
        response.status, response.body = 202, b"after"
        response.headers["X-Value"] = "changed"
        status, body, headers = exchange.finish()
        assert (status, body) == (201, b"before")
        assert dict(headers) == {b"X-Value": b"caf\xc3\xa9\xff", b"content-type": b"text/plain"}
        assert all(type(name) is type(value) is bytes for name, value in headers)
        # The framework's second finalization: the exchange no longer sends (Http.send
        # is None), so BaseHTTPResponse.send ignores it.
        assert exchange.send is None
        await response.send(end_stream=True)
        assert exchange.finish() == (status, body, headers)
    uvloop.run(scenario())


def test_send_preserves_header_getter_decode_hooks_and_mutable_values():
    calls = []
    value = bytearray(b"before\xff")
    class Encoded(bytes):
        def decode(self, encoding):
            calls.append(encoding)
            return "overridden"
    class Custom(HTTPResponse):
        @property
        def processed_headers(self):
            calls.append("getter")
            yield b"X-Mutable", value
            yield b"X-Custom", Encoded(b"original")
    async def scenario():
        exchange = _BufferedExchange(b"", 64)
        exchange.respond(Custom(b"ok"))
        await exchange.send(b"", end_stream=True)
        value[:] = b"after"
        assert exchange.finish() == (200, b"ok", (
            (b"X-Mutable", b"before\xff"), (b"X-Custom", b"overridden")))
        assert calls == ["getter", "latin-1"]
    uvloop.run(scenario())


def test_send_keeps_repeated_header_names_in_order():
    # The framework host writes each field line, e.g. several Set-Cookie headers.
    class Custom(HTTPResponse):
        @property
        def processed_headers(self):
            yield b"Set-Cookie", b"a=1"
            yield b"set-cookie", b"b=2"
    async def scenario():
        exchange = _BufferedExchange(b"", 64)
        exchange.respond(Custom(b"ok"))
        await exchange.send(b"", end_stream=True)
        assert exchange.finish() == (200, b"ok", ((b"Set-Cookie", b"a=1"), (b"set-cookie", b"b=2")))
    uvloop.run(scenario())


@pytest.mark.parametrize("headers,exception,seen_count", [
    ([(b"X-\xff", b"ok")], UnicodeDecodeError, 1),
    ([(b"X", b"v" * 8188)], ValueError, 1),
    ([(f"X-{i}".encode(), b"v") for i in range(130)], ValueError, 129),
])
def test_send_rejects_at_original_boundary_and_leaves_the_exchange(headers, exception, seen_count):
    # Nothing is handed over: the exchange is still the handler's, so the
    # error handler can answer instead; the same response is refused again,
    # and with no other response the exchange ends incomplete.
    from oldman_server.http import Stage
    seen = []
    class Custom(HTTPResponse):
        @property
        def processed_headers(self):
            for item in headers:
                seen.append(item)
                yield item
    async def scenario():
        exchange = _BufferedExchange(b"", 64)
        exchange.respond(Custom(b"ok"))
        with pytest.raises(exception):
            await exchange.send(b"", end_stream=True)
        assert len(seen) == seen_count
        assert exchange.stage is Stage.HANDLER and exchange.failure is None
        with pytest.raises(exception):
            await exchange.send(b"", end_stream=True)
        with pytest.raises(ValueError, match="incomplete response"):
            exchange.finish()
    uvloop.run(scenario())


def test_invalid_custom_decoder_result_is_left_to_native_validation():
    class Text(str):
        pass
    for invalid in (123, Text("value"), b"already bytes", "\u2603"):
        class Encoded(bytes):
            def decode(self, encoding):
                return invalid
        class Custom(HTTPResponse):
            @property
            def processed_headers(self):
                yield b"X", Encoded(b"value")
        async def scenario():
            exchange = _BufferedExchange(b"", 64)
            exchange.respond(Custom(b"ok"))
            await exchange.send(b"", end_stream=True)
            # The old str boundary rejected these after the application chain;
            # the native boundary does now. Do not invent an earlier exception.
            exchange.finish()
        uvloop.run(scenario())


@pytest.mark.parametrize("cumulative", [False, True])
def test_expanding_decoder_is_bounded_before_copy_without_ending_the_chain(cumulative):
    import tracemalloc
    events = []
    expanded = "a" * (4090 if cumulative else 2 * 1024 * 1024)
    class Encoded(bytes):
        def decode(self, encoding):
            events.append("decode")
            return expanded
    class Custom(HTTPResponse):
        @property
        def processed_headers(self):
            if cumulative:
                yield b"X-Base", b"b" * 4090
            yield b"X-Expand", Encoded(b"x")
            events.append("tail")
            yield b"X-Tail", Encoded(b"y")
    async def scenario():
        exchange = _BufferedExchange(b"", 64)
        exchange.respond(Custom(b"ok"))
        tracemalloc.start()
        try:
            await exchange.send(b"", end_stream=True)
            events.append("after_send")
            result = exchange.finish()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        # Preexisting decoder strings are application-owned; adapting a short
        # value must not copy megabytes, or queue more than the header budget.
        assert peak < 128 * 1024
        assert sum(len(n) + len(v) + 4 for n, v in result[2]
                   if type(n) is type(v) is bytes) <= 8192
        assert events == ["decode", "tail", "decode", "after_send"]
    uvloop.run(scenario())


def test_subclass_listing_headers_in_its_slots_keeps_lazy_headers():
    # Written for Sanic, where headers is a slot (sanic-ext's LazyResponse).
    class Slotted(HTTPResponse):
        __slots__ = ("body", "status", "content_type", "headers", "_cookies", "context")

        def __init__(self, context, headers=None):
            super().__init__(b"x", headers=headers, content_type="text/plain")
            self.context = context

    plain, given = Slotted({}), Slotted({}, headers={"x-a": "1"})
    assert dict(plain.headers) == {} and given.headers["x-a"] == "1"
    plain.headers["x-b"] = "2"
    assert (b"x-b", b"2") in list(plain.processed_headers)
    plain.add_cookie("c", "v")
    assert "c=v" in str(plain.headers["set-cookie"])


def test_the_helpers_make_natively_what_the_classes_make(monkeypatch):
    import oldman_server.native.host  # noqa: F401  (sets the native constructors)
    from oldman_server.response import BaseHTTPResponse, JSONResponse, convenience, html, json, raw, text

    def state(response):
        names = [name for kind in type(response).__mro__ for name in getattr(kind, "__slots__", ())]
        return type(response), {name: getattr(response, name) for name in names}

    class Text(str):
        pass

    plain = "text/plain; charset=utf-8"
    value = {"a": [1, None], 2: "é"}
    for made, same in (
        (json(value), JSONResponse(value)), (json(value, 201, {}, "a/b"), JSONResponse(value, 201, None, "a/b")),
        (json(value, headers={"a": "b"}), JSONResponse(value, headers={"a": "b"})),
        (json(value, dumps=repr), JSONResponse(value, dumps=repr)), (json([1], option=2), JSONResponse([1], option=2)),
        (text("é"), HTTPResponse("é", content_type=plain)), (text(Text("t")), HTTPResponse("t", content_type=plain)),
        (text("t", 201, {"a": "b"}), HTTPResponse("t", 201, {"a": "b"}, plain)),
        (raw(b"r"), HTTPResponse(b"r", content_type="application/octet-stream")),
        (raw("r"), HTTPResponse(b"r", content_type="application/octet-stream")),
        (raw(None), HTTPResponse(None, content_type="application/octet-stream")),
        (html("<p>"), HTTPResponse("<p>", content_type="text/html; charset=utf-8")),
    ):
        assert state(made) == state(same)
    response = json([1])
    response.append(2)
    assert (response.body, response.raw_body) == (b"[1,2]", [1, 2])
    response.body = b"own"
    with pytest.raises(Exception, match="manually set"):
        response.raw_body
    with pytest.raises(TypeError, match="Bad body type"):
        text(b"bytes")
    with pytest.raises(TypeError):
        json(object())
    with pytest.raises(UnicodeEncodeError):
        text("\udcff")
    # An application's own encoder.
    monkeypatch.setattr(BaseHTTPResponse, "_dumps", staticmethod(lambda value: "own"))
    assert json(value).body == b"own" and convenience.native_json is not None


def test_headers_whose_names_or_values_are_not_str():
    """A name is refused where the response is made, a value is sent as str()."""
    from oldman_server.response import html, json, text
    for make in (text, html, lambda body, headers: json(body, headers=headers),
                 lambda body, headers: HTTPResponse(body, headers=headers)):
        with pytest.raises(TypeError):
            make("x", headers={5: "x"})
        response = make("x", headers={"X-Count": 3, "X-On": True})
        assert type(response._headers) is tuple
        assert dict(response.processed_headers).items() >= {(b"X-Count", b"3"), (b"X-On", b"True")}
        assert (response.headers["x-count"], response.headers["x-on"]) == (3, True)
