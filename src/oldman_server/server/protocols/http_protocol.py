from __future__ import annotations

import sys

from typing import TYPE_CHECKING

from oldman_server.http.constants import HTTP
from oldman_server.touchup.meta import TouchUpMeta


if TYPE_CHECKING:
    from oldman_server.app import OldmanServer


from asyncio import CancelledError
from time import monotonic as current_time

from oldman_server.exceptions import (
    RequestCancelled,
    RequestTimeout,
    ServiceUnavailable,
)
from oldman_server.http import Http, Stage
from oldman_server.log import (
    access_logger,
    error_logger,
    logger,
    websockets_logger,
)
from oldman_server.models.server_types import ConnInfo
from oldman_server.request import Request
from oldman_server.server.protocols.base_protocol import ConnectionProtocol


# How much of a response a client has to take within the write deadline, as the
# native host has it for a complete body (write_large_body in native/server.cc).
WRITE_PIECE = 1 << 20

# Seconds since a connection was opened or used within which its client may be
# about to send a request: a stop does not close it before (the native host's
# idle_enough_ms).
IDLE_ENOUGH = 1.0


def response_timeout(config) -> float:
    """RESPONSE_TIMEOUT for either server: 0 and None are no limit (infinity)."""
    seconds = config.RESPONSE_TIMEOUT
    return float("inf") if seconds in (0, None) else seconds


def _write_timeout(config) -> float | None:
    """How long a write may wait for the client to take it (KEEP_ALIVE_TIMEOUT
    + GRACEFUL_TCP_CLOSE_TIMEOUT), as the native host counts it: under 0.1 s
    counts as 0.1 s, over a day as a day; None (infinity) is no limit."""
    seconds = float(config.KEEP_ALIVE_TIMEOUT) + float(config.GRACEFUL_TCP_CLOSE_TIMEOUT)
    if seconds == float("inf"):
        return None
    return min(86_400.0, max(0.1, seconds))


class HttpProtocolMixin:
    __slots__ = ()
    __version__: HTTP

    def _setup_connection(self, *args, **kwargs):
        self._http = self.HTTP_CLASS(self, *args, **kwargs)
        try:
            self.check_timeouts()
        except AttributeError:
            ...

    def _setup(self):
        self.request: Request | None = None
        self.access_log = self.app.config.ACCESS_LOG
        self.request_handler = self.app.handle_request
        self.error_handler = self.app.error_handler
        self.request_timeout = self.app.config.REQUEST_TIMEOUT
        self.response_timeout = response_timeout(self.app.config)
        self.keep_alive_timeout = self.app.config.KEEP_ALIVE_TIMEOUT
        self.write_timeout = _write_timeout(self.app.config)
        self.request_max_size = self.app.config.REQUEST_MAX_SIZE
        self.request_class = self.app.request_class or Request

    @property
    def http(self):
        if not hasattr(self, "_http"):
            return None
        return self._http

    @property
    def version(self):
        return self.__class__.__version__


class HttpProtocol(HttpProtocolMixin, ConnectionProtocol, metaclass=TouchUpMeta):
    """
    This class provides implements the HTTP 1.1 protocol on top of our
    server transport
    """

    HTTP_CLASS = Http

    __touchup__ = (
        "send",
        "connection_task",
    )
    __version__ = HTTP.VERSION_1
    __slots__ = (
        # request params
        "request",
        # request config
        "request_handler",
        "request_timeout",
        "response_timeout",
        "keep_alive_timeout",
        "write_timeout",
        "_write_paused_at",
        "_write_left",
        "request_max_size",
        "request_class",
        "error_handler",
        # enable or disable access log purpose
        "access_log",
        # connection management
        "state",
        "url",
        "_handler_task",
        "_http",
        "_exception",
        "recv_buffer",
        "_callback_check_timeouts",
    )

    def __init__(
        self,
        *,
        loop,
        app: OldmanServer,
        signal=None,
        connections=None,
        state=None,
        unix=None,
        **kwargs,
    ):
        super().__init__(
            loop=loop,
            app=app,
            signal=signal,
            connections=connections,
            unix=unix,
        )
        self.url = None
        self.state = state if state else {}
        self._setup()
        if "requests_count" not in self.state:
            self.state["requests_count"] = 0
        self._exception = None
        self._callback_check_timeouts = None
        self._write_paused_at = None
        self._write_left = 0

    async def connection_task(self):  # no cov
        """
        Run a HTTP connection.

        Timeouts and some additional error handling occur here, while most of
        everything else happens in class Http or in code called from there.
        """
        try:
            self._setup_connection()
            await self.app.dispatch(
                "http.lifecycle.begin",
                inline=True,
                context={"conn_info": self.conn_info},
            )
            await self._http.http1()
        except CancelledError:
            pass
        except Exception:
            error_logger.exception("protocol.connection_task uncaught")
        finally:
            if (
                self.access_log
                and self._http
                and self.transport
                and not self._http.upgrade_websocket
            ):
                self.log_disconnect()
            self._http = None
            self._task = None
            try:
                self.close()
            except BaseException:
                error_logger.exception("Closing failed")
            finally:
                await self.app.dispatch(
                    "http.lifecycle.complete",
                    inline=True,
                    context={"conn_info": self.conn_info},
                )
                # Important to keep this Ellipsis here for the TouchUp module
                ...

    def log_disconnect(self):
        ip = self.transport.get_extra_info("peername")

        req = self._http.request
        res = self._http.response
        extra = {
            "status": res.status if res else str(self._http.stage),
            "byte": "DISCONNECTED",
            "host": f"{id(self):X}"[-5:-1] + "unx",
            "request": "nil",
            "duration": "",
        }
        if req is not None:
            if ip := req.client_ip:
                extra["host"] = f"{ip}:{req.port}"
            extra["request"] = f"{req.method} {req.url}"
        access_logger.info("", extra=extra)

    def check_timeouts(self):
        """
        Runs itself periodically to enforce any expired timeouts.
        """
        try:
            if not self._task:
                return
            duration = current_time() - self._time
            if duration <= 0.1:
                # A shorter timeout, 0 too, counts as 0.1 s, as on the native
                # host (_timeout_ms).
                duration = 0
            stage = self._http.stage
            if stage is Stage.IDLE and duration > self.keep_alive_timeout:
                logger.debug("KeepAlive Timeout. Closing connection.")
            elif stage is Stage.REQUEST and duration > self.request_timeout:
                logger.debug("Request Timeout. Closing connection.")
                self._http.exception = RequestTimeout("Request Timeout")
            elif stage is Stage.HANDLER and self._http.upgrade_websocket:
                websockets_logger.debug(
                    "Handling websocket. Timeouts disabled."
                )
                return
            elif (
                stage in (Stage.HANDLER, Stage.FAILED)
                and duration > self.response_timeout
            ):
                # Until the response starts: a streamed response is not
                # timed between its sends (the client's reading is, below).
                logger.debug("Response Timeout. Closing connection.")
                self._http.exception = ServiceUnavailable("Response Timeout")
            elif (
                stage is Stage.RESPONSE
                and self._write_paused_at is not None
                and self.write_timeout is not None
                and self._write_overdue()
            ):
                # The client stopped taking the response: the connection is
                # cut, which cancels the handler as the client leaving does.
                logger.debug("Write Timeout. Closing connection.")
                self.transport.abort()
                return
            else:
                interval = (
                    min(
                        self.keep_alive_timeout,
                        self.request_timeout,
                        self.response_timeout,
                        self.write_timeout or float("inf"),
                    )
                    / 2
                )
                _interval = max(0.1, interval)
                self._callback_check_timeouts = self.loop.call_later(
                    _interval, self.check_timeouts
                )
                return
            if sys.version_info < (3, 14):
                self._task.cancel("Cancel connection task with a timeout")
            else:
                self._task.cancel()
        except Exception:
            error_logger.exception("protocol.check_timeouts")

    def close(self, timeout: float | None = None):
        """
        Requires to prevent checking timeouts for closed connections

        What the client has not taken yet has the write deadline.
        """

        if self._callback_check_timeouts:
            self._callback_check_timeouts.cancel()
        if timeout is None:
            timeout = self.write_timeout or float("inf")
        return super().close(timeout=timeout)

    async def send(self, data):  # no cov
        """
        Writes HTTP data with backpressure control.
        """
        await self._can_write.wait()
        if self.transport.is_closing():
            raise RequestCancelled
        await self.app.dispatch(
            "http.lifecycle.send",
            inline=True,
            context={"data": data},
        )
        self.transport.write(data)
        self._time = current_time()

    def _write_overdue(self) -> bool:
        """Whether the client has taken less than WRITE_PIECE of what waits
        for it within the write deadline: a client that reads slowly gets all
        of a large response, one that stopped reading is cut off.

        (Windows takes each write as a whole and does not tell what the client
        has read: the first write of a response does not wait, and each other
        one has the deadline for the whole of it.)"""
        now, left = current_time(), self.transport.get_write_buffer_size()
        # (More than at the pause, if another task's write came after it.)
        self._write_left = max(self._write_left, left)
        if self._write_left - left >= WRITE_PIECE:
            self._write_paused_at, self._write_left = now, left
        return now - self._write_paused_at > self.write_timeout

    def pause_writing(self):
        super().pause_writing()
        self._write_paused_at = current_time()
        self._write_left = self.transport.get_write_buffer_size()

    def resume_writing(self):
        super().resume_writing()
        self._write_paused_at = None
        self._time = current_time()  # KEEP_ALIVE_TIMEOUT runs from here

    def close_if_idle(self) -> bool:
        """
        Close the connection if a request is not being sent or received, and
        has not been for a second (IDLE_ENOUGH). The rest of a body whose
        request has its response does not count, as in the native host.

        :return: boolean - True if closed, false if staying open
        """
        if self.http is None or self.http.stage is Stage.IDLE:
            # (No attribute before the first request.)
            rest = getattr(self.http, "request_body", None)
            if not rest and current_time() - self._time < IDLE_ENOUGH:
                return False
            self.close()
            return True
        return False

    # -------------------------------------------- #
    # Only asyncio.Protocol callbacks below this
    # -------------------------------------------- #

    def connection_made(self, transport):
        """
        HTTP-protocol-specific new connection handler
        """
        try:
            # TODO: Benchmark to find suitable write buffer limits
            transport.set_write_buffer_limits(low=16384, high=65536)
            self.connections.add(self)
            self.transport = transport
            self._time = current_time()  # (after the TLS handshake)
            self._task = self.loop.create_task(self.connection_task())
            self.recv_buffer = bytearray()
            self.conn_info = ConnInfo(self.transport, unix=self._unix)
        except Exception:
            error_logger.exception("protocol.connect_made")

    def data_received(self, data: bytes):
        try:
            self._time = current_time()
            if not data:
                return self.close()
            self.recv_buffer += data

            if (
                len(self.recv_buffer) >= self.app.config.REQUEST_BUFFER_SIZE
                and self.transport
            ):
                self.transport.pause_reading()

            if self._data_received:
                self._data_received.set()
        except Exception:
            error_logger.exception("protocol.data_received")
