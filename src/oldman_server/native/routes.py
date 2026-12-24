"""A finalized router's routes for the native matcher (native/routes.hh)."""
from oldman_server.routing import router as _generated
from oldman_server.routing.patterns import REGEX_TYPES, ExtParamInfo, ParamInfo, ext, nonemptystr

from . import _native

# routes.hh's Node::Kind and Group::Limit::Kind.
_LITERAL, _TEXT, _ANY, _INTEGER, _FILE, _CAST = range(6)
_EXTENSION, _NUMBER, _NAME = range(3)
# The types it matches in a route that Python matches by an expression.
_EXPRESSED = {"str": _TEXT, "strorempty": _ANY, "path": _ANY, "int": _INTEGER, "ext": _FILE}


def native_routes(router):
    """`router`'s static paths, tree of segments and routes with a
    <name:path>: get(path, method) finds the route Router.get(path, method,
    None) returns, or None when Python has to look: for no match, another
    method, and what the native matcher does not take (an expression of the
    route's own, say)."""
    if router.stacking or router.delimiter != "/" or router._routing_requires_host:
        return _native.Routes({}, (_LITERAL, "", None, [], []), [])
    paths = {"/" + "/".join(parts): [(route, (method,), (), False)
                                      for method, route in group.methods_index.items()]
             for parts, group in router.static_routes.items()}
    return _native.Routes(paths, _node(router.tree.root),
                          [_spanning(group) for group in router._get_non_static_non_path_groups(True)])


def _node(node, kinds=()):
    kind, cast = _LITERAL, None
    if node.dynamic:
        # The generated source calls the cast by its name.
        cast = getattr(_generated, node.param.cast.__name__, None) or node.param.cast
        kind = (_TEXT if cast is nonemptystr else _ANY if cast is str
                else _INTEGER if cast is int else _FILE if cast is ext else _CAST)
    if not node.root:
        kinds = (*kinds, kind)
    return (kind, node.part, cast, [_group(group, kinds) for group in sorted(node.groups, key=node._group_sorting)],
            [_node(child, kinds) for child in node.children.values()])


def _expressed(param, router):
    """The kind of a built-in type of _EXPRESSED, or None: an application may
    have registered its own under the name, also after the route was added
    (whose expression then is that type's)."""
    known = param.label in _EXPRESSED and REGEX_TYPES[param.label]
    return (_EXPRESSED[param.label] if known and param.cast is known[0]
            and param.pattern == router.regex_types[param.label][1] == known[1] else None)


def _spanning(group):
    """A route with a <name:path>: its parts, which of them that is, and the
    group. Where Python has to match the route, only the parts before the
    first that may span segments or that only Python knows."""
    route = group[0]
    parts, spanning, python = [], [], False
    for index, part in enumerate(route.parts):
        param = route.params.get(index)
        kind = _LITERAL if param is None else _expressed(param, route.router)
        if kind is None or param and param.label == "path":
            spanning.append(index)
            python = kind is None or len(spanning) > 1
            if python:
                break
        parts.append((kind, part if param is None else "", param and param.cast, [], []))
    if python:
        # An expression in the route may take in what stands before it: a|(b)
        # goes into the route's as it is.
        own = any(param.regex for param in route.params.values())
        parts = [] if own else parts[:spanning[0]]
    return parts, spanning[0], _group(group, [part[0] for part in parts], python)


def _group(group, kinds, python=False):
    """What a group asks of the segments that its types take (as `kinds`), and
    the routes a path that meets it may be for: none where only Python
    tells."""
    if (python or group.regex and group.pattern != group[0].pattern
            or any(type(param) is not (ExtParamInfo if kinds[index] == _FILE else ParamInfo)
                   for route in group.routes for index, param in route.params.items())):
        # (Also where the group still has the expression of a type that was
        # registered again since, and a file name whose type an application
        # registered in part: a function of its own by the name ext, say.)
        return [], []
    limits = []
    for index, param in group.params.items():
        limited = type(param) is ExtParamInfo
        if limited and param.ctx.allowed:
            limits.append((index, _EXTENSION, param.ctx.allowed_sub_count, tuple(param.ctx.allowed)))
        kind = _expressed(param, group.router) if group.regex else _ANY
        if kind == _INTEGER:
            limits.append((index, _NUMBER, 0, ()))
        elif kind == _FILE:
            limits.append((index, _NAME, 0, ()))
        python = python or group.regex and kind != kinds[index] or limited and param.ctx.cast
    if python:
        return [], []
    return limits, [
        (route, tuple(route.methods),
         tuple((param.name, index, param.ctx.allowed_sub_count if type(param) is ExtParamInfo else -1)
               for index, param in route.params.items()),
         route.unquote) for route in group.routes]
