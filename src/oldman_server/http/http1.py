from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from oldman_server.request import Request
    from oldman_server.response import BaseHTTPResponse

import re

from asyncio import CancelledError, sleep
from functools import partial
from time import perf_counter

from oldman_server.compat import Header
from oldman_server.exceptions import (
    BadRequest,
    ExpectationFailed,
    OldmanServerException,
    PayloadTooLarge,
    RequestCancelled,
    ServerError,
    ServiceUnavailable,
)
from oldman_server.headers import format_http1_response
from oldman_server.helpers import has_message_body
from oldman_server.http.constants import Stage
from oldman_server.http.stream import Stream
from oldman_server.log import access_logger, error_logger, logger
from oldman_server.touchup import TouchUpMeta


HTTP_CONTINUE = b"HTTP/1.1 100 Continue\r\n\r\n"


ABORT_NOT_STARTED = (
    "The response has not started: nothing was sent to abort. Raise an "
    "exception or return an error response instead."
)


_HEX_DIGITS = b"0123456789abcdefABCDEF"
# Control characters other than HTAB (RFC 9110 5.5), not allowed in a chunk
# size line's extensions.
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")


class Http(Stream, metaclass=TouchUpMeta):
    """ "Internal helper for managing the HTTP/1.1 request/response cycle.

    Raises:
        BadRequest: If the request body is malformed.
        Exception: If the request is malformed.
        ExpectationFailed: If the request is malformed.
        PayloadTooLarge: If the request body exceeds the size limit.
        RuntimeError: If the response status is invalid.
        ServerError: If the handler does not produce a response.
        ServerError: If the response is bigger than the content-length.
    """

    HEADER_CEILING = 16_384
    HEADER_MAX_SIZE = 0
    __touchup__ = (
        "http1_request_header",
        "http1_response_header",
        "read",
    )
    __slots__ = [
        "_send",
        "_receive_more",
        "dispatch",
        "recv_buffer",
        "protocol",
        "expecting_continue",
        "fixed",
        "stage",
        "keep_alive",
        "head_only",
        "request",
        "exception",
        "url",
        "request_body",
        "request_bytes",
        "request_bytes_left",
        "response",
        "response_func",
        "response_size",
        "response_bytes_left",
        "upgrade_websocket",
        "perft0",
    ]

    def __init__(self, protocol):
        self._send = protocol.send
        self._receive_more = protocol.receive_more
        self.recv_buffer = protocol.recv_buffer
        self.protocol = protocol
        self.keep_alive = True
        self.stage: Stage = Stage.IDLE
        self.dispatch = self.protocol.app.dispatch

    def init_for_request(self):
        """Init/reset all per-request variables."""
        self.exception = None
        self.expecting_continue: bool = False
        self.head_only = None
        self.request_body = None
        self.request_bytes = None
        self.request_bytes_left = None
        self.request_max_size = self.protocol.request_max_size
        self.request: Request = None
        self.response: BaseHTTPResponse = None
        self.upgrade_websocket = False
        self.url = None
        self.perft0 = None
        # app.add_fixed_response's (status, body, headers) for this request.
        self.fixed = None

    def __bool__(self):
        """Test if request handling is in progress"""
        return self.stage in (Stage.HANDLER, Stage.RESPONSE)

    async def http1(self):
        """HTTP 1.1 connection handler"""
        # Handle requests while the connection stays reusable
        while self.keep_alive and self.stage is Stage.IDLE:
            self.init_for_request()
            # Wait for incoming bytes (in IDLE stage)
            if not self.recv_buffer:
                await self._receive_more()
            self.stage = Stage.REQUEST
            try:
                # Receive and handle a request
                self.response_func = self.http1_response_header

                await self.http1_request_header()

                self.stage = Stage.HANDLER
                self.perft0 = perf_counter()
                if self.fixed is not None:
                    await self.fixed_response()
                else:
                    await self.protocol.request_handler(self.request)

                # Handler finished, response should've been sent
                if self.stage is Stage.HANDLER and not self.upgrade_websocket:
                    raise ServerError("Handler produced no response")

                # (After a WebSocket there is no response to end.)
                if self.stage is Stage.RESPONSE and self.response is not None:
                    await self.response.send(end_stream=True)
                    # (The handler may have stopped waiting for its last send.)
                    await self._taken()
                    self.stage = Stage.IDLE
            except CancelledError as exc:
                # Write an appropriate response before exiting
                if not self.protocol.transport:
                    logger.info(
                        f"Request: {self.request.method} {self.request.url} "
                        "stopped. Transport is closed."
                    )
                    return
                e = (
                    RequestCancelled()
                    if self.protocol.conn_info.lost
                    else (self.exception or exc)
                )
                self.exception = None
                self.keep_alive = False
                if e is exc and self.stage is Stage.RESPONSE and self.response is None:
                    # Of websocket.handler.before: reported as any other error
                    # there, then the connection closes.
                    await self.protocol.app.handle_exception(self.request, e)
                else:
                    await self.error_response(e)
            except Exception as e:
                # Write an error response
                await self.error_response(e)

            # Try to consume any remaining request body (of a client that is
            # there: from one that left, no more comes)
            if self.request_body and not self.protocol.conn_info.lost:
                if self.response and 200 <= self.response.status < 300:
                    error_logger.error(f"{self.request} body not consumed.")
                # Limit the size because the handler may have set it infinite
                self.request_max_size = min(
                    self.request_max_size, self.protocol.request_max_size
                )
                try:
                    async for _ in self:
                        pass
                except (BadRequest, PayloadTooLarge):
                    # The remaining body was malformed (e.g. a chunked
                    # trailer, which must never be reparsed as a smuggled
                    # request) or too large. Drop the connection. This little
                    # delay allows clients to push a small request into
                    # network buffers before we close the socket, so that
                    # they are then able to read the response.
                    await sleep(0.001)
                    self.keep_alive = False

            # Clean up to free memory and for the next request
            if self.request:
                self.request.stream = None
                if self.response:
                    self.response.stream = None

    async def http1_request_header(self):  # no cov
        """Receive and parse request header into self.request."""
        # Receive until full header is in buffer
        buf = self.recv_buffer
        pos = 0

        while True:
            pos = buf.find(b"\r\n\r\n", pos)
            if pos != -1:
                break

            pos = max(0, len(buf) - 3)
            if pos >= self.HEADER_MAX_SIZE:
                break

            await self._receive_more()

        if pos >= self.HEADER_MAX_SIZE:
            raise PayloadTooLarge("Request header exceeds the size limit")

        # Parse header content
        try:
            head = buf[:pos]
            raw_headers = head.decode(errors="surrogateescape")
            reqline, *split_headers = raw_headers.split("\r\n")
            method, self.url, protocol = reqline.split(" ")

            # A fixed response (app.add_fixed_response) dispatches no signal;
            # one for a request with a body is not used.
            fixed = self.protocol.app.fixed_responses
            if fixed and method in ("GET", "HEAD"):
                self.fixed = fixed.get(self.url.split("?", 1)[0])
            if self.fixed is None:
                await self.dispatch(
                    "http.lifecycle.read_head",
                    inline=True,
                    context={"head": bytes(head)},
                )

            if protocol not in ("HTTP/1.1", "HTTP/1.0"):
                raise Exception  # Raise a Bad Request on try-except

            self.head_only = method.upper() == "HEAD"
            request_body = False
            host = False
            # Connection is a list of options (RFC 9110 7.6.1), in one or
            # more fields: close ends the connection; HTTP/1.0 keeps it only
            # with keep-alive (RFC 9112 9.3), as the native host parses it.
            close = keep_alive = False
            headers = []

            for name, value in (h.split(":", 1) for h in split_headers):
                # Optional whitespace on both sides is not part of the value
                # (RFC 9110 5.5), as the native host parses it.
                name, value = h = name.lower(), value.strip()

                if name in ("content-length", "transfer-encoding"):
                    if request_body:
                        raise ValueError(
                            "Duplicate Content-Length or Transfer-Encoding"
                        )
                    # RFC 9112 6.1: an HTTP/1.0 message with Transfer-Encoding
                    # has faulty framing.
                    if name == "transfer-encoding" and protocol == "HTTP/1.0":
                        raise ValueError("Transfer-Encoding in HTTP/1.0")
                    request_body = True
                elif name == "host":
                    # RFC 9112 3.2: several Host fields are ambiguous.
                    if host:
                        raise ValueError("Duplicate Host")
                    host = True
                elif name == "connection":
                    for option in value.split(","):
                        option = option.strip().lower()
                        if option == "close":
                            close = True
                        elif option == "keep-alive":
                            keep_alive = True

                headers.append(h)
            self.keep_alive = not close and (
                protocol == "HTTP/1.1" or keep_alive
            )
        except Exception:
            raise BadRequest("Bad Request")

        if self.fixed is not None and request_body:
            self.fixed = None
            await self.dispatch(
                "http.lifecycle.read_head",
                inline=True,
                context={"head": bytes(head)},
            )

        if not self.protocol.app.config.KEEP_ALIVE:
            self.keep_alive = False

        headers_instance = Header(headers)
        self.upgrade_websocket = (
            headers_instance.getone("upgrade", "").lower() == "websocket"
        )

        try:
            url_bytes = self.url.encode("ASCII")
        except UnicodeEncodeError:
            raise BadRequest("URL may only contain US-ASCII characters.")

        # Prepare a Request object
        request = self.protocol.request_class(
            url_bytes=url_bytes,
            headers=headers_instance,
            head=bytes(head),
            version=protocol[5:],
            method=method,
            transport=self.protocol.transport,
            app=self.protocol.app,
        )
        # Before http.lifecycle.request: its handlers may read the client
        # address, which TRUSTED_PROXIES decides from the connection.
        request.conn_info = self.protocol.conn_info
        self.protocol.request_class._current.set(request)
        if self.fixed is None:
            await self.dispatch(
                "http.lifecycle.request",
                inline=True,
                context={"request": request},
            )

        # Prepare for request body
        self.request_bytes_left = self.request_bytes = 0
        if request_body:
            headers = request.headers
            expect = headers.getone("expect", None)

            if expect is not None:
                if expect.lower() == "100-continue":
                    self.expecting_continue = True
                else:
                    raise ExpectationFailed(f"Unknown Expect: {expect}")

            if headers.getone("transfer-encoding", None) == "chunked":
                self.request_body = "chunked"
                pos -= 2  # One CRLF stays in buffer
            else:
                self.request_body = True
                try:
                    self.request_bytes_left = self.request_bytes = (
                        self._safe_int(headers["content-length"])
                    )
                except Exception:
                    raise BadRequest("Bad content-length")

        # Remove header and its trailing CRLF
        del buf[: pos + 4]
        self.request, request.stream = request, self
        self.protocol.state["requests_count"] += 1

    async def http1_response_header(
        self, data: bytes, end_stream: bool
    ) -> None:  # no cov
        """Format response header and send it."""
        res = self.response

        # Compatibility with simple response body
        if not data and getattr(res, "body", None):
            data, end_stream = res.body, True  # type: ignore

        size = len(data)
        headers = res.headers
        status = res.status
        self.response_size = size

        if not isinstance(status, int) or status < 200:
            raise RuntimeError(f"Invalid response status {status!r}")

        if self.protocol.app._cors_table is not None:
            # As the native host appends them (oldman_server.cors): the fixed
            # response's or the route's policy, else the default.
            cors = self.protocol.app._cors_table
            request = self.request
            if self.fixed is not None:
                code = cors.fixed.get(self.url.split("?", 1)[0], 0)
            else:
                route = request.route if request is not None else None
                code = getattr(route.extra, "cors_code", 0) if route is not None else 0
            origin = request.headers.get("origin") if request is not None else None
            for name, value in cors.response_headers(code, origin):
                headers.add(name, value)

        if not has_message_body(status):
            # Header-only response status
            self.response_func = None
            if (
                data
                or not end_stream
                or "content-length" in headers
                or "transfer-encoding" in headers
            ):
                data, size, end_stream = b"", 0, True
                headers.pop("content-length", None)
                headers.pop("transfer-encoding", None)
                logger.warning(
                    f"Message body set in response on {self.request.path}. "
                    f"A {status} response may only have headers, no body."
                )
        elif self.head_only and "content-length" in headers:
            self.response_func = None
        elif end_stream:
            # Non-streaming response (all in one block)
            headers["content-length"] = size
            self.response_func = None
        elif "content-length" in headers:
            # Streaming response with size known in advance
            self.response_bytes_left = int(headers["content-length"]) - size
            self.response_func = self.http1_response_normal
        else:
            # Length not known, use chunked encoding
            headers["transfer-encoding"] = "chunked"
            data = b"%x\r\n%b\r\n" % (size, data) if size else b""
            self.response_func = self.http1_response_chunked

        if self.head_only:
            # Head request: don't send body
            data = b""
            self.response_func = self.head_response_ignored

        if self.protocol.signal.stopped and not self.recv_buffer:
            # The last response before the server stops, as the native host's:
            # the client sends its next request on another connection. (With
            # the rest of this one's body in the buffer it is not told so, and
            # has a second for that request: see close_if_idle().)
            self.keep_alive = False
        headers["connection"] = "keep-alive" if self.keep_alive else "close"

        ret = format_http1_response(status, res.processed_headers)
        if data:
            ret += data

        # Send a 100-continue if expected and not Expectation Failed
        if self.expecting_continue:
            self.expecting_continue = False
            if status != 417:
                ret = HTTP_CONTINUE + ret

        # Send response
        if self.protocol.access_log and self.fixed is None:
            self.log_response()

        await self._send(ret)
        await self._taken()
        self.stage = Stage.IDLE if end_stream else Stage.RESPONSE

    async def _taken(self) -> None:
        """Wait until the client has taken what was written, but for what the
        transport's buffer may keep: only then is a response finished. Within
        the write deadline (HttpProtocol.check_timeouts).

        A handler cancelled in the wait may still send: what is kept about the
        response is set before."""
        can_write = self.protocol._can_write
        if not can_write.is_set():
            self.stage = Stage.RESPONSE
            await can_write.wait()

    def head_response_ignored(self, data: bytes, end_stream: bool) -> None:
        """HEAD response: body data silently ignored."""
        if end_stream:
            self.response_func = None
            self.stage = Stage.IDLE

    async def http1_response_chunked(
        self, data: bytes, end_stream: bool
    ) -> None:
        """Format a part of response body in chunked encoding."""
        # Chunked encoding
        size = len(data)
        if end_stream:
            await self._send(
                b"%x\r\n%b\r\n0\r\n\r\n" % (size, data)
                if size
                else b"0\r\n\r\n"
            )
            self.response_func = None
            await self._taken()
            self.stage = Stage.IDLE
        elif size:
            await self._send(b"%x\r\n%b\r\n" % (size, data))
            await self._taken()

    async def http1_response_normal(
        self, data: bytes, end_stream: bool
    ) -> None:
        """Format / keep track of non-chunked response."""
        bytes_left = self.response_bytes_left - len(data)
        if bytes_left <= 0:
            if bytes_left < 0:
                raise ServerError("Response was bigger than content-length")

            await self._send(data)
            self.response_bytes_left = bytes_left
            self.response_func = None
            await self._taken()
            self.stage = Stage.IDLE
        else:
            if end_stream:
                raise ServerError("Response was smaller than content-length")

            await self._send(data)
            self.response_bytes_left = bytes_left
            await self._taken()

    async def error_response(self, exception: Exception) -> None:
        """Handle response when exception encountered"""
        # Disconnect after an error if in any other state than handler
        if self.stage is not Stage.HANDLER:
            self.keep_alive = False

        # Request failure? Respond but then disconnect
        if self.stage is Stage.REQUEST:
            self.stage = Stage.HANDLER

        # From request and handler states we can respond, otherwise be silent
        if self.stage is Stage.HANDLER:
            app = self.protocol.app

            if self.request is None:
                self.create_empty_request()

            request_middleware = not isinstance(
                exception, (ServiceUnavailable, RequestCancelled)
            )
            try:
                await app.handle_exception(
                    self.request, exception, request_middleware
                )
            except Exception as e:
                await app.handle_exception(self.request, e, False)

    def create_empty_request(self) -> None:
        """Create an empty request object for error handling use.

        Current error handling code needs a request object that won't exist
        if an error occurred during before a request was received. Create a
        bogus response for error handling use.
        """

        # Reformat any URL already received with \xHH escapes for better logs
        url_bytes = (
            self.url.encode(errors="surrogateescape")
            .decode("ASCII", errors="backslashreplace")
            .encode("ASCII")
            if self.url
            else b"*"
        )

        # FIXME: Avoid this by refactoring error handling and response code
        request = partial(
            self.protocol.request_class,
            headers=Header({}),
            version="1.1",
            method="NONE",
            transport=self.protocol.transport,
            app=self.protocol.app,
        )
        try:
            self.request = request(url_bytes=url_bytes)
        except OldmanServerException:  # the error to answer may be this one
            self.request = request(url_bytes=b"*")
        self.request.stream = self

    def log_response(self) -> None:
        """Helper method provided to enable the logging of responses in case if the `HttpProtocol.access_log` is enabled."""  # noqa: E501
        req, res = self.request, self.response
        extra = {
            "status": getattr(res, "status", 0),
            "byte": res.headers.get("content-length", 0)
            if res.headers.get("transfer-encoding") != "chunked"
            else "chunked",
            "host": f"{id(self.protocol.transport):X}"[-5:-1] + "unx",
            "request": "nil",
            "duration": (
                f" {1000 * (perf_counter() - self.perft0):.1f}ms"
                if self.perft0 is not None
                else ""
            ),
        }
        if ip := req.client_ip:
            extra["host"] = f"{ip}:{req.port}"
        extra["request"] = f"{req.method} {req.url}"
        access_logger.info("", extra=extra)

    # Request methods

    async def __aiter__(self):
        """Async iterate over request body."""
        while self.request_body:
            data = await self.read()

            if data:
                yield data

    async def read(self) -> bytes | None:  # no cov
        """Read some bytes of request body."""

        # Send a 100-continue if needed
        if self.expecting_continue:
            self.expecting_continue = False
            await self._send(HTTP_CONTINUE)

        # Receive request body chunk
        buf = self.recv_buffer
        if self.request_bytes_left == 0 and self.request_body == "chunked":
            # Process a chunk header: \r\n<size>[;<chunk extensions>]\r\n
            while True:
                pos = buf.find(b"\r\n", 3)

                if pos != -1:
                    break

                if len(buf) > 64:
                    self.keep_alive = False
                    raise BadRequest("Bad chunked encoding")

                await self._receive_more()

            # RFC 9112 7.1: the previous chunk's data ends with CRLF, and the
            # size is hex digits only (int() would also take "0x5" or " 5"),
            # as the native host parses it.
            line = buf[2:pos]
            raw = line.split(b";", 1)[0]
            # The 64-byte bound also when the line arrives at once; no control
            # characters in an extension, as the native host parses it.
            if (buf[:2] != b"\r\n" or not raw or raw.strip(_HEX_DIGITS)
                    or len(line) > 64 or _CONTROL.search(line)):
                self.keep_alive = False
                raise BadRequest("Bad chunked encoding")
            size = int(raw, 16)

            if size == 0:
                self.request_body = None

                # Consume the leading CRLF, the terminating size line and
                # the CRLF that follows it.
                del buf[: pos + 2]

                # Only the empty line that ends the (empty) trailer section
                # may follow. Wait for it to arrive.
                while len(buf) < 2:
                    await self._receive_more()

                # Reject any trailer-part. Leaving trailer bytes in the
                # buffer would let them be reparsed as a smuggled request on
                # this keep-alive connection.
                if buf[:2] != b"\r\n":
                    self.keep_alive = False
                    raise BadRequest("Bad chunked encoding")

                # Consume the final empty line. Anything after it is a
                # legitimately pipelined next request.
                del buf[:2]
                return None

            # Remove CRLF, chunk size and the CRLF that follows
            del buf[: pos + 2]

            self.request_bytes_left = size
            self.request_bytes += size

        # Request size limit
        if self.request_bytes > self.request_max_size:
            self.keep_alive = False
            raise PayloadTooLarge("Request body exceeds the size limit")

        # End of request body?
        if not self.request_bytes_left:
            self.request_body = None
            return None

        # At this point we are good to read/return up to request_bytes_left
        if not buf:
            await self._receive_more()

        data = bytes(buf[: self.request_bytes_left])
        size = len(data)

        del buf[:size]

        self.request_bytes_left -= size

        await self.dispatch(
            "http.lifecycle.read_body",
            inline=True,
            context={"body": data},
        )

        return data

    # Response methods

    async def fixed_response(self) -> None:
        """Send the request's fixed response (app.add_fixed_response) in place
        of the request handler."""
        from oldman_server.response import HTTPResponse

        status, body, headers = self.fixed
        response = HTTPResponse(body, status=status, headers=Header(headers), content_type=None)
        await self.respond(response).send(end_stream=True)

    def respond(self, response: BaseHTTPResponse) -> BaseHTTPResponse:
        """Initiate new streaming response.

        Nothing is sent until the first send() call on the returned object, and
        calling this function multiple times will just alter the response to be
        given.
        """
        if self.stage is not Stage.HANDLER:
            self.stage = Stage.FAILED
            raise RuntimeError("Response already started")

        # Disconnect any earlier but unused response object
        if self.response is not None:
            self.response.stream = None

        # Connect and return the response
        self.response, response.stream = response, self
        return response

    @property
    def send(self):
        return self.response_func

    def abort(self) -> None:
        """BaseHTTPResponse.abort(): close the connection after the data
        already sent, without completing the response."""
        if self.stage is Stage.HANDLER:
            raise ServerError(ABORT_NOT_STARTED)
        if self.stage is not Stage.RESPONSE:
            return  # the response ended (or the connection failed)
        self.stage = Stage.FAILED
        self.keep_alive = False
        self.response_func = None
        self.protocol.close()

    @classmethod
    def set_header_max_size(cls, *sizes: int):
        cls.HEADER_MAX_SIZE = min(
            *sizes,
            cls.HEADER_CEILING,
        )

    @staticmethod
    def _safe_int(value: str, base: int = 10) -> int:
        if "-" in value or "+" in value or "_" in value:
            raise ValueError
        return int(value, base)
