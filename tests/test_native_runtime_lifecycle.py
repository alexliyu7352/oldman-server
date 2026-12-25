"""The native runtime's own lifecycle, used directly (the Engine interface):
each case runs in a process of its own, as a process starts one runtime."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_http import free_port

ROOT = Path(__file__).resolve().parents[1]

START = textwrap.dedent('''
    import os, select, sys, time
    from oldman_server.native import _native as n
    cpus = sorted(os.sched_getaffinity(0))

    def ready(runtime):
        fd = runtime.fd()
        while runtime.stats()["state"] == 0:
            select.select([fd], [], [], 1)
            runtime.clear_notification()
        assert runtime.stats()["state"] == 1, runtime.stats()
        return fd

    def readable(fd, timeout):
        return bool(select.select([fd], [], [], timeout)[0])
''')


def run(script, *args, timeout=30, **environment):
    try:
        done = subprocess.run([sys.executable, "-W", "ignore", "-c", START + textwrap.dedent(script),
                               *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, **environment})
    except subprocess.TimeoutExpired as expired:
        pytest.fail(f"hung: {expired.stdout!r} {expired.stderr!r}")
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_a_wake_is_not_lost_after_a_server_that_did_not_coalesce():
    # notify_pending was cleared only while the current server coalesced
    # notifications: coalescing, then plain, then coalescing again left it
    # set, and the third server's first completion woke nobody. A file
    # operation's result is such a completion.
    out = run('''
        def config(coalesce):
            config = n.ServerConfig()
            config.coalesce_notifications = coalesce
            return config

        runtime = n.Runtime([cpus[-1]], config(True), "epoll")
        fd = ready(runtime)
        runtime.clear_notification()
        runtime.submit_file(1, 0, sys.executable, 0, -1)  # a file_stat
        assert readable(fd, 5)
        generation = runtime.start_server(config(False))
        runtime.clear_notification()
        assert len(runtime.drain_files(16)) == 1
        runtime.stop_server(generation)
        generation = runtime.start_server(config(True))
        runtime.submit_file(2, 0, sys.executable, 0, -1)
        print("woke", readable(fd, 2))
        runtime.clear_notification()
        runtime.stop_server(generation)
        runtime.stop()
        while runtime.stats()["state"] < 3:
            readable(fd, 0.1)
            runtime.clear_notification()
        runtime.join()
        runtime.close_fd()
    ''')
    assert "woke True" in out


@pytest.mark.parametrize("mode", ["plain", "threads"])
def test_a_forked_child_leaves_the_inherited_runtime_alone(mode):
    # A child forked after the runtime started destroyed its copy: joining
    # the parent's threads hung it.
    out = run('''
        import threading
        mode = sys.argv[1]
        runtime = n.Runtime([cpus[-1]], n.ServerConfig(), "epoll")
        fd = ready(runtime)
        pid = os.fork()
        if pid == 0:
            if mode == "threads":  # a new thread may reuse a parent thread's descriptor
                for _ in range(4):
                    threading.Thread(target=time.sleep, args=(3,), daemon=True).start()
            del runtime
            os._exit(0)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                print("child", os.waitstatus_to_exitcode(status))
                break
            time.sleep(0.05)
        else:
            print("child hung")
            os.kill(pid, 9)
            os.waitpid(pid, 0)
        runtime.stop()
        while runtime.stats()["state"] < 3:
            readable(fd, 0.1)
            runtime.clear_notification()
        runtime.join()
        runtime.close_fd()
    ''', mode)
    assert "child 0" in out, out


SAME_THREAD = '''
    import socket

    def pump(runtime, timeout):
        # The poller's turn (what the Engine does): either descriptor, then poll.
        select.select([runtime.fd(), runtime.reactor_fd()], [], [], timeout)
        runtime.clear_notification()
        runtime.poll()

    def until(runtime, state):
        deadline = time.monotonic() + 10
        while runtime.stats()["state"] < state and time.monotonic() < deadline:
            pump(runtime, 0.1)
        assert runtime.stats()["state"] >= state, runtime.stats()

    def server_config():
        config = n.ServerConfig()
        config.application_dispatch_all = True
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            config.http_port = probe.getsockname()[1]
        return config
'''


def run_same_thread(script):
    return run(textwrap.dedent(SAME_THREAD) + textwrap.dedent(script))


def test_a_same_thread_runtime_runs_while_its_thread_polls_it():
    # No shard thread: the control thread's start and stop of the server
    # reach the shard through the notification, and happen only as the
    # thread that made the runtime polls it.
    out = run_same_thread('''
        threads = len(os.listdir("/proc/self/task"))
        config = server_config()
        runtime = n.Runtime([cpus[-1]], config, "epoll", True)
        assert runtime.reactor_fd() >= 0 and runtime.shards() == []
        until(runtime, 1)
        with socket.create_connection(("127.0.0.1", config.http_port), timeout=5):
            pass
        # The control thread and the file threads; none for a shard.
        print("threads", len(os.listdir("/proc/self/task")) - threads)
        runtime.stop()
        until(runtime, 3)
        runtime.join()
        runtime.close_fd()
        print("stopped")
    ''')
    assert "threads 3" in out and "stopped" in out, out


def test_the_polling_thread_starts_and_stops_a_server_itself():
    # Engine.abandon stops a persistent runtime's server from the thread that
    # polls it, which then runs the shard while it waits instead of hanging.
    out = run_same_thread('''
        runtime = n.Runtime([cpus[-1]], n.ServerConfig(), "epoll", True)
        until(runtime, 1)
        config = server_config()
        generation = runtime.start_server(config)
        with socket.create_connection(("127.0.0.1", config.http_port), timeout=5):
            pass
        runtime.stop_server(generation)
        print("stopped server")
        runtime.stop()
        until(runtime, 3)
        runtime.join()
        runtime.close_fd()
    ''')
    assert "stopped server" in out, out


def test_a_late_answer_reaches_no_request_of_a_server_on_another_thread():
    # The request ids of a same-thread shard counted on per thread: each
    # thread's first request had the same one. (They were also in the memory of
    # a thread that may have ended.)
    out = run('''
        import asyncio, socket, threading, uvloop
        from oldman_server import OldmanServer
        from oldman_server.response import text
        app = OldmanServer("late", configure_logging=False)
        app.config.NATIVE_SAME_THREAD = True
        replaced, asked = threading.Event(), threading.Event()

        @app.get("/first")
        async def first(request):
            await asyncio.to_thread(asked.wait)
            return text("first")

        @app.get("/second")
        async def second(request):
            asked.set()
            await asyncio.sleep(.5)
            return text("second")

        async def ask(path):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            server = await app.create_server("127.0.0.1", port, return_asyncio_server=True)
            if path == "/first":
                await server.startup()
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"GET {path} HTTP/1.1\\r\\nHost: x\\r\\nConnection: close\\r\\n\\r\\n".encode())
            if path == "/first":
                await asyncio.sleep(.2)
                server.server._engine.abandon()
                replaced.set()
                await asyncio.sleep(1.5)
            else:
                print((await reader.read()).split(b"\\r\\n\\r\\n")[-1])
                server.close()
                await server.wait_closed()

        thread = threading.Thread(target=uvloop.run, args=(ask("/first"),))
        thread.start()
        replaced.wait()
        uvloop.run(ask("/second"))
        thread.join()
    ''')
    assert "b'second'" in out, out


@pytest.mark.parametrize("poller", ["its maker", "another thread"])
@pytest.mark.parametrize("call", ["start_server", "drain_server"])
def test_the_polling_thread_stops_the_server_another_thread_is_at(call, poller):
    # The other thread's call waits for the shard, and so for this one, which
    # waited for that call to end: both for ever.
    out = run_same_thread(f'''
        import threading
        runtime = n.Runtime([cpus[-1]], n.ServerConfig(), "epoll", True)

        def scenario():
            until(runtime, 1)
            runtime.poll()  # this thread's from here on
            argument = server_config()
            if "{call}" == "drain_server":
                argument = runtime.start_server(argument)
            other = threading.Thread(target=runtime.{call}, args=(argument,), daemon=True)
            other.start()
            time.sleep(.2)  # it waits for the shard
            if "{call}" == "drain_server":
                runtime.stop_server(argument)
            runtime.stop()
            other.join()
            until(runtime, 3)
            runtime.join()
            runtime.close_fd()
            print("stopped")

        if "{poller}" == "its maker":
            scenario()
        else:
            thread = threading.Thread(target=scenario)
            thread.start()
            thread.join()
    ''')
    assert "stopped" in out, out


SERVED = '''
    import asyncio, socket, threading, uvloop
    from oldman_server import OldmanServer
    from oldman_server.response import text
    app = OldmanServer("cancelled", configure_logging=False)
    app.config.NATIVE_SAME_THREAD = True

    @app.get("/")
    async def answer(request):
        return text("ok")

    async def lifecycle_call():
        # One is under way, on its thread.
        while not any(thread.name == "native-lifecycle" for thread in threading.enumerate()):
            await asyncio.sleep(0)
'''


@pytest.mark.parametrize("on", ["the main thread", "another thread"])
def test_a_start_cancelled_as_the_loop_ends_lets_the_process_exit(on):
    # The server's start comes to wait for the shard when no loop polls it any
    # more: the exit does.
    out = run(textwrap.dedent(SERVED) + textwrap.dedent(f'''
        start_server = n.Runtime.start_server
        n.Runtime.start_server = lambda *args: (time.sleep(.2), start_server(*args))[1]

        async def main():
            start = asyncio.ensure_future(app.create_server("127.0.0.1", {free_port()}, return_asyncio_server=True))
            await lifecycle_call()
            print("ends")

        if "{on}" == "the main thread":
            uvloop.run(main())
        else:
            thread = threading.Thread(target=uvloop.run, args=(main(),))
            thread.start()
            thread.join()
        time.sleep(.4)
    '''))
    assert "ends" in out


@pytest.mark.parametrize("same_thread", [True, False])
def test_a_start_cancelled_as_the_loop_ends_leaves_no_server(same_thread):
    # asyncio.run() cancels every task as its main one ends, also those that
    # look after a cancelled start: nobody stopped its server, which went on
    # with what its Engine had lent it, and the process could start no other.
    out = run(textwrap.dedent(SERVED) + textwrap.dedent(f'''
        app.config.NATIVE_SAME_THREAD = {same_thread}
        app.config.NATIVE_SHARDS = 1
        start_server, first, called = n.Runtime.start_server, {free_port()}, threading.Event()

        def start(*args):
            generation = start_server(*args)
            called.set()
            time.sleep(.2)
            return generation

        async def main():
            n.Runtime.start_server = start
            asyncio.ensure_future(app.create_server("127.0.0.1", first, return_asyncio_server=True))
            while not called.is_set():
                await asyncio.sleep(0)
            n.Runtime.start_server = start_server

        async def again():
            with socket.socket() as probe:
                print("first", probe.connect_ex(("127.0.0.1", first)) and "gone")
            server = await app.create_server("127.0.0.1", {free_port()}, return_asyncio_server=True)
            print("again", type(server.server).__name__)
            server.close()
            await server.wait_closed()

        uvloop.run(main())
        uvloop.run(again())
    '''))
    assert out.split() == ["first", "gone", "again", "NativeServer"], out


@pytest.mark.parametrize("same_thread", [True, False])
@pytest.mark.parametrize("delay", [0, .01])
def test_a_start_cancelled_twice_as_the_loop_ends_leaves_no_server(delay, same_thread):
    # The program cancels the start and its main ends at once: asyncio.run()
    # then cancels what is to undo the start, before it has run at all.
    out = run(textwrap.dedent(SERVED) + textwrap.dedent(f'''
        app.config.NATIVE_SAME_THREAD = {same_thread}
        app.config.NATIVE_SHARDS = 1
        start_server, failed = n.Runtime.start_server, []

        def start(*args):
            time.sleep({delay})
            try:
                return start_server(*args)
            except RuntimeError as error:  # it was given a closed socket
                failed.append(error)
                raise

        n.Runtime.start_server = start

        async def main(port, steps):
            starting = asyncio.ensure_future(app.create_server("127.0.0.1", port, return_asyncio_server=True))
            for _ in range(steps):
                await asyncio.sleep(0)
            starting.cancel()

        async def again():
            server = await app.create_server("127.0.0.1", {free_port()}, return_asyncio_server=True)
            server.close()
            await server.wait_closed()

        uvloop.run(again())
        for steps in range(1, 9):
            uvloop.run(main({free_port()}, steps))
            uvloop.run(again())
        print("failed", failed)
    '''))
    assert out.split() == ["failed", "[]"], out


@pytest.mark.parametrize("call", ["engine._native.drain_server()", "api._native.Batch().refuse(engine._native)"])
def test_one_thread_at_a_time_runs_the_shard(call):
    # A program ends while its server's loop still polls, on another thread:
    # the calls of the exit run the shard as well, and have to wait until that
    # thread is out of it, here out of a function that it calls. So has what
    # refuses the requests of a batch, whose connections the shard may end.
    out = run(f'''
        import asyncio, socket, threading
        from oldman_server.native import engine as api
        inside, port = threading.Event(), {free_port()}

        def handler(request):
            inside.set()
            time.sleep(.5)
            print("answered", flush=True)
            return 200, b"", ()

        async def main():
            global engine
            engine = await api.Engine.open(
                api.Config(shard_cpus=(cpus[-1],), same_thread=True,
                           server=api.ServerConfig(http_port=port, application_dispatch_all=True)),
                application_handler=handler, persistent=True)
            client = socket.create_connection(("127.0.0.1", port))
            client.sendall(b"GET / HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
            await asyncio.sleep(60)

        threading.Thread(target=asyncio.run, args=(main(),), daemon=True).start()
        inside.wait()
        engine._native.poll_here()
        {call}
        print("called", flush=True)
    ''')
    assert out.split() == ["answered", "called"], out


@pytest.mark.parametrize("subinterpreter", [False, True])
def test_an_engine_abandoned_as_it_drains_with_requests_unread(subinterpreter):
    # What a close that is cancelled does.
    # The shard runs while this thread waits without the GIL, and must not hand
    # Python the requests it finds: PyGILState_Check() says that a thread has
    # the GIL, whatever the case, once the process has made a subinterpreter.
    out = run(textwrap.dedent(SERVED) + textwrap.dedent(f'''
        if {subinterpreter}:
            try:
                import _interpreters
            except ImportError:  # Python 3.12
                import _xxsubinterpreters as _interpreters
            made = _interpreters.create()

        async def main():
            loop, port = asyncio.get_running_loop(), {free_port()}
            server = await app.create_server("127.0.0.1", port, return_asyncio_server=True)
            await server.startup()
            clients, request = [], b"GET / HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n"
            for _ in range(40):
                client = socket.create_connection(("127.0.0.1", port))
                client.setblocking(False)
                clients.append(client)
                await loop.sock_sendall(client, request)
                await loop.sock_recv(client, 999)
            server.server.close()
            await lifecycle_call()
            for client in clients:
                client.send(request)
            time.sleep(.1)
            server.server._engine.abandon()
            print("abandoned", flush=True)
            if {subinterpreter}:
                _interpreters.destroy(made)  # Python 3.12 does not end with it

        uvloop.run(main())
    '''))
    assert "abandoned" in out


@pytest.mark.parametrize("backend", ["epoll", "io_uring"])
def test_a_same_thread_runtime_serves_on_either_backend(backend):
    # The poller waits on the reactor's descriptor: the epoll set, or the
    # io_uring ring (where the system allows io_uring; else epoll and why).
    from test_sanic_native_run import io_uring_available
    out = run_same_thread(f'''
        config = server_config()
        runtime = n.Runtime([cpus[-1]], config, "{backend}", True)
        print("fallback", repr(runtime.fallback()), runtime.reactor_fd() >= 0)
        until(runtime, 1)
        with socket.create_connection(("127.0.0.1", config.http_port), timeout=5):
            pass
        runtime.stop()
        until(runtime, 3)
        runtime.join()
        runtime.close_fd()
        print("stopped")
    ''')
    expected = "fallback '' True" if backend == "epoll" or io_uring_available() else "fallback 'io_uring"
    assert expected in out and "stopped" in out, out


@pytest.mark.parametrize("state", ["starting", "serving"])
def test_a_runtime_nobody_stopped_lets_the_process_exit(state):
    # An Engine whose program failed before aclose(), with shard threads. (In
    # the same-thread mode it hangs still: see ~AsioRuntime.)
    out = run('''
        import socket
        config = n.ServerConfig()
        config.application_dispatch_all, config.http_port = True, int(sys.argv[2])
        runtime = n.Runtime([cpus[-1:]] * 2, config, "epoll")
        if sys.argv[1] == "serving":
            ready(runtime)
            client = socket.create_connection(("127.0.0.1", config.http_port), timeout=5)
            client.sendall(b"GET / HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
            assert readable(runtime.fd(), 5)
        print("ends", flush=True)
    ''', state, str(free_port()), timeout=10)
    assert out == "ends\n"


@pytest.mark.parametrize("same_thread", ["", "same thread"])
def test_a_runtime_that_gets_too_few_threads_says_so(same_thread):
    # A limit on processes (a container's) can be reached at any of its
    # threads: at some of them the process was terminated without an error.
    # Here the address space has room for the stacks of so many threads.
    out = run('''
        import resource
        stack = 64 << 20
        if len(sys.argv) < 3:  # threads take their default stack from the limit as the program starts
            resource.setrlimit(resource.RLIMIT_STACK, (stack, resource.getrlimit(resource.RLIMIT_STACK)[1]))
            os.execv(sys.executable, [*sys.orig_argv, "again"])
        shards = 1 if sys.argv[1] else 3
        needs = 1 + max(2, shards) + (0 if sys.argv[1] else shards)  # its own, the file threads, the shards

        def start(threads):
            pages = int(open("/proc/self/statm").read().split()[0])
            limit = pages * resource.getpagesize() + threads * (stack + (1 << 20)) + stack // 2
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
            try:
                runtime = n.Runtime([()] * shards, n.ServerConfig(), "epoll", same_thread=bool(sys.argv[1]))
            except RuntimeError as error:
                return str(error)
            while runtime.stats()["state"] == 0:
                select.select([runtime.fd()], [], [], 1)
                runtime.clear_notification()
            error = runtime.stats()["error"]
            runtime.stop()
            runtime.join()
            runtime.close_fd()
            return error or "started"

        for threads in range(needs + 1):
            pid = os.fork()
            if pid == 0:
                print(start(threads), flush=True)
                os._exit(0)
            ended = os.waitpid(pid, 0)[1]
            if ended:
                print("ended with", ended, flush=True)
    ''', same_thread, timeout=60, MALLOC_ARENA_MAX="1")
    *few, enough = out.splitlines()
    assert enough == "started" and set(few) == {"Resource temporarily unavailable"}, out


def test_a_same_thread_runtime_takes_one_cpu():
    with pytest.raises(AssertionError, match="one CPU"):
        run_same_thread('''
            n.Runtime(cpus[-2:], n.ServerConfig(), "epoll", True)
        ''')


@pytest.mark.parametrize("same_thread", ["", "same thread"])
@pytest.mark.parametrize("backend", ["epoll", "io_uring"])
def test_a_deadline_tick_that_is_due_as_the_server_stops(same_thread, backend):
    # The tick was queued already, which cancelling its timer does not undo:
    # it ran after the shard's state was freed (filled with rubbish here).
    out = run('''
        import asyncio, uvloop
        from oldman_server.native.engine import Config, Engine, ServerConfig

        async def cycle(number):
            server = ServerConfig(http_port=int(sys.argv[3]), application_dispatch_all=True, keep_alive_timeout_ms=60000)
            engine = await Engine.open(Config(shard_cpus=(cpus[-1],), same_thread=bool(sys.argv[1]), server=server,
                                              reactor_backend=sys.argv[2]),
                                       application_handler=lambda request: (200, b"ok", ()), persistent=True)
            for _ in range(3):
                reader, writer = await asyncio.open_connection("127.0.0.1", server.http_port)
                writer.write(b"GET / HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n")
                await reader.readuntil(b"ok")
            await asyncio.sleep(number % 10 / 1000)
            await engine.aclose()

        async def main():
            for number in range(500):
                await cycle(number)
                print(number, flush=True)
        uvloop.run(main())
        print("done")
    ''', same_thread, backend, str(free_port()), MALLOC_PERTURB_="165")
    assert "done" in out
