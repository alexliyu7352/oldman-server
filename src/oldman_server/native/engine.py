"""The framework host: one ordinary CPython asyncio loop and native shards
(Asio) that parse and write HTTP/1.1; no Python object reaches a shard.

Use `await engine.aclose()` before loop exit.
"""
import asyncio
import atexit
from collections import deque
import contextvars
from dataclasses import dataclass
import functools
import os
import resource
import threading
import time
import inspect
import itertools
from types import CoroutineType

from oldman_server.constants import CANCELLED_WAIT as _CANCELLED_WAIT
from oldman_server.helpers import STATUS_CODES
from oldman_server.log import error_logger

from . import _native


def _settle(future, result, error):
    if not future.done():
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)


def _off_loop(func, *args):
    """func(*args), a blocking native lifecycle call, on its own daemon thread;
    the Future of its result, in this thread's running loop.
    Not the loop's default executor: a signal can interrupt its submit after
    the worker thread started but before the executor recorded it, and that
    non-daemon thread then keeps the process from exiting (a worker process
    told to stop while it starts, say)."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def run():
        try:
            result, error = func(*args), None
        except BaseException as caught:
            result, error = None, caught
        try:
            loop.call_soon_threadsafe(_settle, future, result, error)
        except RuntimeError:
            pass  # the loop closed meanwhile: nobody awaits the result

    threading.Thread(target=run, name="native-lifecycle", daemon=True).start()
    return future


@dataclass(frozen=True)
class ServerConfig:
    http_port: int = 0
    max_requests: int = 256
    max_bytes: int = 64 * 1024 * 1024
    max_body_bytes: int = 1024 * 1024
    decision_timeout_ms: int = 1000
    coalesce_notifications: bool = False
    generate_date_header: bool = False
    max_response_bytes: int = 65536
    # The framework owns all HTTP routing; required.
    application_dispatch_all: bool = False
    # Diagnostic headers on the framework host: "all", "pid" or "none".
    probe_headers: str = "all"
    # Framework host (application_dispatch_all) HTTP/1.1 settings; 0 disables
    # a timeout.
    http_host: str = "127.0.0.1"
    # Instead of http_host:http_port: a listening socket's fd (TCP or AF_UNIX;
    # the caller keeps it open while serving) and, for AF_UNIX, the path
    # requests report as the server address.
    listen_fd: int = -1
    unix_path: str = ""
    # Other worker processes accept on listen_fd too: shard 0 accepts on its
    # own, so that stopping does not shut the socket down for them.
    listen_shared: bool = False
    # Worker processes sharing listen_fd take turns accepting
    # (oldman_server.native.accept): the address of the shared table of
    # accept_slots lines, and this process's line (-1: not taking part).
    accept_counts: int = 0
    accept_slots: int = 0
    accept_slot: int = -1
    # This process's own listening socket besides listen_fd
    # (NATIVE_WORKER_LISTEN) and, for AF_UNIX, the path its requests report.
    worker_listen_fd: int = -1
    worker_unix_path: str = ""
    max_header_bytes: int = 8192
    keep_alive: bool = True
    # A request body still arriving goes to Python at most this far ahead of
    # what its handler has read.
    body_window_bytes: int = 65536
    keep_alive_timeout_ms: int = 0
    request_timeout_ms: int = 0
    # A write the peer does not take within this time closes the connection.
    write_timeout_ms: int = 0
    # Protocol errors are rendered by application_error_handler and request body
    # errors raised from Engine.receive, instead of plain native error responses.
    framework_errors: bool = False
    # Answered by the host without Python: ((path, status, body, ((name, value),
    # ...)), ...), for complete GET and HEAD requests for each path (the target
    # up to any query string).
    fixed_responses: tuple = ()
    # A shard may keep a complete response sent as CACHED (see that).
    response_cache: bool = False
    # CORS (oldman_server.cors.CorsTable.native): the policies (index 0 none),
    # the default's index, and whether a route has its own (then only Python
    # answers preflights). A decision names its policy in its kind's high bits
    # (kind | cors << 8; 0 the default, n policy n - 1). No policies: off.
    cors: tuple = ((), 0, False)
    # The reason phrase of each status: oldman_server.helpers.STATUS_CODES,
    # the table the asyncio server writes status lines from too.
    reason_phrases: tuple = tuple((status, phrase.decode()) for status, phrase in STATUS_CODES.items())


# Python owns this extension object; its plain native data outlives the request
# independently of the server. Header/body Python objects are built on access.
ApplicationRequest = _native.ApplicationRequest


@dataclass(frozen=True)
class Config:
    # An entry per shard: the CPU its thread runs on, or a tuple of those it
    # may use (empty: any).
    shard_cpus: tuple[int | tuple[int, ...], ...]
    completion_batch: int = 64
    # Same-thread mode: seconds after which the loop has its turn before the
    # next handler starts, however few ran. (Not for plain function handlers,
    # which the shard calls directly as long as more requests come.)
    batch_time: float = .001
    server: ServerConfig | None = None
    # The shards' I/O: "epoll" (or "") or "io_uring", which falls back to
    # epoll, with a warning, where the system refuses it.
    reactor_backend: str = "epoll"
    # No shard thread: the one shard runs on this event loop's thread, which
    # polls it (shard_cpus: one entry, for the file threads).
    same_thread: bool = False


# The native runtime starts once per process. Engines opened with
# persistent=True share one and start/stop only its network server:
# (runtime, shard CPUs, backend, same-thread mode).
_persistent = None
# A process forked after the runtime started (the framework's "fork" start method, say)
# has the runtime's memory but not its threads, and a process starts one
# runtime only: such a child cannot serve natively.
_started = False
_forked_after_start = False
# The ids of file operations, for all Engines of the process: the persistent
# runtime still reports the operations that an earlier Engine left running.
_file_ids = itertools.count(1)

def _after_fork_in_child():
    global _persistent, _forked_after_start
    if _started:
        _persistent = None
        _forked_after_start = True


os.register_at_fork(after_in_child=_after_fork_in_child)


def startable():
    """Whether this process can start the native runtime: it is not a child
    forked after the runtime started in its parent."""
    return not _forked_after_start


def _new_runtime(*args):
    global _started
    if _forked_after_start:
        raise RuntimeError("the native host cannot start in a process forked after it "
                           "started; use the spawn start method")
    _started = True
    runtime = _native.Runtime(*args)
    if runtime.fallback():
        error_logger.warning(
            "io_uring is unavailable (%s): the native host uses epoll", runtime.fallback())
    return runtime


def _persistent_runtime(config):
    """The process's persistent runtime, created on first use: (runtime, created)."""
    global _persistent
    if _persistent is None:
        runtime = _new_runtime(list(config.shard_cpus), _native.ServerConfig(), config.reactor_backend,
                               config.same_thread)
        _persistent = (runtime, tuple(config.shard_cpus), config.reactor_backend, config.same_thread)
        atexit.register(_stop_persistent_runtime)
        return runtime, True
    runtime, shards, backend, same_thread = _persistent
    if shards != tuple(config.shard_cpus):
        raise ValueError("the persistent native runtime already runs on other CPUs")
    if backend != config.reactor_backend:
        raise ValueError(f"the persistent native runtime already runs the {backend or 'default'} reactor backend")
    if same_thread != config.same_thread:
        raise ValueError("the persistent native runtime already runs in the other threading mode")
    return runtime, False


def _stop_persistent_runtime():
    """At exit: stop the process's persistent runtime and wait for it.

    A same-thread runtime's shard starts and stops only while polled (its
    control thread waits for it), as Engine's cleanup does: with no event
    loop polling it at exit, a runtime still serving (a server never closed)
    or still starting kept its control thread waiting and join() never
    returned, so the process never exited."""
    if _persistent is None:
        return  # a forked child's: not its runtime
    runtime, _shards, _backend, same_thread = _persistent
    poll = runtime.poll if same_thread else (lambda: None)
    while runtime.stats()["state"] == 0:
        poll()
        time.sleep(.001)
    if same_thread:
        runtime.poll_here()  # stop() may have to
    if runtime.stats()["state"] == 1:
        runtime.stop()
    while runtime.stats()["state"] < 3:
        poll()
        time.sleep(.001)
    runtime.join()
    runtime.close_fd()


class _ApplicationStream:
    """A streamed application response: bytes queued but not yet written, and
    a file range the shard is writing into it (future, path)."""
    __slots__ = ("unacked", "waiter", "file")

    def __init__(self):
        self.unacked = 0
        self.waiter = None
        self.file = None


class _Inbound:
    """The rest of a request body still arriving as application_data events."""
    __slots__ = ("shard", "chunks", "ended", "error", "waiter")

    def __init__(self, shard):
        self.shard = shard
        self.chunks = deque()
        self.ended = False
        self.error = None
        self.waiter = None


# In _Inbound.chunks: the body declared more than max_body_bytes from here on.
_OVER_LIMIT = object()


def _factory_task(coroutine, *, loop, eager_start):
    """asyncio.Task's call where the loop has a task factory, which decides
    when its tasks start."""
    return loop.create_task(coroutine)


def _connection_lost(state):
    """state.connection_lost(); its exception is logged, not raised: the
    other events (connections) must still be handled."""
    try:
        state.connection_lost()
    except Exception:
        error_logger.exception(
            "connection_lost of a native connection failed")


class BodyError(Exception):
    """The request body cannot be read: the host rejected it (status, message)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


# Decision kinds of the framework host (native/server.hh DecisionKind). A
# STREAM_START with status 101 makes the connection a tunnel (WebSocket).
STREAM_START, STREAM_DATA, STREAM_END, STREAM_ABORT = 1, 2, 3, 4
TUNNEL_PAUSE, TUNNEL_RESUME = 5, 6
STREAM_FILE = 7
BODY_READ = 8  # the handler read this many bytes of a request body still arriving
# A complete response to a GET the shard may keep for this many ms and answer
# requests for the same target with (ServerConfig.response_cache): (status,
# body, headers, CACHED, ms). Only a 200 without Set-Cookie or Vary that a
# shared cache may store, to a request without Cookie or Authorization.
CACHED = 9
FILE_STAT, FILE_READ, FILE_OPEN = 0, 1, 2  # native file operations


def _file_path(path):
    """The bytes of a path a shard opens. Its C string would end at a NUL byte
    (secret.key\\0.txt reading secret.key): refused, as os.stat and open do."""
    encoded = os.fsencode(path)
    if b"\0" in encoded:
        raise ValueError("embedded null byte")
    return encoded


def _stat_result(values):
    """os.stat_result as os.stat builds it, from a native file_stat's numbers."""
    mode, ino, dev, nlink, uid, gid, size, atime, mtime, ctime, blksize, blocks, rdev = values
    (a, a_ns), (m, m_ns), (c, c_ns) = (divmod(t, 1_000_000_000) for t in (atime, mtime, ctime))
    return os.stat_result((mode, ino, dev, nlink, uid, gid, size, a, m, c), {
        "st_atime": a + a_ns * 1e-9, "st_mtime": m + m_ns * 1e-9, "st_ctime": c + c_ns * 1e-9,
        "st_atime_ns": atime, "st_mtime_ns": mtime, "st_ctime_ns": ctime,
        "st_blksize": blksize, "st_blocks": blocks, "st_rdev": rdev})
# Streamed bytes Python may queue before waiting for the shard to write them.
STREAM_WINDOW = 65536


class Engine:
    @classmethod
    async def open(cls, config: Config, *, application_handler=None,
                   application_bytes_headers=False, persistent=False,
                   application_error_handler=None, application_connections=None,
                   opened=None, application_inline=True, application_settles=False):
        """persistent: share the process's native runtime across Engines; this
        Engine starts and stops only the network server, so the process can
        serve again later (requires an HTTP ServerConfig).

        opened(engine): called with the Engine before its server accepts
        connections (with a persistent runtime: once the runtime runs, so the
        caller may narrow its own thread's CPUs). The server dispatches
        requests while open() still awaits its start, so a caller that reaches
        the Engine from its handlers learns it here.

        application_error_handler(request): renders a protocol error the host
        detected (request.error is "<status>:<message>") like application_handler;
        without it the host's plain error response is used.
        application_connections: a dict of the open connections by request.connection
            (a state with connection_lost(), or None or False while none exists;
            False: its peer left).
        A connection maps to None until the handler stores its state there; on
        close the entry is removed and the state's connection_lost() called.
        application_inline: in the same-thread mode a plain function handler is
        called by the shard itself for a complete request, without the queue
        (a coroutine handler, or an awaitable answer, still goes through it:
        its batches keep the Python work together); False queues every
        request, as with shard threads.
        application_settles: the coroutine handler settles its requests itself.
        It is called as handler(request, engine, request_id, shard), its
        coroutine is the request's Task, and it ends as _serve_application
        does around a handler: engine._application_error(request_id, error)
        for what it raised, then engine._application_finished(request_id,
        shard, answer). That saves a second coroutine per request."""
        own = [cpus for cpus in config.shard_cpus if type(cpus) is int]
        shared = [cpus for cpus in config.shard_cpus if type(cpus) is not int]
        if (not config.shard_cpus or len(set(own)) != len(own)
                or not set(own).union(*shared) <= os.sched_getaffinity(0)):
            raise ValueError("shard_cpus must be distinct available CPUs")
        if config.same_thread and len(config.shard_cpus) != 1:
            raise ValueError("the same-thread mode takes one CPU")
        if config.completion_batch <= 0:
            raise ValueError("bounds must be positive")
        if config.server is None:
            raise ValueError("the Engine requires an HTTP ServerConfig")
        s = config.server
        if type(s.listen_fd) is not int or s.listen_fd < -1 or type(s.unix_path) is not str:
            raise ValueError("listen_fd must be an fd or -1 and unix_path a str")
        if s.listen_fd >= 0 and not s.application_dispatch_all:
            raise ValueError("a listening socket requires framework dispatch")
        if (type(s.worker_listen_fd) is not int or s.worker_listen_fd < -1
                or type(s.worker_unix_path) is not str
                or (s.worker_listen_fd >= 0 and not s.application_dispatch_all)):
            raise ValueError("worker_listen_fd must be an fd or -1, with framework dispatch")
        if (any(type(v) is not int for v in (s.accept_counts, s.accept_slots, s.accept_slot))
                or s.accept_counts < 0 or not -1 <= s.accept_slot < max(s.accept_slots, 0)
                or ((s.accept_counts or s.listen_shared) and s.listen_fd < 0)):
            raise ValueError("accept turns need a shared listen_fd and a slot of the table")
        if not any((s.http_port, s.listen_fd >= 0, s.worker_listen_fd >= 0)):
            raise ValueError("at least one server port is required")
        if not isinstance(s.http_port, int) or not 0 <= s.http_port <= 65535:
            raise ValueError("ports must be integers in 0..65535")
        # Without framework_errors the host buffers whole request bodies.
        if (min(s.max_requests, s.max_bytes, s.max_body_bytes, s.decision_timeout_ms) <= 0
                or s.max_body_bytes > (1 << 62 if s.framework_errors else 128 * 1024 * 1024)
                or s.decision_timeout_ms > 86_400_000):
            raise ValueError("invalid server bounds")
        if type(s.body_window_bytes) is not int or not 1 <= s.body_window_bytes <= 1 << 30:
            raise ValueError("body_window_bytes must be within 1..1 GiB")
        if type(s.max_response_bytes) is not int or not 0 < s.max_response_bytes <= 128 * 1024 * 1024:
            raise ValueError("invalid response byte limit")
        if type(s.application_dispatch_all) is not bool:
            raise ValueError("application_dispatch_all must be bool")
        if s.probe_headers not in ("all", "pid", "none"):
            raise ValueError("probe_headers must be 'all', 'pid' or 'none'")
        if type(s.http_host) is not str or not s.http_host:
            raise ValueError("http_host must be a non-empty address")
        if type(s.max_header_bytes) is not int or not 1 <= s.max_header_bytes <= 65536:
            raise ValueError("max_header_bytes must be within 1..65536")
        if type(s.keep_alive) is not bool or type(s.framework_errors) is not bool:
            raise ValueError("keep_alive and framework_errors must be bool")
        if any(type(v) is not int or not 0 <= v <= 86_400_000
               for v in (s.keep_alive_timeout_ms, s.request_timeout_ms, s.write_timeout_ms)):
            raise ValueError("timeouts must be milliseconds within 0..86400000")
        if not s.application_dispatch_all:
            raise ValueError("the native host serves framework dispatch only (application_dispatch_all)")
        if not s.http_port and s.listen_fd < 0:
            raise ValueError("framework dispatch requires an HTTP port or a listening socket")
        if application_handler is None:
            raise ValueError("framework dispatch requires an application_handler")
        if not callable(application_handler):
            raise TypeError("application_handler must be callable")
        if application_error_handler is not None and not callable(application_error_handler):
            raise TypeError("application_error_handler must be callable")
        if type(application_bytes_headers) is not bool:
            raise TypeError("application_bytes_headers must be bool")
        self = cls()
        self.config = config
        self._persistent = persistent
        self._loop = asyncio.get_running_loop()
        self._closed = False
        self._close_task = None
        self._ready = self._loop.create_future()
        self._stopped = self._loop.create_future()
        self._native = None
        self._files = {}  # native file operations: id -> (future, operation, path)
        self._file_operations = 0  # started by this Engine
        self._server_generation = 0  # the persistent runtime's server this Engine started
        self._abandoned = False  # its server stopped by abandon(); the runtime may serve another
        self._draining = False
        self._reader_registered = False
        self._same_thread = config.same_thread
        self._reactor_fd = -1  # same-thread mode: the shard's reactor, while this loop watches it
        self._application_handler = application_handler
        # A plain function (the bare host's) is called as its request is
        # drained, without a Task (_serve_now).
        self._application_handler_sync = (application_handler is not None
                                          and not inspect.iscoroutinefunction(application_handler))
        self._application_inline = bool(application_inline)
        self._application_settles = bool(application_settles)
        self._batch = None  # the shard's requests for the next batch (see _start)
        self._undelivered = False  # a batch ran: its connections wait for _deliver
        self._batch_due = False  # _deliver_batch is scheduled: Python's next round is its
        # The Engine's own callbacks run in this one context, never in a copy of
        # a request's (call_soon's default, where a request's answer schedules
        # them): the requests they start take their copies of it.
        self._call_soon = functools.partial(self._loop.call_soon, context=contextvars.copy_context())
        # Requests with pieces of a streamed response in _application_returns:
        # an answer of theirs follows there, not in its slot.
        self._batch_streams = set()
        self._inline = None  # the handler the shard calls directly (see _start)
        self._application_error_handler = application_error_handler
        self.application_connections = (application_connections
                                        if application_connections is not None else {})
        self._application_timeouts = set()
        # Requests whose peer left (FIN or RST) while they ran: cancelled,
        # as the asyncio server's connection_lost cancels the handler.
        self._application_lost = set()
        self._application_bytes_headers = application_bytes_headers
        self._application_tasks = {}
        self._application_returns = []
        self._application_flush_scheduled = False
        self._application_terminal = set()
        self._application_streams = {}
        self._application_inbound = {}
        self._application_tunnels = {}
        self._decision_stats = dict(python_application_started=0, python_application_finished=0,
                                    python_application_errors=0)
        self._opened = opened
        # A separate task owns startup and its error cleanup. Caller cancellation
        # never cancels this task or transfers an unowned runtime to the loop.
        startup = self._loop.create_task(self._start())
        try:
            return await asyncio.shield(startup)
        except asyncio.CancelledError:
            # In this task: asyncio.run() cancels every task as its main one
            # ends, and one made just before then does not run at all. That
            # can happen to aclose's: abandon() stops the server without it.
            while not startup.done():
                try:
                    await asyncio.wait((startup,))
                except asyncio.CancelledError:
                    continue
            if not startup.cancelled() and startup.exception() is None:
                while not self.closed:
                    try:
                        await self.aclose()
                    except asyncio.CancelledError:
                        if self._close_task.cancelled():
                            self.abandon()
                            break
            raise

    async def _start(self):
        c = self.config
        self._server_config = server = _native.ServerConfig()
        for key, value in vars(c.server).items():
            setattr(server, key, value)
        if self._same_thread and self._application_handler_sync and self._application_inline:
            # The shard calls the handler itself for a complete request (on this
            # thread, inside poll(), as _serve_now would; see _inline_outcome):
            # no queue, no drain. The configuration only borrows what it is
            # given, which this Engine holds while the server runs.
            self._inline = self._application_handler
            server.set_inline(self, self._inline, self._decision_stats,
                              self.application_connections, self._application_bytes_headers)
        if self._same_thread and self._application_settles and not self._application_handler_sync:
            # For a coroutine handler that settles its requests, the shard
            # collects the complete requests of one poll: _take_requests runs
            # them one after the other, and _deliver_batch has their answers
            # written together. (Held here while the server runs, as above.)
            self._batch = _native.Batch()
            server.set_batch(self._batch, self.application_connections, self._application_bytes_headers)
        if self._persistent:
            return await self._start_persistent(server)
        if self._opened is not None:
            self._opened(self)
        try:
            self._native = _new_runtime(list(c.shard_cpus), server, c.reactor_backend, c.same_thread)
            self.notification_fd = self._native.fd()
            self._loop.add_reader(self.notification_fd, self._drain)
            self._reader_registered = True
            if self._same_thread:
                self._loop.add_reader(self._native.reactor_fd(), self._pump)
                self._reactor_fd = self._native.reactor_fd()
            await self._ready
            self._serving_applications()
            return self
        except Exception:
            # Registration can fail, so cleanup cannot require a working reader.
            if self._native is not None:
                self._remove_readers()
                # The same-thread shard starts and stops only while polled.
                poll = self._native.poll if self._same_thread else (lambda: None)
                while self._native.stats()["state"] == 0:
                    poll()
                    await asyncio.sleep(.001)
                if self._native.stats()["state"] == 1:
                    self._native.stop()
                while self._native.stats()["state"] < 3:
                    poll()
                    await asyncio.sleep(.001)
                await _off_loop(self._native.join)
                self._native.close_fd()
            raise

    async def _start_persistent(self, server):
        runtime, created = _persistent_runtime(self.config)
        self._native = runtime
        self.notification_fd = runtime.fd()
        self._loop.add_reader(self.notification_fd, self._drain)
        self._reader_registered = True
        try:
            if self._same_thread:
                self._loop.add_reader(runtime.reactor_fd(), self._pump)
                self._reactor_fd = runtime.reactor_fd()
                # Not a thread that has ended: _off_loop's may get its id.
                runtime.poll_here()
            if created:
                await self._ready  # the runtime reports running through the notification fd
            if self._opened is not None:
                self._opened(self)
            starting = _off_loop(runtime.start_server, server)
            while not starting.done():
                try:
                    await asyncio.shield(starting)
                except asyncio.CancelledError:
                    # asyncio.run() cancels this task too as its main one ends.
                    # The start goes on, on its thread, and only that can end
                    # it: open() closes the server that it leaves.
                    continue
            self._server_generation = starting.result()
        except BaseException:
            self._remove_readers()
            raise
        if not self._ready.done():
            self._ready.set_result(None)
        self._serving_applications()
        return self

    def _serving_applications(self):
        """A handler that settles its requests (application_settles) may have
        the native finish settle them for it, as _application_finished would,
        while this Engine serves (until _close or abandon)."""
        if self._application_settles:
            _native.set_application_state(
                self, self._application_tasks, self._application_inbound, self._application_timeouts,
                self._application_lost, self._application_terminal, self._application_returns,
                self._decision_stats, self._call_soon)

    def _queue_application(self, request_id, shard, status, body=b"", headers=()):
        self._queue_application_result(request_id, shard, (status, body, headers))

    def _queue_application_result(self, request_id, shard, result):
        if request_id in self._application_terminal:
            return
        self._application_returns.append((request_id, shard, *result))
        if not self._application_flush_scheduled:
            self._application_flush_scheduled = True
            self._call_soon(self._flush_application)

    async def receive(self, request_id, limited=True):
        """The next piece of a request body that is still arriving, or None at its
        end. limited: a chunked body past max_body_bytes raises BodyError 413
        (otherwise, for a stream handler, it is read on)."""
        inbound = self._application_inbound.get(request_id)
        if inbound is None:
            return None
        while True:
            while not inbound.chunks and not inbound.ended and inbound.error is None:
                inbound.waiter = self._loop.create_future()
                try:
                    await inbound.waiter
                finally:
                    inbound.waiter = None
            if not inbound.chunks or inbound.chunks[0] is not _OVER_LIMIT:
                break
            inbound.chunks.popleft()
            if limited:
                raise BodyError(413, "Request body exceeds the size limit")
        if inbound.chunks:
            data = inbound.chunks.popleft()
            # The shard sends at most body_window_bytes ahead of what was read.
            self._queue_stream_item((request_id, inbound.shard, 0, b"", (), BODY_READ, len(data)))
            return data
        if inbound.error is not None:
            raise BodyError(*inbound.error)
        return None

    def timed_out(self, request_id):
        """Whether the host reported the response deadline of this request."""
        return request_id in self._application_timeouts

    def lost(self, request_id):
        """Whether the host reported that this request's peer left."""
        return request_id in self._application_lost

    async def stream_send(self, request_id, shard, kind, body, status=0, headers=(), length=-1):
        """Queue one piece of a streamed application response.

        STREAM_START carries the status, encoded headers and the application's
        Content-Length (or -1); later pieces carry data. Waits while more than
        STREAM_WINDOW bytes are queued but not yet written by the shard.
        """
        stream = self._application_streams.get(request_id)
        if stream is None:
            stream = self._application_streams[request_id] = _ApplicationStream()
        # A start's kind may carry its CORS policy in the high bits.
        self._queue_stream_item((request_id, shard, status, body, headers, kind, length)
                                if kind & 0xff == STREAM_START else (request_id, shard, 0, body, (), kind))
        stream.unacked += len(body)
        if kind == STREAM_END:
            self._close_stream(request_id)  # another task may wait below
            return
        while stream.unacked > STREAM_WINDOW:
            # One future for every task that waits here; none of them cancels it.
            if stream.waiter is None or stream.waiter.done():
                stream.waiter = self._loop.create_future()
            await asyncio.shield(stream.waiter)

    def stream_write(self, request_id, shard, body):
        """Queue stream data without waiting for the window (a transport's
        synchronous write); stream_send's waits still count it."""
        stream = self._application_streams.get(request_id)
        if stream is None:
            return
        self._queue_stream_item((request_id, shard, 0, body, (), STREAM_DATA))
        stream.unacked += len(body)

    def stream_end(self, request_id, shard):
        """End a stream without waiting (a transport's synchronous close)."""
        if self._close_stream(request_id):
            self._queue_stream_item((request_id, shard, 0, b"", (), STREAM_END))

    def _close_stream(self, request_id):
        """Forget a stream that takes no more data; a stream_send that waits
        for its peer waits no more. Whether there was one."""
        stream = self._application_streams.pop(request_id, None)
        if stream is None:
            return False
        stream.unacked = 0
        if stream.waiter is not None and not stream.waiter.done():
            stream.waiter.set_result(None)
        return True

    def open_tunnel(self, request_id, protocol):
        """Deliver the peer's bytes after a 101 to `protocol` (data_received,
        eof_received, connection_lost), from the next drained event on."""
        self._application_tunnels[request_id] = protocol

    def tunnel(self, request_id):
        """The protocol open_tunnel registered for the request, or None."""
        return self._application_tunnels.get(request_id)

    def pause_tunnel(self, request_id, shard, paused):
        """Stop (or restart) the shard reading the tunnel's peer."""
        if request_id in self._application_tunnels:
            self._queue_stream_item((request_id, shard, 0, b"", (),
                                     TUNNEL_PAUSE if paused else TUNNEL_RESUME))

    def _tunnel_ended(self, request_id):
        protocol = self._application_tunnels.get(request_id)
        if protocol is not None:  # else lost meanwhile
            protocol.eof_received()

    def _tunnel_lost(self, request_id):
        protocol = self._application_tunnels.pop(request_id, None)
        if protocol is not None:
            self._close_stream(request_id)
            protocol.connection_lost(None)

    def stream_file(self, request_id, shard, path, offset, length, chunk_size):
        """Write `length` bytes of the file at `path` from `offset` into an open
        stream (STREAM_FILE): the shard reads them and frames each chunk_size
        piece as a separate write. Returns a future of the bytes written; OSError
        when the shard cannot read the file."""
        stream = self._application_streams.get(request_id)
        if stream is None or stream.file is not None:
            raise RuntimeError("the stream is not open for a file")
        path = os.fspath(path)
        encoded = _file_path(path)
        future = self._loop.create_future()
        stream.file = future, path
        body = b"%d %d %d %s" % (offset, length, chunk_size, encoded)
        self._queue_stream_item((request_id, shard, 0, body, (), STREAM_FILE))
        return future

    def file_stat(self, path):
        """os.stat(path), run on a native shard: a future of an os.stat_result."""
        return self._file_operation(FILE_STAT, path, 0, -1)

    def file_read(self, path, offset=0, length=-1):
        """`length` bytes of the file at `path` from `offset` (-1: to the end),
        read on a native shard: a future of bytes. OSError as open() and read()
        raise it (a directory: IsADirectoryError)."""
        return self._file_operation(FILE_READ, path, offset, length)

    def file_open_stat(self, path):
        """open(path, "rb") and os.fstat of it, on a native shard: a future of an
        os.stat_result; OSError as open() raises it."""
        return self._file_operation(FILE_OPEN, path, 0, 0)

    def _file_operation(self, operation, path, offset, length):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Engine belongs to a different event loop")
        if self._closed:
            raise RuntimeError("Engine is closing or closed")
        path = os.fspath(path)
        encoded = _file_path(path)
        self._file_operations += 1
        file_id = next(_file_ids)
        future = self._loop.create_future()
        self._native.submit_file(file_id, operation, encoded, offset, length)
        self._files[file_id] = future, operation, path
        return future

    def _drain_files(self):
        for file_id, value, error in self._native.drain_files(self.config.completion_batch):
            mine = self._files.pop(file_id, None)
            if mine is None:  # an earlier Engine's
                continue
            future, operation, path = mine
            if future.done():
                continue
            if error:
                future.set_exception(OSError(error, os.strerror(error), path))
            else:
                future.set_result(value if operation == FILE_READ else _stat_result(value))

    def stream_abort(self, request_id, shard):
        """End a streamed response that cannot be completed; the shard closes
        the connection without terminating the response."""
        self._close_stream(request_id)
        self._queue_stream_item((request_id, shard, 0, b"", (), STREAM_ABORT))

    def _queue_stream_item(self, item):
        if self._inline:
            # During the shard's direct call for this request, its answer is to
            # follow the pieces through the queue.
            _native.inline_streamed(item[0])
        elif self._batch is not None:
            self._batch_streams.add(item[0])
        self._application_returns.append(item)
        if not self._application_flush_scheduled:
            self._application_flush_scheduled = True
            self._call_soon(self._flush_application)

    def _flush_application(self):
        self._application_flush_scheduled = False
        batches = self._batch is not None and self._reactor_fd >= 0
        if self._undelivered and self._application_returns:
            # Before the answers here: some are for requests of the batch.
            self._deliver()
        elif batches:
            self._native.deliver(False)  # the answers that came after their batches
        if self._application_returns:
            # The list stays one object: the native finish appends to it (see
            # _serving_applications).
            batch = self._application_returns.copy()
            self._application_returns.clear()
            self._batch_streams.clear()
            # User-field validation is per response at the native boundary.
            # One bad reply becomes an empty 500 without dropping its siblings.
            # The framework host writes HTTP/1.1 itself, including 204/304.
            invalid = self._native.resolve_http_responses_checked(
                batch, self.config.server.max_response_bytes,
                bytes_headers=self._application_bytes_headers,
                no_body_statuses=self.config.server.application_dispatch_all)
            self._decision_stats["python_application_errors"] += invalid
            if self._same_thread and self._reactor_fd >= 0:
                # Write the responses now; the requests that come with that wait
                # for the round that is due.
                if self._batch_due and not self._closed:
                    self._native.turn()
                else:
                    self._pump()
        elif batches:
            self._pump()  # the requests that came with those answered

    def _deliver(self):
        """The connections of the batch go on: the answers are written together,
        and requests without one yet are answered after it."""
        self._undelivered = False
        self._native.deliver(True)

    def _schedule_batch(self):
        """Python's next round comes after a turn of the loop: one, however many
        ask for it. Until then nothing else starts requests (see _pump): the
        loop has its turn after completion_batch of them, or batch_time."""
        if not self._batch_due:
            self._batch_due = True
            self._call_soon(self._deliver_batch)

    def _deliver_batch(self):
        self._batch_due = False
        if self._reactor_fd >= 0:
            self._pump()

    def _inline_outcome(self, request_id, shard, request, answer, error, streamed):
        """The rest of the shard's direct call for a complete request to a plain
        function handler (see open; the call itself is _native's inline_call,
        which answers a 3- or 5-tuple itself): what the handler returned or
        raised, and whether it streamed pieces of its response meanwhile. The
        answer, or None when it comes later."""
        # In a direct call an awaitable answer's Task starts with the next turn
        # of the loop, with the queue's other work, rather than in the call.
        result = self._plain_answer(request_id, shard, request, answer, error, eager=False)
        if streamed and result is not None:
            # The answer follows the streamed pieces through the queue.
            self._queue_application_result(request_id, shard, result)
            return None
        return result

    def _serve_now(self, request_id, shard, request, handler):
        """_serve_application for a plain function handler: called at once, in
        a copy of the context as a Task would run it, and its answer queued
        without a Task; an awaitable answer is awaited in one as before."""
        try:
            answer = contextvars.copy_context().run(handler, request)
        except BaseException as error:
            result = self._plain_answer(request_id, shard, request, None, error)
        else:
            result = self._plain_answer(request_id, shard, request, answer, None)
        if result is not None:
            self._queue_application_result(request_id, shard, result)

    def _plain_answer(self, request_id, shard, request, answer, error, eager=True):
        """What a plain function handler's call came to, its answer or what it
        raised (`error`): the result to send, or None when it comes later (the
        handler streamed its response, or answered with an awaitable, now
        awaited in a Task that starts at once when `eager`)."""
        stats = self._decision_stats
        result = (500, b"", ())
        try:
            if error is not None:
                raise error
            if type(answer) is not tuple and answer is not None and inspect.isawaitable(answer):
                self._start_application(request_id, shard, request, lambda _: answer, eager=eager)
                return None
            stats["python_application_started"] += 1
            if answer is None:
                result = answer  # the handler streamed its response
            elif len(answer) == 3:
                status, body, headers = answer
                result = (status, body, headers)
            else:
                status, body, headers, kind, length = answer
                result = (status, body, headers, kind, length)
        except TimeoutError:
            stats["python_application_started"] += 1
            result = (504, b"", ())
        except Exception:
            stats["python_application_started"] += 1
            stats["python_application_errors"] += 1
            result = (500, b"", ())
        except BaseException:
            stats["python_application_started"] += 1
            stats["python_application_errors"] += 1
            raise
        stats["python_application_finished"] += 1
        return result

    async def _serve_application(self, request_id, shard, request, handler):
        """Queue a complete owned response while the Task still owns its wrapper."""
        result = (500, b"", ())
        try:
            # The deadline is owned natively: the shard starts decision_timeout_ms
            # when it publishes the request (before this Task exists), then sends
            # application_timeout, which cancels this Task for the handler to
            # answer; without an answer it replies 503 and sends application_done.
            answer = handler(request)
            if type(answer) is CoroutineType or (type(answer) is not tuple
                                                 and inspect.isawaitable(answer)):
                answer = await answer
            if type(answer) is tuple and (len(answer) == 3 or len(answer) == 5):
                result = answer  # what the unpacking below would rebuild
            elif answer is None:
                result = answer  # the handler streamed its response
            elif len(answer) == 3:
                # Preserve the legacy Engine handler's tuple-unpacking API.
                status, body, headers = answer
                result = (status, body, headers)
            else:  # plus the decision kind and a HEAD response's Content-Length
                status, body, headers, kind, length = answer
                result = (status, body, headers, kind, length)
        except BaseException as error:
            result = self._application_error(request_id, error)
        finally:
            self._application_finished(request_id, shard, result, request)

    def _application_error(self, request_id, error):
        """The answer for a request whose handler raised `error`; what is
        neither an Exception nor a cancellation is counted and raised again."""
        if isinstance(error, asyncio.CancelledError):
            # The response deadline (application_timeout) or a cancellation.
            return (504 if request_id in self._application_timeouts else 503, b"", ())
        if isinstance(error, TimeoutError):  # Raised by the handler itself.
            return (504, b"", ())
        self._decision_stats["python_application_errors"] += 1
        if isinstance(error, Exception):
            return (500, b"", ())
        raise error

    def _application_finished(self, request_id, shard, result, request=None):
        """A served request's bookkeeping, and its answer queued (None: the
        handler streamed its response), or kept with the connection when that
        waits for `request` in its slot (same-thread mode)."""
        # The coroutine owns its bookkeeping, so no per-Task done callback is
        # scheduled. A Task cancelled before its first step never runs this;
        # _reap_unstarted_application covers that case where it is cancelled.
        # (An eager Task that finishes in its first step is not registered yet.)
        if self._application_tasks:
            self._application_tasks.pop(request_id, None)
        if self._application_inbound:
            self._application_inbound.pop(request_id, None)
        if self._application_timeouts:
            self._application_timeouts.discard(request_id)
        if self._application_lost:
            self._application_lost.discard(request_id)
        terminal = self._application_terminal
        if terminal and request_id in terminal:
            terminal.discard(request_id)  # already answered natively
        elif result is not None:
            if request is not None and request_id not in self._batch_streams and (kept := request.answer(result)):
                flush = kept == _native.ANSWERED_FLUSH
            else:
                # _queue_application_result, inlined on this per-request path.
                self._application_returns.append((request_id, shard, *result))
                flush = True
            if flush and not self._application_flush_scheduled:
                self._application_flush_scheduled = True
                self._call_soon(self._flush_application)
        self._decision_stats["python_application_finished"] += 1

    def _lose_application(self, request_id):
        entry = self._application_tasks.get(request_id)
        if entry is not None:
            self._application_lost.add(request_id)
            entry[0].cancel()
            self._reap_unstarted_application(request_id)

    def _reap_unstarted_application(self, request_id):
        """Finish a registered Task whose coroutine body never ran (its finally won't)."""
        entry = self._application_tasks.get(request_id)
        if entry is None:
            return
        task, shard = entry
        if not task.done() and inspect.getcoroutinestate(task.get_coro()) != inspect.CORO_CREATED:
            return  # Started: its own finally completes the bookkeeping.
        del self._application_tasks[request_id]
        self._decision_stats["python_application_finished"] += 1
        if request_id in self._application_terminal:
            self._application_terminal.discard(request_id)
        else:
            self._decision_stats["python_application_errors"] += 1
            self._queue_application(request_id, shard, 503)

    def _application_event(self, values):
        request = None
        handler = self._application_handler
        if len(values) == 3:
            request_id, shard, request = values
        elif len(values) == 4:
            request_id, shard, request, marker = values
            if marker == "more":  # the body is still arriving
                self._application_inbound[request_id] = _Inbound(shard)
            else:  # a protocol error, without a request
                handler = self._application_error_handler
                if handler is None:
                    self._queue_application(request_id, shard, int(request.error.split(":", 1)[0]))
                    return
        else:
            request_id, shard, method, route, size, body, parameter, parent = values[:8]
            if route == "application_data":
                tunnel = self._application_tunnels.get(parent)
                if tunnel is not None:
                    if body:
                        tunnel.data_received(body)
                    if parameter == "end":
                        # In a turn of its own, as an asyncio transport reads
                        # the end: the handler first has the messages that
                        # came with it, and can still answer them.
                        self._call_soon(self._tunnel_ended, parent)
                    elif parameter == "lost":
                        self._tunnel_lost(parent)
                    return
                inbound = self._application_inbound.get(parent)
                if inbound is not None:
                    if body:
                        inbound.chunks.append(body)
                    if parameter == "end":
                        inbound.ended = True
                    elif parameter == "over":
                        inbound.chunks.append(_OVER_LIMIT)
                    elif parameter.startswith("error:"):
                        status, message = parameter[6:].split(":", 1)
                        inbound.error = (int(status), message)
                    waiter = inbound.waiter
                    if waiter is not None and not waiter.done():
                        waiter.set_result(None)
                return
            if route == "application_written":
                stream = self._application_streams.get(parent)
                if stream is not None:
                    stream.unacked -= size
                    waiter = stream.waiter
                    if waiter is not None and stream.unacked <= STREAM_WINDOW and not waiter.done():
                        waiter.set_result(None)
                return
            if route == "application_file":
                stream = self._application_streams.get(parent)
                if stream is not None and stream.file is not None:
                    (future, path), stream.file = stream.file, None
                    if not future.done():
                        if parameter.startswith("error:"):
                            code = int(parameter[6:].split(":", 1)[0])
                            future.set_exception(OSError(code, os.strerror(code), path))
                        else:
                            future.set_result(size)
                return
            if route == "application_lost":
                # The peer left; size is the connection's key. Its state is
                # marked lost (False: created later, as lost) before the
                # cancellation, as the asyncio server's connection_lost does.
                connections = self.application_connections
                state = connections.get(size)
                if state:
                    _connection_lost(state)
                elif size in connections:
                    connections[size] = False
                if parent in self._application_tasks:
                    # Cancelled after the handler's first step, as the asyncio server's
                    # connection_lost lands on a running handler: a request that
                    # arrived with the peer's FIN (both in one drain) is still
                    # started, and answered with RequestCancelled.
                    self._call_soon(self._lose_application, parent)
                return
            if route == "application_timeout":
                entry = self._application_tasks.get(parent)
                if entry is not None:
                    self._application_timeouts.add(parent)
                    entry[0].cancel()
                    self._reap_unstarted_application(parent)
                return
            if route == "application_done":
                if self._application_tunnels:
                    self._tunnel_lost(parent)
                entry = self._application_tasks.get(parent)
                if entry is not None:
                    self._application_terminal.add(parent)
                    entry[0].cancel()
                    self._reap_unstarted_application(parent)
                return
            if route == "application_notice":
                self._log_limit(parameter, size)
                return
            return  # no other event reaches Python
        if self._closed or handler is None:
            if self._application_inbound:
                self._application_inbound.pop(request_id, None)
            self._queue_application(request_id, shard, 503)
            return
        if len(values) == 3 and self._application_handler_sync and handler is self._application_handler:
            self._serve_now(request_id, shard, request, handler)
            return
        self._start_application(request_id, shard, request, handler)

    def _log_limit(self, limit, count):
        """The host ran into a limit, `count` times since it last said so (it
        does at most once a minute for each limit)."""
        server = self.config.server
        if limit == "descriptors":
            message = ("New connections wait to be accepted: the process has nearly used up its "
                       "file descriptors (limit %d, RLIMIT_NOFILE). They are accepted as others "
                       "close, idle ones being closed for them; raise the limit (ulimit -n, "
                       "LimitNOFILE in systemd) for more")
            args = (resource.getrlimit(resource.RLIMIT_NOFILE)[0],)
        elif limit == "memory":
            message = ("Refusing requests with 503: those in flight take up the memory that "
                       "NATIVE_MAX_MEMORY allows (%d bytes). Refused since the last such warning: %d")
            args = (server.max_bytes, count)
        else:
            message = ("Refusing requests with 503: as many are in flight as NATIVE_MAX_REQUESTS "
                       "allows (%d). Refused since the last such warning: %d")
            args = (server.max_requests, count)
        error_logger.warning(message, *args)

    def _start_application(self, request_id, shard, request, handler, eager=True):
        """A Task running _serve_application for the request (or the handler
        alone when it settles the request itself; see open)."""
        try:
            if self._application_settles and handler is self._application_handler:
                coroutine = handler(request, self, request_id, shard)
            else:
                coroutine = self._serve_application(request_id, shard, request, handler)
            try:
                if eager and self._same_thread and self._loop.get_task_factory() is None:
                    # Started at once: a handler that does not suspend answers
                    # in this drain, without a turn of the loop. (Not with
                    # shard threads: answering sooner makes their batches,
                    # and what each costs, smaller.)
                    task = asyncio.Task(coroutine, loop=self._loop, eager_start=True)
                else:
                    task = self._loop.create_task(coroutine)
            except BaseException:
                coroutine.close()
                raise
            self._decision_stats["python_application_started"] += 1
            # Eager task factories may finish the coroutine, and its bookkeeping,
            # before create_task returns; only a pending Task is registered.
            if not task.done():
                self._register_application(task, request_id, shard)
        except Exception:
            self._application_not_started(request_id, shard)

    def _register_application(self, task, request_id, shard):
        self._application_tasks[request_id] = (task, shard)
        if task.cancelling():
            # A task factory cancelled it before its first step: its body
            # will never run, so answer as soon as the cancellation lands.
            task.add_done_callback(lambda _, rid=request_id: self._reap_unstarted_application(rid))

    def _application_not_started(self, request_id, shard):
        if self._application_inbound:
            self._application_inbound.pop(request_id, None)
        self._decision_stats["python_application_errors"] += 1
        self._queue_application(request_id, shard, 500)

    def _drain(self):
        self._native.clear_notification()
        if self._files:
            self._drain_files()
        if self._same_thread:
            self._pump()  # also what other threads posted to the shard
        else:
            self._take_requests()
        status = self._native.stats()
        if status["state"] == 1 and not self._ready.done():
            self._ready.set_result(None)
        if status["state"] == 4 and not self._ready.done():
            self._ready.set_exception(RuntimeError(status["error"]))
        if status["state"] >= 3 and not self._stopped.done():
            self._stopped.set_result(None)

    def _take_requests(self):
        event, start = self._application_event, self._start_application
        handler = self._application_handler
        # A complete request for a coroutine handler, the usual event, is
        # started here as _application_event would start it.
        coroutine_handler = handler is not None and not self._application_handler_sync
        # In the same-thread mode the Task of a handler that settles its requests
        # is made here, as _start_application makes it, without a call per request.
        settling = coroutine_handler and self._application_settles and self._same_thread
        loop, task_type, stats = self._loop, asyncio.Task, self._decision_stats
        for values in self._native.drain_requests_owned(self.config.completion_batch,
                                                        self.application_connections):
            if coroutine_handler and len(values) == 3 and not self._closed:
                if settling and loop.get_task_factory() is None:
                    request_id, shard, request = values
                    try:
                        coroutine = handler(request, self, request_id, shard)
                        try:
                            task = task_type(coroutine, loop=loop, eager_start=True)
                        except BaseException:
                            coroutine.close()
                            raise
                        stats["python_application_started"] += 1
                        if not task.done():
                            self._register_application(task, request_id, shard)
                    except Exception:
                        self._application_not_started(request_id, shard)
                else:
                    start(*values, handler)
            else:
                event(values)
        # Not while the server starts: it takes no answers yet (its start
        # notifies this loop once more).
        if self._batch and self._native.serving():
            self._undelivered = True
            self._schedule_batch()
            if self._closed:
                self._batch.refuse(self._native)
            else:
                # (_deliver_batch comes back for those past the limit.)
                self._batch.run(self, handler, loop, task_type if loop.get_task_factory() is None
                                else _factory_task, stats, self.config.completion_batch, self.config.batch_time)

    def _pump(self):
        """Same-thread mode: run the shard's ready work, then take what it
        published. With batches the native rounds do both (Batch.pump), for
        all but what they leave here. While _deliver_batch is due it is left
        to that (the reactor stays readable, the loop does not wait)."""
        if self._batch_due and not self._closed:
            return
        if self._undelivered:
            self._deliver()
        batch, loop = self._batch, self._loop
        if batch is None or self._closed:
            self._native.poll()
            return self._take_requests()
        self._undelivered = True  # while they run (see _queue_stream_item)
        left = _native.UNANSWERED  # also when an exception ends it
        try:
            left = batch.pump(self._native, self, self._application_handler, loop,
                              asyncio.Task if loop.get_task_factory() is None else _factory_task,
                              self._decision_stats, self.config.completion_batch, self.config.batch_time)
        finally:
            if left & _native.UNANSWERED:
                # After a turn of the loop, in which more of them may finish;
                # also for those past the limit, and those that came with the
                # ones answered.
                self._schedule_batch()
            else:
                self._undelivered = False
        if left & _native.QUEUED:
            self._take_requests()

    def _remove_readers(self):
        if self._reader_registered:
            self._loop.remove_reader(self.notification_fd)
            self._reader_registered = False
        if self._reactor_fd >= 0:
            self._loop.remove_reader(self._reactor_fd)
            self._reactor_fd = -1

    def stats(self):
        return self._native.stats()

    def shards(self):
        return self._native.shards()

    def server_stats(self):
        return (self._native.server_stats() | self._decision_stats |
                {"python_application_active": len(self._application_tasks)})

    def _cancel_applications(self):
        """Cancel every running request handler as the server stops. Their
        requests are terminal first: the stop cuts them off without an answer,
        as the asyncio server does, whatever the cancelled handler returns
        (an answer still crossing to a shard as it stops would otherwise race
        the shard's closing of unanswered requests: sometimes a 503, sometimes
        a bare close). A proxy can then send an idempotent request to another
        worker."""
        self._application_terminal.update(self._application_tasks)
        tasks = tuple(task for task, _ in self._application_tasks.values())
        for task in tasks:
            task.cancel()
        return tasks

    def _reap_applications(self):
        for request_id in tuple(self._application_tasks):
            self._reap_unstarted_application(request_id)

    async def _finish_cancelled(self, tasks):
        """Wait up to _CANCELLED_WAIT for cancelled Tasks. A handler that ignores
        its cancellation is left running; its late answer is dropped."""
        if not tasks:
            return
        await asyncio.wait((asyncio.gather(*tasks, return_exceptions=True),),
                           timeout=_CANCELLED_WAIT)
        stuck = 0
        for request_id, (task, _) in tuple(self._application_tasks.items()):
            if task in tasks and not task.done():
                del self._application_tasks[request_id]
                self._application_terminal.add(request_id)
                stuck += 1
        if stuck:
            error_logger.warning(
                "%d request handler(s) kept running after being cancelled; "
                "the server stops without them", stuck)

    async def _close(self):
        await self._finish_cancelled(self._cancel_applications())
        self._reap_applications()
        self._flush_application()
        # After abandon() the runtime (its notification fd, queue and connection
        # registry) may serve another Engine: this one's server already stopped.
        if not self._abandoned:
            if self._persistent:
                # Stop only this Engine's network server; the shared runtime keeps running.
                await _off_loop(self._native.stop_server, self._server_generation)
            else:
                self._native.stop()
                await self._stopped
            while self._native.server_stats().get("queued_decisions", 0):
                self._drain()
                await self._finish_cancelled(self._cancel_applications())
                self._reap_applications()
                self._flush_application()
            self._remove_readers()
            self._release_connections()
        # The server stopped: every tunnel is gone; file results are no longer drained.
        for request_id in tuple(self._application_tunnels):
            self._tunnel_lost(request_id)
        for future, _, _ in self._files.values():
            if not future.done():
                future.set_exception(RuntimeError("the native host stopped"))
        self._files.clear()
        if not self._persistent:
            await _off_loop(self._native.join)
            self._native.close_fd()
        _native.clear_application_state(self)

    def set_cors(self, table):
        """The CORS table (ServerConfig.cors) from the next response on, also
        while the server starts: it shares that of its configuration."""
        self._server_config.cors = table

    def abandon(self):
        """Stop a persistent Engine's network server without its event loop, when
        aclose can no longer run (e.g. the loop was interrupted). Python tasks of
        this Engine are not awaited; the shared runtime stays usable."""
        if self.closed:
            return
        self._closed = True
        _native.clear_application_state(self)
        try:
            self._remove_readers()
        except Exception:
            pass  # the loop may already be closed
        self._reader_registered, self._reactor_fd = False, -1
        if self._persistent:
            if self._same_thread and not self._loop.is_running():
                self._native.poll_here()  # its loop, maybe another thread's, does no longer
            self._native.stop_server(self._server_generation)
            self._abandoned = True
            self._release_connections()

    def _release_connections(self):
        """The server stopped: every connection is gone."""
        for state in tuple(self.application_connections.values()):
            if state:  # None or False: no state was created for it
                _connection_lost(state)
        self.application_connections.clear()

    @property
    def closed(self):
        """Whether its server has stopped (aclose, or abandon)."""
        return self._abandoned or (self._close_task is not None and self._close_task.done()
                                   and not self._close_task.cancelled())

    async def drain_applications(self, timeout):
        """A graceful stop, as the asyncio server's within GRACEFUL_SHUTDOWN_TIMEOUT: the
        server accepts no more connections and closes idle ones (the others
        after their response); requests keep being served for up to `timeout`
        seconds, until no request runs and no connection is open (a response
        is still being written) or on its way to its shard (accepted before
        the stop). aclose then cancels and cuts off the rest."""
        deadline = self._loop.time() + timeout
        if not self._draining and not self._closed and not self._abandoned:
            self._draining = True
            await _off_loop(self._native.drain_server, self._server_generation)
        while (self._application_tasks or self._native.server_stats().get("connections_assigned", 0)) \
                and self._loop.time() < deadline:
            await asyncio.sleep(0.01)

    async def aclose(self):
        if self._close_task is None:
            self._closed = True
            self._close_task = self._loop.create_task(self._close())
        await asyncio.shield(self._close_task)
