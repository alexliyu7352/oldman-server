"""The training run of the profile-guided build (scripts/build_profiled.sh).

A small application served on the extension in the tree, in each mode of the
native host, and sent what a service answers all day: short and long answers,
headers as a browser behind a proxy sends them, bodies, handlers that wait,
streams, errors, pipelined requests, kept and new connections. Every answer is
checked. The instrumented code writes its counts as each server exits.

  profile_training.py [ROUNDS]      (default 400: about 25,000 requests a mode)
"""
import asyncio
import http.client
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# A process starts one native runtime, so each mode has its own.
MODES = {"same-thread": {"NATIVE_SAME_THREAD": True},
         "shard": {"NATIVE_SAME_THREAD": False, "NATIVE_SHARDS": 1},
         "io_uring": {"NATIVE_SAME_THREAD": False, "NATIVE_SHARDS": 1, "NATIVE_REACTOR_BACKEND": "io_uring"}}
CONNECTIONS = 64


def serve(mode, port):
    from oldman_server import OldmanServer
    from oldman_server.credentials import KnownCredentials, credential_guard
    from oldman_server.response import empty, html, json, raw, text

    app = OldmanServer("profile_training", configure_logging=False)
    app.config.update({"NATIVE_SERVER": True, "ACCESS_LOG": False, **MODES[mode]})

    @app.get("/")
    async def index(request):
        return text("")

    @app.get("/user/<user_id:int>")
    async def user(request, user_id):
        return json({"id": user_id, "name": "someone", "tags": ["a", "b"]})

    @app.get("/docs/<page:path>")
    async def docs(request, page):
        return text(page)

    @app.get("/images/<name:ext=png|jpg>")
    async def image(request, name, ext):
        return raw(b"x" * 500, content_type="image/" + ext)

    @app.post("/items")
    async def items(request):
        return json(request.json, status=201)

    @app.get("/page")
    async def page(request):
        response = html("<p>" + "text " * 800, headers={"X-Request-Id": request.headers.get("x-request-id", "-")})
        response.add_cookie("session", request.cookies.get("session", "new"))
        return response

    @app.get("/articles/<number:int>")
    async def articles(request, number):
        return html(ARTICLES[number])

    @app.get("/wait")
    async def wait(request):
        await asyncio.sleep(0)
        return json({"waited": request.args.get("for")})

    @app.get("/timer")
    async def timer(request):
        await asyncio.sleep(.001)
        return text("later")

    @app.get("/stream")
    async def stream(request):
        response = await request.respond(content_type="text/plain")
        for _ in range(4):
            await response.send(b"part " * 40)
        await response.eof()

    @app.get("/large")
    async def large(request):
        return raw(b"x" * 100_000)

    @app.delete("/items/<name>")
    async def delete(request, name):
        return empty()

    async def caller(request):
        return json({"caller": request.ctx.caller})

    async def check(request):
        return text("a key that is not known", 403)

    async def refuse(request):
        return text("no key", 401)

    app.known_credentials = KnownCredentials(
        {"x-api-key": {KEY: {"caller": "someone"}, KEY[::-1]: {"caller": "another"}}, "authorization": {}},
        complete=True)
    app.known_credentials.remember("authorization", f"Bearer {KEY * 8}", {"caller": "someone"}, float("inf"),
                                   began=time.monotonic())
    app.get("/caller")(credential_guard(caller, check, admits=lambda values: True, refuse=refuse))

    @app.get("/fallback")
    async def fallback(request):
        from oldman_server.native import host
        return text(host._engine._native.fallback())

    app.static("/file", __file__)
    app.run(host="127.0.0.1", port=port, single_process=True)


BROWSER = "".join(f"{name}: {value}\r\n" for name, value in {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "gzip, deflate, br, zstd",
    "Cookie": "session=0123456789abcdef0123456789abcdef; theme=dark",
    "Referer": "https://www.example.com/articles/some-title", "Sec-Fetch-Mode": "navigate",
    "Upgrade-Insecure-Requests": "1", "X-Forwarded-For": "203.0.113.17", "X-Forwarded-Proto": "https",
    "X-Request-Id": "7f8a2c"}.items())
KEY = "0123456789abcdef0123456789abcdef"
# Pages whose characters have up to two, three and four bytes, and one that is ASCII but for a single character.
ARTICLES = ["".join(f'<li class="item"><a href="/articles/{i}">{title}</a> <span>2026-12-30</span></li>\n' for i in range(40))
            for title in ("Naïve café", "Описание новых функций", "系統維護與新功能的說明", "Mô tả các tính năng mới",
                          "Great 👍 see you 🎉")]
ARTICLES.append("<p>" + "text " * 2000 + "…</p>")
JSON = '{"name": "item", "price": 12.5, "tags": ["new", "sale"]}'


def request(line, headers="", body=""):
    if body:
        headers += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    return f"{line} HTTP/1.1\r\nHost: www.example.com\r\n{headers}\r\n{body}".encode(), line.split(" ")[0]


# (what is sent, the status expected), the frequent ones several times.
REQUESTS = [(request("GET /"), 200), (request("GET /user/12"), 200), (request("GET /user/7", BROWSER), 200),
            (request("POST /items", body=JSON), 201), (request("GET /page", BROWSER), 200),
            (request("GET /wait?for=it"), 200), (request("GET /timer", BROWSER), 200)] * 3 + [
            (request("POST /items", BROWSER, JSON), 201), (request("HEAD /page"), 200), (request("DELETE /items/a"), 204),
            (request("GET /stream"), 200), (request("GET /large"), 200), (request("GET /file", BROWSER), 200),
            (request("GET /docs/guide/7", BROWSER), 200), (request("GET /images/7.png", BROWSER), 200),
            (request("GET /caller", BROWSER + f"X-API-Key: {KEY}\r\n"), 200), (request("GET /caller"), 401),
            (request("GET /caller", BROWSER + f"Authorization: Bearer {KEY * 8}\r\n"), 200),
            (request("GET /missing"), 404),
            *((request(f"GET /articles/{number}", BROWSER), 200) for number in range(len(ARTICLES)))]


def connect(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=30)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock


def answer(sock, method, expected):
    response = http.client.HTTPResponse(sock, method=method)
    response.begin()
    body = response.read()
    if response.status != expected:
        raise RuntimeError(f"{method}: {response.status}, not {expected}")
    return body


def train(port, rounds):
    sockets = [connect(port) for _ in range(CONNECTIONS)]
    for round_ in range(rounds):
        # All send before any answer is read, as many clients at once do.
        sent = [REQUESTS[(round_ + i) % len(REQUESTS)] for i in range(CONNECTIONS)]
        for i, (sock, ((data, _), _)) in enumerate(zip(sockets, sent)):
            # Many URLs come once: an id of their own.
            sock.sendall(data.replace(b"/7", b"/%d" % (round_ * CONNECTIONS + i), 1))
        for sock, ((_, method), status) in zip(sockets, sent):
            answer(sock, method, status)
        index = round_ % CONNECTIONS  # some connections are new
        sockets[index].close()
        sockets[index] = connect(port)
    for sock in sockets:
        sock.close()


def main(rounds):
    for mode in MODES:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {name: value for name, value in os.environ.items() if not name.startswith("OLDMAN_SERVER_")}
        server = subprocess.Popen([sys.executable, __file__, "serve", mode, str(port)], env=env)
        try:
            for attempt in range(300):
                try:
                    sock = connect(port)
                    break
                except OSError:
                    if server.poll() is not None or attempt == 299:
                        raise RuntimeError(f"the {mode} server did not start") from None
                    time.sleep(.1)
            # Where the system refuses io_uring (many containers) the host uses
            # epoll: that runtime would be built without a profile.
            with sock:
                sock.sendall(request("GET /fallback")[0])
                if refused := answer(sock, "GET", 200):
                    raise RuntimeError(f"the training run needs io_uring: {refused.decode()}")
            train(port, rounds)
            server.send_signal(signal.SIGTERM)
            if server.wait(30):  # its counts are written as it exits
                raise RuntimeError(f"the {mode} server exited with {server.returncode}")
        finally:
            if server.poll() is None:
                server.kill()
        print(f"{mode}: {rounds * CONNECTIONS} requests", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve(sys.argv[2], int(sys.argv[3]))
    else:
        main(int(sys.argv[1]) if len(sys.argv) > 1 else 400)
