English | [简体中文](../zh/background-tasks.md)

# Background tasks

`app.tasks` runs coroutines beside the requests: some once, some for as long as the server runs.

```python
from oldman_server import OldmanServer
from oldman_server.response import json

app = OldmanServer("shop")


async def send_receipt(order_id):
    ...


async def refresh_prices():
    ...


app.tasks.add("prices", refresh_prices, restart_delay=60)


@app.post("/orders")
async def order(request):
    order_id = request.json["id"]
    app.tasks.spawn(send_receipt, order_id)
    return json({"accepted": order_id})
```

Both take the coroutine function and its arguments, not a coroutine: `spawn(send_receipt, order_id)`, not `spawn(send_receipt(order_id))`.

## Tasks that run once

`app.tasks.spawn(func, *args, name=None, **kwargs)` starts the function at once and returns its `asyncio.Task`. The task need not be kept: `app.tasks` refers to it until it ends. With `name=`, a second task of the same name raises `ValueError` while the first one runs.

It is called on the event loop, in handlers, listeners and other tasks. In another thread, use `loop.call_soon_threadsafe(app.tasks.spawn, func)`.

## Tasks that run with the server

`app.tasks.add(name, func, *args, restart_delay=30, max_restarts=-1, **kwargs)` can be called before the application runs. The function starts when the server begins to serve, after the `before_server_start` listeners, so what these set up is there. When the server runs already, it starts at once.

Whenever the function ends, it is started again, whether it returned or failed. Two starts are at least `restart_delay` seconds apart, which gives two ways to use it:

- A function with a loop of its own, such as a queue consumer: it is started again after an error.
- A function that does its work and returns, such as `refresh_prices` above: it runs every `restart_delay` seconds. If one run takes longer, the next follows it directly.

`max_restarts` limits how often it is started again; 0 means never.

| Method | Effect |
|---|---|
| `await app.tasks.stop(name)` | Cancels the task and waits until it has ended. It stays known. Called in a `before_server_start` listener, it keeps the task from starting |
| `await app.tasks.start(name)` | Starts a task that does not run, or starts it afresh |
| `await app.tasks.remove(name)` | Stops the task and forgets it |
| `app.tasks.status()` | For each task its `status` (`running`, `restarting`, `stopped`, `completed`, `failed`), `restarts` and `started_at` |

With several workers, each worker process runs its own copy of these tasks.

## Failures

An exception that a task raises is logged with its traceback, and dispatched as `server.exception.report`, which `@app.report_exception` handles.

## When the server stops

1. After the `before_server_stop` listeners, the server accepts no more connections and finishes the requests in progress. The tasks go on, and the requests can still start new ones.
2. Tasks of `spawn()` may finish, and so may the signal handlers that `await app.dispatch(...)` runs in the background. Tasks of `add()` are cancelled, and the server waits for their `finally` blocks.
3. When `GRACEFUL_SHUTDOWN_TIMEOUT` (15 seconds by default), counted from step 1, is over, the tasks of `spawn()` and the signal handlers that still run are cancelled as well. The log names them.
4. The `after_server_stop` listeners run. No task uses what they close.

A task that must not be lost when the process is killed belongs in a queue outside it, such as a database table or a message broker.

With `app.create_server()` the caller starts and stops the server: `await server.after_start()` starts the tasks of `add()`, and `await server.after_stop()` ends all tasks. Close the server first, and let its requests end. An application with several such servers calls `after_stop()` when all of them have closed: requests that come later can no longer start tasks.

## `app.add_task()`

Sanic's `app.add_task()`, `get_task()`, `cancel_task()`, `purge_tasks()` and `shutdown_tasks()` work as before, on top of the same manager. They take a coroutine, which cannot be started a second time, so these tasks run once. When the server stops they are cancelled and not left to finish: a named one as the stop begins, the others after the last request. [Differences from Sanic](differences.md#behavior-fixes) lists what has been corrected.
