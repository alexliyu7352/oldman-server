# oldman-server

[English](https://github.com/alexliyu7352/oldman-server/blob/main/README.md) | 简体中文

**实测最快的 Python Web 框架，单台服务器每秒超过一百万个请求。C++ 内核，支持 epoll 和 io_uring，Sanic 项目可以平滑迁移。**

| | |
|---|---|
| 构建 | [![CI](https://github.com/alexliyu7352/oldman-server/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/alexliyu7352/oldman-server/actions/workflows/ci.yml) |
| 文档 | [![User guide](https://img.shields.io/badge/user%20guide-oldman--server-blue)](https://oldman.go5.si/zh-Hans/docs/oldman-server) [![Differences](https://img.shields.io/badge/differences-from%20Sanic-blue)](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/differences.md) [![Benchmarks](https://img.shields.io/badge/benchmarks-14%20frameworks-blue)](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/benchmarks.md) |
| 安装包 | [![PyPI](https://img.shields.io/pypi/v/oldman-server.svg)](https://pypi.org/project/oldman-server/) [![Python versions](https://img.shields.io/pypi/pyversions/oldman-server.svg)](https://pypi.org/project/oldman-server/) [![Wheel](https://img.shields.io/pypi/wheel/oldman-server.svg)](https://pypi.org/project/oldman-server/) [![License](https://img.shields.io/pypi/l/oldman-server.svg)](https://github.com/alexliyu7352/oldman-server/blob/main/LICENSE) |
| 支持 | [![Issues](https://img.shields.io/github/issues/alexliyu7352/oldman-server.svg)](https://github.com/alexliyu7352/oldman-server/issues) |
| 统计 | [![Monthly downloads](https://img.shields.io/pypi/dm/oldman-server.svg)](https://pepy.tech/project/oldman-server) [![Weekly downloads](https://img.shields.io/pypi/dw/oldman-server.svg)](https://pepy.tech/project/oldman-server) |

oldman-server 是一个高性能的 Python 异步 Web 框架。它的 HTTP 服务器和路由查找用 C++ 编写，网络部分基于 Asio。中间件和 handler 使用标准的 Python `async`/`await`。同样使用 2 个 CPU 时，吞吐量是 FastAPI 的 7.5 倍、原版 Sanic 的 2.9 倍。

本项目是 [oldman](https://github.com/alexliyu7352/oldman) 框架的服务器和核心，可以单独使用。

[源代码](https://github.com/alexliyu7352/oldman-server) | [文档](https://oldman.go5.si/zh-Hans/docs/oldman-server) | [问题反馈](https://github.com/alexliyu7352/oldman-server/issues) | [版本发布](https://github.com/alexliyu7352/oldman-server/releases)

## 特性

- **单机每秒百万请求**：在 Intel Xeon Gold 6138 的 18 个核上运行 36 个 worker，每秒处理 128 万个小 JSON 请求，原版 Sanic 为 41 万；20 个核上的 40 个 worker 每秒 139 万个。吞吐量随核数增长。
- **高性能**：2 个 CPU 每秒 19.5 万个请求，4 个 CPU 每秒 38.7 万个，在测试的 14 个框架中都是最高，超过使用 Rust 服务器的 Django-Bolt、wred、oxapy、Emmett（Granian）和 Robyn。
- **动态网址同样快**：每个请求的网址都不同时（`/user/<编号>`），每请求 CPU 时间与固定网址相同，吞吐量是原版 Sanic 的 3.3 倍。
- **低延迟**：4 个 worker 返回小 JSON 时，p99 延迟为 1.2 ms，原版 Sanic 为 4.4 ms。
- **C++ 内核**：网络收发、HTTP 解析、路由查找、multipart 表单解析和文件读取由 C++ 完成。
- **支持 io_uring**：用 `NATIVE_REACTOR_BACKEND` 选择 epoll（默认）或 io_uring。系统不支持 io_uring 时自动改用 epoll。
- **从 Sanic 平滑迁移**：路由、蓝图、中间件、信号、监听器、WebSocket 和流式响应的用法与 Sanic 相同。
- **使用标准 CPython**：支持官方的 Python 3.12、3.13、3.14，不依赖自由线程版本或 PyPy。
- **C++ 层直接响应**：`add_fixed_response()` 登记的固定响应，以及 `@native_cache()` 缓存命中的响应，都不执行 Python 代码。
- **完整的异步语义**：每个请求运行在独立的 asyncio Task 中，支持 contextvars、取消、超时和背压。
- **多进程管理**：内置 worker 管理器，支持零停机重启、运行中扩缩容、崩溃的 worker 自动补上、卡死检测、CPU 绑定和 worker 间的连接均衡。
- **后台任务**：`app.tasks` 运行只做一次的协程，也运行随服务器常驻的协程；出错后重新启动，服务器停止时让只做一次的任务先做完。
- **内置 CORS、HEAD 和 OPTIONS**：CORS 响应头由服务器直接附加，支持全局、蓝图和单个路由的策略。每个路由自动支持 HEAD 和 OPTIONS。
- **预编译安装包**：提供 Linux x86_64 和 aarch64 的 wheel。macOS 和 Windows 可以安装纯 Python 版本，用于本地开发。

## 安装

```sh
pip install oldman-server
```

支持 Python 3.12 到 3.14。

| 平台 | 服务器 | 用途 |
|---|---|---|
| Linux x86_64、aarch64（glibc 2.28 及以上） | C++ | 生产环境 |
| macOS、Windows、其他 Linux（如 Alpine） | asyncio | 本地开发、小型服务 |

## 快速开始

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

使用多个 CPU：

```python
app.run(host="0.0.0.0", port=8000, workers=4)    # 启动 4 个 worker
app.run(host="0.0.0.0", port=8000, fast=True)    # 每个 CPU 一个 worker
```

生产环境的 worker 数量见[部署](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/deployment.md#worker-数)。

使用 io_uring：

```python
app.config.NATIVE_REACTOR_BACKEND = "io_uring"
```

## 性能

使用 [web-frameworks-benchmark](https://web-frameworks-benchmark.netlify.app/) 的三个路由，每个框架分配 2 个 CPU，wrk 256 个连接。测试环境为 AMD Ryzen 7 3800X、Linux 5.15、Python 3.14，测试日期 2026-12-24。

| 框架 | 服务器 | 每秒请求数 | 每请求 CPU 时间 |
|---|---|---:|---:|
| **oldman-server 0.1.3** | **内置（C++）** | **194,942** | **10.3 µs** |
| Django-Bolt 0.14（同步 handler） | Actix（Rust） | 157,986 | 12.6 µs |
| wred 0.15 | weft 0.3.0（Rust） | 157,248 | 12.9 µs |
| Django-Bolt 0.14（async handler） | Actix（Rust） | 147,964 | 13.4 µs |
| oxapy 0.11.7 | oxapy（Rust） | 127,547 | 15.5 µs |
| veil | veil（Rust） | 80,321 | 24.8 µs |
| asgineer | uvicorn | 69,914 | 29.3 µs |
| Sanic 25.12.1 | Sanic | 67,761 | 29.4 µs |
| lihil | uvicorn | 66,226 | 31.1 µs |
| BlackSheep | uvicorn | 59,521 | 34.1 µs |
| Starlette | uvicorn | 53,768 | 37.6 µs |
| Emmett | Granian（Rust） | 44,024 | 46.3 µs |
| Robyn | Robyn（Rust） | 35,723 | 55.6 µs |
| Litestar | uvicorn | 35,011 | 57.5 µs |
| FastAPI | uvicorn | 25,885 | 78.3 µs |

oldman-server 0.2.4 在三台机器上的每秒请求数，括号里是相同 CPU 下原版 Sanic 25.12.1 的多少倍。测试日期 2027-01-01。

| 请求 | Ryzen 7 3800X：4 个 worker，4 核 | 双路 Xeon Gold 6138：36 个 worker，18 核 | Xeon E5-1650 v4：4 个 worker，2 核 |
|---|---:|---:|---:|
| 小 JSON | 348,167（3.13 倍） | 1,284,500（3.14 倍） | 219,293（4.16 倍） |
| 回显 1 KiB 请求体 | 340,783（3.39 倍） | 1,266,802（3.41 倍） | 220,717（4.58 倍） |
| 每个请求的网址都不同 | 352,706（3.33 倍） | 1,274,258（3.20 倍） | 231,044（4.49 倍） |
| 中文页面，3 KB | 295,873（3.30 倍） | 976,176（3.23 倍） | 176,578（4.21 倍） |
| 已登录用户，JSON | 230,121（3.49 倍） | 715,723（3.02 倍） | 104,056（3.34 倍） |
| 已登录用户，订单页 | 77,747（1.59 倍） | 236,258（1.52 倍） | 35,640（1.70 倍） |
| 静态文件，4 KiB | 35,302（4.74 倍） | 114,989（4.32 倍） | 15,983（2.87 倍） |
| handler 等 1 ms | 223,953（1.98 倍） | 734,892（2.10 倍） | 142,555（2.89 倍） |

已登录用户的请求带有浏览器的请求头和 cookie，并经过两个中间件。Sanic 程序只把安装包换成 [oldman-sanic](https://pypi.org/project/oldman-sanic/)，吞吐量与上表相差不到 4%。

在双路 Xeon Gold 6138 服务器上，每个 worker 使用一个核（36 个 worker 时每个硬件线程一个），返回小 JSON 的每秒请求数。1、2 个 worker 时，客户端 wrk 可以放在服务端的同一颗 CPU 上；worker 更多时只能放在另一颗 CPU 上，两个框架的每个请求都要多花 3 到 4 µs：

| worker 数 | wrk 所在的 CPU | oldman-server | Sanic | 倍数 |
|---|---|---:|---:|---:|
| 1 | 同一颗 | 55,183 | 14,055 | 3.93 |
| 2 | 同一颗 | 109,963 | 28,155 | 3.91 |
| 1 | 另一颗 | 46,438 | 13,461 | 3.45 |
| 2 | 另一颗 | 91,995 | 26,867 | 3.42 |
| 4 | 另一颗 | 185,042 | 53,686 | 3.45 |
| 8 | 另一颗 | 372,131 | 108,740 | 3.42 |
| 12 | 另一颗 | 558,128 | 163,085 | 3.42 |
| 18 | 另一颗 | 838,162 | 247,139 | 3.39 |
| 36 | 另一颗 | 1,284,500 | 409,396 | 3.14 |

测试方法、延迟、io_uring、静态文件的数据和复现命令见[性能对照](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/benchmarks.md)。

## 实现原理

### 请求处理流程

```text
客户端 → [C++] 接收数据、解析 HTTP、查找路由 → [Python] 中间件、handler → [C++] 生成报文、发送 → 客户端
```

Python Web 服务器的吞吐量由每个请求消耗的 CPU 时间决定。uvicorn 这类服务器用 Python 实现协议层，处理一个请求需要在 C 和 Python 之间往返多次：收到数据、解析出 URL、解析出每个请求头、写出响应头和响应体，都会调用 Python 代码。

oldman-server 从以下几个方面减少这部分开销：

- **减少跨语言调用**：C++ 解析完请求后，一次性交给 Python。普通响应也只需要一次调用交回 C++。
- **按需创建对象**：请求头、查询参数等 Python 对象在第一次访问时创建。
- **批量处理**：事件循环每次被唤醒时，最多取出 64 个已经解析好的请求。
- **缩短框架路径**：没有注册的中间件和信号不产生调用。路由、参数和已经收到的请求体在一次 C++ 调用中交给请求对象，常见响应头的编码结果会被缓存。
- **调整垃圾回收**：提高年轻代的回收阈值，避免高并发时频繁触发全量回收。

### 多核与 GIL

oldman-server 有两种运行方式：

| | 单进程 | 多进程（每个 CPU 一个 worker） |
|---|---|---|
| 网络收发和 HTTP 解析 | 独立的 C++ 线程，不持有 GIL | 与 Python 在同一个线程 |
| Python 代码 | 主线程 | 每个进程各自的主线程 |
| 多核利用 | C++ 线程与 Python 线程并行 | 每个进程占用一个 CPU |

C++ 网络线程只处理原生数据，不访问 Python 对象。每个 worker 能分到两个以上物理核时，使用独立的网络线程。分不到时，网络收发与 Python 在同一个线程。

### 为什么不使用自由线程

自由线程（free-threading）的作用是让一个进程内的多个线程同时执行 Python 代码。HTTP 请求相互独立，每个 CPU 运行一个 worker 进程可以得到同样的并行效果。每个进程有自己的 GIL，请求从接收到响应都在同一个线程内完成，没有跨线程交接的开销。

自由线程版本为了保证线程安全，执行单线程 Python 代码的速度更低，内存占用更高。[CPython 官方文档](https://docs.python.org/3/howto/free-threading-python.html)给出的平均性能损失在 x86-64 Linux 上约为 8%。部分第三方 C 扩展尚未适配自由线程。

## 从 Sanic 迁移

框架层来自 Sanic 25.12.1，测试由 Sanic 的测试集改写而来，共 1900 多个。迁移时替换以下名称：

| Sanic | oldman-server |
|---|---|
| `from sanic import Sanic` | `from oldman_server import OldmanServer` |
| `from sanic.response import json` | `from oldman_server.response import json` |
| `SanicException` | `OldmanServerException` |
| 环境变量 `SANIC_*` | `OLDMAN_SERVER_*` |

sanic-ext、TLS、ASGI 和 `sanic` 命令已移除，JSON 默认使用 orjson。完整列表见[与 Sanic 的差异](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/differences.md)。

## 不包含的功能

| 功能 | 替代方案 |
|---|---|
| HTTPS、HTTP/2、HTTP/3 | nginx 等反向代理 |
| 守护进程 | systemd |
| 模板引擎、OpenAPI、依赖注入 | 在应用中集成第三方库 |
| ASGI | 无 |

systemd 和 nginx 的配置示例见[部署](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/deployment.md)。

## 文档

[使用指南](https://oldman.go5.si/zh-Hans/docs/oldman-server)在 oldman 文档站，有简体中文、繁体中文和英文：

| 页面 | 内容 |
|---|---|
| [入门](https://oldman.go5.si/zh-Hans/docs/oldman-server/getting-started) | 安装、第一个应用、多个 worker、按名称加载应用 |
| [应用与配置](https://oldman.go5.si/zh-Hans/docs/oldman-server/application) | 应用对象、`app.ctx`、配置的来源 |
| [路由](https://oldman.go5.si/zh-Hans/docs/oldman-server/routing) | 路由、路径参数、静态文件、`url_for`、版本与主机 |
| [请求](https://oldman.go5.si/zh-Hans/docs/oldman-server/request) | 查询参数、请求体、表单与文件、JSON、请求头、Cookie、客户端地址 |
| [响应](https://oldman.go5.si/zh-Hans/docs/oldman-server/response) | JSON、文件、流式响应、`abort()`、Cookie |
| [中间件与监听器](https://oldman.go5.si/zh-Hans/docs/oldman-server/middleware-and-listeners) | 中间件、监听器、信号 |
| [蓝图与类视图](https://oldman.go5.si/zh-Hans/docs/oldman-server/blueprints-and-views) | 蓝图、蓝图组、类视图、装饰器 |
| [异常与日志](https://oldman.go5.si/zh-Hans/docs/oldman-server/errors-and-logging) | 异常、错误处理器、错误页面的格式、日志 |
| [WebSocket](https://oldman.go5.si/zh-Hans/docs/oldman-server/websockets) | WebSocket 路由与连接对象 |
| [跨域（CORS）](https://oldman.go5.si/zh-Hans/docs/oldman-server/cors) | 应用、蓝图和单个路由的策略 |
| [原生主机](https://oldman.go5.si/zh-Hans/docs/oldman-server/native-host) | C++ 服务器：线程、多个 worker、固定响应、缓存、io_uring |
| [部署](https://oldman.go5.si/zh-Hans/docs/oldman-server/deployment) | nginx、可信代理、unix socket、systemd |
| [测试](https://oldman.go5.si/zh-Hans/docs/oldman-server/testing) | 测试客户端 |

本仓库中是与各版本对应的参考文档：

- [安装](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/installation.md)
- [配置](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/configuration.md)
- [后台任务](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/background-tasks.md)
- [部署](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/deployment.md)
- [C++ 服务器](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/native-host.md)
- [与 Sanic 的差异](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/differences.md)
- [性能对照](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/benchmarks.md)
- [开发](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/development.md)

## 提问与贡献

欢迎在 [issues](https://github.com/alexliyu7352/oldman-server/issues) 提问、反馈问题，也欢迎提交 pull request。反馈问题时，附上一小段能重现问题的程序最有帮助，并写明 oldman-server、Python 和系统的版本。构建项目和运行测试的方法见[开发](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/development.md)。

## 许可证

MIT。框架层、路由和测试客户端分别来自 Sanic 25.12.1、sanic-routing 23.12.0 和 sanic-testing 24.6.0，均为 MIT 许可。

wheel 中包含 Asio、pybind11 和 liburing，许可证文件见 `LICENSES/`。包的许可证表达式为 `MIT AND BSD-3-Clause AND BSL-1.0`。
