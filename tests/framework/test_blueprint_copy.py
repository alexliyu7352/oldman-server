from threading import Lock

import pytest

from oldman_server.routing.exceptions import RouteExists

from oldman_server import Blueprint, Request, OldmanServer
from oldman_server.response import text


def test_bp_copy(app: OldmanServer):
    bp1 = Blueprint("test_bp1", version=1)
    bp1.ctx.test = 1
    assert hasattr(bp1.ctx, "test")

    @bp1.route("/page")
    def handle_request(request):
        return text("Hello world!")

    bp2 = bp1.copy(name="test_bp2", version=2)
    assert id(bp1) != id(bp2)
    assert bp1._apps == bp2._apps == set()
    assert not hasattr(bp2.ctx, "test")
    assert len(bp2._future_exceptions) == len(bp1._future_exceptions)
    assert len(bp2._future_listeners) == len(bp1._future_listeners)
    assert len(bp2._future_middleware) == len(bp1._future_middleware)
    assert len(bp2._future_routes) == len(bp1._future_routes)
    assert len(bp2._future_signals) == len(bp1._future_signals)

    app.blueprint(bp1)
    app.blueprint(bp2)

    bp3 = bp1.copy(name="test_bp3", version=3, with_registration=True)
    assert id(bp1) != id(bp3)
    assert bp1._apps == bp3._apps and bp3._apps
    assert not hasattr(bp3.ctx, "test")

    bp4 = bp1.copy(name="test_bp4", version=4, with_ctx=True)
    assert id(bp1) != id(bp4)
    assert bp4.ctx.test == 1

    bp5 = bp1.copy(name="test_bp5", version=5, with_registration=False)
    assert id(bp1) != id(bp5)
    assert not bp5._apps
    assert bp1._apps != set()

    app.blueprint(bp5)

    bp6 = bp1.copy(
        name="test_bp6",
        version=6,
        with_registration=True,
        version_prefix="/version",
    )
    assert bp6._apps
    assert bp6.version_prefix == "/version"

    _, response = app.test_client.get("/v1/page")
    assert "Hello world!" in response.text

    _, response = app.test_client.get("/v2/page")
    assert "Hello world!" in response.text

    _, response = app.test_client.get("/v3/page")
    assert "Hello world!" in response.text

    _, response = app.test_client.get("/v4/page")
    assert "Hello world!" in response.text

    _, response = app.test_client.get("/v5/page")
    assert "Hello world!" in response.text

    _, response = app.test_client.get("/version6/page")
    assert "Hello world!" in response.text

    route_names = [route.name for route in app.router.routes]
    assert "test_bp_copy.test_bp1.handle_request" in route_names
    assert "test_bp_copy.test_bp2.handle_request" in route_names
    assert "test_bp_copy.test_bp3.handle_request" in route_names
    assert "test_bp_copy.test_bp4.handle_request" in route_names
    assert "test_bp_copy.test_bp5.handle_request" in route_names
    assert "test_bp_copy.test_bp6.handle_request" in route_names


def test_bp_copy_without_route_overwriting(app: OldmanServer):
    bpv1 = Blueprint("bp_v1", version=1, url_prefix="my_api")

    @bpv1.route("/")
    async def handler_v1(request: Request):
        return text("v1")

    app.blueprint(bpv1)

    bpv2 = bpv1.copy("bp_v2", version=2, allow_route_overwrite=False)
    bpv3 = bpv1.copy(
        "bp_v3",
        version=3,
        allow_route_overwrite=False,
        with_registration=False,
    )

    with pytest.raises(RouteExists, match="Route already registered*"):

        @bpv2.route("/")
        async def handler_v2(request: Request):
            return text("v2")

        app.blueprint(bpv2)

    with pytest.raises(RouteExists, match="Route already registered*"):

        @bpv3.route("/")
        async def handler_v3(request: Request):
            return text("v3")

        app.blueprint(bpv3)


def test_bp_copy_with_route_overwriting(app: OldmanServer):
    bpv1 = Blueprint("bp_v1", version=1, url_prefix="my_api")

    @bpv1.route("/")
    async def handler_v1(request: Request):
        return text("v1")

    app.blueprint(bpv1)

    bpv2 = bpv1.copy("bp_v2", version=2, allow_route_overwrite=True)
    bpv3 = bpv1.copy(
        "bp_v3", version=3, allow_route_overwrite=True, with_registration=False
    )

    @bpv2.route("/")
    async def handler_v2(request: Request):
        return text("v2")

    app.blueprint(bpv2)

    @bpv3.route("/")
    async def handler_v3(request: Request):
        return text("v3")

    app.blueprint(bpv3)

    _, response = app.test_client.get("/v1/my_api")
    assert response.status == 200
    assert response.text == "v1"

    _, response = app.test_client.get("/v2/my_api")
    assert response.status == 200
    assert response.text == "v2"

    _, response = app.test_client.get("/v3/my_api")
    assert response.status == 200
    assert response.text == "v3"


@pytest.mark.parametrize("with_ctx", (False, True))
def test_a_copy_has_objects_of_its_own(app: OldmanServer, with_ctx):
    """What belonged together does so in the copy: handlers that are methods,
    the values of ctx_*, and with it the ctx of the blueprint."""

    class Limits:
        blocked = False

        def check(self, request):
            return text("no", status=401) if self.blocked else None

        def show(self, request):
            return text(str(request.route.ctx.limits is self))

    bp = Blueprint("bp", url_prefix="/bp")
    limits = bp.ctx.limits = Limits()
    bp.on_request(limits.check)
    bp.add_route(limits.show, "/", ctx_limits=limits)
    copy = bp.copy("copy", url_prefix="/copy", with_ctx=with_ctx)
    for each in (bp, copy):
        app.blueprint(each)

    for path in ("/bp/", "/copy/"):
        assert app.test_client.get(path)[1].text == "True"
    limits.blocked = True
    assert app.test_client.get("/bp/")[1].status == 401
    assert app.test_client.get("/copy/")[1].status == 200
    assert vars(copy.ctx).keys() == ({"limits"} if with_ctx else set())
    if with_ctx:
        copy.ctx.limits.blocked = True
        assert app.test_client.get("/copy/")[1].status == 401


def test_a_context_that_is_not_copied_can_hold_anything():
    bp = Blueprint("bp")
    lock = bp.ctx.lock = Lock()
    assert not vars(bp.copy("copy").ctx)
    assert bp.ctx.lock is lock


def test_a_blueprint_that_was_copied_can_still_overwrite(app: OldmanServer):
    bp = Blueprint("bp").copy("first", allow_route_overwrite=True)
    bp.copy("second", allow_route_overwrite=False)
    for answer in ("old", "new"):
        bp.get("/", name=answer)(lambda request, answer=answer: text(answer))
    app.blueprint(bp)
    assert app.test_client.get("/")[1].text == "new"


def test_a_blueprint_is_whole_after_a_copy_that_failed(app: OldmanServer):
    bp = Blueprint("bp")
    app.blueprint(bp)
    bp.ctx.lock = Lock()

    with pytest.raises(TypeError, match="lock"):
        bp.copy("copy", with_ctx=True)

    bp.get("/")(lambda request: text("added later"))
    _, response = app.test_client.get("/")
    assert response.text == "added later"
