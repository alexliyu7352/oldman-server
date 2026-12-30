import asyncio
import secrets

from collections.abc import AsyncIterator, Iterable, Mapping, Sequence

from websockets import exceptions as library
from websockets.exceptions import ConnectionClosed
from websockets.frames import Frame, Opcode
from websockets.protocol import Event, State
from websockets.server import ServerProtocol
from websockets.typing import Data

from oldman_server.log import websockets_logger
from oldman_server.server.protocols.base_protocol import ConnectionProtocol

from ...exceptions import ServerError, WebsocketClosed
from ...response import types as _response_types
from .frame import WebsocketFrameAssembler


OPEN = State.OPEN
CLOSING = State.CLOSING
CLOSED = State.CLOSED


class ConnectionClosedOK(library.ConnectionClosedOK, WebsocketClosed):
    """The websockets library's, which `except WebsocketClosed` catches as
    well: what send() raises on a closed connection. Where a handler does not
    expect it, it is logged as any other error."""

    context = extra = None
    quiet = False


class ConnectionClosedError(library.ConnectionClosedError, WebsocketClosed):
    """As ConnectionClosedOK."""

    context = extra = None
    quiet = False


class WebsocketImplProtocol:
    ws_proto: ServerProtocol
    io_proto: ConnectionProtocol | None
    loop: asyncio.AbstractEventLoop | None
    max_queue: int
    close_timeout: float
    ping_interval: float | None
    ping_timeout: float | None
    assembler: WebsocketFrameAssembler
    # dict[bytes, asyncio.Future[None]]
    pings: dict[bytes, asyncio.Future]
    conn_mutex: asyncio.Lock
    recv_lock: asyncio.Lock
    # asyncio.Future[None] | None
    data_finished_fut: asyncio.Future | None
    # asyncio.Future[None] | None
    pause_frame_fut: asyncio.Future | None
    # asyncio.Future[None] | None
    connection_lost_waiter: asyncio.Future | None
    keepalive_ping_task: asyncio.Task | None
    auto_closer_task: asyncio.Task | None
    # The application handler's Task (handler_started), until it has ended or
    # has read to the end of the connection.
    handler_task: asyncio.Future | None
    # Another task that has read the end, and how many seconds the handler may
    # go on after that task (WEBSOCKET_HANDLER_GRACE).
    handler_reader: asyncio.Task | None
    handler_grace: float | None
    handler_timer: asyncio.TimerHandle | None

    def __init__(
        self,
        ws_proto,
        max_queue=None,
        ping_interval: float | None = 20,
        ping_timeout: float | None = 20,
        close_timeout: float = 10,
        loop=None,
    ):
        self.ws_proto = ws_proto
        self.io_proto = None
        self.loop = None
        self.max_queue = max_queue
        self.close_timeout = close_timeout
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.assembler = WebsocketFrameAssembler(self, high=max_queue or 16)
        self.pings = {}
        self.conn_mutex = asyncio.Lock()
        self.recv_lock = asyncio.Lock()
        self.data_finished_fut = None
        self.pause_frame_fut = None
        self.keepalive_ping_task = None
        self.auto_closer_task = None
        self.connection_lost_waiter = None
        self.handler_task = None
        self.handler_reader = None
        self.handler_grace = None
        self.handler_timer = None
        # Replies the protocol makes (a pong, the closing handshake) that wait
        # for a send in progress (_send_replies), and the task that writes them.
        self._replies: list[bytes] | None = None
        self._replies_task: asyncio.Task | None = None

    @property
    def subprotocol(self):
        return self.ws_proto.subprotocol

    def pause_frames(self):
        if self.pause_frame_fut:
            websockets_logger.debug("Websocket connection already paused.")
            return False
        if (not self.loop) or (not self.io_proto):
            return False
        if self.io_proto.transport:
            self.io_proto.transport.pause_reading()
        self.pause_frame_fut = self.loop.create_future()
        websockets_logger.debug("Websocket connection paused.")
        return True

    def resume_frames(self):
        if not self.pause_frame_fut:
            websockets_logger.debug("Websocket connection not paused.")
            return False
        if (not self.loop) or (not self.io_proto):
            websockets_logger.debug(
                "Websocket attempting to resume reading frames, "
                "but connection is gone."
            )
            return False
        if self.io_proto.transport:
            self.io_proto.transport.resume_reading()
        self.pause_frame_fut.set_result(None)
        self.pause_frame_fut = None
        websockets_logger.debug("Websocket connection unpaused.")
        return True

    async def connection_made(
        self,
        io_proto: ConnectionProtocol,
        loop: asyncio.AbstractEventLoop | None = None,
    ):
        if not loop:
            try:
                loop = getattr(io_proto, "loop")
            except AttributeError:
                loop = asyncio.get_event_loop()
        if not loop:
            # This catch is for mypy type checker
            # to assert loop is not None here.
            raise ServerError("Connection received with no asyncio loop.")
        if self.auto_closer_task:
            raise ServerError(
                "Cannot call connection_made more than once "
                "on a websocket connection."
            )
        self.loop = loop
        self.io_proto = io_proto
        self.connection_lost_waiter = self.loop.create_future()
        self.data_finished_fut = asyncio.shield(self.loop.create_future())

        if self.ping_interval:
            self.keepalive_ping_task = asyncio.create_task(
                self.keepalive_ping()
            )
        self.auto_closer_task = asyncio.create_task(
            self.auto_close_connection()
        )

    async def wait_for_connection_lost(self, timeout=None) -> bool:
        """
        Wait until the TCP connection is closed or ``timeout`` elapses.
        If timeout is None, wait forever.
        Recommend you should pass in self.close_timeout as timeout

        Return ``True`` if the connection is closed and ``False`` otherwise.

        """
        if not self.connection_lost_waiter:
            return False
        if self.connection_lost_waiter.done():
            return True
        else:
            try:
                await asyncio.wait_for(
                    asyncio.shield(self.connection_lost_waiter), timeout
                )
                return True
            except asyncio.TimeoutError:
                # Re-check self.connection_lost_waiter.done() synchronously
                # because connection_lost() could run between the moment the
                # timeout occurs and the moment this coroutine resumes running
                return self.connection_lost_waiter.done()

    def process_events(self, events: Sequence[Event]) -> None:
        """
        Process a list of incoming events, in the order they arrived: data
        frames go to the assembler, pongs acknowledge pings. A close frame is
        the protocol's (ws_proto answers it); the message stream ends after
        the frames before it, when the connection is lost.
        """
        for event in events:
            if not isinstance(event, Frame):
                # Event is not a frame. Ignore it.
                continue
            if event.opcode == Opcode.PONG:
                self.process_pong(event)
            elif event.opcode != Opcode.CLOSE:
                self.assembler.put(event)

    def process_pong(self, frame: Frame) -> None:
        if frame.data in self.pings:
            # Acknowledge all pings up to the one matching this pong.
            ping_ids = []
            for ping_id, ping in self.pings.items():
                ping_ids.append(ping_id)
                if not ping.done():
                    ping.set_result(None)
                if ping_id == frame.data:
                    break
            else:  # noqa
                raise ServerError("ping_id is not in self.pings")
            # Remove acknowledged pings from self.pings.
            for ping_id in ping_ids:
                del self.pings[ping_id]

    async def keepalive_ping(self) -> None:
        """
        Send a Ping frame and wait for a Pong frame at regular intervals.
        This coroutine exits when the connection terminates and one of the
        following happens:
        - :meth:`ping` raises :exc:`ConnectionClosed`, or
        - :meth:`auto_close_connection` cancels :attr:`keepalive_ping_task`.
        """
        if self.ping_interval is None:
            return

        try:
            while True:
                await asyncio.sleep(self.ping_interval)

                # ping() raises CancelledError if the connection is closed,
                # when auto_close_connection() cancels keepalive_ping_task.

                # ping() raises ConnectionClosed if the connection is lost,
                # when connection_lost() calls abort_pings().

                ping_waiter = await self.ping()

                if self.ping_timeout is not None:
                    try:
                        await asyncio.wait_for(ping_waiter, self.ping_timeout)
                    except asyncio.TimeoutError:
                        websockets_logger.warning(
                            "Websocket timed out waiting for pong"
                        )
                        self.fail_connection(1011)
                        break
        except asyncio.CancelledError:
            # It is expected for this task to be cancelled during during
            # normal operation, when the connection is closed.
            websockets_logger.debug(
                "Websocket keepalive ping task was cancelled."
            )
        except WebsocketClosed:
            websockets_logger.debug(
                "Websocket closed. Keepalive ping task exiting."
            )
        except Exception as e:
            websockets_logger.warning(
                "Unexpected exception in websocket keepalive ping task."
            )
            websockets_logger.debug(str(e))

    def _force_disconnect(self) -> bool:
        """
        Internal method used by end_connection and fail_connection
        only when the graceful auto-closer cannot be used
        """
        if self.auto_closer_task and not self.auto_closer_task.done():
            self.auto_closer_task.cancel()
        if self.data_finished_fut and not self.data_finished_fut.done():
            self.data_finished_fut.cancel()
            self.data_finished_fut = None
        if self.keepalive_ping_task and not self.keepalive_ping_task.done():
            self.keepalive_ping_task.cancel()
            self.keepalive_ping_task = None
        if self.loop and self.io_proto and self.io_proto.transport:
            self.io_proto.transport.close()
            self.loop.call_later(
                self.close_timeout, self.io_proto.transport.abort
            )
        # We were never open, or already closed
        return True

    def fail_connection(self, code: int = 1006, reason: str = "") -> bool:
        """
        Fail the WebSocket Connection
        This requires:
        1. Stopping all processing of incoming data, which means cancelling
           pausing the underlying io protocol. The close code will be 1006
           unless a close frame was received earlier.
        2. Sending a close frame with an appropriate code if the opening
           handshake succeeded and the other side is likely to process it.
        3. Closing the connection. :meth:`auto_close_connection` takes care
           of this.
        (The specification describes these steps in the opposite order.)
        """
        if self.io_proto and self.io_proto.transport:
            # Stop new data coming in
            # In Python Version 3.7: pause_reading is idempotent
            # ut can be called when the transport is already paused or closed
            self.io_proto.transport.pause_reading()

            # Keeping fail_connection() synchronous guarantees it can't
            # get stuck and simplifies the implementation of the callers.
            # Not draining the write buffer is acceptable in this context.

            # clear the send buffer
            _ = self.ws_proto.data_to_send()
            # If we're not already CLOSED or CLOSING, then send the close.
            if self.ws_proto.state is OPEN:
                if code in (1000, 1001):
                    self.ws_proto.send_close(code, reason)
                else:
                    self.ws_proto.fail(code, reason)
                try:
                    data_to_send = self.ws_proto.data_to_send()
                    while (
                        len(data_to_send)
                        and self.io_proto
                        and self.io_proto.transport
                    ):
                        frame_data = data_to_send.pop(0)
                        self.io_proto.transport.write(frame_data)
                except Exception:
                    # sending close frames may fail if the
                    # transport closes during this period
                    ...
        if code == 1006:
            # Special case: 1006 consider the transport already closed
            self.ws_proto.state = CLOSED
        if self.data_finished_fut and not self.data_finished_fut.done():
            # We have a graceful auto-closer. Use it to close the connection.
            self.data_finished_fut.cancel()
            self.data_finished_fut = None
        if (not self.auto_closer_task) or self.auto_closer_task.done():
            return self._force_disconnect()
        return False

    def end_connection(self, code=1000, reason=""):
        # This is like slightly more graceful form of fail_connection
        # Use this instead of close() when you need an immediate
        # close and cannot await websocket.close() handshake.

        if code == 1006 or not self.io_proto or not self.io_proto.transport:
            return self.fail_connection(code, reason)

        # Stop new data coming in
        # In Python Version 3.7: pause_reading is idempotent
        # i.e. it can be called when the transport is already paused or closed.
        self.io_proto.transport.pause_reading()
        if self.ws_proto.state == OPEN:
            data_to_send = self.ws_proto.data_to_send()
            self.ws_proto.send_close(code, reason)
            data_to_send.extend(self.ws_proto.data_to_send())
            try:
                while (
                    len(data_to_send)
                    and self.io_proto
                    and self.io_proto.transport
                ):
                    frame_data = data_to_send.pop(0)
                    self.io_proto.transport.write(frame_data)
            except Exception:
                # sending close frames may fail if the
                # transport closes during this period
                # But that doesn't matter at this point
                ...
        if self.data_finished_fut and not self.data_finished_fut.done():
            # We have the ability to signal the auto-closer
            # try to trigger it to auto-close the connection
            self.data_finished_fut.cancel()
            self.data_finished_fut = None
        if (not self.auto_closer_task) or self.auto_closer_task.done():
            # Auto-closer is not running, do force disconnect
            return self._force_disconnect()
        return False

    async def auto_close_connection(self) -> None:
        """
        Close the WebSocket Connection
        When the opening handshake succeeds, :meth:`connection_open` starts
        this coroutine in a task. It waits for the data transfer phase to
        complete then it closes the TCP connection cleanly.
        When the opening handshake fails, :meth:`fail_connection` does the
        same. There's no data transfer phase in that case.
        """
        try:
            # Wait for the data transfer phase to complete.
            if self.data_finished_fut:
                try:
                    await self.data_finished_fut
                    websockets_logger.debug(
                        "Websocket task finished. Closing the connection."
                    )
                except asyncio.CancelledError:
                    # Cancelled error is called when data phase is cancelled
                    # if an error occurred or the client closed the connection
                    websockets_logger.debug(
                        "Websocket handler cancelled. Closing the connection."
                    )

            # Cancel the keepalive ping task.
            if self.keepalive_ping_task:
                self.keepalive_ping_task.cancel()
                self.keepalive_ping_task = None

            # Half-close the TCP connection if possible (when there's no TLS).
            if (
                self.io_proto
                and self.io_proto.transport
                and self.io_proto.transport.can_write_eof()
            ):
                websockets_logger.debug(
                    "Websocket half-closing TCP connection"
                )
                try:
                    self.io_proto.transport.write_eof()
                except RuntimeError:
                    ...
                if self.connection_lost_waiter:
                    if await self.wait_for_connection_lost(timeout=0):
                        return
        except asyncio.CancelledError:
            ...
        except Exception:
            # Not BaseException: GeneratorExit (the task destroyed with its
            # loop) and KeyboardInterrupt go on.
            websockets_logger.exception("Error closing websocket connection")
        finally:
            await self._close_transport()

    async def _close_transport(self) -> None:
        """The end of auto_close_connection: the transport never remains
        open, even if auto_close_connection is cancelled. (Its own method: a return in a
        finally block is a SyntaxWarning from Python 3.14.)"""
        # Does this still exist?
        if self.keepalive_ping_task:
            self.keepalive_ping_task.cancel()
            self.keepalive_ping_task = None
        # The try/finally ensures that the transport never remains open,
        # even if this coroutine is cancelled (for example).
        if (not self.io_proto) or (not self.io_proto.transport):
            # we were never open, or done. Can't do any finalization.
            return
        elif (
            self.connection_lost_waiter
            and self.connection_lost_waiter.done()
        ):
            # connection confirmed closed already, proceed to abort waiter
            ...
        elif self.io_proto.transport.is_closing():
            # Connection is already closing (due to half-close above)
            # proceed to abort waiter
            ...
        else:
            self.io_proto.transport.close()
        if not self.connection_lost_waiter:
            # Our connection monitor task isn't running.
            try:
                await asyncio.sleep(self.close_timeout)
            except asyncio.CancelledError:
                ...
            if self.io_proto and self.io_proto.transport:
                self.io_proto.transport.abort()
        else:
            if await self.wait_for_connection_lost(
                timeout=self.close_timeout
            ):
                # Connection aborted before the timeout expired.
                return
            websockets_logger.warning(
                "Timeout waiting for TCP connection to close. Aborting"
            )
            if self.io_proto and self.io_proto.transport:
                self.io_proto.transport.abort()

    def abort_pings(self) -> None:
        """
        Raise ConnectionClosed in pending keepalive pings.
        They'll never receive a pong once the connection is closed.
        """
        if self.ws_proto.state is not CLOSED:
            raise ServerError(
                "Webscoket about_pings should only be called "
                "after connection state is changed to CLOSED"
            )

        for ping in self.pings.values():
            ping.set_exception(ConnectionClosedError(None, None))
            # If the exception is never retrieved, it will be logged when ping
            # is garbage-collected. This is confusing for users.
            # Given that ping is done (with an exception), canceling it does
            # nothing, but it prevents logging the exception.
            ping.cancel()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """
        Perform the closing handshake.
        This is a websocket-protocol level close.
        :meth:`close` waits for the other end to complete the handshake and
        for the TCP connection to terminate.
        :meth:`close` is idempotent: it doesn't do anything once the
        connection is closed.
        :param code: WebSocket close code
        :param reason: WebSocket close reason
        """
        if code == 1006:
            self.fail_connection(code, reason)
            return
        async with self.conn_mutex:
            if self.ws_proto.state is OPEN:
                self.ws_proto.send_close(code, reason)
                data_to_send = self.ws_proto.data_to_send()
                await self.send_data(data_to_send)

    async def recv(self, timeout: float | None = None) -> Data | None:
        """
        Receive the next message.
        Return a :class:`str` for a text frame and :class:`bytes` for a binary
        frame.
        The messages received before the connection closed are returned
        first. When the end of the message stream is reached, :meth:`recv`
        raises :exc:`~websockets.exceptions.ConnectionClosed`. Specifically, it
        raises :exc:`~websockets.exceptions.ConnectionClosedOK` after a normal
        connection closure and
        :exc:`~websockets.exceptions.ConnectionClosedError` after a protocol
        error or a network failure.
        If ``timeout`` is ``None``, block until a message is received. Else,
        if no message is received within ``timeout`` seconds, return ``None``.
        Set ``timeout`` to ``0`` to check if a message was already received.
        Cancelling :meth:`recv` (``asyncio.wait_for``, say) loses no message.
        :raises ~websockets.exceptions.ConnectionClosed: when the
            connection is closed
        :raises ServerError: if two tasks call :meth:`recv` or
            :meth:`recv_streaming` concurrently
        """
        if self.recv_lock.locked():
            raise ServerError(
                "cannot call recv while another task is "
                "already waiting for the next message"
            )
        async with self.recv_lock:
            try:
                return await self.assembler.get(timeout)
            except EOFError:
                pass
            except UnicodeDecodeError as exc:
                self.fail_connection(1007, f"{exc.reason} at position {exc.start}")
            raise await self._closed_exception()

    async def recv_burst(self, max_recv=256) -> Sequence[Data]:
        """
        Receive the messages which have arrived since last checking.
        Return a :class:`list` containing :class:`str` for a text frame
        and :class:`bytes` for a binary frame.
        When the end of the message stream is reached, :meth:`recv_burst`
        returns the messages left and then raises
        :exc:`~websockets.exceptions.ConnectionClosed`. Specifically,
        it raises :exc:`~websockets.exceptions.ConnectionClosedOK` after a
        normal connection closure and
        :exc:`~websockets.exceptions.ConnectionClosedError` after a protocol
        error or a network failure.
        :raises ~websockets.exceptions.ConnectionClosed: when the
            connection is closed
        :raises ServerError: if two tasks call :meth:`recv_burst` or
            :meth:`recv_streaming` concurrently
        """
        if self.recv_lock.locked():
            raise ServerError(
                "cannot call recv_burst while another task is already waiting "
                "for the next message"
            )
        messages: list[Data] = []
        async with self.recv_lock:
            try:
                while len(messages) < max_recv:
                    message = await self.assembler.get(0)
                    if message is None:
                        break
                    messages.append(message)
                return messages
            except EOFError:
                if messages:
                    return messages
            except UnicodeDecodeError as exc:
                self.fail_connection(1007, f"{exc.reason} at position {exc.start}")
            raise await self._closed_exception()

    async def recv_streaming(self) -> AsyncIterator[Data]:
        """
        Receive the next message frame by frame.
        Return an iterator of :class:`str` for a text frame and :class:`bytes`
        for a binary frame. The iterator should be exhausted, or else the
        connection will become unusable.
        With the exception of the return value, :meth:`recv_streaming` behaves
        like :meth:`recv`.
        """
        if self.recv_lock.locked():
            raise ServerError(
                "Cannot call recv_streaming while another task "
                "is already waiting for the next message"
            )
        async with self.recv_lock:
            try:
                async for data in self.assembler.get_iter():
                    yield data
                return
            except EOFError:
                pass
            except UnicodeDecodeError as exc:
                self.fail_connection(1007, f"{exc.reason} at position {exc.start}")
            raise await self._closed_exception()

    async def _closed_exception(self) -> ConnectionClosed | WebsocketClosed:
        """The exception for the end of the message stream: the protocol's
        ConnectionClosedOK or ConnectionClosedError, known once the connection
        is closed. The stream ends when the connection is lost (its close code
        and reason are then final), right after the server closes it once the
        closing handshake is done."""
        if self.connection_lost_waiter is None:
            return WebsocketClosed("The websocket connection was never open.")
        again = self.connection_lost_waiter.done()
        await asyncio.shield(self.connection_lost_waiter)
        self._end_reached()
        if again:
            # A loop that catches the end with other errors and reads on would
            # otherwise hold the event loop, and all requests with it.
            await asyncio.sleep(0)
        closed = self.ws_proto.close_exc
        normally = isinstance(closed, library.ConnectionClosedOK)
        error = (ConnectionClosedOK if normally else ConnectionClosedError)(
            closed.rcvd, closed.sent, closed.rcvd_then_sent
        )
        error.__cause__ = closed.__cause__
        return error

    def handler_started(
        self, handler: asyncio.Future, grace: float | None
    ) -> None:
        """The application handler runs, as the Task ``handler``; ``grace`` is
        the WEBSOCKET_HANDLER_GRACE setting."""
        self.handler_task = handler
        self.handler_grace = grace
        handler.add_done_callback(self._handler_done)
        lost = self.connection_lost_waiter and self.connection_lost_waiter.done()
        if lost and not self._end_comes_through_recv():
            # connection_lost() found no handler to cancel. This one may be
            # about to read, and then learns of the end.
            self._limit_handler()

    def _handler_done(self, _handler: asyncio.Future) -> None:
        """Nothing keeps this connection's objects any longer."""
        self.handler_task = None
        if self.handler_timer:
            self.handler_timer.cancel()
        if self.handler_reader:
            self.handler_reader.remove_done_callback(self._limit_handler)
            self.handler_reader = None

    def _end_comes_through_recv(self) -> bool:
        """Somebody is in recv(), where a message that is not UTF-8 also makes
        it wait for the end of the connection, or has messages left to read."""
        return self.recv_lock.locked() or self.assembler.reaches_reader()

    def _end_reached(self) -> None:
        """The task that runs now has read to the end of the messages. The
        handler then knows of it, and does what it has left to do. Another
        task may tell the handler or not, which cannot be seen from here: once
        the first one to read the end is done, the handler's time runs."""
        if self.handler_task is None:
            return
        reader = asyncio.current_task()
        if reader is self.handler_task:
            self.handler_task = None
        elif reader and self.handler_reader is None:
            self.handler_reader = reader
            reader.add_done_callback(self._limit_handler)
        else:
            return
        if self.handler_timer:  # since handler_started()
            self.handler_timer.cancel()

    def _limit_handler(self, _reader: asyncio.Task | None = None) -> None:
        if self.handler_task and self.handler_grace and self.handler_grace > 0:
            self.handler_timer = asyncio.get_running_loop().call_later(
                self.handler_grace,
                self._handler_time_is_up,
                self.handler_task,
            )

    def _handler_time_is_up(self, handler: asyncio.Future) -> None:
        if isinstance(handler, asyncio.Task) and handler.cancelling():
            # By somebody else (the server stops, say), and what it does about
            # it is not to be cut short; or by a timeout of its own that runs
            # out right now, after which it goes on: look again later.
            self._limit_handler()
            return
        websockets_logger.info(
            "Cancelling a WebSocket handler that still runs %s seconds after "
            "the end of its connection and of the task that read from it "
            "(WEBSOCKET_HANDLER_GRACE)",
            self.handler_grace,
        )
        handler.cancel()

    async def send(self, message: Data | Iterable[Data]) -> None:
        """
        Send a message.
        A string (:class:`str`) is sent as a `Text frame`_. A bytestring or
        bytes-like object (:class:`bytes`, :class:`bytearray`, or
        :class:`memoryview`) is sent as a `Binary frame`_.
        .. _Text frame: https://tools.ietf.org/html/rfc6455#section-5.6
        .. _Binary frame: https://tools.ietf.org/html/rfc6455#section-5.6
        :meth:`send` also accepts an iterable of strings, bytestrings, or
        bytes-like objects. In that case the message is fragmented. Each item
        is treated as a message fragment and sent in its own frame. All items
        must be of the same type, or else :meth:`send` will raise a
        :exc:`TypeError` and the connection will be closed.
        :meth:`send` rejects dict-like objects because this is often an error.
        If you wish to send the keys of a dict-like object as fragments, call
        its :meth:`~dict.keys` method and pass the result to :meth:`send`.
        :raises TypeError: for unsupported inputs
        """
        async with self.conn_mutex:
            if self.ws_proto.state in (CLOSED, CLOSING):
                raise WebsocketClosed(
                    "Cannot write to websocket interface after it is closed."
                )
            if (not self.data_finished_fut) or self.data_finished_fut.done():
                raise ServerError(
                    "Cannot write to websocket interface after it is finished."
                )

            # Unfragmented message -- this case must be handled first because
            # strings and bytes-like objects are iterable.

            if isinstance(message, str):
                self.ws_proto.send_text(
                    _response_types.encode_text(message)
                    if type(message) is str
                    else message.encode("utf-8")
                )
                await self.send_data(self.ws_proto.data_to_send())

            elif isinstance(message, (bytes, bytearray, memoryview)):
                self.ws_proto.send_binary(message)
                await self.send_data(self.ws_proto.data_to_send())

            elif isinstance(message, Mapping):
                # Catch a common mistake -- passing a dict to send().
                raise TypeError("data is a dict-like object")

            elif isinstance(message, Iterable):
                # Fragmented message -- regular iterator.
                raise NotImplementedError(
                    "Fragmented websocket messages are not supported."
                )
            else:
                raise TypeError("Websocket data must be bytes, str.")

    async def ping(self, data: Data | None = None) -> asyncio.Future:
        """
        Send a ping.
        Return an :class:`~asyncio.Future` that will be resolved when the
        corresponding pong is received. You can ignore it if you don't intend
        to wait.
        A ping may serve as a keepalive or as a check that the remote endpoint
        received all messages up to this point::
            await pong_event = ws.ping()
            await pong_event # only if you want to wait for the pong
        By default, the ping contains four random bytes. This payload may be
        overridden with the optional ``data`` argument which must be a string
        (which will be encoded to UTF-8) or a bytes-like object.
        """
        async with self.conn_mutex:
            if self.ws_proto.state in (CLOSED, CLOSING):
                raise WebsocketClosed(
                    "Cannot send a ping when the websocket interface "
                    "is closed."
                )
            if (not self.io_proto) or (not self.io_proto.loop):
                raise ServerError(
                    "Cannot send a ping when the websocket has no I/O "
                    "protocol attached."
                )
            if data is not None:
                if isinstance(data, str):
                    data = data.encode("utf-8")
                elif isinstance(data, (bytearray, memoryview)):
                    data = bytes(data)

            # Protect against duplicates if a payload is explicitly set.
            if data in self.pings:
                raise ValueError(
                    "already waiting for a pong with the same data"
                )

            # Generate a unique random payload otherwise.
            while data is None or data in self.pings:
                data = secrets.token_bytes(4)

            self.pings[data] = self.io_proto.loop.create_future()

            self.ws_proto.send_ping(data)
            await self.send_data(self.ws_proto.data_to_send())

            return asyncio.shield(self.pings[data])

    async def pong(self, data: Data = b"") -> None:
        """
        Send a pong.
        An unsolicited pong may serve as a unidirectional heartbeat.
        The payload may be set with the optional ``data`` argument which must
        be a string (which will be encoded to UTF-8) or a bytes-like object.
        """
        async with self.conn_mutex:
            if self.ws_proto.state in (CLOSED, CLOSING):
                # Cannot send pong after transport is shutting down
                return
            if isinstance(data, str):
                data = data.encode("utf-8")
            elif isinstance(data, (bytearray, memoryview)):
                data = bytes(data)
            self.ws_proto.send_pong(data)
            await self.send_data(self.ws_proto.data_to_send())

    async def send_data(self, data_to_send):
        for data in data_to_send:
            if data:
                await self.io_proto.send(data)
            else:
                # Send an EOF - We don't actually send it,
                # just trigger to autoclose the connection
                if (
                    self.auto_closer_task
                    and not self.auto_closer_task.done()
                    and self.data_finished_fut
                    and not self.data_finished_fut.done()
                ):
                    # Auto-close the connection
                    self.data_finished_fut.set_result(None)
                else:
                    # This will fail the connection appropriately
                    ConnectionProtocol.close(self.io_proto, timeout=1.0)

    def _send_replies(self, data_to_send) -> None:
        """Write what the protocol produced on receiving (a pong, the closing
        handshake, the end of the data phase), in order. A send in progress
        holds conn_mutex and may write a frame in several pieces: the replies
        then wait for it, so frames never interleave."""
        if not data_to_send:
            return
        if self._replies is not None:  # earlier replies are waiting
            self._replies.extend(data_to_send)
        elif self.conn_mutex.locked():
            self._replies = list(data_to_send)
            self._replies_task = asyncio.create_task(self._send_replies_later())
        else:
            self._write_replies(data_to_send)

    async def _send_replies_later(self) -> None:
        async with self.conn_mutex:
            replies, self._replies = self._replies, None
            self._replies_task = None
            self._write_replies(replies or [])

    def _write_replies(self, data_to_send) -> None:
        for data in data_to_send:
            if data:
                if self.io_proto and self.io_proto.transport:
                    self.io_proto.transport.write(data)
            else:
                # An EOF: not sent as such, it ends the data transfer phase,
                # after which the auto-closer closes the connection.
                self._end_data_phase()

    def _end_data_phase(self) -> None:
        if (
            self.auto_closer_task
            and not self.auto_closer_task.done()
            and self.data_finished_fut
            and not self.data_finished_fut.done()
        ):
            # Auto-close the connection
            self.data_finished_fut.set_result(None)
        else:
            # This will fail the connection appropriately
            ConnectionProtocol.close(self.io_proto, timeout=1.0)

    def data_received(self, data):
        # Handled at once and in order, as received: the messages queue in
        # the assembler in the order they arrived.
        self.ws_proto.receive_data(data)
        self._send_replies(self.ws_proto.data_to_send())
        self.process_events(self.ws_proto.events_received())

    def eof_received(self) -> bool | None:
        self.ws_proto.receive_eof()
        self._send_replies(self.ws_proto.data_to_send())
        self.process_events(self.ws_proto.events_received())
        # The peer ended its side: the data transfer phase is over (after any
        # reply still waiting to be written).
        self._send_replies([b""])
        return False

    def connection_lost(self, exc):
        """
        The WebSocket Connection is Closed.
        """
        if self.ws_proto.state is not CLOSED:
            # The connection is gone: receive_eof (idempotent) makes the
            # protocol CLOSED with its close code and reason final, so
            # close_exc tells a normal closure from a lost connection.
            self.ws_proto.receive_eof()
            self.ws_proto.state = CLOSED

        self.abort_pings()
        # The message stream ends after the frames received before.
        self.assembler.close()
        # The transport is gone, so the data transfer phase is over, whoever
        # closed it: the auto-closer finishes instead of waiting for an end
        # (end_connection, an EOF) that can no longer come.
        if self.data_finished_fut and not self.data_finished_fut.done():
            self.data_finished_fut.cancel()
            self.data_finished_fut = None
        if self.connection_lost_waiter and not self.connection_lost_waiter.done():
            self.connection_lost_waiter.set_result(None)
        # A handler still running learns of the end through recv() when it is
        # waiting for a message or has messages left to read (they come
        # first, then ConnectionClosed); otherwise it is cancelled, as a
        # request handler is when its connection is lost. When it is another
        # task that reads, _end_reached() sees to the handler.
        if self.handler_task and not self._end_comes_through_recv():
            self.handler_task.cancel()

    async def __aiter__(self):
        try:
            while True:
                yield await self.recv()
        except ConnectionClosedOK:
            return
