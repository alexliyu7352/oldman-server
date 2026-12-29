# oldman-server

English | [简体中文](https://github.com/alexliyu7352/oldman-server/blob/main/README.zh-CN.md)

**The fastest Python web framework measured, with more than a million requests per second on one server. A C++ core with epoll and io_uring, and a smooth migration path from Sanic.**

| | |
|---|---|
| Build | [![CI](https://github.com/alexliyu7352/oldman-server/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/alexliyu7352/oldman-server/actions/workflows/ci.yml) |
| Docs | [![User guide](https://img.shields.io/badge/user%20guide-oldman--server-blue)](https://oldman.go5.si/docs/oldman-server) [![Differences](https://img.shields.io/badge/differences-from%20Sanic-blue)](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/differences.md) [![Benchmarks](https://img.shields.io/badge/benchmarks-14%20frameworks-blue)](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/benchmarks.md) |
| Package | [![PyPI](https://img.shields.io/pypi/v/oldman-server.svg)](https://pypi.org/project/oldman-server/) [![Python versions](https://img.shields.io/pypi/pyversions/oldman-server.svg)](https://pypi.org/project/oldman-server/) [![Wheel](https://img.shields.io/pypi/wheel/oldman-server.svg)](https://pypi.org/project/oldman-server/) [![License](https://img.shields.io/pypi/l/oldman-server.svg)](https://github.com/alexliyu7352/oldman-server/blob/main/LICENSE) |
| Support | [![Issues](https://img.shields.io/github/issues/alexliyu7352/oldman-server.svg)](https://github.com/alexliyu7352/oldman-server/issues) |
| Stats | [![Monthly downloads](https://img.shields.io/pypi/dm/oldman-server.svg)](https://pepy.tech/project/oldman-server) [![Weekly downloads](https://img.shields.io/pypi/dw/oldman-server.svg)](https://pepy.tech/project/oldman-server) |

oldman-server is a high-performance asynchronous web framework for Python. Its HTTP server and its route lookup are written in C++, with Asio for the network. Middleware and handlers use standard Python `async`/`await`. On the same 2 CPUs it serves 7.5 times the requests of FastAPI and 2.9 times those of stock Sanic.

It is the server and the core of the [oldman](https://github.com/alexliyu7352/oldman) framework, and also works on its own.

[Source code](https://github.com/alexliyu7352/oldman-server) | [Documentation](https://oldman.go5.si/docs/oldman-server) | [Issues](https://github.com/alexliyu7352/oldman-server/issues) | [Releases](https://github.com/alexliyu7352/oldman-server/releases)

## Features

- **A million requests per second on one server**: 36 workers on 18 cores of an Intel Xeon Gold 6138 answer 1.29 million small JSON requests per second, against 0.41 million for stock Sanic. Throughput grows with the number of cores.
- **High performance**: 195,000 requests per second on 2 CPUs and 387,000 on 4, the highest of the 14 frameworks measured in both cases, ahead of Django-Bolt, wred, oxapy, Emmett (Granian) and Robyn with their Rust servers.
- **Dynamic URLs at the same speed**: when every request has a different URL (`/user/<id>`), the CPU time per request is the same as for a fixed URL, and throughput is 3.3 times that of stock Sanic.
- **Low latency**: with 4 workers returning small JSON, the p99 latency is 1.0 ms, against 5.1 ms for stock Sanic.
- **C++ core**: network I/O, HTTP parsing, route lookup, multipart form parsing and file reads are done in C++.
- **io_uring support**: `NATIVE_REACTOR_BACKEND` selects epoll (the default) or io_uring. Where the system does not support io_uring, epoll is used.
- **Smooth migration from Sanic**: routes, blueprints, middleware, signals, listeners, WebSocket and streaming responses work the same way as in Sanic.
- **Standard CPython**: runs on the official Python 3.12, 3.13 and 3.14, without the free-threaded build or PyPy.
- **Answers from the C++ layer**: fixed responses registered with `add_fixed_response()` and responses cached by `@native_cache()` are served without running Python code.
- **Full asynchronous semantics**: every request runs in its own asyncio Task, with contextvars, cancellation, timeouts and backpressure.
- **Process management**: a built-in worker manager with zero-downtime restarts, scaling at run time, replacement of workers that crash, detection of stuck workers, CPU pinning and connection balancing between workers.
- **Background tasks**: `app.tasks` runs coroutines once or for as long as the server does, starts them again after an error, and lets one-off tasks finish when the server stops.
- **Built-in CORS, HEAD and OPTIONS**: CORS headers are added by the server itself, with policies for the application, a blueprint or a single route. Every route answers HEAD and OPTIONS.
- **Prebuilt packages**: wheels for Linux x86_64 and aarch64. macOS and Windows install a pure Python version for local development.

## Installation

```sh
pip install oldman-server
```

Python 3.12 to 3.14 are supported.

| Platform | Server | Use |
|---|---|---|
| Linux x86_64, aarch64 (glibc 2.28 or later) | C++ | production |
| macOS, Windows, other Linux (such as Alpine) | asyncio | local development, small services |

## Quick start

```python
from oldman_server import OldmanServer
from oldman_server.response import json

app = OldmanServer("hello")


@app.get("/")
async def index(request):
    return json({"hello": "world"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
```

```sh
python app.py
curl http://localhost:8000
```

To use several CPUs:

```python
app.run(host="0.0.0.0", port=8000, workers=4)    # 4 workers
app.run(host="0.0.0.0", port=8000, fast=True)    # one worker per CPU
```

How many workers to run in production is covered in [Deployment](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/deployment.md#number-of-workers).

To use io_uring:

```python
app.config.NATIVE_REACTOR_BACKEND = "io_uring"
```

## Performance

The three routes of [web-frameworks-benchmark](https://web-frameworks-benchmark.netlify.app/), 2 CPUs for each framework, wrk with 256 connections. Measured on 2026-12-24 on an AMD Ryzen 7 3800X, Linux 5.15, Python 3.14.

| Framework | Server | Requests per second | CPU time per request |
|---|---|---:|---:|
| **oldman-server 0.1.3** | **built in (C++)** | **194,942** | **10.3 µs** |
| Django-Bolt 0.14 (sync handlers) | Actix (Rust) | 157,986 | 12.6 µs |
| wred 0.15 | weft 0.3.0 (Rust) | 157,248 | 12.9 µs |
| Django-Bolt 0.14 (async handlers) | Actix (Rust) | 147,964 | 13.4 µs |
| oxapy 0.11.7 | oxapy (Rust) | 127,547 | 15.5 µs |
| veil | veil (Rust) | 80,321 | 24.8 µs |
| asgineer | uvicorn | 69,914 | 29.3 µs |
| Sanic 25.12.1 | Sanic | 67,761 | 29.4 µs |
| lihil | uvicorn | 66,226 | 31.1 µs |
| BlackSheep | uvicorn | 59,521 | 34.1 µs |
| Starlette | uvicorn | 53,768 | 37.6 µs |
| Emmett | Granian (Rust) | 44,024 | 46.3 µs |
| Robyn | Robyn (Rust) | 35,723 | 55.6 µs |
| Litestar | uvicorn | 35,011 | 57.5 µs |
| FastAPI | uvicorn | 25,885 | 78.3 µs |

Throughput relative to stock Sanic 25.12.1 on the same CPUs:

| Scenario | Single process | 4 workers |
|---|---:|---:|
| Small JSON | 2.23 | 3.17 |
| Echo a 1 KiB request body | 2.09 | 3.29 |
| Handler waits 1 ms | 1.49 | 1.97 |

Requests per second for small JSON on a server with two Xeon Gold 6138, one core per worker (with 36 workers, one hardware thread each):

| Workers | oldman-server | Sanic | Ratio |
|---:|---:|---:|---:|
| 1 | 54,023 | 13,607 | 3.97 |
| 2 | 107,512 | 27,531 | 3.91 |
| 18 | 834,561 | 245,323 | 3.40 |
| 36 | 1,287,701 | 406,630 | 3.17 |

Methods, latency, io_uring, static files and the commands to reproduce the figures are in [Benchmarks](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/benchmarks.md).

## How it works

### The path of a request

```text
client → [C++] receive, parse HTTP, find the route → [Python] middleware, handler → [C++] build the response, send → client
```

The throughput of a Python web server is decided by the CPU time each request takes. Servers such as uvicorn implement the protocol layer in Python, so one request crosses between C and Python many times: when data arrives, for the parsed URL, for every request header, and when the response's headers and body are written.

oldman-server cuts this cost in several ways:

- **Fewer calls between the languages**: C++ hands a request to Python once, fully parsed. An ordinary response goes back to C++ in one call.
- **Objects on demand**: Python objects for the headers, the query arguments and so on are created when first accessed.
- **Batches**: each time the event loop wakes up, it takes up to 64 parsed requests.
- **A shorter framework path**: middleware and signals that are not registered cause no calls. The route, its parameters and the body received so far reach the request object in one C++ call, and the encoded forms of common response headers are cached.
- **Garbage collection**: the threshold of the young generation is raised, which avoids frequent full collections under high concurrency.

### Multiple cores and the GIL

oldman-server runs in one of two ways:

| | Single process | Several processes (one worker per CPU) |
|---|---|---|
| Network I/O and HTTP parsing | separate C++ threads, without the GIL | on the same thread as Python |
| Python code | the main thread | the main thread of each process |
| Use of several cores | C++ threads run in parallel with the Python thread | each process uses one CPU |

The C++ network threads work on native data only and never touch Python objects. A worker that can get two or more physical cores uses separate network threads. Otherwise its network I/O runs on the Python thread.

### Why not free threading

Free threading lets several threads of one process run Python code at the same time. HTTP requests are independent of each other, so one worker process per CPU gives the same parallelism. Each process has its own GIL, and a request stays on one thread from arrival to response, with no hand-over between threads.

To be thread-safe, the free-threaded build runs single-threaded Python code more slowly and uses more memory. The [CPython documentation](https://docs.python.org/3/howto/free-threading-python.html) gives an average slowdown of about 8% on x86-64 Linux. Some third-party C extensions do not support it yet.

## Migrating from Sanic

The framework layer comes from Sanic 25.12.1, and its more than 1,900 tests are adapted from Sanic's own. Replace these names:

| Sanic | oldman-server |
|---|---|
| `from sanic import Sanic` | `from oldman_server import OldmanServer` |
| `from sanic.response import json` | `from oldman_server.response import json` |
| `SanicException` | `OldmanServerException` |
| environment variables `SANIC_*` | `OLDMAN_SERVER_*` |

sanic-ext, TLS, ASGI and the `sanic` command have been removed, and JSON uses orjson by default. The full list is in [Differences from Sanic](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/differences.md).

## What is not included

| Feature | Alternative |
|---|---|
| HTTPS, HTTP/2, HTTP/3 | a reverse proxy such as nginx |
| Daemon management | systemd |
| Templates, OpenAPI, dependency injection | third-party libraries in the application |
| ASGI | none |

Example configurations for systemd and nginx are in [Deployment](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/deployment.md).

## Documentation

The [user guide](https://oldman.go5.si/docs/oldman-server) is part of the oldman documentation site, in English, Simplified Chinese and Traditional Chinese:

| Page | Contents |
|---|---|
| [Getting started](https://oldman.go5.si/docs/oldman-server/getting-started) | Installation, a first application, several workers, loading an application by name |
| [Application and settings](https://oldman.go5.si/docs/oldman-server/application) | The application object, `app.ctx`, where settings come from |
| [Routing](https://oldman.go5.si/docs/oldman-server/routing) | Routes, path parameters, static files, `url_for`, versions and hosts |
| [Requests](https://oldman.go5.si/docs/oldman-server/request) | Query arguments, bodies, forms and files, JSON, headers, cookies, client addresses |
| [Responses](https://oldman.go5.si/docs/oldman-server/response) | JSON, files, streaming responses, `abort()`, cookies |
| [Middleware and listeners](https://oldman.go5.si/docs/oldman-server/middleware-and-listeners) | Middleware, listeners, signals |
| [Blueprints and views](https://oldman.go5.si/docs/oldman-server/blueprints-and-views) | Blueprints, groups of blueprints, class-based views, decorators |
| [Exceptions and logging](https://oldman.go5.si/docs/oldman-server/errors-and-logging) | Exceptions, error handlers, the format of error pages, logging |
| [WebSocket](https://oldman.go5.si/docs/oldman-server/websockets) | WebSocket routes and the connection object |
| [CORS](https://oldman.go5.si/docs/oldman-server/cors) | The policy of the application, of a blueprint and of a route |
| [Native host](https://oldman.go5.si/docs/oldman-server/native-host) | The C++ server: its threads, several workers, fixed responses, the cache, io_uring |
| [Deployment](https://oldman.go5.si/docs/oldman-server/deployment) | nginx, trusted proxies, unix sockets, systemd |
| [Testing](https://oldman.go5.si/docs/oldman-server/testing) | The test client |

This repository has the reference that belongs to each version:

- [Installation](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/installation.md)
- [Configuration](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/configuration.md)
- [Background tasks](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/background-tasks.md)
- [Deployment](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/deployment.md)
- [The C++ server](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/native-host.md)
- [Differences from Sanic](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/differences.md)
- [Benchmarks](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/benchmarks.md)
- [Development](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/development.md)

## Questions and contribution

Questions, problem reports and pull requests are welcome in the [issues](https://github.com/alexliyu7352/oldman-server/issues). For a problem, a short program that shows it helps most, with the version of oldman-server, of Python and of the system. How to build the project and run its tests is described in [Development](https://github.com/alexliyu7352/oldman-server/blob/main/docs/en/development.md).

## License

MIT. The framework layer, the router and the test client come from Sanic 25.12.1, sanic-routing 23.12.0 and sanic-testing 24.6.0, all under the MIT license.

The wheels contain Asio, pybind11 and liburing, whose licenses are in `LICENSES/`. The package's license expression is `MIT AND BSD-3-Clause AND BSL-1.0`.
