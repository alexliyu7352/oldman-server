import asyncio

from asyncio.tasks import Task
from unittest.mock import Mock

import pytest

from oldman_server.app import OldmanServer
from oldman_server.application.state import ApplicationServerInfo, ServerStage
from oldman_server.response import empty


try:
    from unittest.mock import AsyncMock
except ImportError:
    from tests.framework.asyncmock import AsyncMock  # type: ignore

pytestmark = pytest.mark.asyncio


async def dummy(n=0):
    for _ in range(n):
        await asyncio.sleep(1)
    return True


@pytest.fixture(autouse=True)
def mark_app_running(app: OldmanServer):
    app.state.server_info.append(
        ApplicationServerInfo(
            stage=ServerStage.SERVING, settings={}, server=AsyncMock()
        )
    )


async def test_add_task_returns_task(app: OldmanServer):
    task = app.add_task(dummy())

    assert isinstance(task, Task)
    assert len(app._task_registry) == 0


async def test_add_task_with_name(app: OldmanServer):
    task = app.add_task(dummy(), name="dummy")

    assert isinstance(task, Task)
    assert len(app._task_registry) == 1
    assert task is app.get_task("dummy")

    for task in app.tasks:
        assert task in app._task_registry.values()


async def test_add_future_with_name(app: OldmanServer):
    # Only a Task has a name: app.stop() raised for a future, and the app
    # could not be stopped.
    future = asyncio.gather(dummy(3), dummy(3))
    task = app.add_task(future, name="both")

    assert isinstance(task, Task) and task is app.get_task("both")
    assert task.get_name() == "both"

    await asyncio.sleep(0)
    app.shutdown_tasks(timeout=0)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert future.done()


async def test_add_task_that_is_one(app: OldmanServer):
    task = asyncio.create_task(dummy())

    assert app.add_task(task, name="dummy") is task


async def test_cancel_task(app: OldmanServer):
    task = app.add_task(dummy(3), name="dummy")

    assert task
    assert not task.done()
    assert not task.cancelled()

    await asyncio.sleep(0.1)

    assert not task.done()
    assert not task.cancelled()

    await app.cancel_task("dummy")

    assert task.cancelled()


async def test_purge_tasks(app: OldmanServer):
    app.add_task(dummy(3), name="dummy")

    await app.cancel_task("dummy")

    assert len(app._task_registry) == 1

    app.purge_tasks()

    assert len(app._task_registry) == 0


async def test_purge_tasks_with_create_task(app: OldmanServer):
    app.add_task(asyncio.create_task(dummy(3)), name="dummy")

    await app.cancel_task("dummy")

    assert len(app._task_registry) == 1

    app.purge_tasks()

    assert len(app._task_registry) == 0


def test_shutdown_tasks_on_app_stop():
    class TestOldmanServer(OldmanServer):
        shutdown_tasks = Mock()

    app = TestOldmanServer("Test")

    @app.route("/")
    async def handler(_):
        return empty()

    app.test_client.get("/")

    app.shutdown_tasks.assert_called_once_with()


async def test_shutdown_tasks_leaves_the_servers(app: OldmanServer):
    task = app.add_task(dummy(3), name="dummy")
    server = app.add_task(dummy(3), name="RunServer")

    await asyncio.sleep(0)
    app.shutdown_tasks()
    await asyncio.wait([task], timeout=1)

    assert task.cancelled()
    assert not server.cancelling()
    server.cancel()


def test_shutdown_tasks_leaves_those_of_an_earlier_run(app: OldmanServer):
    # One that did not end in time: its loop is closed, and cancelling raises.
    earlier = asyncio.new_event_loop()
    left = app.add_task(earlier.create_task(asyncio.sleep(3), name="left"), name="left")
    earlier.run_until_complete(asyncio.sleep(0))
    earlier.close()

    app.shutdown_tasks()
    asyncio.run(app._end_tasks(1))

    assert not left.done()
    left._log_destroy_pending = False


async def test_a_stop_cancels_a_task_that_an_earlier_cancellation_woke(app: OldmanServer):
    # Task.cancelling() stays above zero for one that goes on.
    async def worker():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        await asyncio.Event().wait()

    task = app.add_task(worker(), name="worker")
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and task.cancelling()

    await asyncio.wait_for(app._end_tasks(5), 1)

    assert task.cancelled()


async def test_a_task_that_begins_while_the_tasks_end_ends_as_well(app: OldmanServer):
    begun = []

    async def first():
        try:
            await asyncio.Event().wait()
        finally:
            begun.append(app.add_task(asyncio.Event().wait(), name="second"))

    app.add_task(first(), name="first")
    await asyncio.sleep(0)

    await asyncio.wait_for(app._end_tasks(5), 1)

    assert begun[0].cancelled() and not list(app.tasks)


async def test_task_result_is_preserved(app: OldmanServer):
    async def return_value(x):
        await asyncio.sleep(0)
        return x

    task = app.add_task(return_value(42), name="return_42")

    result = await task

    assert result == 42
    assert task.result() == 42


async def test_task_result_with_callable(app: OldmanServer):
    async def coro_with_app(app):
        await asyncio.sleep(0)
        return app.name

    task = app.add_task(coro_with_app, name="return_app_name")

    result = await task

    assert result == app.name
    assert task.result() == app.name
