"""oldman_server.segment against Jinja itself.

A template is rendered by the code that Jinja generates for it, and by that code
with a Segment in the place of what its loop writes. The text, the error and its
line, and what the values are asked for and when have to be the same.
"""

import ast
import asyncio
import collections
import collections.abc
import enum
import gc
import itertools
import random
import re
import sys
import traceback
import types
import weakref

from importlib.util import find_spec
from pathlib import Path

import pytest

from jinja2 import ChainableUndefined, DebugUndefined, Environment, StrictUndefined, Undefined
from markupsafe import Markup, escape


# A package without the native host has no segment either.
if find_spec("oldman_server.native._native") is None:
    pytest.skip("no native extensions", allow_module_level=True)
from oldman_server.segment import Pending, Segment  # noqa: E402


def environment(undefined=Undefined):
    return Environment(autoescape=True, enable_async=True, undefined=undefined)


ENV = environment()
NAMES = ("id", "name", "mail")
FORMS = ("call", "rows")
ONE_LINE = "{% for row in rows %}<td>{{ row.id }}</td><td>{{ row.name }}</td><td>{{ row.mail }}</td>{% endfor %}"
LINES = "<table>\n{% for row in rows %}<tr>\n<td>{{ row.id }}</td>\n<td>{{ row.name }}</td>\n<td>{{ row.mail }}</td>\n</tr>{% endfor %}"


async def finish(result):
    """What oldman_server/segment.pyi tells its callers to do."""
    while type(result) is not str:
        try:
            value = await result.value
        except BaseException as error:
            result.throw(error)
        else:
            result = result.send(value)
    return result


def with_segment(source, form, env=ENV):
    """The template, its loop writing with a Segment that is called for each row or, once, for all rows."""
    generated = env.compile(source, raw=True)
    [debug] = re.findall(r"^debug_info = '(.*)'$", generated, re.M)
    starts = [int(pair.split("=")[1]) for pair in debug.split("&")]

    def line(node):  # the first one that stands for the same line of the template
        return max(start for start in starts if start <= node.lineno)

    tree = ast.parse(generated)
    [(body, loop)] = [
        (parent.body, node)
        for parent in ast.walk(tree)
        for node in (getattr(parent, "body", None) or () if not isinstance(parent, (ast.IfExp, ast.Lambda)) else ())
        if isinstance(node, ast.AsyncFor)
    ]
    outputs = [node for node in loop.body if isinstance(node, ast.Expr) and isinstance(node.value, ast.Yield)]
    pieces, fields, lines, arguments = [""], [], [], []
    for output in outputs:
        value, field = output.value.value, None
        if isinstance(value, ast.Constant):
            pieces[-1] += value.value
            continue
        [value] = value.args  # of escape()
        if isinstance(value, ast.Await):  # auto_await(environment.getattr(value, field))
            value, name = value.value.args[0].args
            field = name.value
        pieces.append("")
        fields.append(field)
        lines.append(line(output))
        arguments.append(ast.unparse(value))
    if form == "rows":
        place, call = loop, f"segment.rows({ast.unparse(loop.iter.args[0])})"
        body[body.index(loop)] = written = ast.Pass()
        inside = body
    else:
        place, call = outputs[0], f"segment({', '.join(arguments)})"
        loop.body[:] = [node for node in loop.body if node not in outputs] + [written := ast.Pass()]
        inside = loop.body
    code = f"async def _():\n yield result if type(result := {call}) is str else await finish(result)"
    [statement] = ast.parse(code).body[0].body
    for node in ast.walk(statement):
        if hasattr(node, "lineno"):
            node.lineno = node.end_lineno = line(place)
    inside[inside.index(written)] = statement
    template = env.template_class.from_code(env, compile(tree, "<template>", "exec"), env.make_globals(None))
    segment = Segment(tuple(pieces), tuple(fields), Markup, escape, env.undefined, tuple(lines))
    template.root_render_func.__globals__.update(segment=segment, finish=finish)
    return template


def outcome(template, make):
    """What comes of the rows that `make(log)` gives: the page or the error with the lines it names, and the log."""
    log = []

    async def render():
        return await template.render_async(rows=make(log))

    try:
        page = asyncio.run(render())
    except Exception as error:
        steps = traceback.extract_tb(error.__traceback__)
        return (type(error), str(error)), [step.lineno for step in steps if "template" in step.name], log
    assert type(page) is str
    return page, None, log


def same(make, source=LINES, env=ENV, forms=FORMS):
    """Renders each form with rows of its own, and returns what Jinja's gave."""
    expected = outcome(env.from_string(source), make)
    for form in forms:
        page, lines, log = outcome(with_segment(source, form, env), make)
        assert (page, log) == (expected[0], expected[2]), form
        assert bool(lines) == bool(expected[1]), form
        if lines:  # one more step if the field is not on the line of the call
            assert lines[-1:] == expected[1] and len(lines) <= 2, form
    return expected


def given(value):
    """The value, or the error raised, without the steps of an earlier rendering."""
    if isinstance(value, Exception):
        raise value.with_traceback(None)
    return value


class Text(str):
    def __str__(self):
        return "from __str__"

    def __html__(self):
        return "<b>html</b>"


class PlainText(str):
    pass


class Marked(Markup):
    pass


class Number(int):
    pass


class Colour(enum.IntEnum):
    RED = 7


class Html:
    def __init__(self, text="<i>&</i>"):
        self.text = text

    def __html__(self):
        return self.text


class Speaks:
    def __str__(self):
        return "<speaks & 'more'>"


VALUES = {
    "str": "plain",
    "escaped": "<a href=\"x\">'&'</a>",
    "empty": "",
    "latin-1": "é<",
    "two bytes": "漢字 & '",
    "four bytes": "😀<b>",
    "str subclass": Text("<x>"),
    "plain subclass": PlainText("<x>"),
    "Markup": Markup("<b>&</b>"),
    "Markup subclass": Marked("<b>"),
    "empty Markup": Markup(""),
    **{str(n): n for n in (0, -1, 2**30 - 1, 2**30, -(2**30), 2**31, 2**62, -(2**63), 2**200)},
    "too many digits": 10**5000,
    "int subclass": Number(5),
    "IntEnum": Colour.RED,
    **{str(value): value for value in (True, False, None, 1.5, float("nan"), -0.0)},
    "bytes": b"<b>",
    "Undefined": Undefined(name="x"),
    "StrictUndefined": StrictUndefined(name="x"),
    "__html__": Html(),
    "__html__ Markup": Html(Markup("<i>&</i>")),
    "__html__ int": Html(5),
    "__str__": Speaks(),
    "list": ["<", 1],
    "dict": {"<": 1},
    "tuple": ("<",),
    "set": {"<"},
    "function": same,
    "class": Html,
    "module": types,
    "exception": ValueError("<v>"),
}


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES)
def test_values(value, name):
    row = {"id": 1, "name": "Ann & Bob", "mail": Markup("<i>")} | {name: value}
    same(lambda log: [row, {"id": 2, "name": "é", "mail": "漢"}, row])


class Named(dict):
    def __getitem__(self, name):
        return f"item {name}" if name == "name" else super().__getitem__(name)


class Missing(dict):
    def __missing__(self, name):
        return f"<missing {name}>"


class Attributes:
    id, name, mail = 1, "<a>", Markup("<b>")


class Slots:
    __slots__ = ("id", "name")

    def __init__(self):
        self.id, self.name = 1, "slot"


class Items:
    def __getitem__(self, name):
        return f"<{name}>"


class ClassItems:
    def __class_getitem__(cls, name):
        return f"<class {name}>"


@pytest.mark.parametrize(
    "row",
    [
        {},
        {"id": 1},
        {"name": "x", "mail": "y"},
        Named(id=1, name="own", mail="<m>"),
        Named(id=1),
        Missing(id=1),
        collections.OrderedDict(id=1, name="<o>", mail=None),
        collections.defaultdict(lambda: "<made>", id=1),
        collections.UserDict(id=1, name="<u>"),
        collections.namedtuple("Point", NAMES)(1, "<p>", None),
        Attributes(),
        Attributes,
        Slots(),
        Items(),
        ClassItems,
        list[int],
        types.SimpleNamespace(id=1, name="<n>", mail=3),
        types.MappingProxyType({"id": 1, "name": "<p>", "mail": ""}),
        None,
        5,
        "text",
        (1, 2, 3),
        Undefined(name="row"),
        ChainableUndefined(name="row"),
    ],
    ids=lambda row: f"{type(row).__name__} {row!r}"[:40],
)
@pytest.mark.parametrize("undefined", [Undefined, StrictUndefined, ChainableUndefined, DebugUndefined])
def test_rows_of_other_kinds(row, undefined):
    same(lambda log: [row], env=environment(undefined))


def test_names_that_dict_has():
    names = ("items", "keys", "get", "mro", "__class__", "__doc__", "id")
    source = "{% for row in rows %}" + "|".join(f"{{{{ row.{name} }}}}" for name in names) + "{% endfor %}"
    row = {name: f"key {name}" for name in names}
    page, _, _ = same(lambda log: [row], source)
    assert "key mro" in page and "key id" in page and "key items" not in page


def test_the_most_fields():
    names = ["items" if n % 9 == 8 else f"f{n}" for n in range(64)]
    row = {name: f"<{name}>" for name in names}
    source = "{% for row in rows %}" + "|".join(f"{{{{ row.{name} }}}}" for name in names) + "{% endfor %}"
    page, _, _ = same(lambda log: [row], source)
    assert page.count("built-in method items") == 7 and "f63" in page


@pytest.mark.parametrize("error", [None, OSError, TypeError, KeyError, AttributeError])
def test_keys_of_other_kinds(error):
    class Key(str):
        pass

    class Odd:
        def __init__(self, log, equal):
            self.log, self.equal = log, equal

        def __hash__(self):
            return hash("name")

        def __eq__(self, other):
            self.log.append("compared")
            if error:
                raise error("compared")
            return self.equal

    same(lambda log: [{"id": 1, Key("name"): "<found>", "mail": ""}])
    for equal in (True, False):
        same(lambda log: [{"id": 1, Odd(log, equal): "<found>", "mail": ""}])


# ---- What has to be awaited ----


async def coroutine(result, log):
    await asyncio.sleep(0)
    log.append("awaited")
    return given(result)


@types.coroutine
def marked_generator(result, log):
    yield from coroutine(result, log).__await__()
    return result


def future(result, log):
    made = asyncio.get_running_loop().create_future()
    made.set_result(result)
    return made


class Awaited:
    """Can be awaited, and written as well."""

    def __init__(self, result=None, log=None):
        self.result, self.log = result, log

    def __await__(self):
        return coroutine(self.result, self.log).__await__()

    def __str__(self):
        return "<not awaited>"


class Registered:
    """Awaitable by registration only: what awaits it fails."""


collections.abc.Awaitable.register(Registered)


class Refuses:
    __await__ = None

    def __str__(self):
        return "<refuses>"


class Pretends:
    """Says that it is a coroutine, as a proxy does: what awaits it fails."""

    __class__ = property(lambda self: types.CoroutineType)


LAZY = {
    "coroutine": coroutine,
    "types.coroutine": marked_generator,
    "future": future,
    "__await__": Awaited,
    "registered": lambda result, log: Registered(),
    "__await__ = None": lambda result, log: Refuses(),
    "pretends": lambda result, log: Pretends(),
}


class Watched:
    """A row that writes down what it is asked for. A function among its values is called for the value."""

    def __init__(self, log, attributes, keys=()):
        self.__dict__.update(_log=log, _attributes=attributes, _keys=dict(keys))

    def _give(self, what, values, name, missing):
        self._log.append((what, name))
        if name not in values:
            raise missing(name)
        value = given(values[name])
        return value() if isinstance(value, types.LambdaType) else value

    def __repr__(self):
        return "<a row>"

    def __getattr__(self, name):
        return self._give("attribute", self._attributes, name, AttributeError)

    def __getitem__(self, name):
        return self._give("item", self._keys, name, KeyError)


def watched(log, **values):
    return Watched(log, {"id": 1, "name": "<n>", "mail": "m"} | values)


@pytest.mark.parametrize("kind", LAZY.values(), ids=LAZY)
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("result", ["<late & é>", Markup("<b>"), 12, None, 2**80, Html(), 1.5, Awaited()], ids=repr)
def test_values_to_await(kind, name, result):
    def rows(log):
        lazy = lambda: kind(result, log)  # noqa: E731
        return [watched(log, **{name: lazy}), watched(log, **{name: lazy}), {"id": 3, "name": "x", "mail": "y"}]

    same(rows)


def test_every_field_waits_in_turn():
    def rows(log):
        lazy = {name: (lambda name=name: coroutine(f"<{name}>", log)) for name in NAMES}
        return [watched(log, **lazy) for _ in range(3)]

    page, _, log = same(rows)
    assert log == [step for _ in range(3) for name in NAMES for step in (("attribute", name), "awaited")]
    assert page.count("&lt;name&gt;") == 3


@pytest.mark.parametrize("before", [5, 6, 11, 40])
def test_a_wait_after_many_values(before):
    # (More than fit in the call itself: they go on in a block of memory.)
    def rows(log):
        def late():
            return coroutine("<late>", log)

        many = [watched(log)] * before
        return [*many, watched(log, mail=late), *many, watched(log, id=late)]

    same(rows)


def test_a_value_that_cannot_be_asked_whether_it_waits():
    class Odd:
        @property
        def __class__(self):
            raise OSError("asked")

    page, lines, _ = same(lambda log: [watched(log), {"id": 1, "name": Odd(), "mail": ""}])
    assert (page, lines) == ((OSError, "asked"), [4])


def test_only_what_jinja_awaits_is_awaited():
    # {{ row }} is written as it is, {{ row.name }} is awaited.
    source = "{% for row in rows %}{{ row }}{{ row.name }}{{ row }}{% endfor %}"
    row = Awaited()
    row.name = Awaited("<name>", [])
    page, _, _ = same(lambda log: [row], source)
    assert page == "&lt;not awaited&gt;&lt;name&gt;&lt;not awaited&gt;"


# ---- Errors and their lines ----


@pytest.mark.parametrize("source", [LINES, ONE_LINE], ids=["lines", "one line"])
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "error", [ValueError("no"), AttributeError("inner"), KeyError("k"), StopIteration("s"), RuntimeError("r")], ids=repr
)
def test_errors(error, name, source):
    class Fails:
        def __str__(self):
            given(error)

    class FailsHtml:
        def __html__(self):
            given(error)

    def rows(value):
        return lambda log: [watched(log), watched(log, **{name: value and (lambda: value(log))})]

    line = NAMES.index(name) + 3 if source is LINES else 1
    for value in (error, Fails(), FailsHtml()):
        _, lines, _ = same(lambda log: [watched(log), watched(log, **{name: value})], source)
        if type(error) is AttributeError and value is error:
            assert lines is None  # (there is no such attribute then)
        else:  # (a generator that StopIteration leaves raises another error, which has no line)
            assert lines == ([] if isinstance(error, StopIteration) else [line])
    if not isinstance(error, StopIteration):  # (a coroutine words that in another way than a generator)
        for late in (error, Fails(), FailsHtml()):
            _, lines, _ = same(rows(lambda log: coroutine(late, log)), source)
            assert lines == [line]


@pytest.mark.parametrize("source", [LINES, ONE_LINE], ids=["lines", "one line"])
def test_errors_after_a_wait(source):
    def rows(log):
        return [watched(log, id=lambda: coroutine("<id>", log), mail=OSError("lost"))]

    _, lines, _ = same(rows, source)
    assert lines == [5 if source is LINES else 1]


def test_an_iterator_that_fails_after_a_wait():
    def rows(log):
        yield watched(log, name=lambda: coroutine("late", log))
        raise OSError("gone")

    assert same(rows)[1] == [2]
    assert outcome(with_segment(LINES, "rows"), rows)[1] == [2]  # no step of the last field


def test_a_field_on_the_line_of_the_call_adds_no_step():
    for value in (OSError("now"), lambda: coroutine(OSError("late"), [])):
        for form in FORMS:
            _, lines, _ = outcome(with_segment(ONE_LINE, form), lambda log: [watched(log, mail=value)])
            assert lines == [1]


def test_without_lines_the_error_is_that_of_the_call():
    segment = Segment(("", ""), ("name",), Markup, escape, Undefined)
    for call in (segment, lambda row: segment.rows([row])):
        with pytest.raises(OSError) as caught:
            call(watched([], name=OSError("lost")))
        names = [step.name for step in caught.traceback]
        assert names.count("test_without_lines_the_error_is_that_of_the_call") == 1


def test_the_added_step_can_be_looked_at():
    segment = Segment(("", ""), ("name",), Markup, escape, StrictUndefined, (7,))

    def template():
        segment({})

    with pytest.raises(Exception) as caught:
        template()
    step = caught.tb.tb_next.tb_next
    assert (step.tb_lineno, step.tb_frame.f_code.co_name) == (7, "template")
    assert step.tb_frame.f_code.co_filename == __file__
    assert step.tb_frame.f_globals is globals() and step.tb_frame.f_locals == {}
    assert "line 7, in template" in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("name", ["<template>", "/é/漢.html", "/\udcff.html"], ids=ascii)
def test_the_added_step_has_the_name_of_the_file(name):
    made = segment(("", ""), ("x",), undefined=int, lines=(7,))  # (an error without steps of its own)
    code = (lambda: made({})).__code__.replace(co_filename=name)
    with pytest.raises(TypeError, match="keyword argument") as caught:
        types.FunctionType(code, {}, None, None, (types.CellType(made),))()
    assert [frame.f_code.co_filename for frame, _ in traceback.walk_tb(caught.tb)][1:] == [name, name]


def test_the_error_stays_when_no_step_can_be_made():
    made = segment(("", ""), ("x",), undefined=int, lines=(7,))
    code = (lambda: made({})).__code__.replace(co_name="\ud800")
    with pytest.raises(TypeError, match="keyword argument") as caught:
        types.FunctionType(code, {}, None, None, (types.CellType(made),))()
    assert len(list(traceback.walk_tb(caught.tb))) == 2


def test_iterables():
    row = {"id": 1, "name": "<n>", "mail": ""}

    def fails(log):
        for n in range(2):
            log.append(n)
            yield watched(log)
        raise OSError("gone")

    for make in (
        lambda log: [],
        lambda log: (),
        lambda log: iter([row] * 3),
        lambda log: (watched(log, id=n) for n in range(3)),
        fails,
        lambda log: {"a": 1},
        lambda log: 5,
        lambda log: "ab",
        lambda log: None,
    ):
        same(make)
    segment = Segment(("é", ""), (None,), Markup, escape, Undefined)
    assert segment.rows([]) == "" and segment.rows([]).isascii()


@pytest.mark.parametrize("seed", range(8))
def test_random_templates(seed):
    choose = random.Random(seed)
    names = (*NAMES, "items", "count", "__class__", "_x")
    kinds = [kind for name, kind in LAZY.items() if name != "types.coroutine"]
    errors = [ValueError, AttributeError, KeyError, TypeError, OSError]

    def value(log_of):
        chosen, kind = choose.choice(list(VALUES.values())), choose.choice(kinds)
        error = choose.choice(errors)("random")
        return choose.choice(
            [chosen, chosen, chosen, lambda: kind(chosen, log_of()), error, lambda: coroutine(error, log_of())]
        )

    for _ in range(40):
        fields = [choose.choice((*(f"row.{name}" for name in names), "row", "other")) for _ in range(choose.randint(1, 5))]
        texts = choose.choices(["<td>", "\n", "é", " 漢\n\n", "|"], k=len(fields))
        written = "".join(f"{text}{{{{ {field} }}}}" for text, field in zip(texts, fields))
        source = f"x\n{{% for row in rows %}}{written}</td>{{% endfor %}}"
        logs = []
        given = [
            [{name: value(lambda: logs[-1]) for name in names if choose.random() < 0.7} for _ in range(2)]
            for _ in range(choose.randrange(3))
        ]
        plain = [{name: choose.choice(list(VALUES.values())) for name in names if choose.random() < 0.8}]

        def rows(log):
            logs.append(log)
            return [Watched(log, *row) for row in given] + plain

        # (rows() is for loops whose fields are all the row's.)
        forms = FORMS if "other" not in fields else ("call",)
        same(rows, source, environment(choose.choice([Undefined, StrictUndefined, DebugUndefined])), forms)


# ---- The object itself ----


def segment(pieces=("<", ",", ",", ">"), fields=(None, "name", "name"), escape=escape, undefined=Undefined, **more):
    return Segment(pieces, fields, Markup, escape, undefined, **more)


def test_it_can_be_called_from_its_own_values():
    nested = segment(("(", ")"), ("name",))

    class Nested:
        def __init__(self, depth):
            self.depth = depth

        @property
        def name(self):
            if not self.depth:
                return "<"
            return Markup(nested(Nested(self.depth - 1)) + nested.rows([Nested(0)] * 20))

    def text(depth):
        return "(" + (text(depth - 1) + "(&lt;)" * 20 if depth else "&lt;") + ")"

    assert nested(Nested(3)) == text(3)


def test_wrong_use():
    class Index:
        def __index__(self):
            return 1

    for pieces, fields in [
        ((), ()),
        (("a",), ()),
        (("a", "b"), ("x", "y")),
        (("a", "b", "c"), ("x",)),
        (("a",) * 66, ("x",) * 65),
    ]:
        with pytest.raises(ValueError):
            segment(pieces, fields)
    two = ("a", "b")
    for arguments in [
        (["a", "b"], ("x",), Markup, escape, Undefined),
        (("a", b"b"), ("x",), Markup, escape, Undefined),
        (two, (1,), Markup, escape, Undefined),
        (two, ("x",), 5, escape, Undefined),
        (two, ("x",), int, escape, Undefined),
        (two, ("x",), Markup, None, Undefined),
        (two, ("x",), Markup, escape, None),
        (two, ("x",), Markup, escape),
        (two, ("x",), Markup, escape, Undefined, [1]),
        (two, ("x",), Markup, escape, Undefined, ("1",)),
        (two, ("x",), Markup, escape, Undefined, (Index(),)),
    ]:
        with pytest.raises(TypeError):
            Segment(*arguments)
    for lines in ((), (1, 2), (0,), (-1,), (2**31,)):
        with pytest.raises(ValueError):
            segment(two, ("x",), lines=lines)
    with pytest.raises(OverflowError):
        segment(two, ("x",), lines=(2**80,))
    made = segment()
    for call in (
        lambda: made(),
        lambda: made({}),
        lambda: made({}, {}, {}, {}),
        lambda: made({}, {}, x={}),
        lambda: made({}, {}, {}, x=1),
        lambda: made.rows(),
        lambda: made.rows(5),
        Pending,
    ):
        with pytest.raises(TypeError):
            call()
    with pytest.raises(TypeError, match="escape.* returned int"):
        segment(escape=lambda value: 5)(None, {}, {})
    named = Segment(pieces=two, fields=("x",), markup=Markup, escape=escape, undefined=Undefined, lines=(1,))
    assert named({"x": 1}) == "a1b"


def test_pending():
    made = segment()
    one, two = Awaited(), Awaited()
    waits, waits_too = {"name": one}, {"name": two}
    pending = made("&", waits, waits_too)
    assert type(pending) is Pending and pending.value is one
    assert pending.send("<") is pending and pending.value is two
    assert pending.send(3) == "<&amp;,&lt;,3>"
    # It is over.
    with pytest.raises(RuntimeError):
        pending.send(1)
    with pytest.raises(AttributeError):
        pending.value
    # Two calls that wait at once keep apart.
    first, second = made(1, waits, {"name": "x"}), made(2, waits_too, {"name": "y"})
    assert (second.send("b"), first.send("a")) == ("<2,b,y>", "<1,a,x>")
    # One that fails is over, whatever fails.
    for end in (lambda p: p.send(StrictUndefined(name="x")), lambda p: p.throw(OSError())):
        pending = made(1, waits, {"name": "x"})
        with pytest.raises(Exception):
            end(pending)
        with pytest.raises(RuntimeError):
            pending.send("x")
    # Wrong arguments change nothing.
    pending = made(1, waits, {"name": "x"})
    for use in (lambda: pending.send(), lambda: pending.throw(), lambda: pending.throw(OSError), lambda: pending.throw(1)):
        with pytest.raises(TypeError):
            use()
    assert pending.send(2) == "<1,2,x>"


@pytest.mark.parametrize("lines", [(), ((3, 4),)], ids=["no lines", "lines"])
def test_pending_that_its_own_values_use(lines):
    seen = []

    class Asks:
        name = Awaited()

        @property
        def mail(self):
            return "mail"

    class AsksAgain(Asks):
        @property
        def name(self):
            for use, error in ((lambda: pending.send(1), RuntimeError), (lambda: pending.throw(OSError("in")), OSError)):
                with pytest.raises(error):
                    use()
                seen.append(error)
            return "asked"

    made = Segment(("", ",", ";"), ("name", "mail"), Markup, escape, Undefined, *lines)
    pending = made.rows([Asks(), AsksAgain()])
    assert pending.send("first") == "first,mail;asked,mail;"
    assert seen == [RuntimeError, OSError]


# ---- Texts ----

ALPHABETS = ["ab &<>'\"", "abcdefghijklmnop", "é&<ÿ", "漢字<&'\"%\u0126\u0127\u013c\u013e", "😀<&\U00010126\U0001013c>"]


def test_the_escape_is_that_of_markupsafe():
    choose = random.Random(20261228)
    one, many = segment(("", ""), (None,)), segment(("é", "", "|"), (None, None))
    for n in range(20_000):
        alphabet = ALPHABETS[n % 5] if n % 3 else ALPHABETS[1] * 3 + ALPHABETS[n % 5]
        text = "".join(choose.choices(alphabet, k=choose.randrange(45)))
        assert one(text) == str(escape(text)), repr(text)
        if n % 10 == 0:
            other = Markup("".join(choose.choices(ALPHABETS[choose.randrange(5)], k=choose.randrange(20))))
            assert many.rows([text, other]) == "".join(f"é{escape(v)}{escape(v)}|" for v in (text, other))


@pytest.mark.parametrize("pieces", [("a", "b"), ("é", "b"), ("a", "漢"), ("😀", "")], ids=repr)
def test_the_text_is_as_narrow_as_its_characters(pieces):
    made = segment(pieces, (None,))
    for value in ("x", "é", "漢", "😀", Markup("é"), Markup("漢"), 5, 2**70, None, "", "<é"):
        for text in (made(value), made.rows([value, "z"])):
            copy = text.encode("utf-32-le").decode("utf-32-le")
            assert text == copy and hash(text) == hash(copy) and text.isascii() == copy.isascii()
            assert sys.getsizeof(text) == sys.getsizeof(copy)


def test_many_rows():
    rows = [{"id": n, "name": f"<{n}>", "mail": "漢" if n == 9_999 else "a"} for n in range(10_000)]
    same(lambda log: rows)


# ---- What is held ----


class Row:
    pass


def uses():
    """Every way a call can end, each with the row it is for."""
    made = segment(("<", ",", ",", ">"), NAMES, lines=(1, 2, 3))

    def row(**values):
        result = Row()
        result.__dict__.update({"id": 1, "name": "x" * 50, "mail": Markup("m")} | values)
        return result

    def call(row):
        return made(row, row, row)

    def fails(use, row):
        with pytest.raises(Exception):
            use(row)

    yield call, row
    yield lambda r: made.rows([r] * 30), row
    yield lambda r: made.rows([r] * 30), lambda: row(mail=2**90)
    for name in NAMES:
        bad = lambda name=name: row(**{name: StrictUndefined(name="x")})  # noqa: E731
        wait = lambda name=name: row(**{name: Awaited()})  # noqa: E731
        yield lambda r: fails(call, r), bad
        yield lambda r: fails(lambda r: made.rows([r] * 30), r), bad
        yield call, wait  # dropped while it waits
        yield lambda r: made.rows([r] * 30), wait
        yield lambda r: call(r).send("x"), wait
        yield lambda r: made.rows(x for x in [r] * 2).send("x").send("y"), wait
        yield lambda r: fails(lambda r: call(r).send(StrictUndefined(name="x")), r), wait
        yield lambda r: fails(lambda r: call(r).throw(OSError()), r), wait
        yield lambda r: r.__dict__.update(cycle=call(r)), wait
        yield lambda r: r.__dict__.update(cycle=made.rows(iter([r, r]))), wait


def test_nothing_is_kept():
    for n, (use, make) in enumerate(uses()):
        row = make()
        there = weakref.ref(row)
        values = [value for value in vars(row).values() if type(value) in (str, Markup)]
        counts = [sys.getrefcount(value) for value in values]
        for _ in range(5):
            use(row)
        row.__dict__.pop("cycle", None)
        gc.collect()
        assert [sys.getrefcount(value) for value in values] == counts, n
        use(row)
        del row
        gc.collect()
        assert there() is None, n


def test_the_segment_goes_too():
    class Holder:
        def undefined(self, obj, name):
            return "x"

    holder = Holder()
    there = weakref.ref(holder)
    holder.segment = segment(("a", "b"), ("x",), undefined=holder.undefined)
    assert holder.segment(Row()) == "axb"
    del holder
    gc.collect()
    assert there() is None


@pytest.mark.parametrize("way", ["value", "undefined", "escape"])
def test_a_wait_can_be_part_of_a_cycle(way):
    class Holder(Awaited):
        def undefined(self, obj, name):
            return "x"

        def escape(self, value):
            return Markup("x")

    holder = Holder()
    there = weakref.ref(holder)
    if way == "value":
        holder.pending = segment(("", ""), ("x",))({"x": holder})
    else:
        holder.pending = segment(("", ""), ("x",), **{way: getattr(holder, way)})({"x": Awaited()})
    del holder
    gc.collect()
    assert there() is None


def pendings():
    # (Counted: a weak reference is cleared as soon as nothing reaches its object, freed or not.)
    gc.collect()
    return sum(type(kept) is Pending for kept in gc.get_objects())


@pytest.mark.filterwarnings("ignore:coroutine")
@pytest.mark.parametrize("way", ["coroutine", "row", "iterator"])
def test_what_comes_later_can_hold_what_waits(way):
    # The collector can clear neither a new coroutine nor a tuple nor its iterator: the Pending has to be.
    pair = collections.namedtuple("pair", "x y")
    held = []

    def groups():
        yield (pair(Awaited(), 1),)
        if way == "coroutine":
            yield (pair(coroutine(held.pop(), []), 1),)
        elif way == "row":
            yield iter([pair(Awaited(), held.pop())])
        else:
            yield pair(Awaited(), 1), held.pop()

    before = pendings()
    pending = segment(("", "", ""), ("x", "y")).rows(itertools.chain.from_iterable(groups()))
    held.append(pending)
    assert pending.send("") is pending and not held
    del pending
    assert pendings() == before


@pytest.mark.filterwarnings("ignore:coroutine")
def test_nothing_that_waits_stays():
    before = pendings()
    for use, make in uses():
        use(make())
    del use, make
    assert pendings() == before


def test_the_code_and_the_lines_are_let_go():
    lines, row, code = (7000,), {"x": Awaited()}, (lambda made, row: made(row)).__code__
    call = types.FunctionType(code, {})
    counts = [sys.getrefcount(kept) for kept in (code, lines)]
    for _ in range(100):
        call(segment(("", ""), ("x",), lines=lines), row)
    assert [sys.getrefcount(kept) for kept in (code, lines)] == counts


def test_a_wait_keeps_no_globals():
    # (A template's module holds its Segments; what waits holds the module's globals.)
    space = {"made": segment(("a", "b"), ("x",), lines=(1,)), "row": Row(), "kept": Row()}
    space["row"].x = Awaited()
    there = weakref.ref(space["kept"])
    exec("def call(): return made(row)\npending = call()", space)
    assert type(space["pending"]) is Pending
    del space
    gc.collect()
    assert there() is None


def test_the_memory_stays():
    import resource  # (not on Windows)

    ways = [(use, make()) for use, make in uses()]

    def rounds(count):
        for _ in range(count):
            for use, row in ways:
                use(row)
                row.__dict__.pop("cycle", None)
        gc.collect()
        return int(Path("/proc/self/statm").read_text().split()[1]) * resource.getpagesize()

    rounds(300)
    before = rounds(300)
    after = rounds(1500)
    assert after - before < 1_000_000, (before, after)
