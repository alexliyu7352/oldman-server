from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Iterable
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Callable

from oldman_server.helpers import accepts
from oldman_server.log import error_logger


if TYPE_CHECKING:
    from oldman_server import OldmanServer


def trigger_events(
    events: Iterable[Callable[..., Any]] | None,
    loop,
    app: OldmanServer | None = None,
    **kwargs,
):
    """Trigger event callbacks (functions or async)

    Args:
        events (Optional[Iterable[Callable[..., Any]]]): [description]
        loop ([type]): [description]
        app (Optional[OldmanServer], optional): [description]. Defaults to None.
    """
    if events:
        for event in events:
            # By the signature, not by calling it: a TypeError the event
            # raises is its own.
            first = () if not app else (app,)
            if accepts(event, *first, **kwargs) or not accepts(event, *first, loop, **kwargs):
                result = event(*first, **kwargs)
            else:
                result = event(*first, loop, **kwargs)
            if isawaitable(result):
                loop.run_until_complete(result)


def trigger_stop_events(
    name: str,
    events: Iterable[Callable[..., Any]] | None,
    loop,
    app: OldmanServer,
):
    """trigger_events() for main_process_stop and reload_process_stop (`name`).
    As those of the server's own stop (SignalRouter._dispatch), each runs even
    if an earlier one failed, and the first failure is raised in the end. None
    is reported as server.exception.report: only a serving process does that."""
    failure = None
    for event in events or ():
        try:
            trigger_events((event,), loop, app)
        except (Exception, CancelledError) as e:
            if failure is None:
                failure = e
                error_logger.error("%r in a listener of %s", e, name)
            else:
                error_logger.exception("Exception in a listener of %s", name)
    if failure is not None:
        raise failure
