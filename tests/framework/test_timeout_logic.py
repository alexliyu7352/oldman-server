import asyncio

from unittest.mock import Mock

import pytest

from oldman_server import OldmanServer
from oldman_server.exceptions import RequestTimeout, ServiceUnavailable
from oldman_server.http import Stage
from oldman_server.server import HttpProtocol
from oldman_server.server.protocols import http_protocol


@pytest.fixture
def app():
    return OldmanServer("test")


@pytest.fixture
def mock_transport():
    return Mock()


@pytest.fixture
def protocol(app, mock_transport):
    loop = asyncio.new_event_loop()
    protocol = HttpProtocol(loop=loop, app=app)
    protocol.connection_made(mock_transport)
    task = protocol._task
    protocol._setup_connection()
    protocol._http.init_for_request()
    protocol._task = Mock(spec=asyncio.Task)
    protocol._task.cancel = Mock()
    yield protocol
    # Left pending, asyncio reports it as an error once it is collected, in
    # whichever test runs then.
    task.cancel()
    loop.run_until_complete(asyncio.wait([task]))
    loop.close()


def test_setup(protocol: HttpProtocol):
    assert protocol._task is not None
    assert protocol._http is not None
    assert protocol._time is not None


def test_check_timeouts_no_timeout(protocol: HttpProtocol):
    protocol.keep_alive_timeout = 1
    protocol.loop.call_later = Mock()
    protocol.check_timeouts()
    protocol._task.cancel.assert_not_called()
    assert protocol._http.stage is Stage.IDLE
    assert protocol._http.exception is None
    protocol.loop.call_later.assert_called_with(
        protocol.keep_alive_timeout / 2, protocol.check_timeouts
    )


def test_check_timeouts_keep_alive_timeout(protocol: HttpProtocol):
    protocol._http.stage = Stage.IDLE
    protocol._time = 0
    protocol.check_timeouts()
    protocol._task.cancel.assert_called_once()
    assert protocol._http.exception is None


def test_check_timeouts_request_timeout(protocol: HttpProtocol):
    protocol._http.stage = Stage.REQUEST
    protocol._time = 0
    protocol.check_timeouts()
    protocol._task.cancel.assert_called_once()
    assert isinstance(protocol._http.exception, RequestTimeout)


def test_check_timeouts_response_timeout(protocol: HttpProtocol):
    protocol._http.stage = Stage.HANDLER
    protocol._time = 0
    protocol.check_timeouts()
    protocol._task.cancel.assert_called_once()
    assert isinstance(protocol._http.exception, ServiceUnavailable)


@pytest.mark.parametrize(
    "stage,setting,seconds",
    (
        (Stage.IDLE, "keep_alive_timeout", 0),
        (Stage.REQUEST, "request_timeout", 0),
        (Stage.HANDLER, "response_timeout", 0.05),
    ),
)
def test_check_timeouts_under_a_tenth_of_a_second(
    protocol: HttpProtocol, monkeypatch, stage, setting, seconds
):
    protocol._http.stage = stage
    setattr(protocol, setting, seconds)
    for passed, times in ((0.09, 0), (0.11, 1)):
        monkeypatch.setattr(
            http_protocol, "current_time", lambda: protocol._time + passed
        )
        protocol.check_timeouts()
        assert protocol._task.cancel.call_count == times


def test_check_timeouts_no_response_timeout_once_the_response_started(
    protocol: HttpProtocol, mock_transport
):
    # RESPONSE_TIMEOUT runs until the response starts, as on the native
    # host: a stream that sends slowly is not cut.
    protocol._http.stage = Stage.RESPONSE
    protocol._time = 0
    protocol.check_timeouts()
    protocol._task.cancel.assert_not_called()
    mock_transport.abort.assert_not_called()
    assert protocol._http.exception is None


def test_check_timeouts_write_timeout(protocol: HttpProtocol, mock_transport):
    # A write waiting for the client past KEEP_ALIVE_TIMEOUT +
    # GRACEFUL_TCP_CLOSE_TIMEOUT cuts the connection (connection_lost then
    # cancels the handler).
    waiting = mock_transport.get_write_buffer_size
    waiting.return_value = 3 << 20
    protocol._http.stage = Stage.RESPONSE
    protocol.pause_writing()
    # It took a MiB meanwhile: the time starts again.
    protocol._write_paused_at = 0
    waiting.return_value = 2 << 20
    protocol.check_timeouts()
    mock_transport.abort.assert_not_called()
    # It took less.
    protocol._write_paused_at = 0
    waiting.return_value = (1 << 20) + 1
    protocol.check_timeouts()
    mock_transport.abort.assert_called_once()
    assert protocol._http.exception is None


def test_a_connection_is_idle_a_second_after_it_was_made(app, mock_transport):
    """Before its task has begun as well: the server may stop in the same turn
    of the loop."""
    loop = asyncio.new_event_loop()
    protocol = HttpProtocol(loop=loop, app=app)
    protocol.connection_made(mock_transport)
    mock_transport.is_closing.return_value = False
    mock_transport.get_write_buffer_size.return_value = 0
    assert protocol.close_if_idle() is False
    mock_transport.close.assert_not_called()
    protocol._time -= 1
    assert protocol.close_if_idle() is True
    mock_transport.close.assert_called_once()
    protocol._task.cancel()
    loop.run_until_complete(asyncio.wait([protocol._task]))
    loop.close()


def test_a_protocol_with_a_connection_made_of_its_own_is_not_overdue(app, mock_transport):
    """One that does not call HttpProtocol's has no time but that of its
    creation."""

    class Own(HttpProtocol):
        def connection_made(self, transport):
            self.transport = transport
            self.recv_buffer = bytearray()
            self._task = Mock(spec=asyncio.Task)

    loop = asyncio.new_event_loop()
    protocol = Own(loop=loop, app=app)
    protocol.connection_made(mock_transport)
    protocol._setup_connection()
    protocol.check_timeouts()
    protocol._task.cancel.assert_not_called()
    protocol._callback_check_timeouts.cancel()
    loop.close()
