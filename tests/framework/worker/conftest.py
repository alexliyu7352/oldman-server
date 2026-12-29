import signal

import pytest


def pytest_collection_modifyitems(items):
    """Group all worker tests to run on same xdist worker.

    These tests spawn processes and can conflict with parallel execution.
    """
    for item in items:
        if "/worker/" in str(item.fspath):
            item.add_marker(pytest.mark.xdist_group(name="process_spawning"))


@pytest.fixture(autouse=True)
def handlers():
    """What a manager or a reloader handles stays when a test is over."""
    before = [(each, signal.getsignal(each)) for each in (signal.SIGINT, signal.SIGTERM)]
    yield
    for each, handler in before:
        signal.signal(each, handler)
