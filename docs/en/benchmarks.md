English | [简体中文](../zh/benchmarks.md)

# Benchmarks

A full comparison of oldman-server with stock Sanic 25.12.1 on the same machine and the same CPUs, plus how oldman-server changed from stage to stage. The README numbers come from here. Higher throughput (RPS) is better; lower CPU per request and latency are better. Cells worse than stock Sanic are marked **↓**.

## At a glance

All of it was measured on 2026-12-24 with oldman-server 0.1.3, its native extension built like the released wheels: the epoll rows with one process and with 4 workers and the static files at `630c89c`, everything else at `b84cd34`, which differs only in how files are served. The load client has every core that the server leaves free; up to 0.1.1 it had 3, which limited the fastest services, so absolute RPS cannot be compared with earlier versions of this page.

| Scenario | oldman-server RPS | Stock Sanic RPS | Ratio |
|---|---:|---:|---:|
| Single process (3 cores), small JSON | 167,556 | 74,685 | 2.25 |
| Single process (3 cores), echo a 1 KiB request body | 134,048 | 63,738 | 2.10 |
| Single process (3 cores), handler waits a 1 ms timer | 120,801 | 78,925 | 1.53 |
| 4 workers (4 cores), small JSON | 310,738 | 96,651 | 3.20 |
| 4 workers (4 cores), echo a 1 KiB request body | 271,277 | 83,002 | 3.27 |
| 4 workers (4 cores), handler waits a 1 ms timer | 197,798 | 98,590 | 2.00 |
| wrk, empty text route, 256 connections | 391,857 | 130,777 | 3.00 |
| wrk, a different URL in every request (`/user/<id>`), server on 2 CPUs | 186,838 | 56,352 | 3.32 |
| wrk, handler spends 25 µs of CPU | 111,509 | 71,182 | 1.57 |
| wrk, a new connection per request, 256 concurrent | 56,871 | 19,686 | 2.89 |
| wrk, static file 4 KiB | 32,415 | 11,766 | 2.75 |
| wrk, static file 256 KiB | 10,787 | 6,819 | 1.58 |

Server CPU per request is lower than stock Sanic's everywhere (0.31–0.64 times stock Sanic's). With a new connection per request neither side fills its cores, so that ratio also depends on the client; by CPU per request oldman-server needs half as much.

`9b600a7`–`6fcf554` on 2026-10-26: fewer memory allocations per request on the shards, a few trims of the fast path, and the request object the native host hands to Python changed from a pybind11 class to a plain C extension type. A plain function attached directly to the native host no longer goes through a Task; in same-thread mode the shard calls it and writes the answer back from within the connection loop (framework handlers still each run in a Task). Compared with 2026-10-25, echo improved the most (1.42 → 1.57).

Then `726ee60`–`2eb41f2`: less bookkeeping by the engine for each framework request (a complete request gets its Task directly, answers are queued as they are); the parse of a request target (path and query) is shared between requests, while requests whose path is rewritten still each have their own; finishing common responses is inlined; the status and headers of a framework answer are checked only once. The three single-process ratios are 1.84 / 1.69 / 1.21 (`6fcf554`: 1.60 / 1.57 / 1.14), and 2.28 / 2.33 / 1.66 with 4 workers.

After that, `52d7090`–`16fd826`: the framework coroutine ends the request itself instead of going through an engine callback; in same-thread mode the loop that takes requests creates the Task for framework handlers directly; for applications with no response middleware and no `http.lifecycle.response` signal, building the Request (together with setting `Request._current`) and writing back a plain response and ending the request (together with restoring `Request._current`) each happen in one native host call; the fast path's route lookup results are now kept by the router itself and dropped together when the route table is rebuilt. The three single-process ratios are 2.05 / 2.00 / 1.25, and 2.51 / 2.59 / 1.73 with 4 workers.

`b91b272`–`956ef97` on 2026-10-27: in same-thread mode, when the shard calls a bare function it no longer goes through two layers of Python methods; the checks, running in a copy of the context, the bookkeeping and unpacking the answer all happen in that one native call. The connection loop first writes the buffered response with one non-blocking send and hands only what is left to Asio (epoll only: an io_uring write is already submitted in the same system call as the ring's other operations, so a separate send costs more). When it starts serving, the native host raises Python's garbage-collection first-generation threshold to 10000 (`NATIVE_GC_THRESHOLD`, see [Single process](#single-process-3-cores) below). The three single-process ratios are 2.07 / 2.01 / 1.39, and the 1 ms timer p99 dropped from 8.97 to 5.31 ms; with the server on 2 fully loaded CPUs, the bare function went from 10.06 to 9.05 µs per request.

`956ef97`–`f8a9c38`, up to the 0.1.0 release: CORS applied by the server, HEAD and OPTIONS answered by the router for every route, the worker manager restarting a worker whose event loop stops answering, the router included in this package, and fixes. None of it made requests measurably slower: the three single-process ratios are 2.05 / 1.99 / 1.39 and 2.49 / 2.59 / 1.78 with 4 workers, within the variation between two runs of the same code.

`f8a9c38`–`0fffb4e`, up to the 0.1.1 release: in same-thread mode, the requests that arrive together are parsed together, their handlers run one after the other, and the answers are written together; a request's header fields are kept in one block of memory; CPUs are allocated by physical core (see [CPU allocation](native-host.md#cpu-allocation)); the released wheels are compiled with the profile of a training run. The three ratios with 4 workers went from 2.49 / 2.59 / 1.78 to 3.13 / 3.21 / 1.86; the single process, which hands requests between threads, gained little (2.12 / 2.04 / 1.42). With the server on 2 fully loaded CPUs, a request through the framework went from 13.6 to 10.4 µs and the bare function from 9.1 to 8.5 µs.

`0fffb4e`–`630c89c`, the 0.1.2 and 0.1.3 releases: the route of every ordinary request is found in C++, whatever the types of its parameters (regular expressions included), and so is the absence of a route. A request gets its route, its parameters and its body, if that has arrived, in one native call; plain responses are made natively; a request body is copied once instead of twice, into memory that is used again. The path of a static file is resolved once instead of twice, and its size and time are read on the way instead of by a file thread. Compared side by side with 0.1.1 (both builds taking turns every 0.2 seconds on the same CPUs), a same-thread worker uses 31% less CPU per request when every request asks for a different URL, 8% less for small JSON, 5% less for the echo and 8% less for the 1 ms timer. With a shard thread, the Python thread uses 24%, 8% and 5% less for the first three. A 4 KiB static file takes 21% less CPU per request, a 256 KiB one 15% less.

## Environment

- Machine: AMD Ryzen 7 3800X (8 cores, 16 threads), 32 GB of memory, Ubuntu 20.04.6, Linux 5.15.
- CPython 3.14.7 (regular GIL build); both sides run on uvloop 0.22.1 (the comparison driver checks every window). oldman-server is as fast with uvloop 0.24.0, the current version: within 2% in same-thread mode and with shard threads, for handlers that answer directly, suspend once or wait a 1 ms timer.
- oldman-server 0.1.3, the native host on the default epoll, with io_uring measured as well. Stock Sanic 25.12.1 (the archive in `upstream/sanic.json`, checked file by file before comparing).
- `json()` uses each side's default: orjson 3.13.0 for oldman-server, ujson 6.0.0 for stock Sanic.
- Server and client are each pinned to different physical cores; the driver, idle while the client runs, shares one of the client's. The machine was idle while measuring: in the paired comparison other processes used none of the server cores with a single process and at most 0.21 cores with 4 workers, and at most 0.16 cores in the wrk runs.

## Method

**Paired comparison** (`probes/sanic_comparison/run.py --python-only --wide-client`):

- The client is this repository's `build/http_load` (based on Asio): persistent connections, closed loop, every response checked (status, body, process id).
- Each workload first runs 2 A/A windows, then oldman-server and stock Sanic alternate for 4 pairs; each window has 2 seconds of warm-up and 5 seconds of measurement. The ratio is the geometric mean of the 4 pairs' throughput ratios.
- Workloads:
  - Small JSON: returns `{"message":"Hello, World!"}`.
  - Echo: POST a 1 KiB request body; the response carries it back.
  - 1 ms timer: the handler returns small JSON after `await asyncio.sleep(0.001)`, standing for I/O-bound work that waits on a database or another service, without the client library's own cost (that part is the same for any framework).
- Single process: the server has 3 cores. oldman-server runs 1 process (1 Python thread + 2 shard threads), stock Sanic 3 workers. The client has the other 5 cores and 128 connections (512 for the 1 ms timer).
- Multiple workers: the server has 4 cores. oldman-server runs 4 workers (as many as cores, so each runs in same-thread mode), stock Sanic 4 workers. The client has the other 4 cores and 256 connections (1024 for the 1 ms timer).
- CPU per request: the CPU time used by the server's process tree divided by the number of requests. Latency: the p50 / p99 of every request as recorded by the client; in a closed-loop measurement it is mostly queueing (connections ÷ throughput).

**wrk reference** (`probes/wrk_comparison/run.py`):

- The route is the same as [web-frameworks-benchmark](https://web-frameworks-benchmark.netlify.app/) (`/`, empty text), plus `/work`, where the handler spends 25 µs of CPU itself, and two files served by `app.static`.
- The server has 4 cores, wrk the other 4. wrk does not check content; it only counts non-2xx responses (all 0).
- Each cell has 2 rounds in alternating order, each round 3 seconds of warm-up and 10 seconds of measurement, averaged.
- Services:
  - oldman-server, 4 workers (as many as cores, so each runs in same-thread mode);
  - oldman-server, 2 workers × (1 Python thread + 1 shard), the default for 2 workers on 4 cores;
  - bare function: one Python function attached directly to the native host without the framework, i.e. the native host's own ceiling, measured in both layouts;
  - stock Sanic, 4 workers.

## Paired comparison

2026-12-24, oldman-server 0.1.3.

### Single process (3 cores)

| Workload | Backend | oldman-server RPS | Stock RPS | Ratio (lowest–highest of 4 pairs) | CPU per request µs (oldman-server / stock) | p50 ms (oldman-server / stock) | p99 ms (oldman-server / stock) |
|---|---|---:|---:|---:|---:|---:|---:|
| Small JSON | epoll | 167,556 | 74,685 | 2.25 (2.23–2.28) | 15.9 / 40.2 | 0.76 / 1.66 | 0.92 / 3.58 |
| Echo | epoll | 134,048 | 63,738 | 2.10 (2.09–2.12) | 18.6 / 47.0 | 0.94 / 1.84 | 1.35 / 4.21 |
| 1 ms timer | epoll | 120,801 | 78,925 | 1.53 (1.51–1.56) | 20.8 / 38.0 | 4.21 / 6.33 | 5.43 / 9.98 |
| Small JSON | io_uring | 156,547 | 75,806 | 2.06 (2.04–2.08) | 15.7 / 39.5 | 0.78 / 1.61 | 1.12 / 3.45 |
| Echo | io_uring | 134,018 | 65,008 | 2.06 (2.04–2.09) | 18.5 / 46.1 | 0.94 / 1.81 | 1.33 / 4.16 |
| 1 ms timer | io_uring | 123,912 | 83,046 | 1.49 (1.48–1.51) | 20.2 / 36.1 | 4.07 / 5.99 | 5.39 / 9.66 |

Throughput leads stock Sanic in every pair. The 1 ms timer p99 is lower than stock Sanic's in every pair (5.1–5.9 ms across oldman-server's runs on both backends, 9.4–10.4 ms for stock Sanic). At `16fd826` this cell swung widely between pairs and on epoll was even higher than stock Sanic's (8.97 vs 8.32 ms, 7.9–11.0 ms across oldman-server's four runs). The cause was Python's garbage collection: the objects of 512 in-flight requests are still alive at every young-generation collection; with the default threshold (2000) a collection ran about every 7 ms and promoted them, so a full collection was triggered about every 0.75 seconds, each taking 7–8 ms and reclaiming nothing, while all in-flight requests waited. Now the native host raises the first-generation threshold to 10000 when it starts serving (`NATIVE_GC_THRESHOLD`, see [Configuration](configuration.md#native-host-settings)); full collections no longer occur, and the main thread's time per request also dropped by about 8%. Single-process throughput is set by the Python main thread (it is always close to one full core), roughly 1e6 ÷ the main thread's µs per request.

### Multiple workers (4 cores)

| Workload | Backend | oldman-server RPS | Stock RPS | Ratio (lowest–highest of 4 pairs) | CPU per request µs (oldman-server / stock) | p50 ms (oldman-server / stock) | p99 ms (oldman-server / stock) |
|---|---|---:|---:|---:|---:|---:|---:|
| Small JSON | epoll | 310,738 | 96,651 | 3.20 (3.13–3.32) | 12.9 / 41.4 | 0.81 / 2.55 | 1.12 / 5.22 |
| Echo | epoll | 271,277 | 83,002 | 3.27 (3.22–3.35) | 14.7 / 48.1 | 0.93 / 2.96 | 1.26 / 6.02 |
| 1 ms timer | epoll | 197,798 | 98,590 | 2.00 (1.97–2.03) | 20.2 / 40.5 | 5.10 / 10.21 | 6.83 / 15.70 |
| Small JSON | io_uring | 304,874 | 99,607 | 3.06 (3.04–3.07) | 13.1 / 40.1 | 0.83 / 2.49 | 1.00 / 5.03 |
| Echo | io_uring | 268,096 | 84,886 | 3.16 (3.13–3.19) | 14.9 / 47.1 | 0.95 / 2.94 | 1.20 / 5.96 |
| 1 ms timer | io_uring | 199,237 | 104,842 | 1.90 (1.88–1.91) | 20.0 / 38.1 | 5.11 / 9.63 | 5.74 / 14.90 |

Every pair leads stock Sanic. Both sides use all 4 server cores. The client uses 3.5–5.1 of its 8 CPUs for oldman-server. Measured one right after the other (at `b84cd34`, on Linux 5.15), epoll is ahead with 4 workers (about 4% for small JSON, 5% for the echo, 2% for the timer) and for single-process small JSON (8%); the other two are within 1%. epoll remains the default.

## wrk reference

2026-12-24, oldman-server 0.1.3. With keep-alive connections wrk uses at most 6.8 of its 8 CPUs, so it does not limit the results.

### Empty text route (keep-alive)

| Service | 64 connections | 256 connections | 512 connections | CPU per request µs (256) | p99 ms (256) |
|---|---:|---:|---:|---:|---:|
| oldman-server, 4 workers | 381,940 | 391,857 | 391,041 | 10.1 | 0.81 |
| oldman-server, 4 workers, io_uring | 361,170 | 372,855 | 362,203 | 10.6 | 0.85 |
| oldman-server, 2 × (1 + 1) | 197,327 | 195,891 | 179,828 | 16.1 | 1.42 |
| Bare function, 4 processes | 468,846 | 459,956 | 446,461 | 8.6 | 0.66 |
| Bare function, 2 × (1 + 1) | 196,299 | 197,727 | 188,672 | 13.2 | 1.42 |
| Stock Sanic, 4 workers | 128,223 | 130,777 | 127,372 | 30.4 | 3.78 |

The framework layer (routing, Request, Response, a Task per request) costs about 1.5 µs of CPU per request: 10.3 against 8.7 µs for the bare function with the server fully loaded on 2 CPUs (see [below](#server-on-2-cpus)).

### Handler spends 25 µs of CPU (`/work`, 256 connections)

| Service | RPS | CPU per request µs | p99 ms |
|---|---:|---:|---:|
| oldman-server, 4 workers | 111,509 | 35.7 | 2.54 |
| oldman-server, 2 × (1 + 1) | **69,754 ↓** | 43.5 | 3.75 |
| Stock Sanic, 4 workers | 71,182 | 55.8 | 6.98 |

The heavier the work itself, the smaller the share the framework saves. 2 × (1 + 1) has only two cores running Python and falls below stock Sanic's 4 workers here: to fill a machine with handlers that compute, start more workers (`fast=True` starts one per CPU).

### A new connection per request (`Connection: close`)

| Service | 32 concurrent | 256 concurrent | CPU per request µs (256) | p99 ms (256) |
|---|---:|---:|---:|---:|
| oldman-server, 4 workers | 34,729 | 56,871 | 59.2 | 6.37 |
| oldman-server, 4 workers, io_uring | 24,244 | 61,973 | 52.1 | 6.46 |
| oldman-server, 2 × (1 + 1) | 17,085 | 26,874 | 71.6 | 20.04 |
| Bare function, 4 processes | 40,773 | 61,910 | 53.8 | 5.31 |
| Stock Sanic, 4 workers | 19,789 | 19,686 | 118.6 | 286.75 |

Setting up and closing a connection (mostly the kernel's TCP cost) is far more expensive than a request, so throughput is only about one seventh of keep-alive. No service fills the server's 4 cores here (oldman-server's 4 workers use 2.2–3.4 of them, stock Sanic 2.1–2.6) while wrk is busy on 5–7 of its 8 CPUs, so the RPS also depends on the client: compare the CPU per request. Behind nginx with upstream keepalive, new connections rarely reach the application (see [Deployment](deployment.md#behind-nginx)).

### Static files (`app.static`)

| Service | 4 KiB, 256 connections | CPU per request µs | 256 KiB, 64 connections | CPU per request µs |
|---|---:|---:|---:|---:|
| oldman-server, 4 workers | 32,415 | 122.3 | 10,787 | 361.8 |
| oldman-server, 4 workers, io_uring | 32,096 | 123.4 | 10,680 | 363.3 |
| oldman-server, 2 × (1 + 1) | 23,675 | 115.4 | 9,197 | 359.6 |
| Stock Sanic, 4 workers | 11,766 | 334.2 | 6,819 | 572.5 |

Before `378f09e`, `file()` (which `app.static` also uses) read the whole file into Python bytes and the native host copied it again to write it out: the file contents were copied in memory several times, and large blocks of memory were allocated anew for every response (page faults and allocation took about 30% of the CPU in the profile). The 256 KiB file was therefore 14% slower than stock Sanic with 4 workers (6,092 vs 7,057, CPU per request 655.5 vs 555.9 µs). Now files of 128 KiB and more bypass Python: the native host's file thread reads them and the shard writes them directly to the connection (the same as `file_stream()`), which made it 1.42 times stock Sanic right after that change. Reading smaller files into the response is actually cheaper (compared size by size, the two approaches break even at about 100 KiB), so that stays.

## Other Python frameworks (wrk)

2026-12-24, oldman-server 0.1.3. The Python applications of [web-frameworks-benchmark](https://web-frameworks-benchmark.netlify.app/) (commit `26106b6` of the-benchmarker/web-frameworks, weft's from `eb2f909`; the site also uses CPython 3.14) run as written and configured there, on the same machine and the same server CPUs as oldman-server:

- The three routes are the same as on the site: `GET /` empty response, `GET /user/0` answering `0`, `POST /user` empty response. After each service starts, the responses of the three routes are checked first; for oldman-server, that it runs on uvloop is checked as well.
- Django-Bolt has no entry on the site. Its application is this repository's (`probes/framework_comparison/django-bolt`), with the same three routes, measured with synchronous and with `async` handlers.
- One set with the server on 2 CPUs and one with 4 CPUs. Each service's number of workers or processes equals the number of server CPUs (`PYTHON_CPU_COUNT` is set for those that go by the CPU count); oldman-server runs same-thread workers, one per CPU.
- wrk runs 8 threads on the 8 CPUs of the other 4 cores; 64 and 256 connections, 2 rounds per cell in alternating order, each round 2 seconds of warm-up and 6 seconds of measurement. All responses 2xx, no socket errors; other programs used no more than 0.07 cores of the server CPUs.
- Versions: fastpysgi 0.6, weft-server 0.3.0, wred 0.15, oxapy 0.11.7, Django-Bolt 0.14.0 (Django 6.1.4), veil 0.11.0, Robyn 0.88.0, Emmett 2.8.3 (Granian 2.8.10), Sanic 25.12.1, BlackSheep 2.7.0, Starlette 1.11.2, Litestar 2.25.0, FastAPI 0.168.4, lihil 0.2.41, asgineer 0.9.5; ASGI applications are served by uvicorn 0.58.0.
- uvloop: 0.24.0 for uvicorn, Emmett and Django-Bolt; 0.22.1 for oldman-server, stock Sanic and Robyn (which requires a version below 0.23). uvicorn is slower on the newer one: with 0.22.1, asgineer and Starlette take 16–18% less CPU per request than in these tables. oldman-server and Django-Bolt differ by less than 2% between the two.
- peregrine (only manylinux_2_35 wheels) and socketify (no CPython 3.14 wheels) from the site do not install on Ubuntu 20.04 and were not measured.

Sorted by CPU per request (the CPU time of the server's process tree divided by the number of requests, averaged over the three routes and both connection counts).

### Server on 2 CPUs

Every service fully uses the server's 2 CPUs (wrk uses at most 4.7 of its 8 CPUs), so CPU per request is the cost at full load, which best compares the servers and frameworks themselves.

**Without a framework** (a hand-written function that checks the path, attached directly to the server)

| Service | Server | CPU per request µs | RPS, 64 connections | RPS, 256 connections |
|---|---|---:|---:|---:|
| oldman-server bare function | native host, same-thread process | 8.7 | 229,856 | 224,648 |
| weft-wsgi | weft (Rust) | 9.0 | 220,712 | 218,993 |
| fastpysgi-wsgi | fastpysgi (C) | 10.5 | 189,513 | 190,005 |
| weft-asgi | weft (Rust) | 11.4 | 171,641 | 175,523 |

**Frameworks**

| Service | Server | CPU per request µs | RPS, 64 connections | RPS, 256 connections |
|---|---|---:|---:|---:|
| oldman-server | native host, same-thread workers | 10.3 | 192,499 | 194,942 |
| Django-Bolt, synchronous handlers | Actix (Rust) | 12.6 | 159,175 | 157,986 |
| wred | weft (Rust) | 12.9 | 152,188 | 157,248 |
| Django-Bolt, `async` handlers | Actix (Rust) | 13.4 | 149,677 | 147,964 |
| oxapy | oxapy (Rust), synchronous handlers | 15.5 | 129,040 | 127,547 |
| veil | veil (Rust), synchronous handlers | 24.8 | 78,671 | 80,321 |
| asgineer | uvicorn | 29.3 | 67,611 | 69,914 |
| Stock Sanic | Sanic | 29.4 | 67,760 | 67,761 |
| lihil | uvicorn | 31.1 | 64,990 | 66,226 |
| BlackSheep | uvicorn | 34.1 | 58,686 | 59,521 |
| Starlette | uvicorn | 37.6 | 52,870 | 53,768 |
| Emmett | Granian (Rust) | 46.3 | 44,096 | 44,024 |
| Robyn | Robyn (Rust) | 55.6 | 35,713 | 35,723 |
| Litestar | uvicorn | 57.5 | 34,783 | 35,011 |
| FastAPI | uvicorn | 78.3 | 25,506 | 25,885 |

**A different URL in every request**

The route `/user/<id>` with 64 connections: always the same id, and a random one out of a million every time, for the five frameworks that take the least CPU above and stock Sanic. A server that remembers the routes of recent URLs gains from it only in the first case; oldman-server finds the route anew each time.

| Service | Same URL: CPU per request µs | Different URLs: CPU per request µs | Same URL: RPS | Different URLs: RPS |
|---|---:|---:|---:|---:|
| oldman-server | 10.7 | 10.7 | 186,907 | 186,838 |
| Django-Bolt, synchronous handlers | 13.4 | 13.6 | 149,349 | 146,550 |
| wred | 14.0 | 13.9 | 142,129 | 143,654 |
| Django-Bolt, `async` handlers | 14.4 | 14.4 | 138,822 | 138,759 |
| oxapy | 14.8 | 15.9 | 134,711 | 124,757 |
| Stock Sanic | 30.0 | 35.5 | 66,492 | 56,352 |

### Server on 4 CPUs

Every service except veil keeps the server's 4 CPUs busy (3.8 or more); wrk uses at most 6.8 of its 8 CPUs.

**Without a framework**

| Service | Server | CPU per request µs | RPS, 64 connections | RPS, 256 connections |
|---|---|---:|---:|---:|
| oldman-server bare function | native host, same-thread process | 8.7 | 460,880 | 454,438 |
| weft-wsgi | weft (Rust) | 9.1 | 433,093 | 438,888 |
| fastpysgi-wsgi | fastpysgi (C) | 10.5 | 374,103 | 379,167 |
| weft-asgi | weft (Rust) | 12.0 | 319,365 | 342,670 |

**Frameworks**

| Service | Server | CPU per request µs | RPS, 64 connections | RPS, 256 connections |
|---|---|---:|---:|---:|
| oldman-server | native host, same-thread workers | 10.4 | 375,425 | 386,668 |
| Django-Bolt, synchronous handlers | Actix (Rust) | 12.8 | 309,015 | 310,111 |
| wred | weft (Rust) | 13.6 | 279,994 | 305,680 |
| Django-Bolt, `async` handlers | Actix (Rust) | 13.7 | 291,430 | 288,897 |
| oxapy | oxapy (Rust), synchronous handlers | 15.7 | 248,293 | 255,195 |
| Emmett | Granian (Rust) | 29.8 | 118,140 | 146,034 |
| Stock Sanic | Sanic | 30.8 | 127,212 | 130,874 |
| asgineer | uvicorn | 30.9 | 126,676 | 133,816 |
| lihil | uvicorn | 32.8 | 121,124 | 127,535 |
| BlackSheep | uvicorn | 35.8 | 109,928 | 114,642 |
| Starlette | uvicorn | 39.5 | 100,004 | 102,892 |
| veil | veil (Rust), synchronous handlers | 46.2 | 48,797 | 52,812 |
| Robyn | Robyn (Rust) | 48.5 | 75,300 | 89,040 |
| Litestar | uvicorn | 60.1 | 66,270 | 67,179 |
| FastAPI | uvicorn | 81.4 | 49,327 | 49,348 |

veil runs one process with as many threads as CPUs, and its Python handlers share one GIL: with 4 threads it serves fewer requests than with 2, on 2.3–2.4 of the 4 CPUs.

### Ranking

- Without a framework: with the server fully loaded (2 CPUs) oldman-server is narrowly first at 8.74 µs, against 9.03 for weft-wsgi, about 3% less; fastpysgi takes 10.48. On 4 CPUs it is 8.67 against 9.08 µs, about 5% less. Both hold on every route and at both connection counts.
- Frameworks: with the server fully loaded (2 CPUs) oldman-server is first at 10.26 µs, against Django-Bolt 12.56 with synchronous and 13.39 with `async` handlers, wred 12.87 and oxapy 15.50: 18% less than the next one. On 4 CPUs it is first as well, at 10.41 µs against 12.84 for Django-Bolt with synchronous handlers, with 23% more requests per second. Both hold on every route and at both connection counts. Django-Bolt and oxapy do HTTP and routing in Rust. wred is an ASGI micro-framework of about 120 lines (running on weft) that finds the handler by looking up the path in a dict, and the handler returns (body, headers, status) directly, with no middleware, signals, exception handling or request lifecycle; weft drives the ASGI coroutines itself and creates no asyncio Task per request. oldman-server keeps these framework features and one Task per request (contextvars, cancellation and timeouts all rely on it); at full load its CPU per request is 0.35 times stock Sanic's (29.4 µs).
- perf on oldman-server's framework route at `6fcf554` (2 CPUs fully loaded): the kernel's network send and receive take about 39%, Python about 35% (spread over the framework's fast path, creating and scheduling the per-request Task, and the request and response objects, with no single hot spot), the native host about 14%, libc about 6%. The kernel part is about 6 µs per request, roughly the same for everyone.

## With oldman's five extensions

This package used to ship a fork of sanic-ext 25.12.0 (`oldman_server.ext`), and this section compared the cost of both sides with oldman's five extensions attached (last at `956ef97`, 4 CPUs: oldman-server 21.2 µs, stock Sanic + sanic-ext 45.6 µs). The extensions have since been removed from this package and oldman provides companions such as templates and CORS itself, so this comparison is no longer maintained; the earlier tables are in `BENCHMARKS.md` of this repository at `8018234`.

## Memory allocator

With the single-process paired comparison's setup (server on 3 cores: 1 Python thread + 2 shards), oldman-server `793c489` used different allocators through `LD_PRELOAD`, 3 rounds in rotating order, taking the median. `LD_PRELOAD` also applies to the load client, so compare the server's CPU per request, not the RPS.

| Allocator | Small JSON: server µs | Main thread µs | Echo request body: server µs | Main thread µs |
|---|---:|---:|---:|---:|
| glibc 2.31 (default) | 23.1 | 9.49 | 27.3 | 11.01 |
| tcmalloc (gperftools 2.7, `libtcmalloc_minimal.so.4`) | 20.6 | 8.28 | 24.8 | 10.34 |
| jemalloc 5.2.1 | 21.6 | 8.67 | 26.0 | 10.78 |
| mimalloc 2.1.7 | 21.9 | 8.88 | 25.9 | 10.90 |

tcmalloc was the fastest in every round, with about 9–11% less server CPU per request; another set of 3 rounds the day before gave the same result (small JSON 23.0 → 21.4 µs, echo 27.8 → 25.2 µs). For how to use it see [Configuration](configuration.md#memory-allocator).

## Changes by stage

### Ratio to stock Sanic

Absolute RPS on different dates is affected by desktop load (the same code can differ by about 10%), so only ratios are compared; the ratios of two runs on the same day can also differ by about 0.05. Before 2026-10-25 the client in each row was the Seastar version of the same load tool.

| Date | State | Single process, 3 cores: small JSON / echo / 1 ms timer | 4 cores: small JSON / echo / 1 ms timer |
|---|---|---|---|
| 2026-09-30 | Starting point: stock Sanic's code attached directly to the native host (Seastar) | 0.46 / — / — | — |
| 2026-10-20 | Stage one: fast path in the Python layer | 1.19 / 1.19 / — | — |
| 2026-10-21 | Stage two: native HTTP/1.1 layer, response construction | 1.51 / 1.46 / — | — |
| 2026-10-21 | Multiple workers: 2 workers × (1 + 1) | — | 1.75 / 1.79 / 1.35 |
| 2026-10-22 | After the fixes from the pre-release review | 1.50 / 1.40 / 1.13 | 1.77 / 1.81 / 1.40 |
| 2026-10-24 | Base changed from Seastar to Asio | 1.58 / 1.38 / 1.14 | 1.80 / 1.87 / 1.47 |
| 2026-10-24 | Multiple workers default to the same-thread layout (4 workers) | 1.57 / 1.45 / 1.16 | 1.90 / 1.91 / 1.52 |
| 2026-10-25 | Full re-measurement | 1.55 / 1.42 / 1.15 | 2.10 / 2.03 / 1.59 |
| 2026-10-26 | Signals on the fast path, native host by default on Linux, fixed responses and the native cache | 1.48 / 1.39 / 1.12 | 2.00 / 2.03 / 1.57 |
| 2026-10-26 | Fewer memory allocations, bare functions called directly, a C extension type for the request object | 1.60 / 1.57 / 1.14 | 2.11 / 2.17 / 1.60 |
| 2026-10-26 | Less engine bookkeeping, shared parsing of request targets, inlined response finishing | 1.84 / 1.69 / 1.21 | 2.28 / 2.33 / 1.66 |
| 2026-10-26 | The framework coroutine ends the request itself; building and finishing a request each take one native host call | 2.05 / 2.00 / 1.25 | 2.51 / 2.59 / 1.73 |
| 2026-10-27 | Bare function calls completed natively, the response written with one send first (epoll), a higher garbage-collection first-generation threshold while serving | 2.07 / 2.01 / 1.39 | 2.50 / 2.59 / 1.76 |
| 2026-12-21 | The 0.1.0 release: CORS in the server, automatic HEAD and OPTIONS, worker health checks, the router included in the package, fixes | 2.05 / 1.99 / 1.39 | 2.49 / 2.59 / 1.78 |
| 2026-12-22 | The 0.1.1 release: requests that arrive together handled together in same-thread mode, a request's header fields in one block, CPUs by physical core, wheels compiled with a training profile | 2.12 / 2.04 / 1.42 | 3.13 / 3.21 / 1.86 |
| 2026-12-24 | The 0.1.3 release: the route of every ordinary request found in C++, a request's route, parameters and body handed over in one call, plain responses made natively, a request body copied once (this page) | 2.25 / 2.10 / 1.53 | 3.20 / 3.27 / 2.00 |

In the last row the client has all the cores that the server leaves instead of 3. The starting-point row measured only small JSON (30.5k vs 65.7k RPS). The 1 ms timer has been part of the comparison only since 2026-10-21. Before 2026-10-24 the 4-core column is always 2 workers × (1 + 1).

### Same-period comparison when the base changed (2026-10-24)

The Seastar version (tag `seastar-base`) and the Asio version ran alternately in the same period, 3 rounds each, taking the median, with the same client and layout. Main thread µs is the CPU the Python thread used per request.

Single process (1 Python thread + 2 shards):

| Workload | Metric | Seastar | Asio epoll | Asio io_uring |
|---|---|---:|---:|---:|
| Small JSON | Throughput | 110,901 | 117,779 (+6.2%) | 113,300 (+2.2%) |
| | Total CPU per request µs | 22.83 | 20.95 (−8.2%) | 21.57 (−5.5%) |
| | Main thread µs | 9.00 | 8.44 (−6.2%) | 8.70 (−3.3%) |
| Echo | Throughput | 84,431 | 90,976 (+7.8%) | 88,658 (+5.0%) |
| | Total CPU per request µs | 28.70 | 27.08 (−5.6%) | 27.38 (−4.6%) |
| | Main thread µs | 11.79 | 10.92 (−7.4%) | 11.16 (−5.3%) |
| 1 ms timer | Throughput | 91,999 | 94,040 (+2.2%) | 93,167 (+1.3%) |
| | Total CPU per request µs | 26.65 | 25.73 (−3.5%) | 25.93 (−2.7%) |
| | Main thread µs | 10.84 | 10.61 (−2.1%) | 10.72 (−1.1%) |

2 workers × (1 + 1):

| Workload | Metric | Seastar | Asio epoll | Asio io_uring |
|---|---|---:|---:|---:|
| Small JSON | Throughput | 169,122 | 175,076 (+3.5%) | 184,598 (+9.2%) |
| | Total CPU per request µs | 21.57 | **22.59 (+4.7%) ↓** | 20.10 (−6.8%) |
| | Main thread µs | 9.85 | **11.23 (+14.0%) ↓** | 9.55 (−3.0%) |
| Echo | Throughput | 148,140 | 156,192 (+5.4%) | 158,540 (+7.0%) |
| | Total CPU per request µs | 25.62 | 25.37 (−1.0%) | 23.96 (−6.5%) |
| | Main thread µs | 12.41 | **12.67 (+2.1%) ↓** | 11.73 (−5.5%) |
| 1 ms timer | Throughput | 141,664 | 153,203 (+8.1%) | 158,867 (+12.1%) |
| | Total CPU per request µs | 25.53 | 23.93 (−6.3%) | 23.46 (−8.1%) |
| | Main thread µs | 11.67 | 11.19 (−4.1%) | 11.17 (−4.3%) |

Throughput went up in every cell. The marked rises in main thread µs are not slowdowns: the main thread's µs per request varies with its load, and the more requests it handles each time it wakes up, the less it costs per request. With Asio epoll and 2 workers the shards fill up first, so the Python thread handles fewer requests per wake-up (about 6–7 vs 17–19 for io_uring), which is more per request. At the same fixed 120k requests per second, the main thread takes about 16 µs on both backends.

## Not covered

- A reverse proxy such as nginx in front: the proxy's own cost is the same for both sides; for how requests are spread over multiple workers behind nginx see [Deployment](deployment.md#behind-nginx).
- More than 4 cores: on this 8-core machine the server gets at most 4 cores (the client has the other 4), so a server with more cores cannot be measured here.
- TLS, HTTP/2, HTTP/3: oldman-server serves only plain HTTP/1.1; TLS is terminated by a front proxy.
- The cost of client libraries (Redis, MySQL, HTTP clients): the same for any framework, not counted.

## Reproducing

First prepare the development environment as in [Development](development.md#development-environment) (`bash scripts/bootstrap.sh`, then `source scripts/env.sh`), and extract the archive in `upstream/sanic.json` to `build/sanic-upstream/`. The published numbers use an extension built like the wheels, with the `scripts/build_profiled.sh` command in [Development](development.md#development-environment). Before each set it is best to wait until the machine is quiet (desktop programs take cores):

```sh
python probes/sanic_comparison/run.py --python-only --wide-client --out build/gate-single                              # single process, 3 cores
python probes/sanic_comparison/run.py --python-only --wide-client --server-cores 4 --workers 4 --out build/gate-workers # 4 workers
OLDMAN_SERVER_NATIVE_REACTOR_BACKEND=io_uring python probes/sanic_comparison/run.py --python-only --wide-client --out build/gate-single-io_uring
python probes/wrk_comparison/run.py --wide-client --out build/wrk-root --services candidate,candidate-shards,bare,bare-shards,stock,candidate-io_uring
python probes/wrk_comparison/run.py --wide-client --out build/wrk-work --path /work --connections 256 --services candidate,candidate-shards,stock
python probes/wrk_comparison/run.py --wide-client --out build/wrk-close --close --connections 32,256 --services candidate,candidate-shards,bare,stock,candidate-io_uring
python probes/wrk_comparison/run.py --wide-client --out build/wrk-small --path /static/small.bin --connections 256 --services candidate,candidate-shards,stock,candidate-io_uring
python probes/wrk_comparison/run.py --wide-client --out build/wrk-large --path /static/large.bin --connections 64 --services candidate,candidate-shards,stock,candidate-io_uring
bash probes/framework_comparison/setup.sh                                   # web-frameworks-benchmark's applications and their environments (build/framework-comparison)
python probes/framework_comparison/drive.py build/frameworks-2cpu --wide-client --server-cpus 2 --warmup 2 --seconds 6   # all services, server on 2 CPUs
python probes/framework_comparison/drive.py build/frameworks-4cpu --wide-client --warmup 2 --seconds 6                   # server on 4 CPUs
python probes/framework_comparison/drive.py build/users-2cpu --wide-client --server-cpus 2 --routes user,users --connections 64 --seconds 5   # a different URL in every request
```

Each window of the paired comparison writes `row.json` (throughput, latency, CPU per request, other processes' use of the server cores); each wrk window writes `rows.jsonl`.
