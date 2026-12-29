English | [简体中文](../zh/deployment.md)

# Deployment

This package serves plain HTTP/1.1 only, and a front proxy terminates TLS; processes are managed by systemd or by the service commands of a higher-level framework (such as oldman).

## Number of workers

Each worker is a process in which one thread runs Python code. The application's own computing (business logic, ORM, templates, serialization) happens on that thread, so the number of workers decides how much CPU it can use. Network I/O and HTTP parsing take a small part and need no cores set aside.

| Situation | Setting |
|---|---|
| The service has the machine to itself | `fast=True` (one worker per logical CPU), or `workers` equal to the number of physical cores |
| A database, a task queue or other programs run on the same machine | `workers` equal to the number of cores left for the service |
| A container with a CPU quota (such as `--cpus`) | `workers` equal to the quota in cores. `fast=True` counts the CPUs it can see, not the quota |
| Several containers without a CPU quota on one machine | `NATIVE_CPU_AFFINITY = False` in each: they cannot see which cores the others use, see [CPU allocation](native-host.md#cpu-allocation) |
| Only one process is possible (for example, state kept in memory) | `workers=1`; network I/O uses other cores by itself |

- With about as many workers as physical cores, each worker does its network I/O on its Python thread, the CPUs are not restricted, and every core can run Python. With fewer workers, the spare cores go to network threads, see [CPU allocation](native-host.md#cpu-allocation). The table there says how CPUs are allocated for a given number of workers; it does not recommend a number.
- Memory use and database connections grow with the number of workers. Each worker has its own connection pool, so the total is the pool size times the number of workers.
- A blocking call in a handler (a synchronous database driver, `requests`) makes the other requests of the same worker wait. Use an asynchronous client, or `asyncio.to_thread`.

## Under systemd

For a service with several workers, set `KillMode=mixed` in the unit: a stop then sends SIGTERM to the main process only, which stops the workers in order, waits for them to finish and exits; once it has exited (or when `TimeoutStopSec` expires), systemd ends the processes left with SIGKILL. The default `control-group` sends SIGTERM to every process at once: the workers still stop once and finish as usual, but processes started with `app.manager.manage()` and the like also stop on their own at the same time, outside the main process's order. `TimeoutStopSec` (90 s by default) must be longer than the time after which the main process kills workers, 2 × `GRACEFUL_SHUTDOWN_TIMEOUT` + 5 s.

Start the service with the Python of its virtual environment, for example `ExecStart=/srv/myapp/.venv/bin/python app.py`, and not with `uv run`. `uv run` stays as the parent process and passes the stop signal on. With `control-group` the main process then gets the signal twice for one stop, and may take the second for a request to end at once: it kills the workers, so requests in progress are cut off and stop listeners do not run.

## When a worker ends

The main process starts a replacement for a server worker that ends without having been told to: killed (by the system for lack of memory, say), crashed, ended by `sys.exit()` or `os._exit()` in the application, or stopped by a signal sent to it alone. The replacement has the same name and worker number, so it has the same CPUs and the same `NATIVE_WORKER_LISTEN` address. One WARNING in `oldman_server.root` gives the worker, its process ID, the signal or the exit code, and when the replacement starts:

```
Oldman-Server-0-0 [4711] ended unexpectedly (SIGKILL): its replacement starts in 0s
```

- The first replacement starts at once. If that one ends too, or does not start (the database that `before_server_start` connects to is down, or there is no memory for another process, say), the next starts after 1 second, then 2, 4 and so on up to 30 seconds. One that hangs as it starts is killed after 30 seconds and counts as one that does not start; the later ones have up to 30 seconds more. Where a start legitimately takes longer, raise the limit before `app.run()`: `WorkerManager.THRESHOLD = 600` (from `oldman_server.worker.manager`, in units of 0.1 s; it is the limit for the start of the service as well). Once a replacement has served for a minute, the count starts again. The other workers go on serving meanwhile, and the main process does not end.
- Not replaced: workers that `app.m.restart()`, `app.m.scale()`, auto-reload or the stop of the service end; workers that fail as they start or restart (a syntax error in a changed file, say); processes of `app.manager.manage()`; after a restart with `zero_downtime=True` whose new worker did not start, the old one, which goes on serving.
- A worker that `app.m.restart()` or `app.m.scale()` starts and that has not started within 30 seconds (`WorkerManager.THRESHOLD`, in units of 0.1 s) is logged as an ERROR in `oldman_server.error`, and may still start. After a restart with `zero_downtime=True` the old worker is not stopped until then. If the new one hangs or has failed, put the fault right and restart again: `app.m.restart(zero_downtime=True)` stops the new one that hangs and keeps the old one until the next has started; `app.m.restart()` stops both first, which is the way if the new one waits for something that the old one holds. A new one that blocks its event loop (a call without `await` that does not return) cannot stop: it ends when that call returns, or with the service.
- To end one worker for good, use `app.m.scale()`. `app.stop(terminate=False)`, which stops only the worker that calls it, has it replaced.
- A run in a single process (`single_process=True`, or one worker on the native host) has no main process that could do this. Have systemd restart it (`Restart=on-failure`).

To have a worker whose event loop is blocked and no longer answering replaced as well, set `WORKER_HEALTH_TIMEOUT` (see [Configuration](configuration.md#worker-health)).

## Behind nginx

With multiple workers behind nginx (or OpenResty), have each worker listen on an extra address of its own and let nginx balance the requests:

```python
app.config.NATIVE_SERVER = True
app.config.NATIVE_WORKER_LISTEN = "/run/app/{n}.sock"   # worker 0 is /run/app/0.sock, and so on
app.config.TRUSTED_PROXIES = "unix"                     # trust forwarding headers only from unix socket connections
app.config.UNIX_SOCKET_MODE = 0o660                     # only the service's user and its group (nginx) can connect
app.config.PROXIES_COUNT = 1
app.run(unix="/run/app/app.sock", workers=2)            # the run's own address keeps serving (health checks, direct access)
```

```nginx
upstream app {
    least_conn;
    server unix:/run/app/0.sock;
    server unix:/run/app/1.sock;
    keepalive 32;
}
server {
    location / {
        proxy_pass http://app;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Why (measured with OpenResty 1.31): recent nginx uses HTTP/1.1 to upstreams and reuses connections even with no settings, and it prefers the most recently released idle connection. Under moderate load a few "hot" connections carry most of the requests, so when nginx is given a single address, the requests concentrate on the workers those connections belong to: at about 40% load (20k requests/s, with two workers able to do about 50k/s together), the ratio of requests between the less busy and the busier worker was as low as 0.10 for a TCP address and 0.72 for a unix socket, with the busier worker's Python thread at 0.9 cores; with one address per worker and `least_conn` it was 0.97–1.0, with each side at about 0.65 cores. The server can only decide which process a connection lands in, not how nginx spreads requests over its existing connections, so nginx has to see each worker separately.

- `TRUSTED_PROXIES = "unix"` trusts every process that can connect to these sockets. The sockets' permissions are 0o666 by default, so any local account could connect and forge `X-Forwarded-For`; therefore also set `UNIX_SOCKET_MODE = 0o660` and put nginx's user in the service process's group (or put the sockets in a directory that only the two can enter).
- For a same-host deployment, use unix sockets to save the loopback TCP overhead; `NATIVE_WORKER_LISTEN` can also be a TCP address such as `"127.0.0.1:81{n:02d}"` (8100, 8101, …).
- A worker removes its socket file on exit; a restarted worker binds the same address. While it restarts, nginx temporarily marks the address it cannot connect to as failed (`max_fails`, `fail_timeout`, by default 1 attempt and 10 seconds) and sends the requests to the other workers.
- The configuration above sets `Connection` to empty so that upstream connections are reused, which keeps WebSocket upgrade requests from reaching the application. To proxy WebSocket through nginx, add `map $http_upgrade $connection_upgrade { default upgrade; '' ''; }` to the `http` block and set `proxy_set_header Upgrade $http_upgrade;` and `proxy_set_header Connection $connection_upgrade;` in the `location`: for ordinary requests `Upgrade` is empty, `Connection` stays empty, and upstream connections are still reused.
- When the number of workers changes, nginx's `upstream` has to change with it.
- The listening socket's backlog is 2048 by default: when nginx opens hundreds of upstream connections at once, a unix socket does not make nginx answer 502 because of a full queue (stock Sanic's 100 does).
- Under the native host (`NATIVE_SERVER`), the TCP listening socket is not inheritable (stock Sanic makes it inheritable): programs the application starts through exec (`os.system` and the like) do not keep listening on the port after the server exits, which would leave clients connecting with nobody answering. That holds in worker processes, which receive the socket through multiprocessing, and with `app.create_server()` too; unix sockets are not inheritable in either.
