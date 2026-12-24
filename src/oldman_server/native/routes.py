"""A finalized router's routes for the native matcher (native/routes.hh)."""
from uuid import UUID

from oldman_server.routing import router as _generated
from oldman_server.routing.patterns import ExtParamInfo, alpha, ext, nonemptystr, parse_date, slug

from . import _native
from .expressions import structure

# routes.hh's Type::Kind.
_LITERAL, _TEXT, _ANY, _INTEGER, _REAL, _DATE, _UUID, _SLUG, _ALPHA, _FILE, _CALL = range(11)
_KINDS = ((nonemptystr, _TEXT), (str, _ANY), (int, _INTEGER), (float, _REAL), (parse_date, _DATE),
          (UUID, _UUID), (slug, _SLUG), (alpha, _ALPHA), (ext, _FILE))
_NOTHING = (_ANY, None)
_MOST_SEGMENTS = 32


def native_routes(router, cache_size=4096, receive_body=True):
    """`router`'s static paths, tree of segments and routes with a
    <name:path>: get(path, method, host) finds what Router.get(path, method,
    host) returns; text, the path in the message of its NotFound, when no
    route takes that; or None, to ask it. route(request) does the same for a
    request, into it. `cache_size`: for how many URLs it
    remembers the route found, when that has a parameter type of the
    application's own. `receive_body`: route(request) also does what
    Request.receive_body() does, when the body has arrived and the handler
    takes it."""
    routes = router.routes
    if router.stacking or router.delimiter != "/" or any(
            len(route.parts) > _MOST_SEGMENTS or set(route.requirements) - {"host"}
            or not isinstance(route.requirements.get("host", ""), str) for route in routes):
        return _native.Routes({}, ((_LITERAL, None), "", [], []), [], 0, _generated.unquote, 0, frozenset(),
                              receive_body)
    # (A part with a slash in it, of a path with a ">", is no segment.)
    paths = {"/" + "/".join(parts): [(method, route, _exact(route))
                                     for method, route in group.methods_index.items()]
             for parts, group in router.static_routes.items() if not any("/" in part for part in parts)}
    return _native.Routes(paths, _node(router.tree.root, router),
                          [_group(group, router) for group in router._get_non_static_non_path_groups(True)],
                          router.empty_ends, _generated.unquote, cache_size,
                          frozenset(route.requirements["host"] for route in routes if route.requirements),
                          receive_body)


def _type(cast, files=True):
    """How the native matcher makes the values that `cast` makes; `files`: of
    a file name, its parts are taken as ExtParamInfo takes them."""
    for known, kind in _KINDS:
        if cast is known and (files or kind != _FILE):
            return kind, cast
    return _CALL, cast


def _exact(route):
    """Whether a path with one more slash at its end is not the route's."""
    return route.strict and not route.path.endswith("/")


def _groups(node):
    yield from node.groups
    for child in node.children.values():
        yield from _groups(child)


def _files(groups, index):
    return all(type(route.params[index]) is ExtParamInfo for group in groups for route in group.routes)


def _node(node, router, types=()):
    kind = _LITERAL, None
    if node.dynamic:
        kind = _type(node.param.cast, _files(_groups(node), node.level - 1))
    if not node.root:
        types = (*types, kind[0])
    return (kind, node.part, [_group(group, router, types) for group in sorted(node.groups, key=node._group_sorting)],
            [_node(child, router, types) for child in node.children.values()])


def _group(group, router, types=None):
    """`types`: of the segments, in the tree; None for a route with a
    <name:path>, whose expression is for the whole path."""
    alone = types is None
    if alone:
        types = {index: _type(param.cast, _files([group], index))[0] for index, param in group.params.items()}
    limits = []
    for index, param in group.params.items():
        # (regex_matches does not ask it of what str() makes.)
        if isinstance(param, ExtParamInfo) and param.constrained and not (alone and param.cast is str):
            if types[index] == _FILE:
                limits.append((index, param.ctx.allowed_sub_count, param.ctx.allowed, _stem(param), None))
            else:
                limits.append((index, 0, [], _NOTHING, param.matches))
    wholes = []
    if group.regex:
        wholes = [_whole(router.matchers[index], router.regex_routes[group.segments][0], types, alone)
                  for index in group.pattern_idx]
    return limits, wholes, [
        (route, list(route.methods),
         [(param.name, index, param.ctx.allowed_sub_count if types[index] == _FILE else -1,
           _stem(param) if types[index] == _FILE else _NOTHING, param.process)
          for index, param in route.params.items()],
         route.unquote, _exact(route), getattr(route.extra, "cache_match", True), route.requirements.get("host"))
        for route in group.routes], bool(group.requirements)


def _stem(param):
    """The type of a file name without its extension."""
    return _type(param.ctx.cast, False) if param.ctx.cast else _NOTHING


def _whole(pattern, route, types, alone):
    """What BaseRouter.regex_matches does with the values of `pattern`, which
    are named as `route`'s parameters; `alone`: no tree has converted any."""
    values, names = [], []
    for index, param in route.params.items():
        kept = not alone and param.cast is not str
        if param.name in route.own_patterns or not kept:
            values.append((index, pattern.groupindex[param.name], (_ANY if param.cast is str else types[index], param.cast),
                           kept))
            names.append(param.name)
    return (structure(pattern, [value[1] for value in values]), pattern, values,
            [(names.index(name), own) for name, own in route.own_patterns.items()])
