"""SIGINT and SIGTERM in processes that the application starts itself, and in
those of the worker manager while they start: each ends when the service ends
it, instead of holding up its stop, and works on until then when the signal
reaches every process.

GRACEFUL_SHUTDOWN_TIMEOUT is 2 in each: the manager then kills what is left
after 9 seconds ("killing it").
"""
import http.client
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time

from functools import partial

import pytest

from test_manager_failures import (
    describe, finish, read_until, session_gone, session_processes, single_process, start,
)


pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions and signals")
try:
    from oldman_server.native import _native
except ImportError:
    _native = None
# Without it a process that the application forks ignores the signals.
tells_senders = pytest.mark.skipif(_native is None, reason="needs the native extension")
reads_proc = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")

COMMON = """
import hashlib
import multiprocessing
import signal
import subprocess
import time

app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 2
# Ignored if the tests were begun with `&` in a shell script
signal.signal(signal.SIGINT, signal.default_int_handler)

def say(*words):
    os.write(1, (" ".join(map(str, words)) + "\\n").encode())

def own(runs=None):
    say("own runs", os.getpid())
    if runs:
        runs.set()
    while True:
        time.sleep(0.1)

def computing(runs):
    say("own runs", os.getpid())
    runs.set()
    hashlib.pbkdf2_hmac("sha256", b"a", b"b", 500_000_000)

@app.after_server_start
async def up(app):
    say("serving now")
"""


def run(launch, tmp_path, body, method=None):
    chosen = f"\nOldmanServer.start_method = {method!r}\n" if method else ""
    return launch(tmp_path, COMMON + chosen + textwrap.dedent(body))


def stop(process, *markers, sig=signal.SIGTERM, group=False, meanwhile=None):
    """What the service printed: it has ended by itself, and left nothing."""
    text = ""
    try:
        for marker, count in markers:
            missing = count - text.count(marker)
            if missing > 0:
                text += read_until(process, marker.encode(), count=missing).decode()
        if meanwhile is not None:
            meanwhile(text)
        (os.killpg if group else os.kill)(process.pid, sig)
        text += finish(process, timeout=14)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert "killing it" not in text, text
    assert process.returncode == 0, text
    if sys.platform.startswith("linux"):
        assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]
    return text


@pytest.mark.parametrize("target", ["own", "computing"])
@pytest.mark.parametrize(
    "method, listener",
    [
        pytest.param("fork", "before_server_start", marks=tells_senders),
        pytest.param("fork", "after_server_start", marks=tells_senders),
        pytest.param("fork", "before_server_stop", marks=tells_senders),
        ("spawn", "before_server_stop"),
        ("forkserver", "after_server_stop"),
    ],
)
def test_a_process_of_the_application_ends_with_the_server(tmp_path, method, listener, target):
    # The server's handlers were its own as well, or SIG_IGN if it started
    # during the stop; multiprocessing waits for it at the exit, forever.
    process = run(single_process, tmp_path, f"""
        @app.{listener}
        async def helper(app):
            context = multiprocessing.get_context({method!r})
            runs = context.Event()
            app.ctx.helper = context.Process(target={target}, args=(runs,), daemon=True)
            app.ctx.helper.start()
            while not runs.is_set():
                await asyncio.sleep(0.05)
        """)
    # Listeners run in the order of their registration: it serves, then this
    text = stop(process, ("serving now", 1), *[("own runs", 1)] * listener.endswith("start"))
    assert "own runs" in text, text


def test_a_program_started_during_the_stop_takes_the_signal(tmp_path):
    process = run(single_process, tmp_path, """
        @app.before_server_stop
        async def helper(app):
            program = subprocess.Popen(["sleep", "10"])
            await asyncio.sleep(0.3)
            program.terminate()
            say("ended with", program.wait())
        """)
    assert "ended with -15" in stop(process, ("serving now", 1))


@tells_senders
@pytest.mark.parametrize("how", ["before app.run()", "around the server's"])
def test_a_handler_of_the_application_s_is_the_child_s_too(tmp_path, how):
    process = run(single_process, tmp_path, f"""
        def mine(signum, frame):
            say("mine in the", "server" if os.getpid() == server else "child")
            former(signum, frame) if callable(former) else os._exit(3)

        server, former = os.getpid(), None
        if {how == "before app.run()"} and __name__ == "__main__":
            signal.signal(signal.SIGTERM, mine)

        @app.before_server_start
        async def around(app):
            global former
            if {how != "before app.run()"}:
                former = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, mine)

        @app.after_server_start
        async def helper(app):
            app.ctx.helper = multiprocessing.get_context("fork").Process(target=own, daemon=True)
            app.ctx.helper.start()

        @app.after_server_stop
        async def ended(app):
            app.ctx.helper.terminate()
            app.ctx.helper.join(5)
            say("child ended with", app.ctx.helper.exitcode)
        """)
    text = stop(process, ("serving now", 1), ("own runs", 1))
    assert "mine in the child" in text, text
    assert ("mine in the server" in text) == (how != "before app.run()"), text
    assert f"child ended with {3 if how == 'before app.run()' else -15}" in text, text


CTRL_C = pytest.param(signal.SIGINT, True, id="Ctrl+C")
SYSTEMD = pytest.param(signal.SIGTERM, True, id="systemd")  # KillMode=control-group
ONLY_MAIN = pytest.param(signal.SIGTERM, False, id="SIGTERM")


@pytest.mark.parametrize("sig, group", [CTRL_C, SYSTEMD, ONLY_MAIN])
@pytest.mark.parametrize(
    "start_it, use_it",
    [
        ("ProcessPoolExecutor(4, fork)", "helper.submit(work).result"),
        ("fork.Pool(4)", "partial(helper.apply, work)"),
        ("fork.Manager().dict(a='whole')", "lambda: (work(), helper['a'])[1]"),
    ],
    ids=["executor", "pool", "manager"],
)
def test_what_requests_in_progress_need_works_on(tmp_path, start_it, use_it, sig, group):
    # The signal reaches every process: the requests failed, and the server
    # waited forever for the pool's results, if it ended these.
    process = run(single_process, tmp_path, f"""
        from concurrent.futures import ProcessPoolExecutor
        from functools import partial

        fork = multiprocessing.get_context("fork")

        def work():
            say("works")
            time.sleep(1)
            return "whole"

        @app.before_server_start
        async def begin(app):
            global helper
            helper = {start_it}

        @app.get("/work")
        async def answer(request):
            return text(await asyncio.get_running_loop().run_in_executor(None, {use_it}))
        """)
    answers = Requests("/work", 4)
    stop(process, ("serving now", 1), sig=sig, group=group, meanwhile=answers.ask)
    assert answers.all() == [(200, "whole")] * 4


@pytest.mark.parametrize("consume", ["consume", "consume_in_a_loop"])
@pytest.mark.parametrize("sig, group", [CTRL_C, SYSTEMD, ONLY_MAIN])
def test_what_a_stop_listener_waits_for_works_on(tmp_path, consume, sig, group):
    process = run(single_process, tmp_path, f"""
        def consume(queue):
            while (item := queue.get()) is not None:
                time.sleep(0.1)
                say("stored", item)

        def consume_in_a_loop(queue):
            # asyncio.run() takes SIGINT over where it finds Python's handler
            async def main():
                while (item := await asyncio.to_thread(queue.get)) is not None:
                    await asyncio.sleep(0.1)
                    say("stored", item)

            asyncio.run(main())

        @app.before_server_start
        async def begin(app):
            fork = multiprocessing.get_context("fork")
            app.ctx.queue = fork.Queue()
            app.ctx.consumer = fork.Process(target={consume}, args=(app.ctx.queue,))
            app.ctx.consumer.start()
            for item in range(10):
                app.ctx.queue.put(item)

        @app.before_server_stop
        async def drain(app):
            app.ctx.queue.put(None)
            await asyncio.get_running_loop().run_in_executor(None, app.ctx.consumer.join)
        """)
    text = stop(process, ("serving now", 1), ("stored", 1), sig=sig, group=group)
    assert text.count("stored") == 10, text


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("made", [pytest.param("as it starts", marks=tells_senders), "by the first request"])
def test_a_pool_takes_the_signal_twice(tmp_path, made, sig):
    # Forked as the server starts, its processes ended by the second signal,
    # as the server does while it starts: the service never ended.
    process = run(single_process, tmp_path, f"""
        def work():
            time.sleep(1.5)
            return "whole"

        def pool():
            if not hasattr(app.ctx, "pool"):
                app.ctx.pool = multiprocessing.get_context("fork").Pool(4)
            return app.ctx.pool

        @app.before_server_start
        async def begin(app):
            if {made == "as it starts"}:
                pool()

        @app.get("/work")
        async def answer(request):
            return text(await asyncio.get_running_loop().run_in_executor(None, pool().apply, work))
        """)
    answers = Requests("/work", 4)

    def twice(text):
        answers.ask(text)
        os.killpg(process.pid, sig)
        time.sleep(0.3)

    stop(process, ("serving now", 1), sig=sig, group=True, meanwhile=twice)
    assert answers.all() == [(200, "whole")] * 4


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_daemon_process_of_the_start_ends_when_all_get_the_signal(tmp_path, sig):
    # Without the extension by the second signal, the server's as it exits. One
    # that comes just before the process sleeps would be the same to its Python
    # (signal_taken()): it sleeps when they come.
    process = run(single_process, tmp_path, """
        @app.before_server_start
        async def begin(app):
            multiprocessing.get_context("fork").Process(target=own, daemon=True).start()
        """)
    stop(process, ("serving now", 1), ("own runs", 1), sig=sig, group=True, meanwhile=lambda text: time.sleep(0.25))


@reads_proc
@pytest.mark.parametrize(
    "launch, listener, then, markers, held",
    [
        pytest.param(single_process, "before_server_start", "", ["serving now"], 0.6, id="serving"),
        # The signal interrupts the start.
        *(
            pytest.param(single_process, listener, "await asyncio.sleep(60)", [], 0.6, id=listener, marks=tells_senders)
            for listener in ("before_server_start", "after_server_start")
        ),
        pytest.param(start, "main_process_ready", "", ["serving now"] * 2, 1, id="main_process", marks=tells_senders),
    ],
)
def test_a_daemon_process_that_takes_the_signal_late_ends_with_the_server(
    tmp_path, launch, listener, then, markers, held
):
    # It does not run until the server is about to exit, as on a busy machine.
    process = run(launch, tmp_path, f"""
        @app.{listener}
        async def begin(app):
            multiprocessing.get_context("fork").Process(target=own, daemon=True).start()
            {then}
        """)

    def held_up(text):
        pid = int(text.split("own runs")[1].split()[0])
        time.sleep(0.25)  # it sleeps by then, as above
        os.kill(pid, signal.SIGSTOP)
        threading.Timer(held, os.kill, (pid, signal.SIGCONT)).start()

    markers = [(marker, len(markers)) for marker in set(markers)]
    stop(process, ("own runs", 1), *markers, group=True, meanwhile=held_up)


def test_ctrl_c_again_ends_a_fork_of_a_server_that_is_a_daemon(tmp_path):
    # os.fork() keeps the mark of a daemon process, but nobody ends the fork.
    process = run(single_process, tmp_path, """
        @app.before_server_start
        async def begin(app):
            if not os.fork():
                try:
                    own()
                finally:
                    os._exit(0)

        if __name__ == "__main__":
            server = multiprocessing.get_context("fork").Process(
                target=app.run, kwargs={"port": 0, "single_process": True}, daemon=True)
            server.start()
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            server.join()
            sys.exit()
        """)
    stop(process, ("serving now", 1), ("own runs", 1), sig=signal.SIGINT, group=True,
         meanwhile=lambda _: (os.killpg(process.pid, signal.SIGINT), time.sleep(0.5)))


def test_ctrl_c_again_ends_what_goes_on(tmp_path):
    # Not a daemon: the main process waits for it, whatever it does.
    process = run(single_process, tmp_path, """
        @app.before_server_start
        async def begin(app):
            multiprocessing.get_context("fork").Process(target=own).start()
        """)
    stop(process, ("serving now", 1), ("own runs", 1), sig=signal.SIGINT, group=True,
         meanwhile=lambda _: (os.killpg(process.pid, signal.SIGINT), read_until(process, b"stopped"), time.sleep(0.3)))


def test_a_signal_as_the_last_step_of_the_stop_ends(tmp_path):
    # The loop is closed by then, and asyncio's refuses any call.
    process = run(single_process, tmp_path, """
        import logging

        app.config.USE_UVLOOP = False

        class Last(logging.Filter):
            def filter(self, record):
                if "Worker complete" in record.getMessage():
                    os.kill(os.getpid(), signal.SIGTERM)
                    say("another")
                return True

        logging.getLogger("oldman_server.server").addFilter(Last())
        """)
    assert "another" in stop(process, ("serving now", 1))


def test_workers_that_get_the_signal_twice_exit_as_stopped(tmp_path):
    # From the terminal and from the main process, the second perhaps as
    # Python exits, when it has given up the handlers that are functions.
    process = run(start, tmp_path, """
        class Last:
            def __del__(self, kill=os.kill, pid=os.getpid(), signum=signal.SIGINT):
                kill(pid, signum)

        @app.after_server_stop
        async def late(app):
            sys.last_of_all = Last()

        @app.main_process_stop
        async def codes(app):
            say("codes", *(each.exitcode for worker in app.manager.workers for each in worker.processes))
        """)
    text = stop(process, ("serving now", 2), sig=signal.SIGINT, group=True)
    assert "codes 0 0" in text, text


@tells_senders
def test_a_process_of_a_reload_listener_can_be_ended(tmp_path):
    process = run(partial(start, options=", auto_reload=True"), tmp_path, """
        @app.reload_process_start
        async def begin(app):
            app.ctx.child = os.fork()
            if not app.ctx.child:
                try:
                    own()
                finally:
                    os._exit(1)

        @app.reload_process_stop
        async def end(app):
            os.kill(app.ctx.child, signal.SIGTERM)
            say("ended with", os.waitstatus_to_exitcode(os.waitpid(app.ctx.child, 0)[1]))
        """)
    assert "ended with -15" in stop(process, ("serving now", 1), ("own runs", 1))


class Requests:
    """Requests in progress while the service is stopped."""

    def __init__(self, path, number):
        self.path, self.number, self.got, self.threads = path, number, [], []

    def ask(self, text):
        port = int(re.search(r"http://127\.0\.0\.1:(\d+)", text)[1])
        for _ in range(self.number):
            self.threads.append(threading.Thread(target=self._one, args=(port,)))
            self.threads[-1].start()
        time.sleep(0.5)

    def _one(self, port):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            connection.request("GET", self.path)
            response = connection.getresponse()
            self.got.append((response.status, response.read().decode()))
        except OSError as error:
            self.got.append(repr(error))
        finally:
            connection.close()

    def all(self):
        for thread in self.threads:
            thread.join()
        return self.got


@pytest.mark.parametrize("whose", ["manage()", pytest.param("the application's", marks=tells_senders)])
@pytest.mark.parametrize("sig, group", [(signal.SIGTERM, False), (signal.SIGINT, True)], ids=["SIGTERM", "Ctrl+C"])
def test_a_forked_process_beside_the_workers_ends_with_them(tmp_path, whose, sig, group):
    # It ran the manager's shutdown instead: never ended, and with a second
    # signal killed the workers, with the requests that they were answering.
    process = run(start, tmp_path, f"""
        @app.get("/slow")
        async def slow(request):
            await asyncio.sleep(1)
            return text("whole")

        @app.main_process_ready
        async def ready(app):
            if {whose == "manage()"}:
                app.manager.manage("Own", own, {{}})
            else:
                app.ctx.helper = multiprocessing.get_context("fork").Process(target=own, daemon=True)
                app.ctx.helper.start()
        """, method="fork")
    answers = Requests("/slow", 8)
    stop(process, ("serving now", 2), ("own runs", 1), sig=sig, group=group, meanwhile=answers.ask)
    assert answers.all() == [(200, "whole")] * 8


def test_a_managed_process_takes_a_signal_from_elsewhere(tmp_path):
    # Forked, it had the manager's handler, and went on.
    process = run(start, tmp_path, """
        @app.main_process_ready
        async def ready(app):
            app.manager.manage("Own", own, {})
        """, method="fork")

    def interrupt(text):
        os.kill(int(re.search(r"own runs (\d+)", text)[1]), signal.SIGINT)
        read_until(process, b"KeyboardInterrupt")

    stop(process, ("serving now", 2), ("own runs", 1), meanwhile=interrupt)


@pytest.mark.parametrize("method", ["spawn", "fork", "forkserver"])
def test_a_managed_process_that_ignores_the_signal_works_on(tmp_path, method):
    process = run(start, tmp_path, f"""
        signal.signal(signal.SIGINT, signal.SIG_IGN)

        def consume(queue):
            for _ in iter(queue.get, None):
                time.sleep(0.1)
                say("stored")

        @app.main_process_ready
        async def ready(app):
            queue = multiprocessing.get_context({method!r}).Queue()
            for each in [*range(20), None]:
                queue.put(each)
            app.manager.manage("Own", consume, {{"queue": queue}})
        """, method=method)
    text = stop(process, ("serving now", 2), ("stored", 2))
    assert text.count("stored") == 20, text


def test_a_managed_process_keeps_a_handler_of_the_application_s(tmp_path):
    process = run(start, tmp_path, """
        @app.main_process_ready
        async def ready(app):
            signal.signal(signal.SIGINT, lambda *_: sys.exit(say("my own")))
            app.manager.manage("Own", own, {})
        """, method="fork")
    assert "my own" in stop(process, ("serving now", 2), ("own runs", 1))


@tells_senders
def test_a_signal_while_the_extension_is_loaded_ends_the_service(tmp_path):
    # Its C++ code makes an ImportError of the KeyboardInterrupt, or drops it:
    # the service ran on.
    process = run(start, tmp_path, """
        from importlib.machinery import ExtensionFileLoader

        create = ExtensionFileLoader.create_module

        def loading(self, spec):
            if spec.name == "oldman_server.native._native":
                ExtensionFileLoader.create_module = create
                try:
                    os.kill(os.getpid(), signal.SIGINT)
                    time.sleep(0.01)
                except KeyboardInterrupt:
                    raise ImportError(spec.name)
            return create(self, spec)

        if __name__ == "__main__":
            ExtensionFileLoader.create_module = loading
        """)
    try:
        assert "serving now" not in finish(process)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)


@tells_senders
def test_only_its_own_parent_ends_what_a_forked_process_forks(tmp_path):
    process = run(single_process, tmp_path, """
        def child(pipe):
            forked = os.fork()
            if not forked:
                try:
                    own()
                finally:
                    os._exit(1)
            pipe.send(forked)
            pipe.recv()
            say("still there", os.waitpid(forked, os.WNOHANG))
            os.kill(forked, signal.SIGTERM)
            say("ended with", os.waitstatus_to_exitcode(os.waitpid(forked, 0)[1]))

        @app.after_server_start
        async def helper(app):
            fork = multiprocessing.get_context("fork")
            ours, theirs = fork.Pipe()
            helper = fork.Process(target=child, args=(theirs,), daemon=True)
            helper.start()
            forked = ours.recv()
            os.kill(forked, signal.SIGTERM)
            subprocess.run(["kill", "-TERM", str(forked)], check=True)
            time.sleep(0.2)
            ours.send("end it")
            helper.join(5)
        """)
    text = stop(process, ("serving now", 1))
    assert "still there (0, 0)" in text and "ended with -15" in text, text


@tells_senders
@reads_proc
def test_a_process_that_asked_for_a_signal_when_its_parent_dies(tmp_path):
    process = run(single_process, tmp_path, """
        from oldman_server.worker.state import signal_with_parent

        def child():
            signal_with_parent(signal.SIGTERM)
            own()

        @app.after_server_start
        async def helper(app):
            multiprocessing.get_context("fork").Process(target=child).start()
        """)
    read_until(process, b"own runs")
    process.kill()
    try:
        finish(process)
        assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]
    finally:
        for pid in session_processes(process.pid):
            os.kill(pid, signal.SIGKILL)


def test_workers_stopped_right_after_their_fork(tmp_path):
    # Before they have handlers of their own, they had the manager's.
    process = run(start, tmp_path, """
        def begins():
            if getattr(app, "_manager", None):
                say("forked")
                time.sleep(1.5)

        os.register_at_fork(after_in_child=begins)
        """, method="fork")
    text = stop(process, ("forked", 2))
    assert "serving now" not in text and "Traceback" not in text, text


@pytest.mark.parametrize("method", ["spawn", "forkserver"])
def test_a_stop_that_python_loses_while_a_process_starts(tmp_path, method):
    # A KeyboardInterrupt raised in a callback of the garbage collector's is
    # only printed: the process went on, and the manager waited for its limit.
    process = run(start, tmp_path, """
        import weakref

        class Losing:
            def __reduce__(self):
                return lose, ()

        def lose():
            class Each: pass
            each = Each()
            seen = weakref.ref(each, lambda _: (say("losing"), time.sleep(1.5)))
            del each

        def managed(losing):
            own()

        @app.main_process_ready
        async def ready(app):
            app.manager.manage("Own", managed, {"losing": Losing()})
        """, method=method)
    text = stop(process, ("serving now", 2), ("losing", 1))
    assert "own runs" not in text, text


@tells_senders
@reads_proc
def test_restarts_one_after_the_other_leave_no_process(tmp_path):
    # Under fork each is stopped as soon as it has started. Python forgets a
    # signal that comes before the new process runs.
    process = run(start, tmp_path, """
        import threading

        @app.main_process_ready
        async def ready(app):
            app.manager.manage("Own", own, {}, transient=True)

            def restart():
                for _ in range(6):
                    app.manager.monitor_publisher.send("__ALL_PROCESSES__:")
                time.sleep(3)
                say("restarted")

            threading.Timer(1, restart).start()
        """, method="fork")
    left = []
    stop(process, ("serving now", 2), ("restarted", 1), meanwhile=lambda _: left.extend(session_processes(process.pid)))
    # The main process, the shared state's, two workers and the application's
    assert len(left) == 5, left


@tells_senders
def test_a_signal_right_after_the_fork_is_not_lost():
    program = """
import os, signal
from oldman_server.worker.state import signal_here
signal_here(lambda *_: None, signal.SIGINT, signal.SIGTERM)
ended = []
for _ in range(100):
    child = os.fork()
    if not child:
        signal.alarm(20)
        signal.pause()
    os.kill(child, signal.SIGTERM)
    ended.append(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))
assert ended == [-signal.SIGTERM] * 100, ended
if not (child := os.fork()):
    os._exit(len(signal.pthread_sigmask(signal.SIG_BLOCK, ())))
assert os.waitpid(child, 0)[1] == 0, "still blocked in the child"
os.kill(os.getpid(), signal.SIGTERM)  # taken here as before
signal.signal(signal.SIGTERM, signal.SIG_DFL)  # as when app.run() has ended
if not (child := os.fork()):
    signal.pause()
os.kill(child, signal.SIGTERM)
assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == -signal.SIGTERM
"""
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


@tells_senders
def test_threads_that_fork_at_once_keep_their_own_masks():
    program = """
import concurrent.futures.thread, logging, os, signal, threading

def fork():
    child = os.fork() or os._exit(0)
    os.waitpid(child, 0)

def other():
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
    fork()

def between():
    if threading.current_thread() is threading.main_thread():
        thread = threading.Thread(target=other)
        thread.start()
        thread.join()

# Called after the server's, which registers later, and before those of the
# modules above, which hold locks
os.register_at_fork(before=between)
from oldman_server.worker.state import signal_here
signal_here(print, signal.SIGTERM)
fork()
assert not signal.pthread_sigmask(signal.SIG_BLOCK, ()), "another thread's mask"
"""
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


@reads_proc
def test_a_process_that_starts_as_the_main_process_is_killed(tmp_path):
    process = run(start, tmp_path, """
        if multiprocessing.current_process().name == "Oldman-Own-0":
            say("importing", os.getpid())
            time.sleep(1.5)

        @app.main_process_ready
        async def ready(app):
            app.manager.manage("Own", own, {})
        """, method="spawn")
    text = read_until(process, b"importing").decode()
    process.kill()
    try:
        assert session_gone(process.pid), [describe(pid) for pid in session_processes(process.pid)]
        text += finish(process)
    finally:
        for pid in session_processes(process.pid):
            os.kill(pid, signal.SIGKILL)
    assert "own runs" not in text, text
