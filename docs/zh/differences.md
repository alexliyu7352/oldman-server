[English](../en/differences.md) | 简体中文

# 与 Sanic 的差异

oldman-server 的框架层源自 Sanic 25.12.1（MIT），接口大体沿用 Sanic，但不再追求与 Sanic 的公开接口一致。下面列出刻意的差异，oldman 等按 Sanic 写的代码据此调整；每处改动在同一个 commit 里改测试。

## 接口

- 包名 `oldman_server`，不再提供 `import sanic` 的别名。类名去掉 Sanic：`Sanic` → `OldmanServer`、`SanicException` → `OldmanServerException`、`DefaultSanic` → `DefaultServer`、`SanicTestClient` → `TestClient`（内部类同样去掉 Sanic 字样）。配置环境变量前缀 `SANIC_` → `OLDMAN_SERVER_`（如 `OLDMAN_SERVER_NATIVE_SERVER`；不用 `OLDMAN_`，因为 oldman 自己的 `OLDMAN_*` 变量会被读成设置）；日志名 `sanic.root` / `error` / `access` / `server` / `websockets` → `oldman_server.*`；进程名 `Sanic-Main`、`Sanic-Server-*` → `Oldman-Main`、`Oldman-Server-*`。HTML 错误页显示 oldman-server，不再带 Sanic 的标志和 sanic.dev 链接；颜色 `Colors.SANIC` → `Colors.PINK`。日志、报错与 docstring 不再指向 sanic.dev（那是原版 Sanic 的文档，与本包的行为不尽相同）。
- 不支持 Sanic Extensions：没有 `app.ext`、`app.extend()` 与 `AUTO_EXTEND`，服务器启动时也不查找、不加载 sanic-ext（原版装了它就会自动扩展应用）。sanic-ext 导入的是 `sanic` 包本身，不能用在本包的应用上。
- 不再把 setuptools 列为运行依赖（包里没有用到它；原版 Sanic 列着）。
- 路由器随包提供为 `oldman_server.routing`（源自 sanic-routing 23.12.0，之后它没有新的发行版），不再依赖 sanic-routing；`RouteExists` 等异常改由 `oldman_server.routing.exceptions` 提供。`route.extra`（应用可以在上面为路由存放自己的属性）是专用类的实例，不再是 `types.SimpleNamespace`：内容相同的两个并不相等。
- 测试客户端随包提供为 `oldman_server.testing`（源自 sanic-testing 24.6.0），`app.test_client` 需要 httpx；不再需要 sanic-testing。与 sanic-testing 不同：不指定端口时每次调用绑定一个由系统分配的新端口（sanic-testing 固定第一次的端口，服务器先关闭连接之后下一次调用报 “Address already in use”）；一次调用不改变应用的持久状态（`debug=True` 打开的访问日志等设置调用后恢复，不再在应用上登记自己的 405 处理函数，PUT、PATCH、DELETE 的 405 与生产环境一样有错误页）；httpx 的 `follow_redirects=False` 照样生效（`allow_redirects` 是它的别名）；`ReusableClient` 的方法与参数和 `app.test_client` 相同，端口由系统分配；`websocket()` 用 websockets 的 asyncio 客户端，额外的请求头写 `additional_headers=`（原来的 `extra_headers=`），依赖下限因此是 websockets 13.0；返回的 `(request, response)` 里 `response` 永远不是 None，拿不到响应（服务器起不来、连接失败）时抛出异常说明原因，`allow_none=` 参数已去掉（`request` 在 `gather_request=False` 或服务器没收到请求时为 None）；没有任何路由的应用回 404（原来是 500；测试之外它不能启动）。
- 新增 `response.abort()`：对 `request.respond()` 得到的流式响应，在已发出的数据之后关闭连接、不完成响应（没有结束块，或少于 Content-Length），请求方因此知道内容不完整；之后再 `send()` 会抛出，handler 在下一次 await 被取消（与请求方断开时相同）。还没发出任何数据时抛 `ServerError`（这时应抛异常或返回错误响应），响应已结束时什么都不做。asyncio 服务器与原生主机行为相同；oldman 代理里的 `request.transport.get_protocol().close()`（在原生主机上不起作用）可以换成它。
- 新增 `request.has_ctx`：这个请求是否已经有 context。读 `request.ctx` 会建立它；只想看别处有没有写过东西的中间件或装饰器可以先问这个。
- 中间件新增两个参数：`@app.on_request(needs_cookie="session_id")` 在请求没有这个 cookie 时不调用，`@app.on_response(needs_ctx="session")` 在轮到它时还没有人设置过 `request.ctx.session` 就不调用。不调用几乎没有开销，在原生主机上也是如此：响应中间件都带 `needs_ctx` 时，与它们无关的响应仍走快速路径。`middleware()`、`register_middleware()`、蓝图与蓝图组同样接受这两个参数。它们只用来省去调用，函数自己仍要检查：`Cookie` 头在别处含有这个名称（在某个值里，或是更长名称的一部分）时会调用；context 已经建立而又不是 `types.SimpleNamespace`（默认的 context 是）时也总会调用。`request.cookies.get("session_id")` 找得到的 cookie、`vars(request.ctx)` 里有的名称，绝不会漏掉。名称是客户端发送的那个：`request.cookies.session_id` 读的是名为 `session-id` 的 cookie，对应的写法是 `needs_cookie="session-id"`。从别处取得 cookie 的请求类，或自己定义 `ctx` 的请求类，不能与它们一起使用。没有调用的中间件不发送 `http.middleware.before` 与 `after` 信号。
- 新增模块 `oldman_server.credentials`，供在视图前加上自己的认证检查的框架使用，一般应用用不到。`app.known_credentials = KnownCredentials({"x-api-key": {key: {"auth": caller}}}, complete=True)` 列出应用已知的凭据，以及每一个对应要放到 `request.ctx` 上的值；`credential_guard(handler, check, admits=..., refuse=...)` 返回用来代替 `check` 的视图。在原生主机上，带有一个已知凭据、而且 `admits` 认为可以使用这个视图的请求，会得到这些值并直接进入视图，不运行检查；列表是完整的（`complete`）时，没有带任何凭据的请求立刻由 `refuse` 拒绝；其他请求都由 `check` 决定，asyncio 服务器则总是调用它。比对凭据的时间与从哪里开始不同无关。更换密钥后指定新的列表，从下一个请求起生效。只有检查才能判断的值（签名的令牌），由检查调用 `app.known_credentials.remember(...)` 后在一段时间内成为已知，`forget()` 让它们全部失效。例子见[不经 Python 的认证](native-host.md#不经-python-的认证)，确切的规则写在 docstring 里。
- 新增模块 `oldman_server.segment`，供模板编译器使用，应用用不到。`Segment` 用一次原生调用写出模板的一段，即固定文字与夹在中间的值；文字、错误与取值次序都与 Jinja 3.1 为启用 `autoescape` 的异步环境生成的代码相同。接口以及调用方为此要遵守的条件写在 `oldman_server/segment.pyi`。manylinux 的 wheel 带有它；没有它时导入会抛出 `ModuleNotFoundError`。
- 新增 `@app.rewrite_path`：注册的函数在路由与所有中间件之前对每个请求执行，返回新路径（以 `/` 开头）或 None；按注册顺序依次执行。之后请求的 `path` 和路由都用新路径，查询串保留，`raw_url` 仍是请求方发来的。抛出的异常交给错误处理器。oldman 的 `I18nRequest`（重写私有的 `_parsed_url`）可以换成它：自定义请求类会让原生主机走一般路径，用这个钩子则保留快速路径。给 `_parsed_url` 赋值仍然有效；在类里用同名的属性（property）取代它，对路由没有作用。
- 新增 `app.tasks`，即应用的后台任务：`spawn()` 运行一次协程函数，`add()` 让协程函数随服务器一直运行，结束后再次启动（见[后台任务](background-tasks.md)）。Sanic 的 `app.tasks` 只能遍历 `app.add_task()` 中有名称的任务；这里遍历得到所有正在运行的任务。
- 新增设置 `UNIX_SOCKET_MODE`：服务器绑定的 unix socket（`unix=`、`NATIVE_WORKER_LISTEN`）的权限位，默认 0o666（与原版 Sanic 相同）；可写 `0o660` 或八进制字符串（环境变量写 `OLDMAN_SERVER_UNIX_SOCKET_MODE=0o660`）。不是 0–0o777 的值在绑定时报 `ValueError`。
- 新增设置 `TRUSTED_PROXIES`：地址或网段（列表，或逗号分隔的字符串，如 `"127.0.0.1, 10.0.0.0/8"`），`"unix"` 表示 unix socket 连接（能连上 socket 的进程都被信任，权限见 `UNIX_SOCKET_MODE`）。设置后，只有来自这些来源的连接，其 `Forwarded` / `X-Forwarded-*` 等转发头才按 `FORWARDED_SECRET`、`REAL_IP_HEADER`、`PROXIES_COUNT` 生效；其他连接的 `remote_addr` 为空，`client_ip`、`scheme`、`host` 取实际连接。双栈监听收到的 IPv4 映射地址（`::ffff:a.b.c.d`）按 IPv4 网段比较。格式错误在服务器启动时报 `ValueError`。不设置时与原版相同：转发头对所有连接都按上述设置生效。
- 新增 `HTTPMethodView.before_dispatch(request, *args, **kwargs)`：覆写后在方法 handler 之前以同样的参数执行（可为同步或协程），返回响应则直接用它回应，返回 None 才进入 handler；抛出的异常交给错误处理器。不覆写时没有额外开销。oldman 的 `HTTPMethodView` 不必再复制整个 `dispatch_request`，把登录与权限检查放进这里即可。
- 新增 `TooManyRequests`（429，`oldman_server` 与 `oldman_server.exceptions` 都可导入）：限流拒绝请求时抛出，与其他 4xx 异常一样默认不记 traceback；知道要等多久时用 `headers={"Retry-After": "30"}` 给出。
- HEAD 与 OPTIONS 由路由层为每个路由回答，不另外登记路由（设置 `HTTP_AUTO_HEAD`、`HTTP_AUTO_OPTIONS`，默认都开）：路由组有 GET 而没有 HEAD 时，HEAD 请求由 GET 的那条路由本身处理（同样的 handler、中间件（包括蓝图的）、装饰器与类视图，`request.method` 仍是 `"HEAD"`，不送响应体）；路径有路由而没有 OPTIONS 时，OPTIONS 请求得到 204 与 `Allow`（这条路径的方法加上自动的 HEAD 与 OPTIONS，排好序），与 405 一样只经过应用级的请求、响应中间件，不经过错误处理器与异常信号；405 的 `Allow` 同样列出自动的 HEAD 与 OPTIONS；URL 以斜线结尾时，也列出去掉这个斜线后能回答它的路由的方法。显式登记的 HEAD、OPTIONS 路由优先；WebSocket 路由两者都没有；来源匹配的 CORS 预检在路由之前先回答。原版 Sanic 对只有 GET 的路由回 HEAD 405，自动的 HEAD / OPTIONS 由 sanic-ext 另外登记路由来补。
- 新增路由选项 `cache_match`（默认 True）：设为 False 时，路径的匹配结果不留给之后的请求，注册的参数类型的函数因此每个请求都执行（见[路由](native-host.md#路由)）。匹配结果按路径与方法保留，有路由限定 `host` 时才区分 `Host`：函数自己读取当前请求的 `Host` 时需要这个选项。
- 新增 `AsyncTestClient`（`oldman_server.testing`，也可用 `app.async_test_client`）：在已运行的事件循环里（`IsolatedAsyncioTestCase`、pytest-asyncio 等异步测试）`await` 的测试客户端，`app.test_client` 自己运行事件循环，在那里调用不了。它在当前循环里用本包自己的服务器（按 `NATIVE_SERVER` 是原生主机或 asyncio 服务器）服务应用，经本机 socket 用 httpx 发真实的 HTTP 请求，与 ASGI 无关；方法、参数与返回值和 `app.test_client` 相同。不在 `async with` 里时每次调用启动一次服务器、发一个请求再停止；在 `async with` 里时整段共用一个服务器，服务器监听器只执行一次。原版 Sanic 在异步测试里只能用 `app.asgi_client`（ASGI，本包已移除）。
- 请求头的值去掉两端的空白（RFC 9110 的可选空白；原版只去掉开头，`X-A: v␠␠` 原版得到 `"v  "`），两种服务器相同；迭代 `request.headers` 得到的名字都是小写（原版的解析器本来如此，原生主机现在也一样）。
- 状态行的原因短语与错误页的说明按 RFC 9110（`oldman_server.helpers.STATUS_CODES`，如 413 Content Too Large、414 URI Too Long、416 Range Not Satisfiable、422 Unprocessable Content，并有 421、425），两种服务器用同一张表（原生主机在启动时取得它）；表里没有的状态码短语为空（原版写 `UNKNOWN`）。异常的默认消息随之变化（如 `PayloadTooLarge` 为 “Content Too Large”）。
- 监听 socket 的 backlog 默认 2048（`oldman_server.constants.DEFAULT_BACKLOG`，与 Gunicorn、Uvicorn 相同），原版 Sanic 为 100：nginx 等代理同时打开上百条上游连接时，unix socket 的 `connect()` 超出 backlog 即失败，nginx 回 502；仍可用 `run(backlog=...)` 指定，内核以 `net.core.somaxconn` 为上限。
- 进程的文件描述符用到软上限的九成时，原生主机停止接受新连接，其余一成留给应用；新连接在内核的监听队列里等待，其他连接关闭后继续接受，空闲超过 1 秒的 keep-alive 连接会为它们提前关闭，日志里记一条警告（见[配置](configuration.md#文件描述符)）。原版 Sanic 一直接受到描述符用完，应用此时也打不开文件和新连接。
- JSON 默认用 orjson（`json()`、`request.json`、JSON 错误页与 JSON 日志），不再用 ujson：
  - 输出为紧凑的 UTF-8（非 ASCII 字符不再转成 `\uXXXX`）；datetime、UUID、dataclass、enum 可直接编码；非 str 的键照旧转成字符串。
  - 超过 64 位的整数会抛 `TypeError`；`NaN`、`Infinity` 输出为 `null`（原版输出不合法的 `NaN`）；`Decimal`（数据库驱动的 DECIMAL 列）与原版的 ujson 一样编码成 JSON 数字（经 `float`，精度与 double 相同；要保留精确的十进制值就用 `json(..., default=str)`）；不认识的对象不再调用 `__json__` 或 `toDict()`，它们与含孤立代理项的字符串会抛 `TypeError`，要编码它们就用 `json(..., default=...)`。
  - `request.json` 用 orjson 解析：超出 64 位的整数会变成 `float`（失去精度），`NaN`、`Infinity` 不被接受（400）；要精确的大整数就用 `OldmanServer(loads=json.loads)`。
  - JSON 与文本错误页里编码器不认识的上下文值显示为它的 `str()`，不会让错误响应本身变成 500。
  - `json()` 的额外关键字参数交给 orjson（`default`、`option`，如 `option=orjson.OPT_SORT_KEYS`）；`json_dumps` 返回 bytes。要换编码器仍可用 `json(..., dumps=...)` 或 `OldmanServer(dumps=..., loads=...)`。

## 已移除

- 命令行（`oldman-server` 命令与 `python -m oldman_server`，包括 `--simple` 静态文件服务器，以及只供命令行的 `exec` 执行的 `@app.command()`）：由 `app.run()` 或上层框架自己的命令启动，多进程加载应用照旧可用 `AppLoader`。
- 静态目录的列表页（`app.static(..., directory_view=True)` 与 `DirectoryHandler` 的 `directory_view`）：目录只按 `index` 回答索引文件。
- 启动信息（MOTD 与标志；`run()` / `prepare()` 的 `motd`、`motd_display`，设置 `MOTD`、`MOTD_DISPLAY`）：主进程开始服务时改为一行 INFO 日志（`oldman_server.root`），写出应用名、地址、运行方式与 worker 数。
- coffee 模式（`app.make_coffee()`、`prepare(coffee=...)`、`--coffee`，Sanic 标志的彩蛋）。
- REPL（`--repl`、`app.repl_ctx`）。
- 后台运行（`--daemon` 及 `kill` / `status` / `restart` / `stop` 命令）：进程管理交给 systemd 或 oldman 自己的服务命令。
- inspector（`INSPECTOR*` 设置、`app.inspector`、`inspect` 命令）。
- TLS（`run()` / `prepare()` / `create_server()` 的 `ssl`、`auto_tls`，`--cert` / `--key` / `--tls` / `--auto-tls`，`LOCALHOST`、`LOCAL_CERT_CREATOR` 等设置，`certloader_class`，`conn_info.ssl` / `cert` / `server_name`）与 HTTP/3（`version` 参数、`--http` / `-1` / `-3`、`request.stream_id`、`Alt-Svc`）：TLS 由前端代理终止，`request.scheme` 照旧取 `Forwarded` / `X-Forwarded-Proto`。
- ASGI：应用不再是 ASGI 可调用对象，`app.asgi`、`app.asgi_client`、`request.scope` 一并移除，只由本包自己的服务器运行。

## 行为修正

oldman 原先为这些打的补丁，切换后可以删除。

- worker 启动期间收到 SIGTERM 时，主进程结束服务，而不是一直等待 worker 确认（Sanic 25.12.1 会空转；oldman 的 `_wait_for_ack`）。
- worker 重启（`app.m.restart()`、自动重载、扩缩，包括零停机重启）进行中收到停止信号时，主进程在处理完手上这一步之后停止全部进程，包括重启刚启动的新进程与零停机重启还保留着的旧进程，然后退出；停止开始之后不再启动新进程。原版只停止信号到达那一刻的进程，重启出来的 worker 没人叫停，主进程就一直等着它。
- `zero_downtime=True` 的重启在新 worker 启动完成后停止旧 worker，不论要多久。新 worker 在 `WorkerManager.THRESHOLD` 之内没有启动完成时，记一条 ERROR；之后再重启时停止这个新 worker，不带 `zero_downtime` 时连旧的一起停止（见[部署](deployment.md#worker-意外结束时)）。原版 Sanic 在一个线程里等 30 秒，然后以 `TimeoutError` 的 traceback 结束：旧 worker 与新 worker、以及之后每次重启的新 worker 一起继续服务，直到服务停止。`app.manager.manage(..., transient=True)` 启动的进程不报告启动完成，因此先停止旧的再启动新的；原版 Sanic 这样重启全部 worker 之后，它会一直运行两份。
- worker 在已确认启动之后、开始服务之前失败（`after_server_start`，或原生主机启动失败）时，主进程结束服务，而不是把这条消息当作要重启的进程名、留下没有 worker 的主进程（oldman 的 `_handle_message`）。只有启动阶段的失败才结束服务：已经服务过的 worker 在停止时（重启、缩减）出错只记日志；重启的 worker 在确认之前失败（如 auto-reload 读到有语法错误的文件）时记一条错误，其他 worker 照常服务（与原版相同）。服务器启动失败时 `app.run()` 抛出异常（原版只记日志、正常返回，退出码 0）。
- multiprocessing 的启动方式已被设为本包需要的那一种时不再报错（oldman 的 `prepare_process_context` 直接设 `START_METHOD_SET`）。
- 服务器监听器成对执行：`before_server_start` 失败时仍执行 `after_server_stop`；`after_server_start` 失败时照常停止服务器并执行 `before_server_stop`、`after_server_stop`；`before_server_stop` 失败时清理与 `after_server_stop` 仍执行；失败最后照样抛出。同一进程里其他应用的监听器在服务器停止时也这样配对；它们失败时服务照常继续（与原版相同，但原版在失败之后不再执行它的停止监听器，错误也要到任务被回收时才显示）。监听器抛出的 `RuntimeError` 也不再被当成事件循环提前停止而吞掉或再执行一次。（oldman 的 `_services_*_server_*` 里的 except 清理）
- 服务进程的 SIGINT / SIGTERM 处理在启动的各步骤（包括 `before_server_start`）之前就装好，并且是 Python 层的处理。启动期间收到停止信号时取消启动，而不是等它完成：正在执行的启动监听器（`before_server_start` 或 `after_server_start`）在下一个 await 处被取消，之后的启动步骤不再执行，与已经执行的部分配对的停止监听器照常执行（`before_server_start` 被取消时执行 `after_server_stop`；`after_server_start` 被取消时服务器停止，执行 `before_server_stop` 与 `after_server_stop`），在 `oldman_server.root` 记一条 INFO（Startup interrupted by a stop signal），进程正常退出；由主进程管理的 worker 以停止而不是启动失败结束，主进程照常服务。启动卡住时（例如数据库连接挂起），停止不必等到被强制结束、连清理都不执行。不 await 的代码无法取消，它返回之后再停止。单进程运行时第二个信号立即停止（在启动监听器里抛出 KeyboardInterrupt，不 await 的代码也会中断），`after_server_stop` 仍然执行（已经在等 `app.add_task()` 的任务结束时，再来的信号不起作用）；由主进程管理的 worker 只按第一个信号停止一次，之后的信号不起作用：Ctrl+C 与 systemd 的停止会让每个 worker 收到两次信号（终端或 systemd 一次、主进程一次），强制结束由主进程负责，它再收到一个信号，或开始停止之后过了 2 × `GRACEFUL_SHUTDOWN_TIMEOUT` + 5 秒，就强制结束仍在运行的进程（如卡在不 await 的启动代码里的 worker）。存放 worker 共享状态的进程不理会 SIGINT 与 SIGTERM，由主进程在服务结束时关闭（Linux 上也随主进程结束）；原版里 systemd 默认的停止会先结束它，主进程与 worker 之后每次访问共享状态都出错。原版用事件循环的 `add_signal_handler`，uvloop 会丢掉循环没在运行时（启动的各步骤之间）到达的信号，进程就停不下来；原生主机还会在注册之前就应答请求，这时的 SIGTERM 直接杀死进程、不执行停止监听器。`loop.add_signal_handler` 不再被调用。
- `app.run()`（以及 `OldmanServer.serve()`、`serve_single()`、测试客户端的每次调用）结束时，SIGINT 与 SIGTERM 的处理恢复成运行之前的，包括程序自己装的处理。原版在运行结束后留着运行装的处理：单进程时两个信号都被忽略（停止阶段设的），多 worker 时指向已经结束的 worker manager，之后发给这个进程的 SIGTERM 不起作用、Ctrl+C 也没有反应（例如一个跑过服务器的测试进程，`timeout` 结束不了它）。
- `app.run(register_sys_signals=False, single_process=True)` 在服务期间和停止期间都不动程序对 SIGINT 与 SIGTERM 的处理；原版这时忽略两者，只有 SIGKILL 能结束进程。程序没有自己的处理时：Ctrl+C 会运行停止阶段的 listener，然后 `app.run()` 抛出 `KeyboardInterrupt`；SIGTERM 立即结束进程，不运行它们。这样的服务器也可以在主线程以外的线程里运行。
- 应用自己 fork 出来的进程（multiprocessing 的启动方式 `fork`，即 Python 3.14 之前 Linux 上的默认方式，或 `os.fork()`），收到 fork 它的进程发来的 SIGTERM 或 SIGINT 就会结束，例如 `Process.terminate()`。原版里，服务器运行之后才启动的这种进程会忽略它；Python 退出时 multiprocessing 会等待它的 daemon 进程，服务因此永远不会结束。Ctrl+C 与 systemd 停止服务的信号会发到服务的每一个进程，不会结束它：进程池会做完进行中的请求所需的工作。与没有服务器时一样，服务结束时 daemon 进程还没做完的工作会丢失；需要做完时，在 `before_server_stop` 监听器里 `join()` 它。这需要原生扩展（Linux 的 wheel 都有）；没有时，fork 出来的进程忽略这两个信号。
- worker 进程在主进程退出（包括被 SIGKILL）时收到 SIGTERM 而停止，不再成为无人管理、仍占着端口的孤儿进程（Linux；oldman 的 `_process_group` 检查仍可保留给其他子进程）。
- worker manager 结束服务时（worker 启动失败、关机时再收到信号等）只杀 worker 进程：原版对 worker 所在的进程组 `killpg`，而 worker 与主进程同组，主进程也随之被 SIGKILL，`main_process_stop` 监听器、套接字与 unix socket 文件的清理都不执行。现在主进程照常收尾，以退出码 1 结束；自成进程组的 worker 仍连同其进程组一起杀掉。
- `Authorization` 的认证方案取头部第一个词、不分大小写比较，不再按子字符串匹配：`request.token` 只认 `Bearer` / `Token`，其他方案（如 `Basic`）得到 None，不再返回整个头部；`request.credentials` 的 Basic 密码可以含冒号，非法 base64 视为没有凭据（oldman 的 `bearer_credential`、`basic_credentials`；只接受 Bearer 时用 `parse_credentials(header, ("Bearer",))` 并检查返回的方案）。不带方案的单个令牌仍按令牌处理；只有方案名、没有凭据（`Authorization: Bearer`）时没有令牌（`token` 为 None，原版是空字符串）；方案与凭据之间的任意空白（如 Tab）都算分隔。
- 响应中间件抛出的异常与 handler 抛出的一样交给错误处理器，送出错误处理器的响应，这个响应不再经过响应中间件；原版只记一条日志、照样送出原响应（oldman session 的 `save_session` 为此自己把响应换成 500，切换后直接抛出即可）。流式响应在 `request.respond()` 处抛出，handler 不拦截时同样交给错误处理器；拦截之后可以改回别的响应（它不再经过响应中间件）。送错误响应时（包括错误处理器自己调用 `request.respond()`）响应中间件再出错，仍只记日志、照送错误响应（与原版相同）。
- 分块请求体按 RFC 9112 解析：块长度只能是十六进制数字（原版也接受 `0x5`、带空白的长度），块数据后必须是 CRLF（原版不检查这两个字节），块长度行（含扩展）最长 64 字节、扩展里不能有控制字符（原版只在这一行还没收完时限长，扩展内容不看），否则 400，与原生主机相同。HTTP/1.0 请求带 `Transfer-Encoding`（RFC 9112 6.1）或请求有多个 `Host`（RFC 9112 3.2）时 400；缺 `Host` 的 HTTP/1.1 请求仍照原版接受。
- `content_type=None` 的响应不发送 `Content-Type`，不再发送字面值 `None`（oldman 代理里的默认值）。
- `request.form` 包含 urlencoded 表单里的空字段，与 multipart 表单一致：用户清空的字段是 `""`。原版 Sanic 丢掉空字段，因此分不清字段是空的还是表单里没有。迁移时检查：字段为空时 `int(request.form.get("age", 0))` 会出错；`tag=&tag=a` 时 `get("tag")` 给出第一个值，现在是 `""`。用表单的内容类型发送的 JSON（`curl -d '{"a": 1}'` 就是这样）现在得到有一个空字段的表单：如果 handler 在 `request.form` 为空时才读 `request.json`，要改为看内容类型。`FORM_KEEP_BLANK_VALUES = False` 恢复为丢掉（见[配置](configuration.md#表单)）；`request.args` 与原版 Sanic 一样不包含空的网址参数。
- `await app.dispatch(...)` 在后台运行的信号处理函数会运行到结束。服务器停止时，它们可以在 `GRACEFUL_SHUTDOWN_TIMEOUT` 之内做完，之后才执行 `after_server_stop` 监听器；超过时间的被取消，日志里有它们的名称。只有在 `after_server_stop` 里派发的，服务器不再等待。原版 Sanic 没有任何地方引用它们：服务器停止时做到哪里就断在哪里，服务运行期间也可能被垃圾回收中途结束。留下的只有 asyncio 的一行 `Task was destroyed but it is pending!`，没有写明是哪个处理函数。
- `app.event()` 能等待 `dispatch()` 能发出的任何事件：对带参数注册的信号（`shop.order.<status>`），可以等具体的值（`app.event("shop.order.paid")`，只在这个值发出时完成），也可以照旧写 `*`。原版按名字精确查找，等具体的值抛 `NotFound`；开着 `EVENT_AUTOREGISTER` 时还会另登记一个同名的无参数信号，之后派发这个事件时带参数的处理函数拿不到参数（`TypeError`）。
- 再注册另一个同名的蓝图时抛 `OldmanServerException`（原版用 `assert` 检查，`python -O` 下这个检查消失，第二个蓝图被悄悄接受；抛出的也不是框架的异常）。
- 静态文件的 `Range` 按 RFC 9110 求值：结束位置超出文件时截到末尾，后缀长于文件时取整个文件，起点不小于文件长度或空的后缀（`bytes=-0`）回 416（带 `Content-Range: bytes */长度`）；不认识的单位与多段范围忽略 `Range`、回 200 和整个文件；支持 `If-Range`（与 `Last-Modified` 比较，不匹配时回整个文件）。原版只拆语法、不与文件长度比较：越界的范围回 206 却送出不足或零字节，后缀长于文件时 500，不认识的单位与合法的多段范围回 416，`If-Range` 被忽略。
- 静态路由按路径是什么来回答，GET 与 HEAD 相同：不存在回 404；目录交给目录处理器，没有索引文件（或没有设 `index`）时回 404；服务器没有权限读取的文件回 403，并在 `oldman_server.error` 记一条 WARNING。原版靠打开文件时的异常来猜：没有 `index` 的目录抛 `IsADirectoryError`（500 加 traceback），HEAD 同一个目录却回 200，读不了的文件被当成目录。要给目录别的回答，用 `DirectoryHandler` 的子类（`directory_handler=`），不再靠接住 `IsADirectoryError`。
- 目录的 `index` 文件与它自己的网址遵守同一条规则：经符号链接指到静态目录之外的，回 404（接着试 `index` 里的下一个名字），除非 `follow_external_symlink_files`（目录是链接时为 `follow_external_symlink_dirs`）准许；原版不管这两项设置，都会送出。名字本身就指到外面的（`index="../shared/index.html"`）要设 `follow_external_symlink_dirs=True`。请求方已有这个文件时按文件自己的修改时间回 304（`use_modified_since=False` 时不回）。自己建的 `DirectoryHandler` 用参数接受这三项设置，与 `index` 相同。原版按目录的修改时间判断，索引文件在原处改过之后仍回 304。
- 蓝图有 `url_prefix`（或所在的蓝图组有）时，它的静态路由的 `index` 也有效；原版对其中每个目录都回 404。前缀或给 `app.static()` 的路径可以带参数（`/<tenant>`），任何值得到的文件都相同；原版对其下的每个请求都回 500，参数与某项设置同名时（如 `<content_type>`）则取代那项设置。
- `ext` 参数的扩展名与文件名类型的限定参与匹配：不满足的请求接着匹配同一位置的其他路由，都不匹配才 404，它的消息带上请求的路径；只在限定上不同的 `ext` 路由可以同时注册。原版在选定路由之后才检查，不满足时直接 404（消息里的路径是 None），不试其他路由，限定不同的两个 `ext` 路由也注册不了（RouteExists）。一条路由有两个 `ext` 参数时，各用各的限定；原版的第二个用第一个的限定。
- 路由的 `unquote=True` 只解码这个路由自己的参数值：原版把它记在多个路由共用的匹配节点上，之后注册的其他动态路由的参数也被解码（结果取决于注册顺序），`unquote` 与 `ext` 参数同时出现时回 500；正则参数在原版里不解码，现在同样解码。匹配仍在原始的路径段上进行。
- 与 `<name:path>` 写在同一条路由里的其他参数按声明的类型给出：`/u/<id:int>/<rest:path>` 的 `id` 是 `int`；`ext` 参数给出文件名与扩展名，它的限定参与匹配；正则里带组的类型（例如 `ymd`）得到整个值，注册的类型的正则只针对这个值，标志也有效（同一条路由里有两个可能跨段的参数，即 `<name:path>` 或正则参数时除外：这时它只是整条路由正则的一部分，中间的 `$` 与原版一样指整个路径的结尾）。原版给出字符串，有开头相同的其他路由时则是按那条路由的类型转换的值（`<name>` 可能得到 `int`）；带一个组的类型只得到组里的内容，带多个组的（包括 `ymd`）不能这样用，标志被丢掉，正则中间的 `$` 指整个路径的结尾。路径相同、方法不同的正则路由或 `<name:path>` 路由可以给参数取不同的名称：原版一律按其中一条的名称传参，另一条的 handler 收到不认识的参数。
- 每个注册的参数类型都执行自己的函数：原版里，两个类型的函数同名（`__name__`）时都执行最后注册的那个；函数是 lambda 时应用无法启动。
- 含 `<name:path>` 的路由，固定文字里的点只匹配点：`/v1.0/<rest:path>` 不回答 `/v1x0/a`。原版的点匹配任意字符。
- 服务运行中加入的路由（在 `app.amend()` 里）对已经请求过的 URL 同样生效，`url_for()` 也能按之前查过的名称找到它：原版对已经匹配过的 URL 一直沿用原来的路由，`url_for()` 之前没有找到的名称之后也找不到。它的 `cors=` 规则从加入时起生效，其他路由的规则不变；`CORS_*` 设置则不能再改（见[配置](configuration.md#cors)）。`app.amend()` 的代码块抛出异常时，应用继续服务，此前已经做的改动保留；原版从此对所有请求都回 500。
- 设了 `strict_slashes` 的路由，路径结尾多一个斜线时不论什么方法都不存在：只有 `POST /page` 时，`GET /page/` 与 `POST /page/` 一样是 404。原版对前者回 405。
- 路由不再回答比它长的路径：注册了 `/<a>/x`、`/<a>/y`、`/<a>/<b>` 与 `/<a>/<b>/end` 时，原版把 `/1/y/other` 交给 `/<a>/y` 的处理函数，而不是接着试其他路由、都不匹配时回 404。`/` 路由带 `strict_slashes` 时，请求 `//` 回 404，不再是 500。
- 没有路由符合的长 URL，只要与 `<name:path>` 写在同一条路由里的参数都是内置类型，拒绝它的时间就与长度成正比：8,000 个字符最多几毫秒，HEAD 请求最多约 20 毫秒。原版里，含两个 `<name:path>` 的路由所需时间与长度的平方成正比（8,000 个字符约 0.6 秒），含三个的与立方成正比（1,500 个字符约 10 秒），这段时间事件循环停住；结尾有 2,000 个斜线的 URL，没有路由符合时，不论应用有哪些路由，都在约 0.3 秒后回 500。与 `<name:path>`、或与另一个可能跨段的参数写在同一条路由里的正则参数或注册类型，仍和原版一样在每个位置都试一次：8,000 个字符最多约 0.7 秒；一条路由里有三个可能跨段的参数时，2,000 个字符约 14 秒；在 asyncio 服务器上，HEAD 请求是它的数倍。任何人都能发请求的服务应避免这样的路由。
- `file_stream()` 带 Range 时按剩余量读取：范围大于 `chunk_size` 又不是它的整数倍时，原版最后一次多读多发，送出的字节超过 `Content-Range` 声明的范围。两种服务器相同。
- 类视图里某个方法的 `@stream` 只管那个方法，`stream=True` 只管写它的那条路由。原版里只要有一个这样的方法，视图的每个方法拿到的 `request.body` 都是空的，也没有大小限制；同一个 handler 登记在两个网址、只有一个写 `stream=True` 时，两个都变成流式。（`stream=True` 不再给 handler 设 `is_stream`：要知道就看 `route.extra.stream`，这样的视图是那些方法的集合。）
- 蓝图注册之后再加入的路由、静态文件、中间件、异常处理器、监听器与信号，与注册之前定义的一样：按每一次注册的参数（直接注册时给的前缀与版本，所在蓝图组的前缀、版本与 `name_prefix`）加入应用，蓝图（及其所在组）的中间件与异常处理器同样作用于它们；同一个蓝图经几个组注册时，它的中间件作用于每一次注册的路由。原版在这时按蓝图自己的参数整个重新注册：经蓝图组注册的蓝图在启动时报路由重名，直接注册的则让后加的路由不经过蓝图的中间件（如认证）。应用开始服务之后再往已注册的蓝图里加入任何东西，抛 `OldmanServerException`。
- 蓝图的 `on_request()`、`on_response()`、`middleware()` 以及注册监听器的方法接受任何可以调用的东西：方法（`bp.on_request(auth.check)`）、`functools.partial`、有 `__call__` 的对象，以及另一个这类装饰器的返回值。原版对前三种不注册也不报错，直到有蓝图通过同一类方法（中间件或监听器）得到过一个普通函数为止；这样交给它的权限检查会不会运行，取决于在它之前注册过什么。
- 蓝图组的装饰器（`on_request()`、`on_response()`、`middleware()`、`exception()`）返回函数本身，因此上面可以再写别的装饰器，例如 `@one.on_request` 写在 `@group.on_request` 上面。原版返回 None，写在上面的那个不起作用。
- `Blueprint.copy()` 不改变原来的蓝图。原版里，蓝图被拷贝之后会丢失 `allow_route_overwrite`；`ctx` 上有锁的蓝图完全不能拷贝。这里只有加上 `with_ctx=True`，或者一起拷贝的对象引用了 `ctx` 时才拷贝它；否则副本的 `ctx` 从一开始就是空的，注册副本时也是。与原版相同的是：处理函数是方法时，其对象会一起拷贝，副本的处理函数用的是自己的那个对象。
- 蓝图的路由按加入的顺序注册，静态路由随后也按加入的顺序注册；优先级相同的信号处理函数同样按这个顺序运行。原版把它们存放在集合里，每次启动的顺序都不同：蓝图里有两条路由都符合同一个 URL 时（`/<folder:path>/raw` 与 `/<folder:path>/<name>`），一个 worker 可能选中前一条，另一个 worker 选中后一条。
- 错误处理函数不论是普通函数还是协程，规则相同：返回响应就送出它；返回 None 时退回默认错误页（它已用 `request.respond()` 自己回应时除外）；抛出框架异常时按那个异常生成默认错误页；抛出其他异常时记一条错误日志，回 500 “An error occurred while handling an error”。`ErrorHandler.default()` 可以是协程，总会被 await。原版只在普通函数返回 None 时退回默认错误页（协程得到 “Invalid response type None” 的错误页），只对协程抛出的框架异常生成相应的错误页（普通函数得到 500），处理函数抛出框架异常时也不 await 协程的 `default()`。
- `file_stream()` 的响应在响应中间件里读 `body` 得到 None（内容在送出时才读出），读 `processed_headers` 得到它将要送出的响应头；原版两者都抛 `AttributeError`。
- 响应辅助函数（`text()`、`html()`、`json()`、`raw()`、`redirect()`、`empty()`、`file()`、`file_stream()`）、`ResponseStream` 与 `request.respond()` 的 `headers` 接受任何 Mapping（包括只读的与 multidict，多值保留），并复制进响应自己的响应头，不改动调用方的对象。原版的 `redirect()` 把 `Location` 写进调用方传入的字典（传只读 Mapping 时抛 `TypeError`，重复使用同一个字典时 `Location` 留在里面），`file()`、`file_stream()` 同样往里写 `Last-Modified`、`Cache-Control` 等，`ResponseStream` 直接使用传入的 `Header` 对象。
- `redirect()` 把网址里的空格写成 `%20`。原版写成 `+`，而 `+` 只在查询字符串里表示空格：`redirect("/meeting notes")` 会转到 `/meeting+notes`。
- `url_for()` 把路径参数的值里的 `?`、`#` 写成 `%3F`、`%23`；原版里它们会截断路径。其他字符与原版一样照原样写，静态路由的 `filename` 也是（`app.css?v=3`）。值里的反斜杠、名字是另一个参数名开头的参数（`<x>/<xy>`）也都写得正确。应用或蓝图的名字里含 `static` 时，`url_for("static", name=...)` 也找得到路由；原版把名字里所有的 `static` 都换掉，抛 `URLBuildError`。
- `request.accept.match()` 不会返回请求方用 `q=0` 拒绝的类型：`Accept: */*, application/json;q=0` 时不会是 JSON，错误页也一样。原版只看 `*/*`。
- `JSONResponse.set_body(body, **options)` 把选项传给编码函数，与建立响应时的选项合并，同名的以这次的为准；原版不同时给 `dumps` 就忽略它们。编码函数不认识的选项（例如默认的编码函数不认识 `indent`）会报错，与建立响应时相同。内容无法编码时，响应保持原样。
- `file_stream()` 发送文本文件时，`Content-Type` 带 `; charset=utf-8`，与 `file()` 相同；原版在这里不写字符集，由浏览器猜测。
- `validate_file()` 把没有 `GMT` 的 `If-Modified-Since` 当作 UTC，HTTP 里的时间都是 UTC；静态文件的 `If-Range` 相同。原版当作服务器的当地时间：时区与 UTC 差几小时，就有几小时里对改过的文件回 304，或把没改过的文件再发一次。（不带时区的 `last_modified` 是当地时间，与 `file()` 和原版相同。）`datetime` 里不满一秒的部分不计，`Last-Modified` 里没有它；原版会把没改过的文件再发一次。
- cookie 的 `expires` 带时区时换算成 UTC；原版写的是当地时间，却标成 GMT。不带时区的当作 UTC，与原版相同。
- `response.delete_cookie()` 多了 `secure` 和 `samesite` 两个参数，`response.cookies.delete_cookie()` 多了 `samesite`。经 HTTP 发出的带 `Secure` 的删除，以及跨站请求（页面跳转除外）的响应里不带 `SameSite=None` 的删除，浏览器都不理会，所以删除时要用设置 cookie 时的值。带 `Partitioned` 的 cookie 要用 `add_cookie()` 加 `max_age=0` 和 `partitioned=True` 删除。默认值与原版相同：带 `Secure`，不带 `SameSite`。
- 同一进程里再次运行应用（再次 `app.run()`，或测试客户端的每次调用）时，debug 模式与自动重载按这一次的参数设定，不沿用上一次运行的；同一次运行里再加监听地址的 `prepare()` 仍只能把它们打开。原版在第一次以 debug 运行之后，之后的运行一直是 debug。
- `app.add_task()` 收到的可等待对象只要不是 Task（包括 `asyncio.gather()` 返回的 future），都放进一个 Task，并返回这个 Task。原版把有名称的 future 原样登记，`app.stop()` 随后抛出 `AttributeError`，服务器停不下来。
- 监听器、`app.add_task()` 的可调用对象与主进程事件按签名决定传几个参数，不再先调用一次、遇到 `TypeError` 再换参数调用：函数体里抛出的 `TypeError` 照常传出，函数不会被执行两次（原版会再以 `(app, loop)` 调用一次，并记一条误导的“loop 参数已弃用”警告）。
- 应用使用多个地址时（多次调用 `app.prepare()`），服务器停止前会处理完每个地址上正在进行的请求，最多等 `GRACEFUL_SHUTDOWN_TIMEOUT`。原版只处理第一个地址的，其他地址上的请求得不到响应。
- `port=0` 使用由系统选的端口，与其他服务器相同；原版当成 8000。绑定之后日志会写出实际的地址（`MyApp listens on http://127.0.0.1:40123`），从 `before_server_start` 起 `app.serve_location` 也是它。`app.create_server()` 之后，`app.serve_location` 是那个服务器的地址；原版不论端口都是 `http://<unknown>`。
- 在 Windows 上，别的程序正在使用的地址，服务器不会在上面启动；原版也会启动，连接由两者中的任意一个收到。
- 在 Windows 上，有 worker 进程的服务与在 Linux 上一样停止：按 Ctrl+C、调用 `app.stop()` 与 `app.m.restart()`，以及 `auto_reload` 每次重载时，worker 会处理完正在进行的请求，执行 `before_server_stop` 与 `after_server_stop`，负责重载的进程会执行 `reload_process_stop`。原版的主进程直接结束它们，这些都不会发生（Sanic issue 2783、2860）。第二次按 Ctrl+C 会立即结束 worker。`app.manager.manage()` 的进程在 Windows 上仍然直接被结束。
- 在 Windows 上，各 worker 进程轮流接受连接。在原版 Sanic 中，一条新连接会唤醒所有 worker，慢了一步的 worker 的事件循环可能就此停住，直到下一条连接到来；在此期间它正在处理的请求也全部停住。
- 停止的时限（`GRACEFUL_SHUTDOWN_TIMEOUT`）到时，正在发送流式响应的 handler 先被取消，之后才关闭它的连接，最多等它一秒：它在 `finally` 里发送的内容（例如响应的结尾）还能送到。原版先关闭连接，那里的 `send()` 抛出 `AttributeError`。两种服务器行为相同。
- 一次 `app.run()` 带多个应用、又有 worker 进程时，每个应用在 worker 里都有主进程给它设的东西：调试模式、`access_log`、`noisy_exceptions` 与 `shared_ctx`。原版在 worker 重新导入程序时（启动方式为 `spawn` 或 `forkserver`）只有第一个应用有：其他的以生产模式运行，`shared_ctx` 是空的。
- `app.add_task()` 的行为与应用的启动方式无关：用 `app.create_server()` 启动时，任务同样可以有名称，在请求 handler 里加的任务会运行，`app.loop` 也能取得事件循环。原版在这种情况下给名称会抛 `RuntimeError`；不带名称的任务留给下一次启动，而下一次启动不会来，也没有任何提示。
- `app.add_task()` 的任务结束之前，应用一直引用它。原版中没有名称的任务可能在等待时被 Python 的垃圾回收收走，就此消失。
- 应用运行之前把同一个函数交给 `app.add_task()` 两次，会运行两次（原版运行四次）。`app.run_delayed_task()`、`app.dispatch_delayed_tasks()` 与它们使用的 `sanic.delayed_task.*` 信号已移除。
- 用一个仍在运行的任务的名称再次调用 `app.add_task()`：名称归新任务，与原版相同；此外记一条警告（每个名称只记一次），先前的任务在服务器停止时与其他任务一起取消。已经结束的有名称任务，`app.get_task()` 只找得到最近的；满 1,000 个时自动执行 `app.purge_tasks()`（原版在有人调用它之前全部保留）。
- 服务器停止、启动失败或启动被中断时，`app.add_task()` 的任务只取消一次，事件循环继续运行到它们结束（包括 `finally` 与 `except CancelledError` 里的清理），之后才执行 `after_server_stop`；最多等 `GRACEFUL_SHUTDOWN_TIMEOUT`，到时仍在运行的不再等待，记一条警告。同一进程里其他应用的任务也这样结束。有名称的在停止一开始就取消，其余的在最后一个请求之后取消。原版不理会没有名称的任务，它们的 `finally` 不会执行；有名称的在停止时会再取消一次，等待时又不运行事件循环：任务的清理只要有 await，进程就无法结束，并占满一个 CPU；启动失败或被中断时则不等它们。`app.shutdown_tasks()` 只负责取消，参数不起作用。
- 取消 `await app.create_server()` 会结束启动，服务器已经开启时把它关闭。原版 Sanic 的启动会在没有调用者的情况下继续，服务器一直监听到事件循环关闭。
- WebSocket 的接收按消息到达的顺序进行，连接结束（正常关闭或断开）排在已收到的消息之后：`recv()` 与 `async for` 先交出关闭前收到的每一条消息，之后 `recv()` 抛 `ConnectionClosedOK`（正常关闭：`async for` 随之结束，循环之后的代码照常执行，并派发 `websocket.handler.after`）或 `ConnectionClosedError`（断开或协议错误）。两者同时也是 `WebsocketClosed`（`oldman_server.exceptions`），即 `send()` 在已关闭的连接上抛出的异常：连接结束不论从哪里发现，一个 `except WebsocketClosed` 都能接到。`except OldmanServerException` 也会接到它：如果循环里用它包住 `recv()`，以便在错误的消息之后继续，就要在它之前用 `except WebsocketClosed` 离开循环，否则循环不会结束，并一直占用将近一个 CPU 核。`recv()` 超时或被取消（`asyncio.wait_for`）不丢消息，之后照常可用。连接结束时，handler 正在等消息或还有没读的消息，就由 `recv()` 得知；没有人在读、也没有剩下的消息时，handler 立即被取消，与请求方断开时的请求 handler 相同。由另一个任务读取时，得知结束的是那个任务：它结束之后，handler 还有 `WEBSOCKET_HANDLER_GRACE` 秒（默认 10；`None` 或 `0` 不限）可以做完，之后被取消。之后 `send()` 遇到已关闭的连接（`WebsocketClosed`）按请求方离开处理，不派发 `websocket.handler.exception`。原版以取消等待中的 `recv()` 表示对方关闭：`async for` 抛 `CancelledError`，关闭前已到的消息可能丢掉，不派发 `websocket.handler.after`，`asyncio.wait_for(ws.recv(), t)` 超时一次之后每次 `recv()` 都抛 `ServerError`。两种服务器相同。
- 连接切换成 WebSocket 之后，不再向它写出 HTTP 响应。`request.respond()` 抛 `RuntimeError`（“Response already started”）。`websocket.handler.before` 或 `websocket.handler.exception` 信号的处理函数抛出的异常记入日志，并派发 `http.lifecycle.exception`；不为它调用错误处理函数，连接随之关闭，`before` 信号之后的关闭码是 1001，`exception` 信号之后是 1011。原版 Sanic 把这个响应，或这类异常的错误页，作为 HTTP 字节写在 WebSocket 的帧之间。两种服务器相同。
- WebSocket handler 出错时，连接以 1011（internal error）关闭，客户端可以把它与正常结束区分开。关闭原因为空；异常记入日志，并交给 `websocket.handler.exception`。应用自己已经关闭的连接保留它的关闭码，被取消的 handler 以 1000 结束。客户端还在时，handler 自己的连接（如代理到上游的连接）断开算作 handler 出错。测试中，`mimic` 用 `recv()` 等待关闭时，handler 出错会让它得到 `ConnectionClosedError`，测试客户端的调用随之抛出（`app.test_client` 包在 `ValueError` 里）。原版 Sanic 一律以 1000 关闭。两种服务器相同。
- 服务器停止时会取消 WebSocket handler，在这之后才来建立 WebSocket 的客户端得到 503（Service Unavailable），可以重新连接到别的进程。原版会接受这样的连接，但没有任何代码结束它的 handler，停止因此用满 `GRACEFUL_SHUTDOWN_TIMEOUT`。两种服务器相同。
- `Connection` 头按选项列表解析，可以分在几个字段里：只有 `close` 选项才结束连接（HTTP/1.0 则是没有 `keep-alive` 选项时）。原版把整个值与 `keep-alive` 比较，`Connection: Upgrade`、`keep-alive, Upgrade`（Firefox 发的就是这个）、`TE` 都会让连接断开，有多个字段时只看最后一个。两种服务器相同。
- `shared_ctx` 只能在 `main_process_start` 里设置：worker 进程（以及单进程运行开始服务之后）给它赋值会抛 `RuntimeError`，提示改用 `app.ctx`。原版有上锁的代码，但判断“是不是 worker”时 worker 还没设好，锁从未生效，worker 里放入的对象只留在那个 worker、没有任何提示。
- `main_process_stop` 按注册的倒序执行，与其他停止事件相同（先建立的资源最后释放）；原版按注册顺序（它准备的倒序列表从未被用到）。
- worker manager 用 SIGTERM 停止服务进程（停止服务、重启、缩减）与自动重载的进程，原版用 SIGINT：还在导入模块、尚未装好信号处理的 worker 因此安静结束，不再在导入的那一行抛 `KeyboardInterrupt`、打印回溯；装好之后两个信号的处理相同。`app.manager.manage()` 启动的进程仍收 SIGINT（`KeyboardInterrupt`），启动方式是 `fork` 时也一样。
- `app.m.restart()` 换下的、`app.m.scale()` 减掉的 worker 进程，结束后就被回收；原版会留下僵尸进程，直到主进程再启动别的进程。
- 没有被要求停止就结束的服务 worker（被杀掉、崩溃、`os._exit()`、单独收到停止信号）由主进程补上，见[部署](deployment.md#worker-意外结束时)。原版从此少一个 worker，日志里也没有任何消息（Sanic issue 3062）；只有一个 worker 时主进程仍在，连接一直等不到回答。
- `RESPONSE_TIMEOUT` 只计到响应开始（流式响应的第一次发送）为止，之后不再计时；原版在两次发送之间计时，慢慢发送的流式响应（如 SSE）会被切断。请求方不接收响应时，一次写出等待超过 `KEEP_ALIVE_TIMEOUT` + `GRACEFUL_TCP_CLOSE_TIMEOUT` 就断开连接，handler 像请求方断开时一样被取消；原版的 asyncio 服务器没有这个期限。两种服务器相同。
- `RESPONSE_TIMEOUT = 0`（或 `None`）表示不限（见[配置](configuration.md#框架的设置)）。原版设为 `0` 时，运行超过约 0.1 秒的 handler 都以 503 结束；设为 `None` 时，连接的计时器抛 `TypeError`，这条连接的各项超时都不再生效（Sanic issue 2489）。
- asyncio 服务器上，读得慢的请求方也能收到完整的响应：请求方取走之后响应才算结束，每取走 1 MiB，写出的期限（`KEEP_ALIVE_TIMEOUT` + `GRACEFUL_TCP_CLOSE_TIMEOUT`）就重新计算（原生主机上，完整的响应正文每 1 MiB 重新计算，流式响应的每一段各有一个期限）。Windows 的系统把每次写出整块收下，不告知请求方读取了多少。因此期限只用于等待前一次写出的那些写出，一次写完的响应不会因期限被切断，`KEEP_ALIVE_TIMEOUT` 从系统收下响应时开始计算。原版写完就算响应结束：还在接收的请求方，连接会在 `KEEP_ALIVE_TIMEOUT` 之后被当作闲置切断；带 `Connection: close` 时，在最后一次写出的 5 秒后切断。
- `KEEP_ALIVE_TIMEOUT = 0` 时，连接等待请求满 0.1 秒就关闭，两种服务器相同（最短就是这么久，`REQUEST_TIMEOUT` 也是）。原版在连接建立时就关闭它：使用 uvloop 时，与连接同时到达的请求仍有回答，稍晚一点的就没有；使用 asyncio 的事件循环时都没有回答。
- 停止服务时，也等待由 `app.m.scale()` 移除、还在完成请求的 worker 进程，期限与其他 worker 相同，过后结束它；第二次停止信号立即结束它。`app.m.workers` 里这个 worker 的状态保留到它结束为止。原版的状态一直留着，停止有时因此多等 10 秒（“Worker shutdown timed out”）。
- 静态文件（`app.static`）回答 HEAD 时送出与 GET 相同的响应头（`Content-Length`、`Cache-Control` 等），只是不带正文；原版另走一条分支，`Content-Length` 为 0（设了 `use_content_range` 时除外）、没有 `Cache-Control`。

- 配置：`Config` 子类上大写的类属性是默认设置（与 `update_config(类)` 读类的规则相同），`get()`、迭代与原生主机都读得到，环境变量与之后的赋值覆盖它；原版里它只对属性读有效，赋值改不动、`get()` 读不到（原生主机的设置因此被忽略）。`Config(defaults=...)` 里带 setter 的设置（`FALLBACK_ERROR_FORMAT`）照常生效。传给 `OldmanServer(ctx=...)` 的上下文对象即使为空（如空的 dict 子类）也照用，不再被换成 `SimpleNamespace`。`PROXIES_COUNT` 在服务器启动时检查（None 或非负整数，否则 `ValueError`），不再在请求时用 assert 检查。

- 每个监听器装饰器都可以直接带 `priority`（如 `@app.after_server_stop(priority=10)`）；原版只有 `before_server_start` 可以，其余的抛 `TypeError`。
- `oldman_server.log.LOGGING_CONFIG_DEFAULTS` 是纯数据：处理器的流写成 `"ext://sys.stdout"` / `"ext://sys.stderr"`，在应用配置时才解析（替换过的 `sys.stdout` 也跟着用），可以 `copy.deepcopy` 一份再改后传给 `log_config=`；原版放的是导入时的流对象，复制会失败。

## 经原生主机时

- `request.headers` 是 `NativeHeaders`：`[]`、`get`、`getone`、`getall`、`in` 与属性访问（`headers.content_type`）直接查原生请求；迭代、`items()`、`len()`、`==`、`copy()` 与修改在第一次用到时建一个 `Header`，之后都在它上面进行，结果与 `Header` 相同。它是 `multidict.MultiMapping`（也是 `Mapping`），但不是 `CIMultiDict`：`isinstance(request.headers, CIMultiDict)` 为 False。只给 `Request` 增加内容的 `request_class` 也是这样（见[原生主机](native-host.md#快速路径)）；改变了 `Request` 的则是 `Header`。
- 请求行之前的空行按 RFC 9112 跳过，计入请求头上限（`REQUEST_MAX_HEADER_SIZE` 等），超出回 413；原版对任何前导空行都回 400。
- 路由在 C++ 里查找，结果与 Python 路由器相同（见[路由](native-host.md#路由)）。应用注册的参数类型，它的函数只在路径可能符合的路由上调用，Python 路由器则可能也为其他路由调用；因此抛出 `ValueError` 以外异常的函数会让更少的请求失败。
- `request.head`、`raw_headers`、`request_line` 由解析出的请求行与字段重建（冒号后一个空格、值已去掉两端空白、名字保留请求方的大小写），不是请求方发来的原始字节。
- `file()`（`app.static` 也用它）回应 128 KiB 以上的文件时，文件内容不读进 Python：handler 里只打开文件（打不开时照原版在 handler 里抛出），送出响应时由原生主机从文件读出、直接写入连接。响应中间件看到的 `response.body` 是 None；中间件设了别的 body，就送出那个 body。`Content-Length` 是打开时的文件大小，之后文件变短的话，连接在已送出的数据之后关闭。这种响应不受 `NATIVE_MAX_RESPONSE_SIZE` 限制。更小的文件与 asyncio 服务器照旧把文件读进 `response.body`。
- 响应头最多 128 个字段、合计约 8 KiB，超出时交给错误处理器（500）；asyncio 服务器没有这个上限（放在 nginx 之后时，nginx 默认的 `proxy_buffer_size` 也只容纳 4 或 8 KiB 的上游响应头）。
- 不派发 `http.lifecycle.begin`、`http.lifecycle.read_head`、`http.lifecycle.read_body`、`http.lifecycle.send`、`http.lifecycle.complete` 这五个连接与收发层面的信号，只有 asyncio 服务器派发；其余 `http.*` 信号在相同的时点派发。
- `request.protocol` 是原生连接的替身：提供 `state`、`version`、`conn_info`，不是 `HttpProtocol` 实例。
- 原生服务的默认运行没有 worker manager，所以没有 `app.m`（multiplexer）。这与原版 `single_process=True` 相同。
- 原生 WebSocket 不构造 `WebSocketProtocol`，但同样由 `WebsocketImplProtocol` 处理，`WEBSOCKET_*` 设置照样生效。
- 设了 `NATIVE_SHARDS` 时，`fast=True` 启动 CPU 数 ÷ (1 + `NATIVE_SHARDS`) 个 worker，而不是每个 CPU 一个：每个这样的原生 worker 要占一组 CPU。不设时与原版一样每个 CPU 一个（同线程模式）。
- 原生 worker 运行事件循环的线程与 shard 线程默认各自固定在一部分 CPU 上，应用创建的线程与启动的子进程不受限制（见 [CPU 分配](native-host.md#cpu-分配)）。原版不设置 CPU 亲和性。
- 同线程模式下，handler 占着线程期间到达的请求，等它做完才读取，那时才计入 `NATIVE_MAX_REQUESTS`，因此会正常处理；有 shard 线程时，这期间超出上限的请求会直接收到 503。原版 Sanic 没有这个上限。
- `app.create_server()` 创建后即开始服务：`asyncio_server_kwargs`（如 `start_serving=False`）只用于 asyncio 服务器。
- 原生主机开始服务时把垃圾回收的第一个阈值调到 10000（`NATIVE_GC_THRESHOLD`，只在进程仍是 Python 的默认值时，见[配置](configuration.md#原生主机的设置)），对整个进程生效；原版不动垃圾回收。
- 关机时被截断的请求不另记 `Request: ... stopped. Transport is closed.` 日志（asyncio 服务器会记）。
- 带 `Expect: 100-continue` 的请求：请求体还没到时，原生主机在请求交给 Python 之前就回 `100 Continue`（请求体已随请求头到齐时不回，RFC 9110 允许）。原版在第一次读请求体时回；非 stream 路由在 handler 之前就读请求体，所以同样是立即回，只有 `stream=True` 且 handler 不读请求体就回应时，原版把 100 与响应一起发出。
- 请求头的 `REQUEST_TIMEOUT` 从请求的第一个字节起计，原版从最后一次收到数据起计：一个字节一个字节慢慢发请求头的客户端不能无限拖住连接。
- 请求体超过 `REQUEST_MAX_SIZE` 时（`stream=True` 的 handler 照常读完），这个请求的响应之后连接关闭；原版在 stream handler 读完请求体时保持 keep-alive。
- 优雅停止与原版一样先停止接受新连接、关闭空闲连接，但最近一秒内打开过或用过的连接除外：它的客户端可能正要发送请求，而连接被关闭时，客户端不会自动重发 POST（响应已经给出、只是还在发送剩余的请求体，不算在用）。这样的请求照常得到响应；没有请求到来的连接，空闲满一秒后关闭，所以停止可能比原版多用大约一秒（原版立刻关闭这些连接），仍受 `GRACEFUL_SHUTDOWN_TIMEOUT` 限制。服务的最后一个 worker 等待期间，新来的客户端可能先被系统接受、随后断开，以前则是直接被拒绝。自己用 `app.create_server()` 管理 asyncio 服务器时，`connection.close_if_idle()` 按同样的规则，在那之前返回 `False`。在 asyncio 自带的事件循环上（Windows、`USE_UVLOOP=False`），恰好在停止那一刻接受的连接仍可能得不到响应。忙的连接照常服务（已经送达的 pipelined 请求也服务），在 `GRACEFUL_SHUTDOWN_TIMEOUT` 内等在途请求结束、响应写完；不同的是忙的连接在最后一个响应之后关闭（响应带 `Connection: close`，asyncio 服务器也一样），原版则让它保持 keep-alive，到宽限期结束才断开。宽限期过后取消仍在运行的 handler，它们的请求不再得到任何回答、连接直接关闭（与 asyncio 服务器和原版相同；代理可把幂等请求改发给别的 worker），最多再等 1 秒：不理会取消、继续运行的 handler 被留下（记一条警告），服务器照常停止（原版关闭事件循环时同样不等它）。asyncio 服务器在 Python 3.12 起 asyncio 自带的事件循环上（Windows、`USE_UVLOOP=False`）也按这个顺序停止；原版在那里先等所有连接自己关闭（包括空闲的 keep-alive 连接）才开始这些步骤，停止可能一直等下去。
