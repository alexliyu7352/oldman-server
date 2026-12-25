import asyncio
import warnings

from os import getenv

from oldman_server.compat import OS_IS_WINDOWS
from oldman_server.log import error_logger
from oldman_server.utils import str_to_bool


def _use_policy(get_policy_class) -> None:
    """Make get_policy_class()'s the event loop policy, unless it is already."""
    # Python 3.14 deprecates policies and 3.16 removes them: every loop the
    # package creates has to come from a loop factory before 3.16 is supported.
    # Until then the warning is for this package, not for the application.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        policy_class = get_policy_class()  # naming the class warns as well
        if not isinstance(asyncio.get_event_loop_policy(), policy_class):
            asyncio.set_event_loop_policy(policy_class())


def try_use_uvloop() -> None:
    """Use uvloop instead of the default asyncio loop."""
    if OS_IS_WINDOWS:
        error_logger.warning(
            "You are trying to use uvloop, but uvloop is not compatible "
            "with your system. You can disable uvloop completely by setting "
            "the 'USE_UVLOOP' configuration value to false, or simply not "
            "defining it and letting oldman-server handle it for you. "
            "oldman-server will now continue to run using the default event loop."
        )
        return

    try:
        import uvloop  # type: ignore
    except ImportError:
        error_logger.warning(
            "You are trying to use uvloop, but uvloop is not "
            "installed in your system. In order to use uvloop "
            "you must first install it. Otherwise, you can disable "
            "uvloop completely by setting the 'USE_UVLOOP' "
            "configuration value to false. oldman-server will now continue "
            "to run with the default event loop."
        )
        return

    uvloop_install_removed = str_to_bool(getenv("OLDMAN_SERVER_NO_UVLOOP", "no"))
    if uvloop_install_removed:
        error_logger.info(
            "The 'OLDMAN_SERVER_NO_UVLOOP' environment variable is set, but "
            "oldman-server always installs uvloop and uses it. To keep the "
            "default event loop policy, set the 'USE_UVLOOP' configuration "
            "value to false."
        )

    _use_policy(lambda: uvloop.EventLoopPolicy)


def try_windows_loop():
    """Try to use the WindowsSelectorEventLoopPolicy instead of the default"""
    if not OS_IS_WINDOWS:
        error_logger.warning(
            "You are trying to use an event loop policy that is not "
            "compatible with your system. You can simply let oldman-server "
            "handle selecting the best loop for you. oldman-server will now "
            "continue to run using the default event loop."
        )
        return

    _use_policy(lambda: asyncio.WindowsSelectorEventLoopPolicy)
