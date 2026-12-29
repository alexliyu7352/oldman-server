[English](../en/background-tasks.md) | 简体中文

# 后台任务

`app.tasks` 在请求之外运行协程：有的只运行一次，有的随服务器一直运行。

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

两个方法收的都是协程函数和它的参数，不是协程对象：写 `spawn(send_receipt, order_id)`，不写 `spawn(send_receipt(order_id))`。

## 只运行一次的任务

`app.tasks.spawn(func, *args, name=None, **kwargs)` 立即启动函数，返回它的 `asyncio.Task`。不必自己保存这个任务，它结束之前由 `app.tasks` 引用。给了 `name=` 时，前一个同名任务还在运行就抛出 `ValueError`。

它要在事件循环上调用，例如在 handler、监听器和其他任务里。在别的线程里用 `loop.call_soon_threadsafe(app.tasks.spawn, func)`。

## 随服务器运行的任务

`app.tasks.add(name, func, *args, restart_delay=30, max_restarts=-1, **kwargs)` 可以在应用运行之前调用。函数在服务器开始服务时启动，排在 `before_server_start` 监听器之后，监听器准备好的东西都可以用。服务器已经在运行时，立即启动。

函数结束后会再次启动，不论是正常返回还是出错。两次启动至少间隔 `restart_delay` 秒，因此有两种用法：

- 函数自己带循环，例如消费队列：出错后重新启动。
- 函数做完一次工作就返回，例如上面的 `refresh_prices`：每 `restart_delay` 秒运行一次。某一次超过这个时间时，下一次紧接着开始。

`max_restarts` 限制再次启动的次数，0 表示不再启动。

| 方法 | 作用 |
|---|---|
| `await app.tasks.stop(name)` | 取消任务并等它结束，登记保留。在 `before_server_start` 监听器里调用时，任务不会启动 |
| `await app.tasks.start(name)` | 启动没有在运行的任务；正在运行的则停下后重新开始 |
| `await app.tasks.remove(name)` | 停止任务并移除登记 |
| `app.tasks.status()` | 每个任务的 `status`（`running`、`restarting`、`stopped`、`completed`、`failed`）、`restarts` 与 `started_at` |

有多个 worker 时，每个 worker 进程各自运行一份。

## 失败

任务抛出的异常连同堆栈写入日志，并以 `server.exception.report` 派发，由 `@app.report_exception` 处理。

## 服务器停止时

1. `before_server_stop` 监听器执行之后，服务器不再接受连接，处理完正在进行的请求。这期间任务继续运行，请求也可以启动新的任务。
2. `spawn()` 的任务可以做完，`await app.dispatch(...)` 在后台运行的信号处理函数也可以。`add()` 的任务被取消，服务器等它们的 `finally` 执行完。
3. 从第 1 步算起，超过 `GRACEFUL_SHUTDOWN_TIMEOUT`（默认 15 秒）仍在运行的 `spawn()` 任务与信号处理函数也被取消，日志里有它们的名称。
4. 执行 `after_server_stop` 监听器。这时已经没有任务在使用它们要关闭的资源。

进程被强制结束时也不能丢的工作，应当放进进程之外的队列，例如数据库表或消息队列。

用 `app.create_server()` 时，启动与停止由调用方负责：`await server.after_start()` 启动 `add()` 的任务，`await server.after_stop()` 结束所有任务。调用后者之前，先关闭服务器，等它的请求结束。同一个应用有几个这样的服务器时，全部关闭之后再调用 `after_stop()`：在那之后的请求不能再启动任务。

## `app.add_task()`

Sanic 的 `app.add_task()`、`get_task()`、`cancel_task()`、`purge_tasks()` 和 `shutdown_tasks()` 用法不变，底层是同一个管理器。它们收的是协程对象，不能再次启动，所以这些任务只运行一次。服务器停止时，它们被取消，不会等到做完：有名称的在停止一开始就取消，其余的在最后一个请求之后取消。修正了哪些问题见[与 Sanic 的差异](differences.md#行为修正)。
