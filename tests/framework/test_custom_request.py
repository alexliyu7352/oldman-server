from io import BytesIO

from httptools import parse_url

from oldman_server import OldmanServer
from oldman_server.request import Request
from oldman_server.response import json_dumps, text


class CustomRequest(Request):
    """Alternative implementation for loading body (non-streaming handlers)"""

    async def receive_body(self):
        buffer = BytesIO()
        async for data in self.stream:
            buffer.write(data)
        self.body = buffer.getvalue().upper()
        buffer.close()


def test_custom_request():
    app = OldmanServer(name="Test", request_class=CustomRequest)

    @app.route("/post", methods=["POST"])
    async def post_handler(request):
        return text("OK")

    @app.route("/get")
    async def get_handler(request):
        return text("OK")

    payload = {"test": "OK"}
    headers = {"content-type": "application/json"}

    request, response = app.test_client.post(
        "/post", data=json_dumps(payload), headers=headers
    )

    assert request.body == b'{"TEST":"OK"}'
    assert request.json.get("TEST") == "OK"
    assert response.text == "OK"
    assert response.status == 200

    request, response = app.test_client.get("/get")

    assert request.body == b""
    assert response.text == "OK"
    assert response.status == 200


def test_a_request_class_that_routes_under_another_path():
    class LanguageRequest(Request):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            url = self._parsed_url
            if url.path.startswith(b"/zh/"):
                query = b"?" + url.query if url.query else b""
                self._parsed_url = parse_url(url.path[3:] + query)

    app = OldmanServer(name="Test", request_class=LanguageRequest)

    @app.get("/page")
    async def page(request):
        return text(f"{request.path} {request.args.get('a')}")

    for path in "/page?a=1", "/zh/page?a=1":
        _, response = app.test_client.get(path)
        assert (response.status, response.text) == (200, "/page 1")
