from ast import (
    And,
    Attribute,
    BoolOp,
    If,
    Name,
    NodeTransformer,
    Pass,
    Try,
    copy_location,
)
from typing import Any

from .base import BaseScheme


class OptionalCors(BaseScheme):
    """The native host's code for the preflights of routes with CORS policies of
    their own (oldman_server.cors), an ``if`` whose test starts with
    ``._cors_routes`` and the ``_Answered`` handler, is compiled in only while
    the application has such routes. It is compiled for one application, and
    again when that changes (NativeApplication.compile_cors).

    The checks of ``_cors_table`` stay: the methods they are in are compiled
    once, when the first application of the process starts, and a route with a
    policy can be added after that, or belong to another application."""

    ident = "CORS"

    def visitors(self) -> list[NodeTransformer]:
        table = self.app._cors_table
        return [] if table is not None and table.route_policies else [RemoveCors()]


class RemoveCors(NodeTransformer):
    def visit_If(self, node: If) -> Any:
        self.generic_visit(node)
        test = node.test
        if isinstance(test, BoolOp) and isinstance(test.op, And):
            test = test.values[0]
        if isinstance(test, Attribute) and test.attr == "_cors_routes":
            # The else branch, or a pass keeping the enclosing block valid.
            return node.orelse or copy_location(Pass(), node)
        return node

    def visit_Try(self, node: Try) -> Any:
        self.generic_visit(node)
        node.handlers = [
            handler for handler in node.handlers
            if not (isinstance(handler.type, Name) and handler.type.id == "_Answered")
        ]
        return node
