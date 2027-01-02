"""app.py PORT WORKERS: one application for every framework that run.py compares. FRAMEWORK names the package it is imported from: oldman_server,
or sanic, which is stock Sanic or oldman-sanic, whichever is installed. Every setting is the default one; only the access log is off.

SITE=1: the routes of a site with accounts, whose two middleware run for every request."""
import asyncio
import importlib
import os
import sys
from html import escape

FRAMEWORK = os.environ["FRAMEWORK"]
package = importlib.import_module(FRAMEWORK)
App = package.OldmanServer if FRAMEWORK == "oldman_server" else package.Sanic
response = importlib.import_module(FRAMEWORK + ".response")
html, json, raw, text = response.html, response.json, response.raw, response.text

ROW = {"id": 1, "name": "Alice", "active": True, "score": 98.5, "tags": ["a", "b"]}
NEWS = "<!doctype html><title>最新消息</title><ul>" + '<li class="item"><a href="/articles/1024">系統維護與新功能的說明</a><span>2026-12-30</span></li>\n' * 30 + "</ul>"
SESSIONS = {"0123456789abcdef0123456789abcdef": {"id": 1024, "name": "Alice", "orders": 20}}  # a real site asks Redis
ORDERS = [{"id": 1000 + n, "title": "系統維護 & 新功能", "date": "2026-12-30", "total": 1280.5 + n} for n in range(20)]  # a page of them

app = App("comparison")

if os.environ.get("SITE"):

    @app.on_request
    async def load_user(request):
        request.ctx.user = SESSIONS.get(request.cookies.get("session_id"))

    @app.on_response
    async def keep_private(request, response):
        if request.ctx.user:
            response.headers["cache-control"] = "private"

    @app.get("/me")
    async def me(request):
        user = request.ctx.user
        if not user:
            return text("", 401)
        return json({"id": user["id"], "name": user["name"], "language": request.cookies.get("language"), "theme": request.cookies.get("theme")})

    @app.get("/orders")
    async def orders(request):
        user = request.ctx.user
        if not user:
            return text("", 401)
        await asyncio.sleep(0.001)  # a query
        rows = [
            f'<tr><td><a href="/orders/{order["id"]}">{order["id"]}</a></td><td>{escape(order["title"])}</td><td>{order["date"]}</td><td>{order["total"]:.2f}</td></tr>'
            for order in ORDERS
        ]
        await asyncio.sleep(0.001)  # another one
        return html(f"<!doctype html><title>訂單</title><h1>{escape(user['name'])}</h1><table>{''.join(rows)}</table>")

else:
    app.static("/static", os.environ["STATIC"])

    @app.get("/json")
    async def small(request):
        return json(ROW)

    @app.post("/echo")
    async def echo(request):
        return raw(request.body)

    @app.get("/user/<id:str>")
    async def user(request, id):
        return text(id)

    @app.get("/timer")
    async def timer(request):
        await asyncio.sleep(0.001)
        return json(ROW)

    @app.get("/news")
    async def news(request):
        return html(NEWS)


@app.get("/about")
async def about(request):
    return json(
        {
            "framework": FRAMEWORK,
            "version": package.__version__,
            "file": package.__file__,
            "loop": type(asyncio.get_running_loop()).__module__,
            "cpus": len(os.sched_getaffinity(0)),
            "threads": len(os.listdir("/proc/self/task")),
            "uring": "native_uring" in open("/proc/self/maps").read(),
        }
    )


if __name__ == "__main__":
    app.prepare(host="127.0.0.1", port=int(sys.argv[1]), workers=int(sys.argv[2]), single_process=False, access_log=False)
    App.serve(primary=app)
