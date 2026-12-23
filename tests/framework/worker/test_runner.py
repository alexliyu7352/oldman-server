import asyncio
import sys
from unittest.mock import Mock, call, patch

import pytest
from oldman_server.app import OldmanServer
from oldman_server.server.runners import (
    _exits,
    _run_server_forever,
    _run_shutdown_coro,
    serve,
)


@patch("oldman_server.server.runners._serve_http_1")
def test_run_http_1(_serve_http_1: Mock, app: OldmanServer):
    serve("", 0, app)
    _serve_http_1.assert_called_once()


@patch("oldman_server.server.runners.remove_unix_socket")
@pytest.mark.parametrize("do_cleanup", (True, False))
def test_run_server_forever(remove_unix_socket: Mock, do_cleanup: bool):
    loop = Mock()
    cleanup = Mock()
    loop.run_forever = Mock(side_effect=KeyboardInterrupt())
    start = Mock()
    before_stop = Mock()
    before_stop.return_value = Mock()
    after_stop = Mock()
    after_stop.return_value = Mock()
    unix = Mock()

    with pytest.raises(KeyboardInterrupt):
        _run_server_forever(
            loop,
            start,
            before_stop,
            after_stop,
            cleanup if do_cleanup else None,
            unix,
            12345,
        )

    start.assert_called_once_with()
    loop.run_forever.assert_called_once_with()
    # Each stop phase runs as one task.
    loop.create_task.assert_has_calls(
        [call(before_stop.return_value), call(after_stop.return_value)]
    )
    loop.run_until_complete.assert_has_calls(
        [call(loop.create_task.return_value)] * 2
    )

    if do_cleanup:
        cleanup.assert_called_once_with()
    else:
        cleanup.assert_not_called()

    remove_unix_socket.assert_called_once_with(unix)
    loop.close.assert_called_once_with()


def test_a_step_of_the_stop_ends_though_another_task_exits():
    # In the turn of the loop in which the step ends as well.
    loop = asyncio.new_event_loop()

    async def step():
        event = asyncio.Event()

        async def other():
            await event.wait()
            sys.exit(3)

        step.task = loop.create_task(other())
        await asyncio.sleep(0.01)
        event.set()
        return "done"

    try:
        assert _run_shutdown_coro(loop, step) == "done"
        assert _exits.pop(loop).code == 3
    finally:
        loop.close()


def test_a_step_of_the_stop_may_exit_itself():
    loop = asyncio.new_event_loop()

    async def step():
        sys.exit(5)

    try:
        with pytest.raises(SystemExit) as exit:
            _run_shutdown_coro(loop, step)
        assert exit.value.code == 5 and loop not in _exits
    finally:
        loop.close()
