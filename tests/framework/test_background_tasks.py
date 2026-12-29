import asyncio
import gc
import logging
import warnings

import pytest

from oldman_server import OldmanServer
from oldman_server.exceptions import OldmanServerException
from oldman_server.response import text
from oldman_server.tasks import TaskManager
from oldman_server.testing.reusable import ReusableClient

from .conftest import get_port


async def forever():
    await asyncio.Event().wait()


async def get(port):
    """The answer to GET /, on a connection of its own."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"GET / HTTP/1.1\r\nHost: a\r\nConnection: close\r\n\r\n")
    answer = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return answer.splitlines()[-1].decode()


async def until(condition, timeout=5):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


class Lonely:
    """Nothing but its own frame refers to what it waits for."""

    def __init__(self, seen):
        self.queue = asyncio.Queue()
        self.seen = seen

    async def run(self):
        try:
            await self.queue.get()
        except asyncio.CancelledError:
            self.seen.append("cancelled")
            raise
        finally:
            self.seen.append("ended")


# --- spawn() --------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_spawn_runs_a_function_once():
    async def add(a, b=0):
        await asyncio.sleep(0)
        return a + b

    tasks = TaskManager()
    task = tasks.spawn(add, 1, b=2)

    assert task.get_name() == "add-1" and list(tasks) == [task]
    assert await task == 3
    await asyncio.sleep(0)
    assert not list(tasks)


@pytest.mark.asyncio
async def test_a_task_that_nothing_refers_to_goes_on(app: OldmanServer):
    seen = []
    app.tasks.spawn(Lonely(seen).run)
    await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0)
    assert not seen and len(list(app.tasks)) == 1

    await app.tasks._end(0.1, finish=0)
    assert seen == ["cancelled", "ended"]


@pytest.mark.asyncio
async def test_spawn_raises_for_what_it_cannot_run():
    async def one(argument): ...

    tasks = TaskManager()
    with pytest.raises(TypeError, match="argument"):
        tasks.spawn(one)
    with pytest.raises(TypeError, match="not a coroutine function"):
        tasks.spawn(len, "abc")
    coroutine = forever()
    with pytest.raises(TypeError, match="function and its arguments"):
        tasks.spawn(coroutine)
    with pytest.raises(TypeError, match="function and its arguments"):
        tasks.add("one", coroutine)
    coroutine.close()

    task = tasks.spawn(forever, name="one")
    with pytest.raises(ValueError, match="'one'"):
        tasks.spawn(forever, name="one")
    with pytest.raises(ValueError, match="'one'"):
        tasks.add("one", forever)
    task.cancel()
    await asyncio.wait([task])
    await tasks.spawn(asyncio.sleep, 0, name="one")  # free again


def test_spawn_needs_the_running_loop(app: OldmanServer):
    with pytest.raises(RuntimeError, match=r"app\.tasks\.add\(\)"):
        app.tasks.spawn(forever)


@pytest.mark.asyncio
async def test_a_failure_before_the_application_has_started(app, caplog):
    async def fails():
        raise ValueError("no such mailbox")

    task = app.tasks.spawn(fails, name="mail")
    with pytest.raises(ValueError, match="no such mailbox"):
        await task
    assert "Task mail failed" in caplog.text


def test_a_failure_is_logged_and_reported(app: OldmanServer, caplog):
    reported = []

    @app.report_exception
    async def report(app, exception):
        reported.append(exception)

    async def fails():
        raise ValueError("no such mailbox")

    @app.get("/")
    async def handler(request):
        await asyncio.wait([app.tasks.spawn(fails, name="mail")])
        await asyncio.sleep(0.01)
        return text("ok")

    with caplog.at_level(logging.ERROR):
        _, response = app.test_client.get("/")

    assert response.text == "ok"
    assert [str(error) for error in reported] == ["no such mailbox"]
    records = [r for r in caplog.records if r.message == "Task mail failed"]
    assert len(records) == 1 and records[0].exc_info


# --- add() ----------------------------------------------------------------- #


def test_add_runs_with_the_server(app: OldmanServer):
    seen = []

    async def collect(source):
        seen.append(source)
        try:
            await forever()
        finally:
            await asyncio.sleep(0.01)
            seen.append("cleaned up")

    app.tasks.add("collector", collect, "sensor")

    @app.before_server_start
    async def ready(app):
        await asyncio.sleep(0.01)
        seen.append("ready")

    @app.before_server_stop
    async def stopping(app):
        seen.append("stopping")

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    @app.get("/")
    async def handler(request):
        return text(app.tasks.status()["collector"]["status"])

    run = ["ready", "sensor", "stopping", "cleaned up", "stopped"]
    _, response = app.test_client.get("/")
    assert response.text == "running" and seen == run
    assert app.tasks.status()["collector"]["status"] == "stopped"

    # The next run of the application starts it again.
    _, response = app.test_client.get("/")
    assert response.text == "running" and seen == run * 2


def test_add_while_the_server_runs(app: OldmanServer):
    @app.get("/")
    async def handler(request):
        started = asyncio.Event()

        async def work():
            started.set()
            await forever()

        app.tasks.add("late", work)
        await asyncio.wait_for(started.wait(), 5)
        return text(app.tasks.status()["late"]["status"])

    _, response = app.test_client.get("/")
    assert response.text == "running"


@pytest.mark.asyncio
async def test_a_task_that_ends_is_started_again(caplog):
    starts = []
    loop = asyncio.get_running_loop()

    async def work():
        starts.append(loop.time())
        if len(starts) == 1:
            raise ValueError("lost the connection")
        if len(starts) == 2:
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

    tasks = TaskManager()
    tasks.add("work", work, restart_delay=0.05, max_restarts=3)
    tasks._serve()
    await until(lambda: tasks.status()["work"]["status"] == "completed")

    assert len(starts) == 4 and tasks.status()["work"]["restarts"] == 3
    # From one start to the next.
    assert all(b - a > 0.045 for a, b in zip(starts, starts[1:]))
    assert "Task work failed" in caplog.text
    assert "max_restarts (3) is used up" in caplog.text


@pytest.mark.asyncio
async def test_a_task_that_fails_for_good():
    async def fails():
        raise ValueError

    tasks = TaskManager()
    tasks.add("work", fails, max_restarts=0)
    tasks._serve()
    await until(lambda: tasks.status()["work"]["status"] == "failed")
    assert tasks.status()["work"]["restarts"] == 0


@pytest.mark.asyncio
async def test_start_stop_and_remove():
    running = 0

    async def work():
        nonlocal running
        running += 1
        try:
            await forever()
        finally:
            await asyncio.sleep(0.01)
            running -= 1

    tasks = TaskManager()
    tasks.add("work", work)
    assert tasks.status()["work"] == {
        "status": "stopped", "restarts": 0, "started_at": None,
    }
    await tasks.start("work")
    await asyncio.sleep(0)
    (first,) = tasks
    assert running == 1 and tasks.status()["work"]["started_at"]

    await tasks.start("work")  # afresh, once the first has cleaned up
    await asyncio.sleep(0)
    (second,) = tasks
    assert first.cancelled() and second is not first and running == 1

    await tasks.stop("work")
    assert running == 0 and tasks.status()["work"]["status"] == "stopped"
    await tasks.stop("work")

    await tasks.start("work")
    await tasks.remove("work")
    assert running == 0 and not tasks.status() and not list(tasks)
    for method in (tasks.start, tasks.stop, tasks.remove):
        with pytest.raises(OldmanServerException, match="work"):
            await method("work")


@pytest.mark.asyncio
async def test_of_several_calls_at_once_the_last_one_counts():
    cleanups = []

    async def work():
        try:
            await forever()
        finally:
            await asyncio.sleep(0.01)
            cleanups.append(1)

    tasks = TaskManager()
    tasks.add("work", work)
    await tasks.start("work")
    await asyncio.sleep(0)

    await asyncio.gather(tasks.start("work"), tasks.stop("work"))
    assert tasks.status()["work"]["status"] == "stopped" and not list(tasks)
    assert len(cleanups) == 1  # not interrupted by the second one

    await asyncio.gather(tasks.stop("work"), *map(tasks.start, ["work"] * 3))
    assert tasks.status()["work"]["status"] == "running"
    assert len(list(tasks)) == 1
    await asyncio.sleep(0)

    await asyncio.gather(tasks.remove("work"), tasks.start("work"))
    assert tasks.status()["work"]["status"] == "running"
    await asyncio.sleep(0)
    await asyncio.gather(tasks.start("work"), tasks.remove("work"))
    assert not tasks.status() and not list(tasks)


@pytest.mark.asyncio
async def test_a_task_that_removes_itself_is_waited_for():
    tasks = TaskManager()
    seen = []

    async def work():
        try:
            await tasks.remove("work")
            await forever()
        finally:
            await asyncio.sleep(0.05)
            seen.append("cleaned up")

    tasks.add("work", work)
    await tasks.start("work")
    await until(lambda: not tasks.status())
    assert len(list(tasks)) == 1
    await tasks._end(1)
    assert seen == ["cleaned up"]


@pytest.mark.asyncio
async def test_a_task_stops_itself_and_a_waiting_restart_is_stopped():
    tasks = TaskManager()

    async def work():
        await tasks.stop("work")
        await forever()

    tasks.add("work", work, restart_delay=0)
    await tasks.start("work")
    await until(lambda: not list(tasks))
    await asyncio.sleep(0.02)
    assert tasks.status()["work"]["status"] == "stopped"

    starts = []

    async def returns():
        starts.append(1)

    tasks.add("returns", returns, restart_delay=0.05)
    await tasks.start("returns")
    await until(lambda: tasks.status()["returns"]["status"] == "restarting")
    await tasks.stop("returns")
    await asyncio.sleep(0.1)
    assert len(starts) == 1


# --- The server's stop ----------------------------------------------------- #


def test_a_stop_lets_the_spawned_tasks_finish(app: OldmanServer):
    seen = []

    async def mail(address):
        await asyncio.sleep(0.2)
        seen.append(address)
        app.tasks.spawn(record)

    async def record():
        await asyncio.sleep(0.01)
        seen.append("recorded")

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")
        with pytest.raises(RuntimeError, match="await the function"):
            app.tasks.spawn(record)

    @app.get("/")
    async def handler(request):
        app.tasks.spawn(mail, "a@example.com")
        return text("ok")

    app.test_client.get("/")
    assert seen == ["a@example.com", "recorded", "stopped"]


def test_a_stop_cancels_what_does_not_finish_in_time(app, caplog):
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.2
    seen = []

    async def slow():
        try:
            await forever()
        finally:
            await asyncio.sleep(0.05)
            seen.append("cleaned up")

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    @app.get("/")
    async def handler(request):
        app.tasks.spawn(slow, name="slow")
        return text("ok")

    app.test_client.get("/")
    assert seen == ["cleaned up", "stopped"]
    assert "Tasks cancelled before they finished: slow" in caplog.text
    assert "still running" not in caplog.text


def test_a_stop_lets_the_handlers_of_signals_finish(app: OldmanServer, caplog):
    # They ended without a word where they had got to.
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.5
    seen = []

    @app.signal("shop.order.paid")
    async def receipt(number):
        await asyncio.sleep(0.2)
        seen.append(number)
        await app.dispatch("shop.order.sent")

    @app.signal("shop.order.sent")
    async def hangs():
        seen.append("sent")
        try:
            await forever()
        finally:
            seen.append("cancelled")

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    @app.get("/")
    async def handler(request):
        await app.dispatch("shop.order.paid", context={"number": 7})
        return text("ok")

    app.test_client.get("/")
    assert seen == [7, "sent", "cancelled", "stopped"]
    assert "Tasks cancelled before they finished: signal shop.order.sent" in caplog.text


@pytest.mark.asyncio
async def test_a_signal_handler_that_nothing_refers_to_goes_on(app: OldmanServer):
    # The garbage collector ended it in the middle.
    seen = []

    @app.signal("shop.order.paid")
    async def handler():
        await Lonely(seen).run()

    app.signal_router.finalize()
    await app.dispatch("shop.order.paid")
    gc.collect()
    await asyncio.sleep(0)
    assert not seen and [task.get_name() for task in app.tasks] == ["signal shop.order.paid"]

    await app.tasks._end(0.1, finish=0)
    assert seen == ["cancelled", "ended"] and not list(app.tasks)


@pytest.mark.asyncio
async def test_a_stop_leaves_a_task_that_does_not_end(caplog):
    released = asyncio.Event()

    async def stubborn():
        while not released.is_set():
            try:
                await released.wait()
            except asyncio.CancelledError:
                pass

    tasks = TaskManager()
    task = tasks.spawn(stubborn, name="stubborn")
    await asyncio.sleep(0)
    async with asyncio.timeout(3):
        await tasks._end(0.05)
        await tasks._end(0.05)  # nothing is waited for twice
    assert caplog.text.count("Tasks still running after they were") == 1
    assert not task.done()
    released.set()
    await task


def test_requests_that_end_with_the_server_can_use_the_tasks(app, port):
    # The tasks of add() run, and spawn() works, until the last request ends.
    seen = []

    async def mail():
        await asyncio.sleep(0.05)
        seen.append("mail")

    app.tasks.add("collector", forever)

    @app.get("/")
    async def handler(request):
        app.stop(terminate=False)
        await asyncio.sleep(0.2)
        seen.append(app.tasks.status()["collector"]["status"])
        app.tasks.spawn(mail)
        return text("ok")

    @app.after_server_start
    async def ask(app):
        async def request():
            seen.append(await get(port))

        app.tasks.spawn(request)

    app.run(host="127.0.0.1", port=port, single_process=True)
    assert seen[0] == "running" and sorted(seen[1:]) == ["mail", "ok"]


# --- app.add_task() -------------------------------------------------------- #


def test_a_function_added_twice_before_the_start_runs_twice(app: OldmanServer):
    runs = []

    async def job():
        runs.append(1)

    @app.get("/")
    async def handler(request):
        await asyncio.sleep(0.05)
        return text("ok")

    app.add_task(job)
    app.add_task(job)
    app.test_client.get("/")
    assert len(runs) == 2


def test_a_stop_ends_the_tasks_without_a_name(app: OldmanServer):
    seen = []

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    @app.get("/")
    async def handler(request):
        app.add_task(Lonely(seen).run())
        await asyncio.sleep(0.01)
        gc.collect()
        return text("ok")

    app.test_client.get("/")
    assert seen == ["cancelled", "ended", "stopped"]


@pytest.mark.asyncio
async def test_a_name_used_again_leaves_no_task_behind(app, caplog):
    app.tasks._open()
    first = app.add_task(forever(), name="x")
    second = app.add_task(forever(), name="x")
    third = app.add_task(forever(), name="x")
    app.add_task(forever(), name="y")
    app.add_task(forever(), name="y")

    assert app.get_task("x") is third
    # Once for a name: a request handler may add its task each time.
    assert caplog.text.count("a task named x runs already") == 1
    assert caplog.text.count("a task named y runs already") == 1
    await asyncio.sleep(0)
    await app._end_tasks(1)
    assert first.cancelled() and second.cancelled() and third.cancelled()
    assert not app.tasks._doubled  # of names that are gone


@pytest.mark.asyncio
async def test_ended_tasks_with_names_do_not_pile_up(app: OldmanServer):
    app.tasks._open()
    running = app.add_task(forever(), name="running")
    for number in range(2500):
        await app.add_task(asyncio.sleep(0), name=f"job-{number}")
    assert len(app._task_registry) <= 1000
    assert app.get_task("running") is running
    assert app.get_task("job-2499").done()
    await app._end_tasks(1)


async def add_tasks(app, seen):
    async def job(name):
        await asyncio.sleep(0.01)
        seen.append(name)

    named = app.add_task(job("named"), name="job")
    assert app.get_task("job") is named
    unnamed = app.add_task(job("unnamed"))
    await asyncio.wait_for(asyncio.wait([named, unnamed]), 5)
    assert app.loop is asyncio.get_running_loop()


def stopping(app, seen):
    async def cleans_up():
        try:
            await forever()
        finally:
            await asyncio.sleep(0.01)
            seen.append("cleaned up")

    app.tasks.add("collector", cleans_up)

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    @app.get("/")
    async def handler(request):
        await add_tasks(app, seen)
        return text(app.tasks.status()["collector"]["status"])


SEEN = ["named", "unnamed", "cleaned up", "stopped"]


@pytest.mark.asyncio
async def test_tasks_under_create_server(app: OldmanServer, port):
    seen = []
    stopping(app, seen)
    server = await app.create_server(
        host="127.0.0.1", port=port, return_asyncio_server=True
    )
    await server.startup()
    await server.before_start()
    await server.after_start()

    assert await get(port) == "running"

    await server.before_stop()
    await server.close()
    await server.after_stop()
    assert seen == SEEN


def test_tasks_with_the_reusable_client(app: OldmanServer):
    seen = []
    stopping(app, seen)
    with ReusableClient(app) as client:
        _, response = client.get("/")
        assert response.text == "running"
    assert seen == SEEN


@pytest.mark.asyncio
async def test_tasks_with_the_async_client(app: OldmanServer):
    seen = []
    stopping(app, seen)
    async with app.async_test_client as client:
        _, response = await client.get("/")
        assert response.text == "running"
    assert seen == SEEN


@pytest.mark.parametrize("asked", [0, 1])
def test_tasks_of_an_application_with_two_addresses(app, asked):
    # They end once, when the requests of both have, and before the listeners
    # of either. Each address answers its requests before it closes.
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 5
    seen = []
    # Two ports: macOS has no 127.0.0.2.
    ports = [get_port(), get_port()]

    async def ends():
        await asyncio.sleep(0.05)
        seen.append("spawned")

    app.tasks.add("collector", forever)

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    @app.get("/")
    async def handler(request):
        app.stop(terminate=False)
        await asyncio.sleep(0.3)  # the other address has stopped
        app.tasks.spawn(ends)
        return text(app.tasks.status()["collector"]["status"])

    @app.after_server_start
    async def ask(app):
        async def request():
            seen.append(await get(ports[asked]))

        app.ctx.request = asyncio.create_task(request())

    for port in ports:
        app.prepare(host="127.0.0.1", port=port, single_process=True)
    OldmanServer.serve_single(primary=app)
    assert sorted(seen[:2]) == ["running", "spawned"]
    assert seen[2:] == ["stopped", "stopped"]


# --- One stop, several runs ------------------------------------------------ #


def test_a_cleanup_is_waited_for_when_the_requests_took_all_the_time(app, port):
    app.config.GRACEFUL_SHUTDOWN_TIMEOUT = 0.3
    seen = []

    async def consumer():
        try:
            await forever()
        finally:
            await asyncio.sleep(0.05)
            seen.append("closed")

    app.tasks.add("consumer", consumer)

    @app.get("/")
    async def handler(request):
        app.stop(terminate=False)
        await asyncio.sleep(5)

    @app.after_server_start
    async def ask(app):
        app.ctx.request = asyncio.create_task(get(port))

    @app.after_server_stop
    async def stopped(app):
        seen.append("stopped")

    app.run(host="127.0.0.1", port=port, single_process=True)
    assert seen == ["closed", "stopped"]


def test_a_task_added_by_a_listener_is_gone_with_its_run(app: OldmanServer):
    app.tasks.add("for good", forever)

    @app.before_server_start
    async def begin(app):
        app.tasks.add("of this run", forever)

    @app.get("/")
    async def handler(request):
        return text(" ".join(app.tasks.status()))

    for _ in range(2):
        _, response = app.test_client.get("/")
        assert response.text == "for good of this run"


def test_a_task_stopped_before_the_server_serves_does_not_start(app):
    app.tasks.add("optional", forever)
    app.tasks.add("early", forever)

    @app.before_server_start
    async def begin(app):
        await app.tasks.stop("optional")
        await app.tasks.start("early")
        app.ctx.early = app.tasks.status()["early"]

    @app.get("/")
    async def handler(request):
        status = app.tasks.status()
        assert status["early"] == app.ctx.early
        return text(status["optional"]["status"])

    for _ in range(2):  # the listener decides again in each run
        _, response = app.test_client.get("/")
        assert response.text == "stopped"


@pytest.mark.asyncio
async def test_start_and_remove_while_the_server_stops():
    tasks = TaskManager()
    starts, errors = [], []

    async def persistent():
        starts.append(1)
        try:
            await forever()
        finally:
            await asyncio.sleep(0.05)

    async def late():
        await asyncio.sleep(0.02)
        try:
            await tasks.start("kept")
        except RuntimeError as error:
            errors.append(str(error))

    tasks._open()
    tasks.add("kept", persistent, restart_delay=0)
    tasks.add("removed", persistent, restart_delay=0)
    tasks._serve()
    await asyncio.sleep(0)
    removal = asyncio.create_task(tasks.remove("removed"))
    await asyncio.sleep(0)
    tasks.spawn(late)
    await tasks._end(5)
    await removal
    await asyncio.sleep(0.02)

    assert list(tasks.status()) == ["kept"] and len(starts) == 2
    assert len(errors) == 1 and "has stopped" in errors[0]


@pytest.mark.asyncio
async def test_a_start_that_outlasts_the_stop_starts_nothing():
    # It waits for a cleanup that takes longer than the server's stop does.
    tasks = TaskManager()

    async def slow_to_end():
        try:
            await forever()
        finally:
            await asyncio.sleep(0.1)

    tasks._open()
    tasks.add("slow", slow_to_end)
    tasks._serve()
    await asyncio.sleep(0)
    starting = asyncio.create_task(tasks.start("slow"))
    await asyncio.sleep(0)
    await tasks._end(0.02, keep=starting)
    await starting
    assert tasks.status()["slow"]["status"] == "stopped" and not list(tasks)


def test_a_run_without_a_stop_leaves_nothing_behind():
    # Its loop was closed with the task running, or waiting for its restart.
    tasks = TaskManager()

    async def returns():
        pass

    async def run(stop):
        tasks._open()
        tasks._serve()
        await asyncio.sleep(0.01)
        status = {name: each["status"] for name, each in tasks.status().items()}
        if stop:
            await tasks._end(1)
        return status

    tasks.add("runs", forever)
    tasks.add("waits", returns)
    for stop in (False, True, False):
        assert asyncio.run(run(stop)) == {"runs": "running", "waits": "restarting"}


@pytest.mark.asyncio
async def test_a_task_cancelled_before_it_begins():
    async def never():
        raise AssertionError

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        task = TaskManager().spawn(never)
        task.cancel()
        await asyncio.wait([task])
        await asyncio.sleep(0)
        gc.collect()
    assert task.cancelled()
    assert not [each for each in caught if "never'" in str(each.message)]
