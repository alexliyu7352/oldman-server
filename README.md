# oldman-server

English | [简体中文](https://github.com/alexliyu7352/oldman-server/blob/main/README.zh-CN.md)

`oldman-server` (import name `oldman_server`) is a Python web framework with a native C++ HTTP/1.1 host built on Asio. It is made mainly for [oldman](https://github.com/alexliyu7352/oldman) and also works on its own. The framework layer is forked from Sanic 25.12.1 (MIT).

On Linux the native host serves by default: network I/O, HTTP parsing and writing, and finding a request's route are done in C++, while middleware, exception handling, the lifecycle and your code still run in Python, each request in its own Task as before. In a single process the shards are separate threads, and the Python side is one process with one regular GIL interpreter and one uvloop event loop. With several workers, each worker gets a share of the physical cores: its shards run on cores of their own while there are enough, otherwise on its Python thread (same-thread mode), see [CPU allocation](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/native-host.md#cpu-allocation).

## Performance

**More than a million requests per second on one server**: with 36 workers on 18 cores of an Intel Xeon Gold 6138, oldman-server answers 1.29 million small JSON requests per second, 3.2 times as many as stock Sanic (0.41 million), and 99% of them within 1.2 ms. Throughput grows with the number of cores ([measurements](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/benchmarks.md#more-cores-a-server-with-two-cpus-wrk)).

Paired against stock Sanic 25.12.1 on the same machine and the same server CPUs, both on uvloop (AMD Ryzen 7 3800X, Linux 5.15, CPython 3.14, 2026-12-24):

| Scenario | oldman-server RPS | Stock Sanic RPS | Ratio |
|---|---:|---:|---:|
| Single process (3 cores), small JSON | 168,329 | 75,460 | 2.23 |
| Single process (3 cores), echo a 1 KiB body | 134,938 | 64,631 | 2.09 |
| Single process (3 cores), handler waits a 1 ms timer | 123,668 | 83,057 | 1.49 |
| 4 workers (4 cores), small JSON | 316,752 | 98,544 | 3.17 |
| 4 workers (4 cores), echo a 1 KiB body | 280,552 | 85,154 | 3.29 |
| 4 workers (4 cores), handler waits a 1 ms timer | 202,962 | 103,056 | 1.97 |
| 2 workers (2 CPUs), a different URL in every request (`/user/<id>`, wrk) | 186,838 | 56,352 | 3.32 |

Against other Python frameworks (the apps and routes of web-frameworks-benchmark, driven by wrk, ranked by CPU per request with the server's 2 CPUs saturated): oldman-server 0.1.3 takes 10.3 µs, first of the 14 frameworks measured, ahead of Django-Bolt 0.14 (12.6 with synchronous handlers, 13.4 with async ones), wred 0.15 (12.9), oxapy 0.11.7 (15.5), stock Sanic (29.4) and FastAPI (78.3). A bare function served without the framework takes 8.7 µs, narrowly first (weft 0.3.0: 9.0, fastpysgi 0.6: 10.5).

CPU per request, latency, io_uring, static files, the changes by stage and how to reproduce them are in [Benchmarks](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/benchmarks.md).

## Installation

```sh
pip install oldman-server               # or: uv add oldman-server
```

Native wheels cover Linux x86_64 and aarch64 (glibc 2.28 or later) on CPython 3.12–3.14. Other platforms, such as macOS and Windows, get the compatibility build: no native host, served by the asyncio server, meant for local development and small services that do not need the speed. See [Installation](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/installation.md).

## Quick start

```python
from oldman_server import OldmanServer
from oldman_server.response import json

app = OldmanServer("hello")


@app.get("/")
async def index(request):
    return json({"hello": "world"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)   # fast=True runs one worker per CPU
```

The usage guide (routing, middleware, blueprints, signals, WebSocket, testing) is the oldman-server section of the [oldman documentation](https://alexliyu7352.github.io/oldman/), published with oldman's next release. The application class is `OldmanServer`, the environment prefix for settings is `OLDMAN_SERVER_`, and the loggers are `oldman_server.*`. Coming from Sanic, see [Differences from Sanic](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/differences.md).

This package is only the server and the core framework on the request path. CORS is built in and applied by the server itself, configured at startup ([Configuration](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/configuration.md#cors)), and HEAD and OPTIONS are answered by the routing layer for every route ([Configuration](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/configuration.md#automatic-head-and-options)). The worker manager restarts a worker whose event loop stops answering ([Configuration](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/configuration.md#worker-health)). Templates, OpenAPI and dependency injection are not included; a framework on top, such as oldman, or the application provides them.

## Documentation

| Page | Contents |
|---|---|
| [Installation](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/installation.md) | Native wheels and the compatibility build, choosing the server, building from source |
| [Configuration](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/configuration.md) | How the settings apply under the native host, native host settings, memory allocators |
| [Native host](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/native-host.md) | File responses, listening sockets, multiple workers, the fast path, fixed responses and the native micro-cache |
| [Deployment](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/deployment.md) | Behind nginx |
| [Differences from Sanic](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/differences.md) | Interface differences, removed features, behavior fixes, differences under the native host |
| [Benchmarks](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/benchmarks.md) | Full comparison with stock Sanic and other Python frameworks, with the commands to reproduce it |
| [Development](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/development.md) | Development environment, tests and measurement, releases, repository layout |

## License

MIT (`LICENSE`). The framework layer derives from Sanic 25.12.1, `oldman_server.routing` from sanic-routing 23.12.0 and `oldman_server.testing` from sanic-testing 24.6.0, all MIT (their licenses ship in the package). The licenses of the third-party code in the published wheels (Asio, pybind11, liburing) are in `LICENSES/`, so the package's license expression is `MIT AND BSD-3-Clause AND BSL-1.0`.
