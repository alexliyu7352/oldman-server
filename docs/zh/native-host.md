[English](../en/native-host.md) | 简体中文

# 原生主机

原生主机在当前进程内服务明文 HTTP/1.1，监听 TCP 或 unix socket，包括 keep-alive、pipelining、chunked 请求体、流式请求与流式响应、背压、100-continue 和 WebSocket。网络 IO、HTTP 解析与写出由原生 shard 承担，请求的路由在 C++ 里查找，中间件、异常处理、生命周期和业务代码仍在 Python 中执行。

`app.run()`、`app.create_server()`、测试客户端 `app.test_client`（`oldman_server.testing`）都会走原生主机，默认运行的 `main_process_*` 监听器照常触发。要用 asyncio 服务器，见[安装](installation.md#选择服务器)。

## 路由

原生主机启动时，用应用的路由建一张表，在 C++ 里查找每个请求的路由（`native/routes.hh`）：固定路径、所有内置类型的参数、带扩展名的文件名、一条路由里的多个 `<name:path>`、正则表达式、限定 host 的路由、`strict_slashes`、`unquote` 和自动 HEAD。找到的路由与参数和 Python 路由器（`Router.get`，asyncio 服务器使用它）相同。

正则表达式的结构由 Python 自己的 `re` 解析器读出，每个部分接受哪些字符也由 `re` 回答，所以含义与 Python 相同。以下情况交给 Python：

| 情况 | 由谁处理 |
|---|---|
| 路径没有所请求的方法（405）和自动 `OPTIONS` | Python 路由器，由它列出方法 |
| 含 `\b`、`\B`、后行断言、反向引用，或某个分组可能不存在的正则；匹配某条路径需要太多步骤的正则 | Python 的 `re`，从 C++ 调用 |
| 应用注册的参数类型（`app.router.register_pattern()`） | 它的函数，从 C++ 调用 |
| 超过 32 段的路由 | 该应用的所有路由都由 Python 路由器查找 |

注册类型的函数可能很贵，例如查询数据库。因此对使用这种类型的路由，原生主机保留最近 4,096 条不同路径找到的路由与参数（`NATIVE_ROUTE_CACHE_SIZE`；路径最长 1,024 个字符），再次请求其中一条时不再调用这个函数。函数的结果会变化，或不只取决于传给它的文本（例如还看请求的 `Host`）时，可以为这条路由关掉：

```python
@app.get("/articles/<article:published>", cache_match=False)
async def show(request, article):
    ...
```

这样每个请求都会调用这个函数；因为这条路由拒绝了路径而找到的其他路由也不保留。应用与蓝图的路由装饰器、`add_route()`、`add_websocket_route()` 都有 `cache_match` 选项。其他路由从不保留，因为重新查找一次的成本与查缓存相近。

Python 路由器保留最近 1,024 个结果，不分路由种类；应用里有 `cache_match=False` 的路由时，只保留固定路径的结果。

不能走快速路径的应用（启动时日志会说明原因），例如使用自定义路由器或请求类的，由 Python 路由器查找。

## 文件响应

`file()`、`file_stream()` 与 `app.static()` 的 stat 和读取由原生主机的文件线程完成（在 shard 可用的 CPU 上，读盘时不阻塞 shard），不再经 aiofiles 线程池。

- `file_stream()` 与 128 KiB 以上的 `file()` 的文件内容由文件线程读出、shard 直接写入连接，不经 Python（`file()` 因此带来的差异见[与 Sanic 的差异](differences.md#经原生主机时)）。`file_stream()` 按 `chunk_size` 分块，与 asyncio 服务器相同（带 Range 时的修正见[行为修正](differences.md#行为修正)）。
- 更小的文件由 `file()` 读进响应，这样更省。
- 响应头、304/206、错误类型与 asyncio 服务器一致。

## multipart 表单

`request.form` / `request.files` 的解析由 C++ 完成（`native/multipart.hh`），结果与 Python 的解析器（`oldman_server.request.form` 的 `parse_multipart_form`）相同；遇到需要 Python 编解码或 Unicode 处理的表单（非 ASCII 的段头、非 UTF-8 字段、`filename*`、没有 name 的段、格式错误）则照旧由 Python 的解析器处理。

## 监听 socket

监听 socket 在 Python 里绑定，与 asyncio 服务器相同（unix socket 用临时名、权限默认 0o666（`UNIX_SOCKET_MODE`）、改名替换，退出时删除），原生主机在这个 socket 上接受连接（shard 0 接受后分给各 shard）。它在服务期间保持打开、随服务器关闭，所以传入的 `sock`（TCP 或 AF_UNIX）、`app.serve_location` 与 asyncio 服务器一致。

多 worker 时由主进程绑定并监听一次，各 worker 都在这一个 socket 上接受连接（unix socket 也是，退出时由主进程删除）。主进程从启动到退出一直在监听：

- 还没有 worker 在接受时（启动时、所有 worker 一起重启时），新连接在队列里等，而不是被拒绝；别的程序这时也绑定不了这个地址。
- 一个 worker 停止（重启、缩减）不会关闭其他 worker 仍在用的这个 socket，已在队列里的连接由其他 worker 接走。
- 原版的 unix socket 是每个 worker 各自绑定再改名覆盖路径，结果只有最后改名的 worker 收到连接。

各 worker 经主进程分配的共享内存公布自己的连接数，轮流接受：连接数不是最少的 worker 暂不 accept（50 µs 后再看，之后间隔加倍、最长 1 ms；连接等了 1 ms 仍没有人接时照接；退出的 worker 立即让出，崩溃或卡住的 200 ms 后不再等它；重启的 worker 接替原来的位置），否则 shard 正忙（轮询而不睡眠）的那个 worker 几乎总是先接到新连接。用户传入的共用 socket 同样如此。放在 nginx 之后的部署见[部署](deployment.md)。

## 只服务明文 HTTP/1.1

TLS 由前端代理（如 nginx）终止，本包不提供 TLS 与 HTTP/3（见[与 Sanic 的差异](differences.md#已移除)）。

## 多 worker

会启动 worker 进程的运行（`workers > 1`、`fast`、`auto_reload`、`dev`）与 asyncio 服务器一样由 worker manager 管理（重启、扩缩、`app.m` 都相同），每个 worker 进程各自运行原生主机：

- 主进程为每个 worker 分配 CPU（见下一节），重启的 worker 接着用原来的（按 worker 编号；编号见 [`NATIVE_WORKER_LISTEN`](configuration.md#原生主机的设置)）。
- 物理核不够每个 worker 再配一个 shard 时，shard 在 worker 的 Python 线程上运行（同线程模式，`NATIVE_SAME_THREAD`）：同样的核上跑 Python 的进程多了一倍，也省掉线程之间的交接。同时到达的请求一起解析，handler 依次执行，响应再一起写出。执行约 64 个，或者累计执行满 1 ms，就轮到事件循环，所以请求不断到来时，定时器和正在等待（例如等数据库）的请求也能继续；单个 handler 计算得更久，就会占用这么久，与任何 asyncio 服务器相同。请求体是 chunked 编码或还在到达的请求，以及用 `app.run()` 启动、不走[快速路径](#快速路径)的应用的请求，不在这样的批次里执行：已就绪的各执行一次，再轮到事件循环，与 asyncio 服务器相同。4 个核上，同一个空文本路由至少 31.4 万 RPS（已到压测客户端的上限），2 个 worker × (1 + 1) 为 20.1 万；handler 自己花 25 µs CPU 时 11.0 万对 6.9 万（原版 Sanic 4 worker 13.2 万、7.1 万）。

用 `fork` 启动方式、且父进程已经运行过原生主机时（一个进程只启动一次原生运行时，fork 出的子进程有它的状态却没有它的线程），子进程改用 asyncio 服务器并记一条警告；默认的 `spawn` 不受影响。

每个进程只有一个原生服务器：同一进程里的第二个服务器（应用的另一个地址，或另一个应用的服务器）使用 asyncio 服务器（记一条警告），两者都正常服务。第一个服务器停止，或它的事件循环关闭之后，下一个服务器才能使用原生主机。

## CPU 分配

请求在 Python 线程与 shard 线程之间传递。两者各有自己的物理核、又共用同一组末级缓存（通常是 L3）时最快，所以默认按物理核分配：

1. 每个 worker 在一组末级缓存之内分到几个物理核，最多 4 个。Python 线程用其中一个，shard 线程共用其余的，每个 shard 平均有一个物理核。相邻编号的 worker 尽量分在不同的缓存组。
2. shard 数是分到的物理核数减一。响应很小时，一个 Python 线程最多让约 3 个 shard 忙碌，handler 自己的计算越多，需要的 shard 越少。
3. 分不到两个物理核时用同线程模式，不限制 CPU。

一台 8 个物理核、分成两组 L3 的机器：

| `workers` | 每个 worker |
|---|---|
| 1、2 | 1 个 Python 线程 + 3 个 shard |
| 3、4 | 1 个 Python 线程 + 1 个 shard |
| 5 个以上，或 `fast=True` | 同线程模式，不限制 CPU |

- 同一台机器上的几个服务各自占用不同的核，停止后释放。剩下的核不够时，后启动的服务不限制 CPU。不同容器里的服务互相看不到：同一台机器上没有 CPU 配额的多个容器会占用相同的核，其他核空闲。请在每个容器里设置 `NATIVE_CPU_AFFINITY = False`，或用 `--cpuset-cpus`、`NATIVE_WORKER_CPUS` 分开。
- 有 CPU 配额（cgroup，如容器的 `--cpus`）时按配额计算线程数，不限制 CPU。系统没有提供缓存与物理核的信息时（部分虚拟机）也不限制。
- 固定在 Python 那个核上的只有 worker 里运行事件循环的线程。应用创建的线程（`asyncio.to_thread`、线程池、`threading.Thread`）与启动的子进程（`subprocess`、`multiprocessing`、`os.fork` 等）不受限制，可以使用所有 CPU。C 扩展自行创建的线程与进程沿用创建者的 CPU：通过 `asyncio.to_thread` 调用这类扩展（例如使用 OpenMP 的），它们也可以使用所有 CPU。这类扩展要在应用模块的开头导入，第一次调用也要经过 `asyncio.to_thread`：OpenMP 在加载或第一次使用时计算一次 CPU 数，如果发生在事件循环线程上，就只算这个线程可用的 CPU。
- 进程开始服务时，如果分配给它的 CPU 用不了，这个进程就不限制 CPU，并记一条警告：服务运行中容器的 CPU 集合变了、之后重启 worker，系统不允许进程选择 CPU（例如 systemd 的 `SystemCallFilter=~@resources` 加 `SystemCallErrorNumber=EPERM`），或应用自己设置了 CPU 亲和性。用 `NATIVE_WORKER_CPUS` 或 `NATIVE_SHARD_CPUS` 指定的 CPU 必须可用，否则启动失败。只设 `SystemCallFilter=~@resources`、没有设 `SystemCallErrorNumber` 时，系统会直接终止选择 CPU 的进程，服务无法启动，需要设置 `NATIVE_CPU_AFFINITY = False`。
- 扩容超出启动时 `workers` 数的 worker 不限制 CPU。
- 没有 worker 进程的运行（`single_process=True`、默认的 `workers=1`、`app.create_server()`）只限制 shard 线程，Python 线程属于应用自己的程序，不受限制。
- `NATIVE_SHARDS` 指定的数量分不到各自的物理核时，照指定的数量启动，不限制 CPU。

## 快速路径

普通应用的请求由原生主机一次建好请求对象、由原生代码收尾与记账，每请求比一般路径（`OldmanServer.handle_request`）少数微秒。以下情况退回一般路径，行为相同，启动时在 `oldman_server.server` 记一条 INFO 说明原因：

- debug 模式（TOUCHUP 关闭）；
- 换了 router，或 `request_class` 改变了 `Request` 的行为（见下）；
- 覆写了 `handle_request` 等方法；
- 注册了带参数的 `http.*` 信号。

`Request` 的子类保留快速路径，条件是它自己与组成它的其他类都只增加 `Request` 没有的名称（属性、方法、property、`__slots__`），或者覆写 `make_context()`、`generate_id()`。覆写 `Request` 已有的其他名称、定义 `__init__`、`__getattr__` 这类特殊方法、使用元类（`abc.ABC` 就有）时走一般路径，INFO 记录会写出第一个这样的名称。这些类在启动时检查，之后再修改它们不受支持。

## 不经 Python 的认证

`oldman_server.credentials` 供自带认证装饰器的框架或应用使用。装饰器不返回自己的 `check`，而是返回 `credential_guard(handler, check, admits=..., refuse=...)`，已知的凭据由 `app.known_credentials` 说明。原生主机在 C++ 里比对请求的标头，直接调用视图；它判断不了的才交给 `check`。回答与只用 `check` 时相同，asyncio 服务器则总是调用 `check`。

凭据成为已知有两种方式：

- API key 等固定的值，在建立 `KnownCredentials` 时列出：`KnownCredentials({"x-api-key": {key: {"user": "monitor"}}}, ...)`。
- 只有检查才能判断的值，例如签名的令牌（JWT），由检查在验证通过后记住：`remember(header, value, values, until, began=...)`。在 `until` 之前，同一个令牌不再验证。

只用令牌的例子，`verify()` 代表您自己的检查：

```python
import time
from functools import wraps

from oldman_server import OldmanServer
from oldman_server.credentials import KnownCredentials, credential_guard
from oldman_server.response import json

app = OldmanServer("shop")
app.known_credentials = KnownCredentials(
    {"authorization": {}},  # 令牌在这个标头里，一开始都不知道
    decided=("user",),      # 检查写到 request.ctx 上的名字
    complete=True,          # 没有这个标头就是没有凭据
)


async def verify(authorization):
    """令牌的用户与到期时间（time.time()），无效时为 None。"""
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
    ...  # 先写到 verify() 会查的地方
    app.known_credentials.forget()
```

关于记住的值：

- 只有检查的结论完全取决于这个值时才记住它：记住之后，带着它的任何请求都算通过。检查还要看客户端地址、主机名、路径或其他标头（例如租户）时不要记住。只因视图而异的，用 `admits` 判断。
- 值是完整的标头（包括 `Bearer`），逐字节比对：同一个令牌换一种写法就是另一个值。已列出的值的规则同样适用：每个视图由 `admits` 决定；标头重复出现，或者同时带了两种凭据标头的请求，交给 `check`。
- `values` 设置到 `request.ctx` 上，每个请求得到的是同一批对象，不要在视图里修改它们。其中的名字必须在 `decided` 里（或由某个已列出的值设置），否则 `remember()` 抛出 `ValueError`。
- `until` 是 `time.monotonic()` 的时刻，不是 `time.time()` 的，每个请求都会检查。它不应晚于令牌的到期时间，也不应晚于检查需要重新查看令牌是否已撤销的时间（例子里是一分钟）。
- 每个 worker 各记各的，每个标头 1,024 个。超出时丢掉最早记住的一个；被丢掉的值只是多调用一次检查。

`forget()` 忘掉全部，用于撤销令牌或用户权限变化之后：从下一个请求起，每个令牌都重新验证。它只对当前 worker 有效，其他 worker 里的令牌到各自的 `until` 为止仍然有效。正在进行的检查可能是在撤销之前查看的，所以要用 `began` 传入检查开始的时刻（同样是 `time.monotonic()` 的，在查看任何内容之前取；晚于当前时刻时抛出 `ValueError`）：如果此后调用过 `forget()`，`remember()` 就什么也不记。给 `app.known_credentials` 指定另一个 `KnownCredentials` 时，新的没有记住任何值，也不接受 `began` 早于它建立时刻的检查结果。撤销要调用 `forget()`：换上早先建好的或以前用过的 `KnownCredentials` 起不到同样的作用。

`remember()` 与 `forget()` 要在事件循环的线程里调用（在其他线程里用 `loop.call_soon_threadsafe()`）。

## 协议错误

协议错误（如非法请求行、请求头过大、坏的 chunked 编码、请求体超限）与 asyncio 服务器报出相同的状态码和消息，并交给应用的错误处理器。

## 不经 Python 的回答

两种方式，都要明确设置。

### 固定响应

`app.add_fixed_response("/health", "ok")`（可选 `status`、`content_type`、`headers`）。这个路径的 GET 与 HEAD 请求（不管查询字符串与 Host）在一切之前回答：不改写路径、不路由、不跑中间件、不触发信号、没有 Request 对象、不记访问日志；带请求体的请求和其他方法照常路由，同一路径的路由收不到这两个方法。原生主机直接写出，不进 Python；asyncio 服务器按同样的规则回答（只在读到请求行之前触发的连接级信号除外）。在服务器启动之前设置。

### 原生微缓存

`@native_cache(seconds)`（`from oldman_server.native import native_cache`，加在 handler 上、路由装饰器之下）。这个 handler 对 GET 的完整 200 响应，没有 Set-Cookie、Vary，Cache-Control 也允许共享缓存保存（没有 private、no-store、no-cache）时，原生主机保存 `seconds` 秒，期间同一 Host（按原样比较）、同一请求目标（路径加查询字符串）的 GET 直接由它回答：不进 Python，所以中间件（包括认证）、信号、handler 都不运行，其他请求头也不看；带 Cookie 或 Authorization 的请求既不从缓存回答，响应也不保存。只适合公开内容；代理把 Host 换掉、应用靠转发标头（`X-Forwarded-Host`）区分网站时不要使用。每个 shard（同线程模式即每个 worker 进程）各有一份，最多 1024 条、每条 1 MiB。asyncio 服务器忽略它。

### CORS

开了 CORS（[配置](configuration.md#cors)）时，原生主机写出的每个响应都按策略与请求的 `Origin` 附加 CORS 头，包括上面两种不经 Python 的回答与过载时它自己回的 503：固定响应用它自己的策略（`add_fixed_response(..., cors=...)`，不设即默认）；缓存保存的是不带 CORS 头的响应，命中时按这次请求的 `Origin` 附加，所以不同来源从同一条缓存各得到自己的 `Access-Control-Allow-Origin`，按来源回显的 `Vary: Origin` 也不妨碍缓存。只有默认策略时，来自允许来源的预检由原生主机在路由之前直接回答 204，不进 Python（计入 `stored_responses`）；有路由级策略时交给 Python，在路由之前按路由取策略回答。
