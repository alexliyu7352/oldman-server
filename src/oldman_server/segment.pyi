"""A stretch of a template's output, its texts and the values between them, written in one call.

For compilers of templates that generate Python code as Jinja does (3.1, with
``autoescape`` and ``enable_async``, without ``finalize``): the text, the errors, and what
the values are asked for and in which order are those of Jinja's own code, under the
conditions below.
An extension of its own, which the manylinux wheels have; without it importing raises
ModuleNotFoundError.

::

    row = Segment(("<tr><td>", "</td><td>", "</td></tr>"), ("id", "name"), Markup, escape, environment.undefined, (7, 8))
    row(user, user)     # '<tr><td>1</td><td>Ann &amp; Bob</td></tr>'
    row.rows(users)     # that for each of them, joined

Both return a Pending instead when a value has to be awaited. A function apart from the
template's code goes on from there, awaited by the function that called and on the line
of the call::

    async def finish(result):
        while type(result) is not str:
            try:
                value = await result.value
            except BaseException as error:
                result.throw(error)
            else:
                result = result.send(value)
        return result
"""

from collections.abc import Callable, Iterable
from typing import Any, NoReturn, final

@final
class Segment:
    def __new__(
        cls,
        pieces: tuple[str, ...],
        fields: tuple[str | None, ...],
        markup: type[str],
        escape: Callable[[Any], str],
        undefined: Callable[..., Any],
        lines: tuple[int, ...] = ...,
    ) -> Segment:
        """
        pieces: the texts, one more than fields; they are not escaped.
        fields: 1 to 64. A name stands for ``{{ argument.name }}``: it is looked up as
            ``Environment.getattr()`` of Jinja does (one that is overridden is not asked),
            and awaited if it has to be. None stands for ``{{ argument }}``: the argument
            itself, which is not awaited, as in Jinja. What Jinja awaits, the result of a
            call or a filter for example, has to be awaited in the argument.
            All arguments are evaluated before the first field is asked for, so that only
            the first may be more than a variable: ``{{ row.a }}{{ row.b.c }}`` and
            ``{{ row.a }}{{ call() }}`` take two Segments.
        markup, escape: those of MarkupSafe.
        undefined: ``environment.undefined``, called with ``obj`` and ``name`` for a field
            that is not found. Jinja reads it at each use, a Segment when it is made.
        lines: for each field its line in the code that calls the Segment. An error of a
            field that is not on the line of the call then has one more step in its
            traceback, with the field's line, which Jinja translates into the template's.
            The call belongs on the line of the first field, that of rows() on the line of
            the loop, which an error of the iteration names.
            (Several lines of the code stand for one of the template: give the first of
            them, also to the call, and an error on the line of the call has no more
            steps than with Jinja.) Without lines there is only the line of the call. That
            line is the step of the calling function, also after a wait: hence where the
            result has to be awaited.
        """

    def __call__(self, /, *arguments: Any) -> str | Pending:
        """The text, with an argument for each field."""

    def rows(self, iterable: Iterable[Any], /) -> str | Pending:
        """The text of every row in turn, each of them being all the arguments of its call.

        For what ``iter()`` takes: a loop of Jinja's asks for ``__aiter__`` first, and an
        object that has it is not one for rows().
        """

@final
class Pending:
    """A text that waits for a value."""

    @property
    def value(self) -> Any:
        """What to await."""

    def send(self, result: Any, /) -> str | Pending:
        """Go on with what awaiting ``value`` gave."""

    def throw(self, error: BaseException, /) -> NoReturn:
        """Raise what awaiting ``value`` raised, with the line of its field."""
