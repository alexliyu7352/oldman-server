[English](../en/deployment.md) | 简体中文

# 部署

本包只服务明文 HTTP/1.1，TLS 由前端代理终止；进程由 systemd 或上层框架（如 oldman）的服务命令管理。

## worker 数

每个 worker 是一个进程，只有一个线程执行 Python 代码。应用的计算（业务逻辑、ORM、模板、序列化）都在这个线程上，能用上多少 CPU 由 worker 数决定。网络收发和 HTTP 解析只占很小一部分，不需要为它预留核。

| 情况 | 设置 |
|---|---|
| 服务独占一台机器 | `fast=True`（每个逻辑 CPU 一个 worker），或 `workers` 等于物理核数 |
| 同一台机器上还有数据库、任务队列等程序 | `workers` 等于留给本服务的核数 |
| 容器用 `--cpus` 等配额限制 CPU | `workers` 等于配额的核数。`fast=True` 按能看到的 CPU 数启动，不看配额 |
| 同一台机器上有多个没有 CPU 配额的容器 | 每个容器都设置 `NATIVE_CPU_AFFINITY = False`：它们互相看不到对方用了哪些核，见 [CPU 分配](native-host.md#cpu-分配) |
| 只能有一个进程（如状态保存在内存里） | `workers=1`，网络收发自动使用另外的核 |

- worker 数接近物理核数时，网络收发在各 worker 的 Python 线程上进行，不限制 CPU，每个核都能执行 Python。worker 较少时，空闲的核用于网络线程，见 [CPU 分配](native-host.md#cpu-分配)。那张表说明给定 worker 数时 CPU 如何分配，不是推荐的 worker 数。
- 内存占用和数据库连接数随 worker 数增加。每个 worker 有自己的连接池，总连接数是连接池大小乘以 worker 数。
- handler 里的阻塞调用（同步的数据库驱动、`requests` 等）会让同一个 worker 的其他请求一起等待。改用异步客户端，或放进 `asyncio.to_thread`。

## 用 systemd 管理

多 worker 的服务在 unit 里设 `KillMode=mixed`：停止时 SIGTERM 只发给主进程，由主进程按顺序停止各 worker、等它们收尾后退出；主进程退出之后（或 `TimeoutStopSec` 到期时），systemd 再以 SIGKILL 结束剩下的进程。默认的 `control-group` 同时向每个进程发 SIGTERM：worker 照样只停止一次、照常收尾，但 `app.manager.manage()` 启动的进程等也同时各自停止，不再由主进程按顺序安排。`TimeoutStopSec`（默认 90 秒）要大于主进程强制结束 worker 的期限，即 2 × `GRACEFUL_SHUTDOWN_TIMEOUT` + 5 秒。

用虚拟环境里的 Python 启动服务，例如 `ExecStart=/srv/myapp/.venv/bin/python app.py`，不要用 `uv run`。`uv run` 会留作父进程，并转发停止信号。在 `control-group` 下，一次停止会让主进程收到两次信号，第二次可能被当成要求立即结束：worker 被强制结束，处理中的请求中断，停止监听器不执行。

## worker 意外结束时

服务 worker 没有被要求停止就结束时，主进程启动一个新的进程补上：被杀掉（如内存不足时被系统杀掉）、崩溃、应用里调用了 `sys.exit()` 或 `os._exit()`、单独收到停止信号。补上的进程沿用原来的名字与 worker 编号，因此 CPU 与 `NATIVE_WORKER_LISTEN` 地址不变。`oldman_server.root` 记一条 WARNING，写明哪个 worker、进程号、信号或退出码，以及多久之后补：

```
Oldman-Server-0-0 [4711] ended unexpectedly (SIGKILL): its replacement starts in 0s
```

- 第一次立即补。补上的进程又结束，或启动不了（如 `before_server_start` 要连接的数据库不可用、内存不够再开一个进程），下一次隔 1 秒，再下一次 2 秒、4 秒，直到 30 秒；补上的进程服务满一分钟后重新算起。启动时卡住的，30 秒后被杀掉，按启动不了处理；之后几次最多再多等 30 秒。启动确实需要更久时，在 `app.run()` 之前调高这个限制：`WorkerManager.THRESHOLD = 600`（来自 `oldman_server.worker.manager`，单位 0.1 秒，服务启动时的限制也是它）。其间其他 worker 照常服务，主进程也不会退出。
- 不补的：`app.m.restart()`、`app.m.scale()`、自动重载、停止服务时结束的 worker；启动或重启时失败的 worker（如改动后的文件有语法错误）；`app.manager.manage()` 启动的进程；`zero_downtime=True` 的重启中新 worker 没能启动时，继续服务的旧 worker。
- `app.m.restart()` 或 `app.m.scale()` 启动的 worker 如果 30 秒内没有启动完成（`WorkerManager.THRESHOLD`，单位 0.1 秒），`oldman_server.error` 里有一条 ERROR，它之后仍可能启动完成。用 `zero_downtime=True` 重启时，在那之前不会停止旧 worker。新 worker 卡住或失败时，排除错误后再重启一次：`app.m.restart(zero_downtime=True)` 停止卡住的新 worker，旧 worker 保留到下一个启动完成；`app.m.restart()` 先停止这两个，新 worker 在等旧 worker 占用的东西时要用这种方式。新 worker 如果阻塞了自己的事件循环（没有 `await` 的调用一直不返回），就停不下来：要等那个调用返回，或者整个服务停止。
- 要永久减少一个 worker，用 `app.m.scale()`。`app.stop(terminate=False)` 只停止调用它的那个 worker，它会被补上。
- 单进程运行（`single_process=True`，或原生主机只有一个 worker）没有主进程来补，由 systemd 重启（`Restart=on-failure`）。

要让事件循环被阻塞而不再应答的 worker 也被替换，设 `WORKER_HEALTH_TIMEOUT`（见[配置](configuration.md#worker-存活监视)）。

## 放在 nginx 之后

多 worker 放在 nginx（或 OpenResty）之后时，推荐让每个 worker 另外监听自己的地址，由 nginx 按请求均衡：

```python
app.config.NATIVE_SERVER = True
app.config.NATIVE_WORKER_LISTEN = "/run/app/{n}.sock"   # worker 0 是 /run/app/0.sock，依次类推
app.config.TRUSTED_PROXIES = "unix"                     # 只信任经 unix socket 来的转发头
app.config.UNIX_SOCKET_MODE = 0o660                     # 只有服务的用户与同组（nginx）能连上
app.config.PROXIES_COUNT = 1
app.run(unix="/run/app/app.sock", workers=2)            # 运行本身的地址照常服务（健康检查、直接访问）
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

原因（OpenResty 1.31 实测）：新版 nginx 不写任何设置时也对上游用 HTTP/1.1 并复用连接，且优先取最近释放的空闲连接。负载不高时少数几条“热”连接承担大部分请求，所以只给 nginx 一个地址时，请求集中在这几条连接所在的 worker：约四成负载（2 万请求/秒，两个 worker 共约 5 万/秒的能力）时，较闲 worker 与较忙 worker 的请求比，TCP 地址最低 0.10，unix socket 最低 0.72，较忙 worker 的 Python 线程到 0.9 核；每个 worker 一个地址并用 `least_conn` 时为 0.97–1.0，两边各约 0.65 核。服务器只能决定连接落在哪个进程，决定不了 nginx 在已有连接上怎么分请求，所以要让 nginx 分别看待各 worker。

- `TRUSTED_PROXIES = "unix"` 信任所有能连上这些 socket 的进程。socket 的权限默认是 0o666，本机任何账号都能连上并伪造 `X-Forwarded-For`；所以同时设 `UNIX_SOCKET_MODE = 0o660`，并让 nginx 的用户属于服务进程的组（或把 socket 放在只有两者能进入的目录里）。
- 同机部署用 unix socket，省掉 loopback TCP 的开销；`NATIVE_WORKER_LISTEN` 也可以是 `"127.0.0.1:81{n:02d}"` 这样的 TCP 地址（8100、8101……）。
- worker 退出时删除自己的 socket 文件；重启的 worker 绑定同一地址。重启期间连接不上的那个地址被 nginx 暂时标记为失败（`max_fails`、`fail_timeout`，默认 1 次、10 秒），请求改走其他 worker。
- 上面的配置为了复用上游连接把 `Connection` 设为空，WebSocket 的升级请求因此到不了应用。要经 nginx 转发 WebSocket，在 `http` 块里加 `map $http_upgrade $connection_upgrade { default upgrade; '' ''; }`，并在 `location` 里设 `proxy_set_header Upgrade $http_upgrade;` 与 `proxy_set_header Connection $connection_upgrade;`：普通请求的 `Upgrade` 为空，`Connection` 仍为空，上游连接照样复用。
- worker 数改变时，nginx 的 `upstream` 要同时增减。
- 监听 socket 的 backlog 默认 2048：nginx 同时打开上百条上游连接时，unix socket 不会因队列满而让 nginx 回 502（原版 Sanic 的 100 会）。
- 原生主机（`NATIVE_SERVER`）时，TCP 监听 socket 不可继承（原版 Sanic 设为可继承）：应用经 exec 启动的程序（`os.system` 等）不会在服务器退出后还占着这个端口的监听，让客户端连上却没人应答。在经 multiprocessing 收到这个 socket 的 worker 进程里、用 `app.create_server()` 时也是如此；unix socket 在两边都不可继承。
