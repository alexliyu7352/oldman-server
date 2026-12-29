English | [简体中文](../zh/native-host.md)

# Native host

The native host serves plain HTTP/1.1 inside the current process, listening on TCP or a unix socket, including keep-alive, pipelining, chunked request bodies, streaming requests and streaming responses, backpressure, 100-continue and WebSocket. Native shards do the network IO and the HTTP parsing and writing, and a request's route is found in C++; middleware, exception handling, the lifecycle and application code still run in Python.

`app.run()`, `app.create_server()` and the test client `app.test_client` (`oldman_server.testing`) all go through the native host, and the default run's `main_process_*` listeners fire as usual. To use the asyncio server, see [Installation](installation.md#choosing-the-server).

## Routing

The host finds a request's route in C++ (`native/routes.hh`), from a table made of the application's routes when it starts: fixed paths, parameters of every built-in type, file names with an extension, several `<name:path>` in one route, regular expressions, routes for a host, `strict_slashes`, `unquote` and the automatic HEAD. The route and the arguments are the ones the Python router finds (`Router.get`), which the asyncio server uses.

For a regular expression, the structure is read by Python's own `re` parser and `re` is asked which characters each part of it takes, so it means the same as in Python. Some work is left to Python:

| Case | Who does it |
|---|---|
| A method that the path does not have (405) and the automatic `OPTIONS` | The Python router, which lists the methods |
| An expression with `\b`, `\B`, a lookbehind, a back-reference, or a group that may be missing; one that takes too many steps on a path | Python's `re`, called from C++ |
| A parameter type the application registers (`app.router.register_pattern()`) | Its function, called from C++ |
| A route of more than 32 segments | The Python router, for all routes of the application |

The function of a registered type may be expensive, a database query for example. The host therefore keeps the route and the arguments it found for the last 4,096 different paths of such routes (`NATIVE_ROUTE_CACHE_SIZE`; paths of up to 1,024 characters), and does not call the function when one of them is requested again. For a function whose result changes, or depends on more than the text it is given (the request's `Host`, for example), turn that off for the route:

```python
@app.get("/articles/<article:published>", cache_match=False)
async def show(request, article):
    ...
```

The function is then called for every request, and a route found because this one refused the path is not kept either. `cache_match` is an option of the route decorators, `add_route()` and `add_websocket_route()`, of the application and of blueprints. Other routes are never kept: finding them again costs about as much as looking them up in a cache.

The Python router keeps its last 1,024 results, for all kinds of routes; in an application that has a route with `cache_match=False`, only those of fixed paths.

Applications that the fast path does not serve (the log says why when the server starts), such as those with a router or request class of their own, use the Python router.

## File responses

The stat and reads of `file()`, `file_stream()` and `app.static()` are done by the native host's file thread (on the CPUs the shards may use; reading the disk does not block a shard), no longer through the aiofiles thread pool.

- The contents of `file_stream()`, and of `file()` for files of 128 KiB or more, are read by the file thread and written by the shard straight to the connection, without Python (for the resulting differences of `file()`, see [Differences from Sanic](differences.md#under-the-native-host)). `file_stream()` writes the same `chunk_size` chunks as on the asyncio server (for the fix with Range, see [Behavior fixes](differences.md#behavior-fixes)).
- Smaller files are read into the response by `file()`, which is cheaper.
- Response headers, 304/206 and error types are the same as on the asyncio server.

## Multipart forms

`request.form` / `request.files` are parsed in C++ (`native/multipart.hh`), with the same results as the Python parser (`parse_multipart_form` in `oldman_server.request.form`); forms that need Python decoding or Unicode handling (non-ASCII part headers, non-UTF-8 fields, `filename*`, parts without a name, malformed input) are still handled by the Python parser.

## Listening sockets

The listening socket is bound in Python, as on the asyncio server (a unix socket gets a temporary name and permissions 0o666 by default (`UNIX_SOCKET_MODE`), is renamed into place, and is removed on exit), and the native host accepts connections on that socket (shard 0 accepts and hands them out to the shards). The socket stays open while serving and closes with the server, so a passed-in `sock` (TCP or AF_UNIX) and `app.serve_location` behave as on the asyncio server.

With multiple workers, the main process binds and listens once, and every worker accepts on that one socket (unix sockets too; the main process removes it on exit). The main process listens from startup until exit:

- While no worker is accepting yet (at startup, or when all workers restart together), new connections wait in the queue instead of being refused, and no other program can bind the address in the meantime.
- One worker stopping (restart, scale-down) does not close the socket that the other workers still use; connections already in the queue are taken by the other workers.
- Stock Sanic binds a unix socket in each worker and renames it over the path, so only the worker that renamed last receives connections.

The workers publish their connection counts through shared memory that the main process allocates, and take turns accepting: a worker that does not have the fewest connections holds off accepting (it checks again after 50 µs, then at doubling intervals up to 1 ms, and accepts anyway once a connection has waited 1 ms without anyone taking it; a worker that exits yields at once, and one that has crashed or hung is no longer waited for after 200 ms; a restarted worker takes over the old one's place). Otherwise the worker whose shard is busy (polling instead of sleeping) would almost always get new connections first. A shared socket passed in by the user works the same way. For deployment behind nginx, see [Deployment](deployment.md).

## Plain HTTP/1.1 only

A front proxy (such as nginx) terminates TLS; this package provides neither TLS nor HTTP/3 (see [Differences from Sanic](differences.md#removed)).

## Multiple workers

Runs that start worker processes (`workers > 1`, `fast`, `auto_reload`, `dev`) are managed by the worker manager as on the asyncio server (restarts, scaling and `app.m` are all the same), and each worker process runs its own native host:

- The main process allocates CPUs to each worker (see the next section); a restarted worker goes on with the same ones (by worker number; for the numbering see [`NATIVE_WORKER_LISTEN`](configuration.md#native-host-settings)).
- When there are not enough physical cores to give each worker one more for a shard, the shard runs on the worker's Python thread (same-thread mode, `NATIVE_SAME_THREAD`): twice as many processes run Python on the same cores, and the hand-off between threads is saved. The requests that arrive together are parsed together, their handlers run one after the other, and the answers are written together. The event loop has its turn after about 64 of them, or once they have taken 1 ms, so timers and the requests that wait (for a database, say) go on while others keep coming; a handler that computes for longer holds it up for that long, as on any asyncio server. Requests whose body is chunked or still arriving, and under `app.run()` the requests of an application that does not take the [fast path](#fast-path), are not run in such batches: those that are ready each run once before the loop goes on, as on an asyncio server. On 4 cores, the same empty-text route serves at least 314k RPS (the load client is the limit) against 201k for 2 workers × (1 + 1); with the handler spending 25 µs of CPU itself, 110k against 69k (stock Sanic with 4 workers: 132k and 71k).

With the `fork` start method, when the parent process has already run the native host (a process starts the native runtime only once, and a forked child has its state but not its threads), the child uses the asyncio server instead and logs a warning; the default `spawn` is not affected.

There is one native server per process: a second server in the same process (another address of the application, or another application's server) uses the asyncio server (a warning is logged), and both serve normally. The first server has the native host until it has stopped or its event loop is closed.

## CPU allocation

Requests pass between the Python thread and the shard threads. That is fastest when each has a physical core of its own and they share a last-level cache (usually the L3), so by default the CPUs are allocated by physical core:

1. Each worker gets a few physical cores within one last-level cache, at most 4. The Python thread uses one of them and the shard threads share the others, one physical core per shard on average. Workers with neighbouring numbers go to different caches where possible.
2. The number of shards is the number of those cores minus one. With very small responses, one Python thread keeps up to about 3 shards busy; the more the handler computes itself, the fewer shards are needed.
3. Where a worker cannot get two physical cores, it uses same-thread mode, and its CPUs are not restricted.

On a machine with 8 physical cores in two L3 groups:

| `workers` | Each worker |
|---|---|
| 1, 2 | 1 Python thread + 3 shards |
| 3, 4 | 1 Python thread + 1 shard |
| 5 or more, or `fast=True` | same-thread mode, CPUs not restricted |

- Several services on one machine take different cores and release them when they stop. When the remaining cores are not enough, the service started later is not restricted. Services in different containers cannot see each other: several containers without a CPU quota on one machine take the same cores, while others stay idle. Set `NATIVE_CPU_AFFINITY = False` in each of them, or separate them with `--cpuset-cpus` or `NATIVE_WORKER_CPUS`.
- Under a CPU quota (cgroups, such as a container's `--cpus`), the quota decides the number of threads and the CPUs are not restricted. They are not restricted either where the system does not describe its caches and physical cores (some virtual machines).
- In a worker, only the thread that runs the event loop stays on Python's core. The threads the application creates (`asyncio.to_thread`, thread pools, `threading.Thread`) and the child processes it starts (`subprocess`, `multiprocessing`, `os.fork` and so on) are not restricted and may use every CPU. Threads and processes that a C extension creates by itself take the CPUs of the thread that creates them: call such an extension (one that uses OpenMP, for example) through `asyncio.to_thread`, and they may use every CPU too. Import it at the top of the application's module, and make its first call through `asyncio.to_thread` as well: OpenMP counts the CPUs once, when it is loaded or first used, and on the event loop's thread it would count only that thread's.
- When the CPUs allocated are not available as a process starts serving, that process is not restricted, with a warning: the CPU set of the container changed while the service ran and a worker is restarted, the system does not let a process choose its CPUs (`SystemCallFilter=~@resources` with `SystemCallErrorNumber=EPERM` of systemd, for example), or the application has set its own. CPUs named with `NATIVE_WORKER_CPUS` or `NATIVE_SHARD_CPUS` must be available: startup fails otherwise. Under `SystemCallFilter=~@resources` without `SystemCallErrorNumber`, the system ends a process that chooses its CPUs, and the service does not start: set `NATIVE_CPU_AFFINITY = False` there.
- Workers added by scaling beyond the `workers` count at startup are not restricted.
- Runs without worker processes (`single_process=True`, the default `workers=1`, `app.create_server()`) restrict the shard threads only: the Python thread belongs to the application's own program.
- When the number asked for with `NATIVE_SHARDS` cannot get a physical core each, that many shards start and the CPUs are not restricted.

## Fast path

For an ordinary application, the native host builds the request object in one step and native code finishes the request and does its accounting, which saves a few microseconds per request over the full path (`OldmanServer.handle_request`). The following fall back to the full path, with the same behavior, and an INFO record in `oldman_server.server` at startup says why:

- debug mode (TOUCHUP off);
- a replaced router, or a `request_class` that changes what `Request` does (see below);
- an overridden `handle_request` or similar method;
- a registered parameterized `http.*` signal.

A subclass of `Request` keeps the fast path as long as it, and every other class it is made of, only adds names that `Request` does not have (attributes, methods, properties, `__slots__`), or overrides `make_context()` or `generate_id()`. Overriding anything else that `Request` has, special methods such as `__init__` or `__getattr__`, and a metaclass (`abc.ABC` has one) lead to the full path; the INFO record names the first of them. Classes are examined at startup: changing them later is not supported.

## Authentication without Python

`oldman_server.credentials` is for a framework or an application with an authentication decorator of its own. The decorator returns `credential_guard(handler, check, admits=..., refuse=...)` in place of its `check`, and `app.known_credentials` says which credentials are known. The native host then compares the header of a request in C++ and calls the view at once; only what it cannot tell goes to `check`. The answers are the same as with `check` alone, which the asyncio server always calls.

Credentials become known in two ways:

- API keys and other fixed values are listed when the `KnownCredentials` is made: `KnownCredentials({"x-api-key": {key: {"user": "monitor"}}}, ...)`.
- A value that only the check can judge, such as a signed token (JWT), is remembered by the check once it has been found good: `remember(header, value, values, until, began=...)`. The same token is not verified again until then.

An example with tokens only; `verify()` stands for the check of your own:

```python
import time
from functools import wraps

from oldman_server import OldmanServer
from oldman_server.credentials import KnownCredentials, credential_guard
from oldman_server.response import json

app = OldmanServer("shop")
app.known_credentials = KnownCredentials(
    {"authorization": {}},  # tokens come in this header; none is known yet
    decided=("user",),      # what the check sets on request.ctx
    complete=True,          # without the header there are no credentials
)


async def verify(authorization):
    """The user of a token and when it expires (time.time()), or None."""
    if authorization == "Bearer signed-for-alice":
        return "alice", time.time() + 900
    return None


async def refuse(request):
    return json({"error": "sign in first"}, 401)


def login_required(handler):
    @wraps(handler)
    async def check(request, *args, **kwargs):
        began = time.monotonic()
        authorization = request.headers.get("authorization")
        found = await verify(authorization) if authorization else None
        if found is None:
            return await refuse(request)
        user, expires = found
        request.app.known_credentials.remember(
            "authorization",
            authorization,
            {"user": user},
            until=began + min(expires - time.time(), 60),
            began=began,
        )
        request.ctx.user = user
        return await handler(request, *args, **kwargs)

    return credential_guard(handler, check, admits=lambda values: True, refuse=refuse)


@app.get("/orders")
@login_required
async def orders(request):
    return json({"user": request.ctx.user})


async def revoke(token):
    ...  # first write it where verify() looks
    app.known_credentials.forget()
```

What is remembered:

- Remember a value only if the check goes by that value alone: from then on it is good for any request that has it. Do not where the check also looks at the client's address, the host, the path or another header (a tenant). What differs only by view is for `admits`.
- The value is the complete header (`Bearer` included), compared byte by byte: written in another way, the same token is another value. The rules for listed values apply to remembered ones too: `admits` decides for each view, and a request that has the header twice, or two of the headers, goes to `check`.
- `values` is set on `request.ctx`, the same objects for every request: do not change them in a view. Their names must be in `decided` (or be set by a listed value), else `remember()` raises `ValueError`.
- `until` is a time of `time.monotonic()`, not of `time.time()`, and is looked at for every request. It should not be later than the token expires, nor than the check is to look again whether it was revoked (a minute in the example).
- Each worker remembers for itself, 1,024 values for each header. When there are more, the one remembered longest ago is dropped; a dropped value costs one more call of the check.

`forget()` forgets all of them, for a token that was revoked or a user whose rights changed: from the next request on, every token is verified again. It counts for this worker only; in the others a token stays known until its `until`. A check that is under way may have looked before the token was revoked. That is what `began` is for, the time at which the check began (of `time.monotonic()` too; a later time than now raises `ValueError`), taken before it looks at anything: `remember()` keeps nothing if `forget()` was called since. Another `KnownCredentials` assigned to `app.known_credentials` remembers nothing either, nor does it take what a check found that `began` before it was made. To revoke something, call `forget()`: assigning a `KnownCredentials` that was made earlier, or used before, does not do the same.

Call `remember()` and `forget()` in the thread of the event loop (from another one with `loop.call_soon_threadsafe()`).

## Protocol errors

Protocol errors (such as a malformed request line, oversized headers, bad chunked encoding, an oversized body) report the same status codes and messages as the asyncio server and go to the application's error handler.

## Answers without Python

Two ways, both set explicitly.

### Fixed responses

`app.add_fixed_response("/health", "ok")` (optional `status`, `content_type`, `headers`). GET and HEAD requests for this path (whatever the query string and the Host) are answered before anything else: no path rewriting, no routing, no middleware, no signals, no Request object, no access log. Requests with a body and other methods are routed as usual, and a route on the same path never receives these two methods. The native host writes the answer directly without entering Python; the asyncio server answers by the same rules (except for connection-level signals fired before the request line is read). Set it before the server starts.

### Native micro-cache

`@native_cache(seconds)` (`from oldman_server.native import native_cache`, on the handler, below the route decorator). When this handler's complete 200 response to a GET has no Set-Cookie or Vary, and its Cache-Control allows a shared cache to store it (no private, no-store, no-cache), the native host keeps it for `seconds` seconds, and meanwhile answers GETs for the same Host (compared as written) and request target (path plus query string) itself: Python is not entered, so middleware (authentication included), signals and the handler do not run, and the other request headers are not looked at. Requests with a Cookie or Authorization header are neither answered from the cache nor have their responses stored. Suitable for public content only, and not for an application that tells sites apart by a forwarded header (`X-Forwarded-Host`) behind a proxy that replaces Host. Each shard (each worker process in same-thread mode) has its own cache, at most 1024 entries of 1 MiB each. The asyncio server ignores it.

### CORS

With CORS on ([Configuration](configuration.md#cors)), the native host appends CORS headers to every response it writes, by the policy and the request's `Origin`, the two answers above and its own overload 503 included: a fixed response has its own policy (`add_fixed_response(..., cors=...)`, the default when not given); the cache keeps responses without CORS headers and appends them for each request that hits it, so different origins get their own `Access-Control-Allow-Origin` from one cached entry, and the `Vary: Origin` of an echoing policy does not stop caching. With the default policy only, a preflight from an allowed origin is answered by the native host with 204 before routing, without entering Python (counted in `stored_responses`); with route policies it goes to Python, which answers it before routing by the route's policy.
