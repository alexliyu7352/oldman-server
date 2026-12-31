from __future__ import annotations

from asyncio import CancelledError
from typing import TYPE_CHECKING

from oldman_server.exceptions import OldmanServerException


if TYPE_CHECKING:
    from oldman_server import OldmanServer


class AsyncioServer:
    """Wraps an asyncio server with functionality that might be useful to a user who needs to manage the server lifecycle manually."""  # noqa: E501

    __slots__ = ("app", "connections", "loop", "serve_coro", "server", "signal")

    def __init__(
        self,
        app: OldmanServer,
        loop,
        serve_coro,
        connections,
        signal=None,
    ):
        # Note, the application already called "before_server_start" events
        # before this helper was even created. So we don't need it here.
        self.app = app
        self.connections = connections
        self.loop = loop
        self.serve_coro = serve_coro
        self.server = None
        # Of its connections; None on the native host, which has its own.
        self.signal = signal

    def startup(self):
        """Trigger "startup" operations on the app"""
        return self.app._startup()

    def before_start(self):
        """Trigger "before_server_start" events"""
        return self._server_event("init", "before")

    def after_start(self):
        """Trigger "after_server_start" events"""
        return self._server_event("init", "after")

    def before_stop(self):
        """Trigger "before_server_stop" events"""
        return self._server_event("shutdown", "before")

    async def after_stop(self):
        """End the application's background tasks, then trigger
        "after_server_stop" events

        For when every server of the application has closed: only the caller
        knows which of several is the last, and the tasks end with the first
        call. If it is cancelled while it waits for the tasks, the events are
        not triggered."""
        await self.app._end_tasks(self.app.config.GRACEFUL_SHUTDOWN_TIMEOUT)
        await self._server_event("shutdown", "after")

    def is_serving(self) -> bool:
        """Returns True if the server is running, False otherwise"""
        if self.server:
            return self.server.is_serving()
        return False

    def wait_closed(self):
        """Wait until the server is closed"""
        if self.server:
            return self.server.wait_closed()

    def close(self):
        """Close the server"""
        if self.server:
            self.server.close()
            if self.signal is not None:
                self.signal.stopped = True
            coro = self.wait_closed()
            task = self.loop.create_task(coro)
            return task

    def start_serving(self):
        """Start serving requests"""
        return self._serve(self.server.start_serving)

    def serve_forever(self):
        """Serve requests until the server is stopped"""
        return self._serve(self.server.serve_forever)

    def _serve(self, serve_func):
        if self.server:
            if not self.app.state.is_started:
                raise OldmanServerException(
                    "Cannot run the server without first running "
                    "await server.startup()"
                )

            try:
                return serve_func()
            except AttributeError:
                name = serve_func.__name__
                raise NotImplementedError(
                    f"server.{name} not available in this version "
                    "of asyncio or uvloop."
                )

    def _server_event(self, concern: str, action: str):
        if not self.app.state.is_started:
            raise OldmanServerException(
                "Cannot dispatch server event without "
                "first running await server.startup()"
            )
        return self.app._server_event(concern, action, loop=self.loop)

    def __await__(self):
        """
        Starts the asyncio server, returns AsyncServerCoro
        """
        task = self.loop.create_task(self.serve_coro)
        cancelled = None
        while not task.done():
            try:
                yield
            except CancelledError as error:
                # The start is cancelled with its caller, and undoes what it
                # has done: nobody else would hold the server.
                cancelled = error
                task.cancel()
        if cancelled:
            if not task.cancelled() and not task.exception():
                # It was there already.
                self.server = task.result()
                closing = self.close()
                while not closing.done():
                    try:
                        yield
                    except CancelledError:
                        continue
            raise cancelled
        self.server = task.result()
        return self
