"""credential_guard(): a view answers as with the framework's check alone, and
on the native host without calling it where app.known_credentials says how."""

import asyncio
import copy
import gc
import inspect
import pickle
import re
import sys
import weakref

from functools import partial, wraps
from math import inf
from time import monotonic, time
from types import SimpleNamespace

import pytest

from oldman_server import Blueprint, OldmanServer
from oldman_server.compat import Header
from oldman_server.config import Config
from oldman_server.credentials import REMEMBERED, KnownCredentials, _numbers, credential_guard
from oldman_server.native import native_server
from oldman_server.request import Request
from oldman_server.response import json, text
from oldman_server.views import HTTPMethodView

from tests.framework.client import RawClient


# What only the native host does: the asyncio server always calls the check.
native_only = pytest.mark.skipif(not native_server(Config()), reason="native host")


class Caller:
    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return self.name


PROGRAM = Caller("a program")  # the user of every caller below
MONITOR, WORKER, OPS = "key-of-the-monitor", "key-of-one-worker", "Basic b3BzOmtleQ=="
KEYS = {MONITOR: Caller("monitor"), WORKER: Caller("worker"), "鑰匙": Caller("unicode")}
ACCOUNTS = {OPS: Caller("ops")}
DECIDED = ("auth", "user", "session")
# What only a check can judge, until it is remembered.
SIGNED, SIGNED_FOR_WORKER = f"Bearer {'e30.' * 90}signed", "Bearer signed-for-the-worker"
TOKENS = {
    SIGNED: Caller("monitor"),
    SIGNED_FOR_WORKER: Caller("worker"),
    "Bearer 憑證": Caller("unicode"),
}


def known(keys=KEYS, accounts=ACCOUNTS, decided=DECIDED, complete=True):
    def values(callers):
        return {
            value: {"user": PROGRAM, "auth": caller}
            for value, caller in callers.items()
        }

    return KnownCredentials(
        {"X-API-Key": values(keys), "authorization": values(accounts)},
        decided=decided,
        complete=complete,
    )


def authenticate(request):
    """As frameworks do it: who was found already, then one way after another."""
    ctx = request.ctx
    for name in DECIDED:
        if hasattr(ctx, name):
            return getattr(ctx, name)
    headers = request.headers
    token = headers.get("authorization") == "Bearer signed"
    return (
        KEYS.get(headers.get("x-api-key"))
        or ACCOUNTS.get(headers.get("authorization"))
        or TOKENS.get(headers.get("authorization"))
        or (Caller("token") if token else None)
    )


def protected(calls, callers=("monitor", "ops", "unicode"), guard=True):
    """An authentication decorator; `calls` gets the calls of its check."""

    def admitted(caller):
        return caller.name in callers

    async def refuse(request):
        return text("Who is it?", 401, {"www-authenticate": "Basic"})

    def decorator(handler):
        @wraps(handler)
        async def check(*args, **kwargs):
            calls.append("check")
            given = (*args[:2], kwargs.get("request"))
            request = next(one for one in given if isinstance(one, Request))
            caller = authenticate(request)
            if caller is None:
                return await refuse(request)
            request.ctx.user, request.ctx.auth = PROGRAM, caller
            if not admitted(caller):
                return text("Not for you", 403)
            return await handler(*args, **kwargs)

        if not guard:
            return check
        return credential_guard(
            handler, check, admits=lambda values: admitted(values["auth"]), refuse=refuse
        )

    return decorator


async def show(request, **parameters):
    """The context and the parameters, as the view finds them."""
    return json({**{k: repr(v) for k, v in sorted(vars(request.ctx).items())}, **parameters})


async def ask(client, path, *headers, method="GET"):
    """The whole answer, but for its date."""
    head = [f"{method} {path} HTTP/1.1".encode(), b"Host: x", b"Connection: close"]
    head += [name.encode() + b": " + (value if isinstance(value, bytes) else value.encode())
             for name, value in headers]
    raw = RawClient("127.0.0.1", client.port)
    await raw.connect()
    await raw.send(b"\r\n".join(head) + b"\r\n\r\n")
    answer = await asyncio.wait_for(raw.recv(), 10)
    await raw.close()
    return re.sub(rb"(?i)\r\ndate:[^\r]*", b"", answer).decode("latin-1")


def status(answer):
    return int(answer.split(" ", 2)[1])


def spared(app, calls):
    """Whether the check was not called (never so on the asyncio server)."""
    count = len(calls)
    calls.clear()
    return count == 0 if native_server(app.config) else True


KEY, BASIC = "x-api-key", "authorization"
#: What is sent, and whether the list says how it is answered.
REQUESTS = {
    "nothing": ([], True),
    "a key": ([(KEY, MONITOR)], True),
    "a header in capitals": ([("X-API-KEY", MONITOR)], True),
    "a key among spaces": ([(KEY, f"  {MONITOR}\t ")], True),
    "an account": ([(BASIC, OPS)], True),
    "a key that is not ASCII": ([(KEY, "鑰匙")], True),
    "a key not for this view": ([(KEY, WORKER)], False),
    "a wrong key": ([(KEY, "key-of-the-monitoR")], False),
    "wrong in its first eight": ([(KEY, "Key-of-the-monitor")], False),
    "wrong in its second eight": ([(KEY, "key-of-the-Monitor")], False),
    "a shorter key": ([(KEY, MONITOR[:-1])], False),
    "a longer key": ([(KEY, MONITOR + "r")], False),
    "no key in the header": ([(KEY, "")], False),
    "bytes that are no text": ([(KEY, b"\xff\xfe")], False),
    "a key, then a wrong one": ([(KEY, MONITOR), (KEY, "wrong")], False),
    "a wrong one, then a key": ([(KEY, "wrong"), (KEY, MONITOR)], False),
    "the same key twice": ([(KEY, MONITOR), (KEY, MONITOR)], False),
    "a key and an account": ([(KEY, MONITOR), (BASIC, OPS)], False),
    "a wrong key and an account": ([(KEY, "wrong"), (BASIC, OPS)], False),
    "a key and a token": ([(KEY, MONITOR), (BASIC, "Bearer signed")], False),
    "a token": ([(BASIC, "Bearer signed")], False),
    "a wrong token": ([(BASIC, "Bearer forged")], False),
    "an account as a key": ([(KEY, OPS)], False),
    "names that are like it": ([("x-api-keys", MONITOR), ("api-key", MONITOR)], True),
    "a key and a cookie": ([(KEY, MONITOR), ("cookie", "session=1")], True),
}


def replace_headers(request):
    request.headers = Header({"x-api-key": MONITOR})


#: What request middleware did, and whether the list still says anything.
BEFORE = {
    "nothing": (lambda request: None, True),
    "read a header": (lambda request: request.headers.get("x-api-key") and None, True),
    "removed the key": (lambda request: request.headers.pop("x-api-key", None) and None, False),
    "brought a key": (lambda request: request.headers.update({"x-api-key": MONITOR}), False),
    "replaced the headers": (replace_headers, False),
    "another name": (lambda request: setattr(request.ctx, "locale", "zh"), True),
    "a caller": (lambda request: setattr(request.ctx, "auth", KEYS[MONITOR]), False),
    "nobody": (lambda request: setattr(request.ctx, "auth", None), False),
    "a user": (lambda request: setattr(request.ctx, "user", Caller("monitor")), False),
    "a session": (lambda request: setattr(request.ctx, "session", Caller("signed in")), False),
}


@pytest.mark.parametrize("before", BEFORE)
async def test_it_answers_as_the_check_alone(before):
    app, calls = OldmanServer("alike"), []
    middleware, says = BEFORE[before]
    app.on_request(middleware)
    app.known_credentials = known()
    app.get("/guarded")(protected(calls)(show))
    app.get("/checked", name="checked")(protected([], guard=False)(show))
    statuses = set()
    async with app.async_test_client as client:
        for name, (headers, listed) in REQUESTS.items():
            expected = await ask(client, "/checked", *headers)
            assert await ask(client, "/guarded", *headers) == expected, name
            assert spared(app, calls) == (listed and says or not native_server(app.config)), name
            statuses.add(status(expected))
    if says:
        assert statuses == {200, 401, 403}


#: The same, of tokens that are remembered.
REMEMBERED_REQUESTS = {
    "a remembered token": ([(BASIC, SIGNED)], True),
    "a header in capitals": ([("AUTHORIZATION", SIGNED)], True),
    "a token among spaces": ([(BASIC, f"  {SIGNED}\t ")], True),
    "a token that is not ASCII": ([(BASIC, "Bearer 憑證")], True),
    "an account": ([(BASIC, OPS)], True),
    "a token and a cookie": ([(BASIC, SIGNED), ("cookie", "session=1")], True),
    "a token not for this view": ([(BASIC, SIGNED_FOR_WORKER)], False),
    "a token that is not remembered": ([(BASIC, "Bearer signed")], False),
    "another case": ([(BASIC, SIGNED.replace("Bearer", "bearer"))], False),
    "two spaces": ([(BASIC, SIGNED.replace(" ", "  "))], False),
    "wrong at its end": ([(BASIC, SIGNED[:-1] + "D")], False),
    "a shorter token": ([(BASIC, SIGNED[:-1])], False),
    "a longer token": ([(BASIC, SIGNED + "=")], False),
    "nothing in the header": ([(BASIC, "")], False),
    "bytes that are no text": ([(BASIC, b"Bearer \xff")], False),
    "the same token twice": ([(BASIC, SIGNED), (BASIC, SIGNED)], False),
    "two tokens": ([(BASIC, SIGNED_FOR_WORKER), (BASIC, SIGNED)], False),
    "a token and a key": ([(BASIC, SIGNED), (KEY, MONITOR)], False),
    "a token and a wrong key": ([(KEY, "wrong"), (BASIC, SIGNED)], False),
    "a token as a key": ([(KEY, SIGNED)], False),
    "a key": ([(KEY, MONITOR)], True),
    "nobody": ([], True),
}


def now():
    """time.monotonic(), once it has gone on. On Windows it goes in steps of
    16 ms before Python 3.13, and what began in the step in which the list was
    made or forgot is not remembered."""
    last = monotonic()
    while (time := monotonic()) == last:
        pass
    return time


def remember(listed, token, caller=None, until=inf, began=None):
    values = {"user": PROGRAM, "auth": caller or TOKENS[token]}
    listed.remember("Authorization", token, values, until, began=now() if began is None else began)


@pytest.mark.parametrize("before", BEFORE)
async def test_a_remembered_value_answers_as_the_check_alone(before):
    app, calls = OldmanServer("remembered_alike"), []
    middleware, says = BEFORE[before]
    app.on_request(middleware)
    app.known_credentials = known()
    for token in TOKENS:
        remember(app.known_credentials, token)
    app.get("/guarded")(protected(calls)(show))
    app.get("/checked", name="checked")(protected([], guard=False)(show))
    async with app.async_test_client as client:
        for name, (headers, listed) in REMEMBERED_REQUESTS.items():
            expected = await ask(client, "/checked", *headers)
            for _ in range(2):
                assert await ask(client, "/guarded", *headers) == expected, name
                assert spared(app, calls) == (listed and says or not native_server(app.config)), name


def signed(listed, calls, until=lambda: inf, callers=("monitor", "worker")):
    """A view for those with a token, which its check remembers."""

    async def refuse(request):
        return text("Who is it?", 401)

    async def check(request):
        began = now()
        calls.append("check")
        caller = TOKENS.get(request.headers.get("authorization"))
        if caller is None:
            return await refuse(request)
        remember(listed, request.headers["authorization"], until=until(), began=began)
        request.ctx.user, request.ctx.auth = PROGRAM, caller
        return await show(request) if caller.name in callers else text("Not for you", 403)

    return credential_guard(
        show, check, admits=lambda values: values["auth"].name in callers, refuse=refuse
    )


def tokens_only():
    return KnownCredentials({"authorization": {}}, decided=DECIDED, complete=True)


async def test_the_check_remembers_what_it_found():
    app, calls = OldmanServer("finds"), []
    app.known_credentials = listed = tokens_only()
    app.get("/")(signed(listed, calls))
    app.get("/worker", name="worker")(signed(listed, calls, callers=("worker",)))
    async with app.async_test_client as client:
        first = await ask(client, "/", (BASIC, SIGNED))
        assert status(first) == 200 and calls == ["check"]
        calls.clear()
        for _ in range(3):
            assert await ask(client, "/", (BASIC, SIGNED)) == first and spared(app, calls)
        # What one view may take is not for another, however often it is asked for.
        for _ in range(3):
            assert status(await ask(client, "/worker", (BASIC, SIGNED))) == 403
            assert calls == ["check"]
            calls.clear()
            assert await ask(client, "/", (BASIC, SIGNED)) == first and spared(app, calls)
        assert status(await ask(client, "/")) == 401 and spared(app, calls)
        for _ in range(2):  # what is wrong is not remembered
            assert status(await ask(client, "/", (BASIC, "Bearer forged"))) == 401
            assert calls == ["check"]
            calls.clear()


@native_only
async def test_a_remembered_value_ends_by_itself():
    app, calls = OldmanServer("ends"), []
    app.known_credentials = listed = tokens_only()
    until = monotonic() + 0.5
    app.get("/")(signed(listed, calls, until=lambda: until))
    async with app.async_test_client as client:
        remember(listed, SIGNED, until=until)
        while not calls:
            began = now()
            assert status(await ask(client, "/", (BASIC, SIGNED))) == 200
            assert monotonic() >= until if calls else began < until
        for over in monotonic(), -inf, float("nan"), 0:
            calls.clear()
            remember(listed, SIGNED, until=over)
            assert status(await ask(client, "/", (BASIC, SIGNED))) == 200
            assert calls == ["check"]
        # Another end, and other values, count at once.
        remember(listed, SIGNED, Caller("worker"), until=monotonic() + 3600)
        calls.clear()
        assert '"worker"' in await ask(client, "/", (BASIC, SIGNED)) and calls == []


@native_only
async def test_what_is_forgotten_is_the_checks_again():
    app, calls = OldmanServer("forgets"), []
    app.known_credentials = listed = known()
    paths = "/", "/other"
    for path in paths:
        app.get(path, name=path.strip("/") or "first")(signed(listed, calls))
    async with app.async_test_client as client:
        for _ in range(3):
            remember(listed, SIGNED)
            for path in paths:
                assert status(await ask(client, path, (BASIC, SIGNED))) == 200 and calls == []
            listed.forget()
            for path in paths:
                assert status(await ask(client, path, (BASIC, SIGNED))) == 200 and calls == ["check"]
                calls.clear()
                assert status(await ask(client, path, (KEY, MONITOR))) == 200 and calls == []
                listed.forget()
        # A check that began before does not bring it back; one that began since does.
        before = monotonic()
        listed.forget()
        for began, spares in (before, False), (listed._forgotten, False), (now(), True):
            listed.remember("authorization", SIGNED, {"auth": TOKENS[SIGNED]}, inf, began=began)
            calls.clear()
            assert status(await ask(client, "/", (BASIC, SIGNED))) == 200
            assert calls == ([] if spares else ["check"])
            calls.clear()
            listed.remember("authorization", SIGNED, {"auth": TOKENS[SIGNED]}, -inf, began=now())
        # Another list remembers nothing, and what the old one is given does not count.
        remember(listed, SIGNED)
        app.known_credentials = tokens_only()
        remember(listed, SIGNED)
        # Nor does the new one take what a check has found that began before it was made.
        remember(app.known_credentials, SIGNED, began=before)
        assert status(await ask(client, "/", (BASIC, SIGNED))) == 200 and calls == ["check"]
        remember(app.known_credentials, SIGNED, began=now())
        assert status(await ask(client, "/", (BASIC, SIGNED))) == 200 and calls == ["check"]


@native_only
async def test_those_remembered_last_are_kept():
    app, calls = OldmanServer("many"), []
    app.known_credentials = listed = tokens_only()
    app.get("/")(signed(listed, calls))

    async def kept(index):
        calls.clear()
        answer = await ask(client, "/", (BASIC, f"Bearer {index}"))
        assert status(answer) == (401 if calls else 200)
        return not calls

    async with app.async_test_client as client:
        for index in range(REMEMBERED):
            remember(listed, f"Bearer {index}", TOKENS[SIGNED])
        assert REMEMBERED == 1024 and await kept(0) and await kept(REMEMBERED - 1)
        remember(listed, "Bearer 5", TOKENS[SIGNED])  # again: the last now
        for index in range(REMEMBERED, REMEMBERED + 10):
            remember(listed, f"Bearer {index}", TOKENS[SIGNED])
        for index in 5, 11, REMEMBERED + 9:
            assert await kept(index), index
        for index in 0, 4, 6, 10:
            assert not await kept(index), index
        assert len(listed._remembered["authorization"]) == REMEMBERED


@native_only
async def test_a_view_asks_once_whether_it_admits_what_is_remembered():
    app, calls, asked = OldmanServer("asks_once"), [], []
    app.known_credentials = listed = tokens_only()

    def view(*callers):
        def admits(values):
            asked.append(values["auth"].name)
            return values["auth"].name in callers

        async def check(request):
            calls.append("check")
            return text("checked")

        return credential_guard(show, check, admits=admits, refuse=check)

    app.get("/")(view("monitor"))
    app.get("/worker", name="worker")(view("worker"))
    async with app.async_test_client as client:
        async def both(token):
            """Whether each of the views took it."""
            answers = [await ask(client, path, (BASIC, token)) for path in ("/", "/worker")]
            return ["checked" not in answer for answer in answers]

        for turn in range(3):
            remember(listed, SIGNED)
            for _ in range(3):
                assert await both(SIGNED) == [True, False]
            assert asked == ["monitor"] * 2
            asked.clear()
            remember(listed, SIGNED, Caller("worker"))  # anew: asked again
            assert await both(SIGNED) == [False, True]
            asked.clear()
        # The answers that are kept have as many places: these two share one.
        remember(listed, SIGNED)
        for _ in range(1023):
            next(_numbers)
        remember(listed, SIGNED_FOR_WORKER)
        numbers = [number for number, *_ in listed._remembered["authorization"].values()]
        assert numbers[1] - numbers[0] == 1024
        for _ in range(3):
            assert await both(SIGNED) == [True, False]
            assert await both(SIGNED_FOR_WORKER) == [False, True]


@native_only
async def test_applications_that_share_a_view_remember_for_themselves():
    calls, bp, apps = [], Blueprint("shared"), []
    bp.get("/")(protected(calls)(show))
    for index in range(2):
        app = OldmanServer(f"remembers_{index}")
        app.known_credentials = known()
        app.blueprint(bp)
        apps.append(app)
    remember(apps[0].known_credentials, SIGNED)
    remember(apps[1].known_credentials, SIGNED, KEYS[WORKER])
    for app, answers in (apps[0], 200), (apps[1], 403), (apps[0], 200):
        TOKENS[SIGNED].name = "monitor" if answers == 200 else "worker"
        try:
            async with app.async_test_client as client:
                assert status(await ask(client, "/", (BASIC, SIGNED))) == answers
        finally:
            TOKENS[SIGNED].name = "monitor"
        assert calls == ([] if answers == 200 else ["check"])
        calls.clear()


@native_only
async def test_a_view_that_forgets_while_it_is_asked():
    """The request goes on with what it found, which is released after it."""
    app, asked = OldmanServer("forgets_meanwhile"), []
    released = []

    class Last(Caller):
        def __del__(self):
            released.append(self.name)
            remember(listed, SIGNED, TOKENS[SIGNED])

    def admits(values):
        asked.append(values["auth"].name)
        if failing:
            raise LookupError("not yet")
        listed.forget()
        gc.collect()
        return True

    async def check(request):
        return text("checked")

    app.known_credentials = listed = tokens_only()
    app.get("/")(credential_guard(show, check, admits=admits, refuse=check))
    async with app.async_test_client as client:
        remember(listed, SIGNED, Caller("fails"))
        failing = True
        for _ in range(2):  # what it raises is raised, and nothing is forgotten
            assert status(await ask(client, "/", (BASIC, SIGNED))) == 500
        assert asked == ["fails"] * 2
        failing = False
        remember(listed, SIGNED, Last("last"))
        assert '"last"' in await ask(client, "/", (BASIC, SIGNED))
        gc.collect()
        assert released == ["last"]
        assert '"monitor"' in await ask(client, "/", (BASIC, SIGNED))
        assert "checked" in await ask(client, "/", (BASIC, SIGNED))
    assert asked[2:] == ["last", "monitor"]


@pytest.mark.parametrize("over", ("forgotten", "replaced", "dropped", "again"))
async def test_nothing_is_left_of_what_is_no_longer_remembered(over):
    app = OldmanServer("nothing_left")
    app.known_credentials = listed = tokens_only()
    app.get("/")(protected([])(show))
    caller = Caller("monitor")
    gone = weakref.ref(caller)
    remember(listed, SIGNED, caller)
    caller = None
    async with app.async_test_client as client:
        assert status(await ask(client, "/", (BASIC, SIGNED))) == 200
        assert gone() is not None
        if over == "forgotten":
            listed.forget()
        elif over == "replaced":
            app.known_credentials = listed = tokens_only()
            assert status(await ask(client, "/")) == 401
        elif over == "again":
            remember(listed, SIGNED)
        else:
            began = now()
            for index in range(REMEMBERED):
                remember(listed, f"Bearer {index}", TOKENS[SIGNED], began=began)
        gc.collect()
        assert gone() is None


@pytest.mark.parametrize("decided", ("user", "auth", "session"))
@pytest.mark.parametrize("sent", ([], [(KEY, MONITOR)]))
async def test_a_name_that_is_decided_is_left_to_the_check(decided, sent):
    """Also where no value sets it: all lists empty, or none for this view."""
    app, calls = OldmanServer("decided"), []

    @app.on_request
    def decide(request):
        setattr(request.ctx, decided, Caller("monitor"))

    app.get("/")(protected(calls)(show))
    app.get("/nobody", name="nobody")(protected(calls, callers=("monitor",))(show))
    async with app.async_test_client as client:
        for listed in (known(), known(keys={}, accounts={}), known(keys={WORKER: KEYS[WORKER]})):
            app.known_credentials = listed
            for path in "/", "/nobody":
                assert status(await ask(client, path, *sent)) == 200
                assert calls == ["check"]
                calls.clear()


async def test_names_that_the_values_set_are_decided_unasked():
    app, calls = OldmanServer("unasked"), []
    app.on_request(lambda request: setattr(request.ctx, "auth", Caller("ops")))
    app.known_credentials = known(decided=())
    app.get("/")(protected(calls)(show))
    # (Nor are they taken from the values that this view admits: it has none.)
    app.get("/nobody", name="nobody")(protected(calls, callers=())(show))
    async with app.async_test_client as client:
        for path, expected in ("/", 200), ("/nobody", 403):
            for sent in [], [(KEY, MONITOR)]:
                assert status(await ask(client, path, *sent)) == expected
    assert calls == ["check"] * 4


async def test_an_incomplete_list_leaves_those_without_credentials_to_the_check():
    app, calls = OldmanServer("incomplete"), []
    app.known_credentials = known(complete=False)
    app.get("/")(protected(calls)(show))
    async with app.async_test_client as client:
        assert status(await ask(client, "/")) == 401 and calls == ["check"]
        calls.clear()
        assert status(await ask(client, "/", (KEY, MONITOR))) == 200 and spared(app, calls)


@native_only
async def test_another_list_counts_from_the_next_request_on():
    app, calls = OldmanServer("another"), []
    app.get("/")(protected(calls)(show))
    now = {MONITOR: KEYS[MONITOR]}, {"key-of-the-monitoR": Caller("monitor")}
    async with app.async_test_client as client:
        for turn in range(20):
            app.known_credentials = None  # so that the next may get its address
            app.known_credentials = known(keys=now[turn % 2])
            for index, keys in enumerate(now):
                calls.clear()
                answer = await ask(client, "/", (KEY, *keys))
                if index == turn % 2:
                    assert status(answer) == 200 and spared(app, calls)
                else:
                    assert calls == ["check"]
        for nothing in None, {"x-api-key": {MONITOR: {}}}, "x":
            app.known_credentials = nothing
            calls.clear()
            assert status(await ask(client, "/", (KEY, MONITOR))) == 200
            assert status(await ask(client, "/")) == 401
            assert calls == ["check"] * 2


@native_only
async def test_applications_that_share_a_view():
    calls, bp = [], Blueprint("shared")
    bp.get("/")(protected(calls)(show))
    apps = {}
    for key in MONITOR, "key-of-the-monitoR":
        apps[key] = app = OldmanServer(f"shares_{len(apps)}")
        app.known_credentials = known(keys={key: Caller("monitor")})
        app.blueprint(bp)
    for key in (*apps, *apps):
        async with apps[key].async_test_client as client:
            for sent in apps:
                await ask(client, "/", (KEY, sent))
                assert calls == ([] if sent == key else ["check"])
                calls.clear()


@native_only
async def test_a_view_asks_once_whom_it_admits():
    app, asked = OldmanServer("once"), []
    failing = True

    def admits(values):
        asked.append(values["auth"].name)
        if failing:
            raise LookupError("not yet")
        with pytest.raises(TypeError):
            values["auth"] = None
        return True

    async def check(request):
        raise AssertionError("the check was called")

    app.known_credentials = known(accounts={})
    app.get("/")(credential_guard(show, check, admits=admits, refuse=check))
    async with app.async_test_client as client:
        for _ in range(2):  # what it raises is raised, and nothing kept
            assert status(await ask(client, "/", (KEY, MONITOR))) == 500
            assert asked == ["monitor"]
            asked.clear()
        failing = False
        for _ in range(3):
            assert status(await ask(client, "/", (KEY, MONITOR))) == 200
        assert asked == ["monitor", "worker", "unicode"]


def changing(app, calls, keys):
    """A list whose first value `admits` answers by assigning the next of `keys`."""
    app.known_credentials = known(keys={keys[0]: Caller("changes it")}, accounts={})

    def admits(values):
        if values["auth"].name == "changes it":
            for _ in range(50):  # so that one of them gets the address, if it is free
                app.known_credentials = known(keys={keys[1]: Caller("next")})
        return True

    async def check(request):
        calls.append("check")
        return text("checked")

    return credential_guard(show, check, admits=admits, refuse=check)


@native_only
async def test_a_view_that_replaces_the_list_while_it_is_asked():
    """The request goes by the list it began with; the next by the new one."""
    app, calls = OldmanServer("meanwhile"), []
    app.get("/")(changing(app, calls, (MONITOR, "new")))
    async with app.async_test_client as client:
        assert '"changes it"' in await ask(client, "/", (KEY, MONITOR))
        assert '"next"' in await ask(client, "/", (KEY, "new"))
        assert calls == []
        assert "checked" in await ask(client, "/", (KEY, MONITOR))


@native_only
async def test_the_old_list_is_over_when_it_is_released():
    app, calls, asked, kept = OldmanServer("released"), [], [], []

    class Last(Caller):
        def __del__(self):  # the view again, with the old key
            kept[0]._ctx = None
            try:
                view(kept[0]).send(None)
            except StopIteration as answer:
                asked.append(answer.value.body)

    async def handler(request):
        kept.append(request)
        return await show(request)

    async def check(request):
        return text("checked")

    def admits(values):  # so that only the list holds it, not what the view keeps of it
        return values["auth"].name != "last"

    view = credential_guard(handler, check, admits=admits, refuse=check)
    app.get("/")(view)
    app.known_credentials = known(keys={MONITOR: KEYS[MONITOR], WORKER: Last("last")})
    async with app.async_test_client as client:
        assert '"monitor"' in await ask(client, "/", (KEY, MONITOR))
        app.known_credentials = known(keys={"new": Caller("new")})
        assert '"new"' in await ask(client, "/", (KEY, "new"))
    assert asked == [b"checked"]


@native_only
@pytest.mark.parametrize("cycle", (False, True))
async def test_nothing_is_left_of_a_view_that_was_used(cycle):
    app, views = OldmanServer("left"), {}

    @app.get("/")
    async def through(request):
        return await views["it"](request)

    caller = Caller("monitor")
    app.known_credentials = known(keys={MONITOR: caller})
    views["it"] = protected([])(show)
    async with app.async_test_client as client:
        for _ in range(3):
            assert status(await ask(client, "/", (KEY, MONITOR))) == 200
            assert status(await ask(client, "/")) == 401
    if cycle:
        caller.view = views["it"]  # what the view keeps leads back to it
    gone = weakref.ref(caller)
    app.known_credentials = caller = None
    views.clear()
    if cycle:
        gc.collect()
    assert gone() is None


class Slots:
    __slots__ = ("user", "auth")


class Refusing(SimpleNamespace):
    def __setattr__(self, name, value):
        raise PermissionError(name)


class Lazy(SimpleNamespace):
    """Works out what is not there, as the contexts of frameworks do."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return "worked out"


@pytest.mark.parametrize("made", (False, True))
@pytest.mark.parametrize(
    "context, spares",
    ((SimpleNamespace, True), (Lazy, True), (Slots, False), (Caller, False)),
)
async def test_contexts_and_request_classes_of_the_application(context, spares, made):
    class Own(Request):
        __slots__ = ()

        def make_context(self):
            return context("own") if context is Caller else context()

    async def handler(request):
        assert type(request.ctx) is context
        return text(f"{request.ctx.user} {request.ctx.auth}")

    async def check(request):
        calls.append("check")
        request.ctx.user, request.ctx.auth = PROGRAM, KEYS[MONITOR]
        return await handler(request)

    app, calls = OldmanServer("own", request_class=Own), []
    app.known_credentials = known()
    app.get("/")(credential_guard(handler, check, admits=lambda values: True, refuse=check))
    if made:
        app.on_request(lambda request: request.ctx and None)
    async with app.async_test_client as client:
        answer = await ask(client, "/", (KEY, MONITOR))
        assert status(answer) == 200 and answer.endswith("a program monitor")
    # (One that is there and of another type may have names nobody can see.)
    assert spared(app, calls) == (spares or not made or not native_server(app.config))


@pytest.mark.parametrize("context", (Slots, Caller))
async def test_a_context_that_nobody_can_look_into_is_not_refused(context):
    """Not even by a list that names nothing on it."""

    class Own(Request):
        __slots__ = ()

        def make_context(self):
            return context("own") if context is Caller else context()

    app, calls = OldmanServer("own", request_class=Own), []
    app.known_credentials = known(keys={}, accounts={}, decided=())
    app.on_request(lambda request: request.ctx and None)
    app.get("/")(protected(calls)(show))
    async with app.async_test_client as client:
        assert status(await ask(client, "/")) == 401
    assert calls == ["check"]


async def test_a_context_that_takes_nothing_is_an_error():
    class Own(Request):
        __slots__ = ()

        def make_context(self):
            return Refusing()

    app, calls = OldmanServer("refusing", request_class=Own), []
    app.known_credentials = known()
    app.get("/")(protected(calls)(show))
    async with app.async_test_client as client:
        assert status(await ask(client, "/", (KEY, MONITOR))) == 500
    assert spared(app, calls)  # not once more by the check


async def test_a_request_class_with_headers_of_its_own():
    class Own(Request):
        __slots__ = ()

        @property
        def headers(self):
            return Header({"x-api-key": "wrong"})

        @headers.setter
        def headers(self, value):
            pass

    app, calls = OldmanServer("own_headers", request_class=Own), []
    app.known_credentials = known()
    app.get("/")(protected(calls)(show))
    async with app.async_test_client as client:
        assert status(await ask(client, "/", (KEY, MONITOR))) == 401
    assert calls == ["check"]


async def test_what_views_are_called_with():
    app, calls = OldmanServer("called_with"), []

    def outer(handler):
        @wraps(handler)
        async def wrapper(*args, **kwargs):
            response = await handler(*args, **kwargs)
            response.headers["x-outer"] = "1"
            return response

        return wrapper

    class View(HTTPMethodView):
        @protected(calls)
        async def get(self, request, number):
            assert isinstance(self, View)
            return text(f"{number} {request.ctx.auth}")

    class Decorated(HTTPMethodView):
        decorators = [protected(calls), outer]

        async def get(self, request):
            return text(f"{request.ctx.auth}")

    app.get("/function/<number:int>")(outer(protected(calls)(outer(show))))
    app.get("/twice", name="twice")(protected(calls)(protected(calls)(show)))
    app.add_route(View.as_view(), "/view/<number:int>")
    app.add_route(Decorated.as_view(), "/decorated")

    @app.get("/keyword")
    async def keyword(request):
        return await protected(calls)(show)(request=request, number=1)

    @app.get("/raises")
    @protected(calls)
    async def raises(request):
        raise LookupError("the view's own")

    @app.get("/stream")
    @protected(calls)
    async def stream(request):
        response = await request.respond(content_type="text/plain")
        await response.send(f"{request.ctx.auth}")
        await response.eof()

    app.known_credentials = known()
    async with app.async_test_client as client:
        for path in "/function/7", "/view/7", "/decorated", "/stream":
            for sent, expected in ([], 401), ([(KEY, MONITOR)], 200):
                answer = await ask(client, path, *sent)
                assert status(answer) == expected, path
                assert expected == 401 or "monitor" in answer, path
                # (as_view() makes no coroutine function: the check guards it.)
                assert calls == ["check"] if path == "/decorated" else spared(app, calls), path
                calls.clear()
        answer = await ask(client, "/function/7", (KEY, MONITOR))
        assert answer.count("x-outer") == 1 and '"number":7' in answer
        assert spared(app, calls)
        head = await ask(client, "/function/7", (KEY, MONITOR), method="HEAD")
        assert status(head) == 200 and head.endswith("\r\n\r\n")
        assert spared(app, calls)
        # The inner one finds the caller that the outer one set.
        assert status(await ask(client, "/twice", (KEY, MONITOR))) == 200
        assert calls == ["check"] or not native_server(app.config)
        calls.clear()
        assert '"number":1' in await ask(client, "/keyword", (KEY, MONITOR))
        assert calls == ["check"]
        calls.clear()
        assert status(await ask(client, "/raises", (KEY, MONITOR))) == 500
        assert spared(app, calls)


async def test_a_websocket_view():
    """Answered alike; the handshake has read the headers, so the check may be called."""
    from websockets.asyncio.client import connect

    app = OldmanServer("websocket")
    ended = asyncio.Queue()

    @app.websocket("/")
    @protected([])
    async def feed(request, ws):
        await ws.send(f"{request.ctx.auth}")
        ended.put_nowait("fed")

    app.known_credentials = known()
    async with app.async_test_client as client:
        url = f"ws://127.0.0.1:{client.port}/"
        async with connect(url, additional_headers={KEY: MONITOR}) as ws:
            assert await ws.recv() == "monitor"
        async with connect(url) as ws:
            await ws.wait_closed()
    assert ended.qsize() == 1


def view(request):
    """What a view says of itself."""


async def aview(request, number: int = 1):
    """What a view says of itself."""


async def acheck(request, *args, **kwargs):
    """The check's own words."""


module_level = credential_guard(
    aview, wraps(aview)(acheck), admits=bool, refuse=acheck
)
module_level.__qualname__ = module_level.__name__ = "module_level"


def test_it_does_as_a_function_does():
    guarded = credential_guard(aview, wraps(aview)(acheck), admits=bool, refuse=acheck)
    assert guarded.__name__ == guarded.__qualname__ == "aview"
    assert guarded.__module__ == __name__ and guarded.__doc__ == aview.__doc__
    assert inspect.unwrap(guarded) is aview
    assert inspect.signature(guarded) == inspect.signature(aview)
    assert inspect.getsource(guarded) == inspect.getsource(aview)
    assert callable(guarded) and hash(guarded) == hash(guarded)
    guarded.stream = True
    assert guarded.stream and "stream" in vars(guarded)


def test_whatever_the_check_is_it_is_to_be_awaited():
    pytest.importorskip("oldman_server.native._native")  # without it: the check
    for check in acheck, lambda request: acheck(request), partial(acheck):
        guarded = credential_guard(aview, check, admits=bool, refuse=acheck)
        assert inspect.iscoroutinefunction(guarded)
        # So is what is bound.
        assert inspect.iscoroutinefunction(partial(guarded))
        # What is around it says for itself whether it is one.
        assert not inspect.iscoroutinefunction(wraps(guarded)(lambda request: None))
        view_class = type("View", (), {"get": guarded})
        assert view_class.get is guarded
        assert inspect.iscoroutinefunction(view_class().get)
        assert view_class().get.__self__.__class__ is view_class
        assert copy.copy(guarded) is guarded and copy.deepcopy([guarded]) == [guarded]
    assert pickle.loads(pickle.dumps(module_level)) is module_level


def test_what_is_no_coroutine_function_keeps_the_check():
    assert credential_guard(view, acheck, admits=bool, refuse=acheck) is acheck


def test_without_the_extension_the_check_is_the_view(monkeypatch):
    monkeypatch.setitem(sys.modules, "oldman_server.native._native", None)
    assert credential_guard(aview, acheck, admits=bool, refuse=acheck) is acheck


def test_a_blueprint_that_has_one_can_be_copied():
    app, calls = OldmanServer("copies"), []
    bp = Blueprint("first", url_prefix="/first")
    bp.get("/")(protected(calls)(show))
    app.blueprint(bp)
    app.blueprint(bp.copy("second", url_prefix="/second"))
    app.known_credentials = known()
    for path in "/first/", "/second/":
        _, response = app.test_client.get(path, headers={KEY: MONITOR})
        assert response.json["auth"] == "monitor" and spared(app, calls)
    assert {route.name for route in app.router.routes} == {
        "copies.first.show", "copies.second.show",
    }


@pytest.mark.parametrize("app", (None, SimpleNamespace(known_credentials=known())))
async def test_a_request_made_by_hand(app):
    calls = []
    request = Request(b"/", Header({KEY: MONITOR}), "1.1", "GET", None, app)
    response = await protected(calls)(show)(request)
    assert response.status == 200 and calls == ["check"]
    with pytest.raises(StopIteration):  # the check's own: nobody gave a request
        try:
            await protected(calls)(show)()
        except RuntimeError as error:
            raise error.__cause__


@pytest.mark.parametrize(
    "error, arguments",
    (
        (AttributeError, (None,)),
        (TypeError, ({b"x-api-key": {}},)),
        (ValueError, ({"": {}},)),
        (ValueError, ({"x-鑰匙": {}},)),
        (ValueError, ({"x-api-key": {}, "X-API-Key": {}},)),
        (TypeError, ({"x-api-key": {b"secret": {}}},)),
        (ValueError, ({"x-api-key": {"": {}}},)),
        (ValueError, ({"x-api-key": {"secret\udcff": {}}},)),
        (TypeError, ({"x-api-key": {"secret": {1: 1}}},)),
        (TypeError, ({"x-api-key": {"secret": ["ab", "cd"]}},)),
        (TypeError, ({"x-api-key": {"secret": [("secret", 1)]}},)),
        (TypeError, ({"x-api-key": ["secret"]},)),
        (TypeError, ({}, "session")),
        (TypeError, ({}, [None])),
    ),
)
def test_a_list_that_is_none(error, arguments):
    with pytest.raises(error) as raised:
        KnownCredentials(*arguments)
    assert "secret" not in str(raised.value) and raised.value.__cause__ is None


@pytest.mark.parametrize(
    "error, arguments",
    (
        (ValueError, ("x-other", "secret", {"auth": 1}, 0)),  # not a header of the list
        (ValueError, (b"x-api-key", "secret", {"auth": 1}, 0)),
        (TypeError, ("x-api-key", b"secret", {"auth": 1}, 0)),
        (ValueError, ("x-api-key", "", {"auth": 1}, 0)),
        (ValueError, ("x-api-key", "secret\udcff", {"auth": 1}, 0)),
        (TypeError, ("x-api-key", "secret", [("auth", 1)], 0)),
        (TypeError, ("x-api-key", "secret", {1: 1}, 0)),
        (ValueError, ("x-api-key", "secret", {"auth": 1, "claims": 1}, 0)),  # nobody looks for it
        (TypeError, ("x-api-key", "secret", {"auth": 1}, None)),
    ),
)
def test_what_cannot_be_remembered(error, arguments):
    listed = KnownCredentials({"X-API-Key": {"known": {"user": 1}}}, decided=["auth"])
    with pytest.raises(error) as raised:
        listed.remember(*arguments, began=now())
    assert "secret" not in str(raised.value) and raised.value.__cause__ is None
    assert listed._remembered == {"x-api-key": {}}
    with pytest.raises(TypeError, match="began"):  # left out, it would bring back what is revoked
        listed.remember("X-Api-KEY", "secret", {"auth": 1, "user": 2}, 1)
    with pytest.raises(ValueError, match="began"):  # as with the time of another clock
        listed.remember("X-Api-KEY", "secret", {"auth": 1, "user": 2}, 1, began=time())
    assert listed._remembered == {"x-api-key": {}}
    listed.remember("X-Api-KEY", "secret", {"auth": 1, "user": 2}, 1, began=now())
    assert "secret" not in repr(listed) and len(listed._remembered["x-api-key"]) == 1
    listed.forget()
    assert listed._remembered == {"x-api-key": {}}


def test_a_list_does_not_change_and_does_not_show_its_values():
    values = {"auth": 1}
    keys = {"secret": values}
    listed = KnownCredentials({"X-API-Key": keys}, decided=iter(["session"]))
    keys["another"] = values["user"] = {}
    assert listed.headers == {"x-api-key": {"secret": {"auth": 1}}}
    assert listed.decided == ("session",) and listed.complete is False
    assert "secret" not in repr(listed)
    with pytest.raises(AttributeError):
        listed.complete = True
    for part in listed.headers, listed.headers["x-api-key"], listed.headers["x-api-key"]["secret"]:
        with pytest.raises(TypeError):
            part["x"] = {}


@native_only
@pytest.mark.parametrize(
    "table",
    (
        1,
        (),
        ((), ()),
        ([], (), True),
        ((), [], True),
        (((b"x-api-key",),), (), True),
        ((("x-api-key", ((), {})),), (), True),
        (((b"x-api-key", ()),), (), True),
        (((b"x-api-key", ((), ())),), (), True),
        (((b"x-api-key", ((("secret", ()),), {})),), (), True),
        (((b"x-api-key", (((b"secret", (1,)),), {})),), (), True),
        (((b"x-api-key", (((b"secret", (("auth",),)),), {})),), (), True),
        (((b"x-api-key", ((), {MONITOR.encode(): ()})),), (), True),
        (((b"x-api-key", ((), {MONITOR.encode(): (1, 1, {}, ())})),), (), True),
        (((b"x-api-key", ((), {MONITOR.encode(): (1.0, inf, {}, ())})),), (), True),
        (((b"x-api-key", ((), {MONITOR.encode(): (-1, inf, {}, ())})),), (), True),
        (((b"x-api-key", ((), {MONITOR.encode(): (1, inf, {}, (1,))})),), (), True),
    ),
)
async def test_a_table_of_another_shape_is_an_error(monkeypatch, table):
    app = OldmanServer("shape")
    app.known_credentials = known()
    monkeypatch.setattr(KnownCredentials, "_table", lambda self, admits: table)
    app.get("/")(protected([])(show))
    async with app.async_test_client as client:
        assert status(await ask(client, "/", (KEY, MONITOR))) == 500
