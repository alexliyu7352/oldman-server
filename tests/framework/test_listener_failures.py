"""Server listeners come in pairs: after_server_stop releases what
before_server_start set up, before_server_stop what after_server_start
started. A failing listener does not skip its pair's release, nor a later
stop phase; the failure still ends the run."""
import asyncio
import socket

from contextlib import nullcontext

import pytest

from oldman_server import OldmanServer
from oldman_server.response import text

from .conftest import get_port


class Failure(Exception):
    pass


def lifecycle(app: OldmanServer, failing: str):
    calls = []

    def listener(event):
        async def run(app):
            calls.append(event)
            if event == failing:
                raise Failure(event)
            if event == "after_server_start":
                app.stop()

        return run

    for event in ("before_server_start", "after_server_start",
                  "before_server_stop", "after_server_stop"):
        app.register_listener(listener(event), event)

    @app.get("/")
    async def index(request):
        return text("ok")

    return calls


def serving(port):
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def test_before_server_start_failure_still_runs_after_server_stop(app, port):
    calls = lifecycle(app, "before_server_start")
    with pytest.raises(Failure):
        app.run(single_process=True, port=port, access_log=False)
    assert calls == ["before_server_start", "after_server_stop"]


def test_after_server_start_failure_stops_the_server(app, port):
    calls = lifecycle(app, "after_server_start")
    with pytest.raises(Failure):
        app.run(single_process=True, port=port, access_log=False)
    assert calls == ["before_server_start", "after_server_start",
                     "before_server_stop", "after_server_stop"]
    assert not serving(port)


def test_before_server_stop_failure_still_runs_after_server_stop(app, port):
    calls = lifecycle(app, "before_server_stop")
    with pytest.raises(Failure):
        app.run(single_process=True, port=port, access_log=False)
    assert calls == ["before_server_start", "after_server_start",
                     "before_server_stop", "after_server_stop"]
    assert not serving(port)


def test_a_failing_shutdown_listener_runs_once(app, port):
    # A RuntimeError from a listener is its own failure, not the loop
    # stopping early: the stop phase is not started a second time.
    calls = []

    @app.after_server_start
    async def stop(app):
        app.stop()

    @app.before_server_stop
    async def fail(app):
        calls.append("before_server_stop")
        raise RuntimeError("listener failure")

    @app.get("/")
    async def index(request):
        return text("ok")

    with pytest.raises(RuntimeError, match="listener failure"):
        app.run(single_process=True, port=port, access_log=False)
    assert calls == ["before_server_stop"]


@pytest.mark.parametrize("event, ran", (
    # What failed to start is not started any further.
    ("before_server_start", ["first", "second"]),
    ("after_server_start", ["first", "second"]),
    # Each releases something of its own.
    ("before_server_stop", ["fourth", "third", "second", "first"]),
    ("after_server_stop", ["fourth", "third", "second", "first"]),
))
def test_a_failing_stop_listener_does_not_skip_the_others(app, port, caplog, event, ran):
    calls = []

    def add(name):
        @app.listener(event)
        async def listener(app):
            calls.append(name)
            if name in ("second", "third"):
                raise Failure(name)

    for name in ("first", "second", "third", "fourth"):
        add(name)
    reported = []

    @app.report_exception
    async def report(app, exception):
        reported.append(str(exception))

    @app.after_server_start
    async def stop(app):
        app.stop()

    app.add_fixed_response("/", "")
    first_failure = "second" if "start" in event else "third"
    with pytest.raises(Failure, match=first_failure):
        app.run(single_process=True, port=port, access_log=False)
    assert calls == ran
    if "stop" in event:  # the one that is not raised is told all the same
        assert reported == ["third", "second"]
        assert "Failure: second" in caplog.text


@pytest.mark.parametrize("event", ("shutdown.before", "shutdown.after"))
def test_a_stop_handler_that_returns_or_lets_a_cancellation_out(app, port, event):
    """None of it skips the others, or hides the failure of an earlier one."""
    calls = []

    def add(name, end):
        @app.signal(f"server.{event}")
        async def handler(**_):
            calls.append(name)
            return await end()

    async def nothing():
        pass

    async def value():
        return "a value"

    async def fail():
        raise Failure("the first of them")

    async def cancelled():
        task = asyncio.create_task(asyncio.sleep(60))
        await asyncio.sleep(0)
        task.cancel()
        await task

    ends = {"last": nothing, "returns": value, "cancels": cancelled, "fails": fail, "returned": value}
    for name, end in ends.items():
        add(name, end)

    @app.after_server_start
    async def stop(app):
        app.stop()

    app.add_fixed_response("/", "")
    with pytest.raises(Failure, match="the first of them"):
        app.run(single_process=True, port=port, access_log=False)
    assert calls == ["returned", "fails", "cancels", "returns", "last"]


@pytest.mark.parametrize("whose", ("this", "another"))
def test_a_task_group_that_fails_does_not_skip_the_other_stop_listeners(app, port, whose):
    """It cancels its own task, which must not pass for a cancellation of the
    stop: Python 3.12 leaves that counted; and the server of another application
    stops in a task that has been cancelled, where newer ones cancel once more."""
    calls = []
    other = OldmanServer("other")
    for each, address in ((app, port), (other, get_port())):
        each.add_fixed_response("/", "")
        each.prepare(host="127.0.0.1", port=address, single_process=True)
    stopping = app if whose == "this" else other

    @stopping.before_server_stop
    async def last(app):
        calls.append("last")

    @stopping.before_server_stop
    async def cancelled(app):
        calls.append("cancelled")
        raise asyncio.CancelledError

    @stopping.before_server_stop
    async def handled(app):
        calls.append("handled")
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(fail())
        except* Failure:
            pass

    @stopping.before_server_stop
    async def group(app):
        calls.append("group")
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(fail())

    async def fail():
        raise Failure("in the group")

    @app.after_server_start
    async def stop(app):
        app.stop()

    # The run raises the failures of its primary application only.
    with pytest.raises(ExceptionGroup) if whose == "this" else nullcontext():
        OldmanServer.serve_single(primary=app)
    assert calls == ["group", "handled", "cancelled", "last"]


def test_failures_of_several_steps_of_the_stop_are_all_told(app, port, caplog):
    for event in ("before_server_stop", "after_server_stop"):
        @app.listener(event)
        async def fail(app, event=event):
            raise Failure(event)

    @app.after_server_start
    async def stop(app):
        app.stop()

    app.add_fixed_response("/", "")
    with pytest.raises(Failure, match="before_server_stop"):
        app.run(single_process=True, port=port, access_log=False)
    assert "Failure: after_server_stop" in caplog.text  # with its traceback


def test_a_failed_start_is_raised_whatever_its_release_raises(app, port):
    @app.before_server_start
    async def fail(app):
        raise Failure("the start's")

    @app.after_server_stop
    async def cancelled(app):
        raise asyncio.CancelledError

    app.add_fixed_response("/", "")
    with pytest.raises(Failure, match="the start's"):
        app.run(single_process=True, port=port, access_log=False)


@pytest.mark.asyncio
async def test_a_cancelled_stop_ends_its_listeners(app, port):
    calls = []

    @app.before_server_stop
    async def other(app):
        calls.append("other")

    @app.before_server_stop
    async def waits(app):
        calls.append("waits")
        await asyncio.sleep(60)

    app.add_fixed_response("/", "")
    server = await app.create_server("127.0.0.1", port, return_asyncio_server=True)
    await server.startup()
    await server.before_start()
    await server.after_start()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(server.before_stop(), 0.1)
    await server.close()
    await server.after_stop()
    assert calls == ["waits"]


@pytest.mark.asyncio
async def test_a_task_group_that_fails_in_a_stop_after_a_cancellation(app, port):
    """Ctrl+C in asyncio.run(): it cancels the program's task, which then stops
    the server. In such a task Python 3.13 and later let a failed TaskGroup
    cancel once more; the others run all the same."""
    calls = []

    @app.before_server_stop
    async def last(app):
        await asyncio.sleep(0)
        calls.append("last")

    @app.before_server_stop
    async def group(app):
        calls.append("group")
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(fail())

    async def fail():
        raise Failure("in the group")

    app.add_fixed_response("/", "")
    server = await app.create_server("127.0.0.1", port, return_asyncio_server=True)
    await server.startup()
    await server.before_start()
    await server.after_start()

    async def program():
        try:
            await asyncio.sleep(60)
        finally:
            await server.before_stop()

    running = asyncio.create_task(program())
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(ExceptionGroup):
        await running
    await server.close()
    await server.after_stop()
    assert calls == ["group", "last"]
