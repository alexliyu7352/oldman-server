"""Regular expressions for the native matcher (native/expression.hh): the
structure that Python's own parser reads in one, with the characters a part of
it takes asked of `re`, so that it means what it means in Python."""
import re
from functools import lru_cache

try:
    from re import _constants as _names, _parser
except ImportError:  # they are not a public interface
    _names = _parser = None

# expression.hh's Builder::Item.
_TEXT, _ONE, _REPEAT, _GROUP, _BRANCH, _ATOMIC, _AHEAD, _START, _END = range(9)
_KINDS_OF_TEXT = re.ASCII | re.LOCALE | re.UNICODE


class _Unknown(Exception):
    """A part that Python's engine has to match."""


def structure(pattern, values=()):
    """What the compiled `pattern` matches in ASCII text without a line feed,
    `values` the numbers of the groups asked for. None when it has something
    that is left to Python's engine."""
    if _parser is None:
        return None
    try:
        return _items(_parser.parse(pattern.pattern, pattern.flags), pattern.flags, tuple(values), True)
    except Exception:  # (as is what the parser gives)
        return None


def _items(tree, flags, values, single):
    """`single`: these parts match once, whenever the expression does."""
    out = []
    for name, value in tree:
        if name in (_names.LITERAL, _names.NOT_LITERAL, _names.ANY, _names.IN):
            _add_one(out, _source(name, value), flags)
        elif name in (_names.MAX_REPEAT, _names.MIN_REPEAT, _names.POSSESSIVE_REPEAT):
            least, most, body = value
            inner = _items(body, flags, values, False)
            if len(inner) == 1 and inner[0][0] == _TEXT and len(inner[0][1]) == 1:
                inner = [_one(re.escape(inner[0][1]), flags & ~re.IGNORECASE)]
            if not (len(inner) == 1 and inner[0][0] == _ONE) and (
                    not body.getwidth()[0]  # when repeating nothing ends is a matter of its own
                    # It does not go back to the time before, as in an atomic group.
                    or name is _names.POSSESSIVE_REPEAT and least > 1):
                raise _Unknown
            repeat = (_REPEAT, least, -1 if most is _names.MAXREPEAT else most,
                      name is not _names.MIN_REPEAT, inner)
            out.append((_ATOMIC, [repeat]) if name is _names.POSSESSIVE_REPEAT else repeat)
        elif name is _names.SUBPATTERN:
            number, added, removed, body = value
            if number in values and not single:
                raise _Unknown  # a value that may be missing
            if added & _KINDS_OF_TEXT:
                flags_inside = flags & ~_KINDS_OF_TEXT | added
            else:
                flags_inside = flags | added
            out.append((_GROUP, values.index(number) if number in values else -1,
                        _items(body, flags_inside & ~removed, values, single)))
        elif name is _names.BRANCH:
            out.append((_BRANCH, [_items(way, flags, values, False) for way in value[1]]))
        elif name is _names.ATOMIC_GROUP:
            out.append((_ATOMIC, _items(value, flags, values, single)))
        elif name in (_names.ASSERT, _names.ASSERT_NOT) and value[0] == 1:
            out.append((_AHEAD, _items(value[1], flags, values, False), name is _names.ASSERT_NOT))
        elif name is _names.AT and value in (_names.AT_BEGINNING, _names.AT_BEGINNING_STRING):
            out.append((_START,))
        elif name is _names.AT and value in (_names.AT_END, _names.AT_END_STRING):
            out.append((_END,))
        else:
            raise _Unknown
    return out


def _source(name, value):
    """A part that takes one character, written as an expression."""
    if name is _names.LITERAL:
        return _character(value)
    if name is _names.NOT_LITERAL:
        return f"[^{_character(value)}]"
    if name is _names.ANY:
        return "."
    source = ""
    for kind, item in value:
        if kind is _names.NEGATE:
            source += "^"
        elif kind is _names.LITERAL:
            source += _character(item)
        elif kind is _names.RANGE:
            source += f"{_character(item[0])}-{_character(item[1])}"
        else:
            source += _CATEGORIES[item]
    return f"[{source}]"


def _character(code):
    return f"\\U{code:08x}"


def _one(source, flags):
    return _asked(source, flags & (re.IGNORECASE | _KINDS_OF_TEXT))


@lru_cache(1024)
def _asked(source, flags):
    takes = re.compile(source, flags).fullmatch
    found = [takes(chr(code)) is not None for code in range(128)]
    # (No text has a line feed: what takes all the others takes every character.)
    found[10] = sum(found) - found[10] == 127
    return (_ONE, *(sum(1 << code for code in range(64) if found[half + code]) for half in (0, 64)))


def _add_one(out, source, flags):
    item = _one(source, flags)
    both = item[1] | item[2] << 64
    if both.bit_count() != 1:
        out.append(item)
    elif out and out[-1][0] == _TEXT:
        out[-1] = (_TEXT, out[-1][1] + chr(both.bit_length() - 1))
    else:
        out.append((_TEXT, chr(both.bit_length() - 1)))


_CATEGORIES = _names and {
    _names.CATEGORY_DIGIT: r"\d", _names.CATEGORY_NOT_DIGIT: r"\D",
    _names.CATEGORY_SPACE: r"\s", _names.CATEGORY_NOT_SPACE: r"\S",
    _names.CATEGORY_WORD: r"\w", _names.CATEGORY_NOT_WORD: r"\W"}
