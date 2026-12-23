"""A finalized router's routes for the native matcher (native/routes.hh)."""
from oldman_server.routing import router as _generated
from oldman_server.routing.patterns import ParamInfo, nonemptystr

from . import _native

# routes.hh's Node::Kind.
_LITERAL, _TEXT, _ANY, _INTEGER, _CAST = range(5)


def native_routes(router):
    """`router`'s static paths and tree of segments: get(path, method) finds
    the route Router.get(path, method, None) returns, or None when Python has
    to look: for no match (a regular expression or path parameter is tried
    only then), another method, and what the native matcher does not take."""
    if router.stacking or router.delimiter != "/" or router._routing_requires_host:
        return _native.Routes({}, (_LITERAL, "", None, None, []))
    paths = {"/" + "/".join(parts): [(route, (method,), (), False)
                                      for method, route in group.methods_index.items()]
             for parts, group in router.static_routes.items()}
    return _native.Routes(paths, _node(router.tree.root))


def _node(node):
    kind, cast = _LITERAL, None
    if node.dynamic:
        # The generated source calls the cast by its name.
        cast = getattr(_generated, node.param.cast.__name__, None) or node.param.cast
        kind = (_TEXT if cast is nonemptystr else _ANY if cast is str
                else _INTEGER if cast is int else _CAST)
    return kind, node.part, cast, _choices(node), [_node(child) for child in node.children.values()]


def _choices(node):
    """The routes a path that ends at the node may be for; None without any."""
    if not node.groups:
        return None
    group = min(node.groups, key=node._group_sorting)
    if group.regex or any(type(param) is not ParamInfo for param in group.params.values()):
        return False
    return [(route, tuple(route.methods), tuple((param.name, index) for index, param in route.params.items()),
             route.unquote) for route in group.routes]
