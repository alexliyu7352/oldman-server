# oldman-server

[English](https://github.com/alexliyu7352/oldman-server/blob/main/README.md) | 简体中文

`oldman-server`（import 名 `oldman_server`）是带 C++ 原生 HTTP/1.1 主机（基于 Asio）的 Python Web 框架，主要配合 [oldman](https://github.com/alexliyu7352/oldman) 使用，也可单独使用。框架层从 Sanic 25.12.1 分叉而来（MIT）。

在 Linux 上默认由原生主机服务：网络 IO、HTTP 解析与写出、查找请求的路由由 C++ 完成，中间件、异常处理、生命周期和业务代码仍在 Python 中执行，每个请求照旧在自己的 Task 里运行。单进程时 shard 是另外的线程，Python 端只有一个进程、一个普通 GIL 解释器和一个 uvloop 事件循环；多 worker 时按物理核分配：核够用时 shard 有自己的核，不够时在 worker 的 Python 线程上运行（同线程模式），见 [CPU 分配](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/native-host.md#cpu-分配)。

## 性能

**单台服务器每秒超过一百万个请求**：在 Intel Xeon Gold 6138 的 18 核上开 36 个 worker，本项目每秒处理 129 万个小 JSON 请求，是原版 Sanic（41 万）的 3.2 倍，99% 的请求在 1.2 ms 内完成。吞吐随核数增长（见[测量结果](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/benchmarks.md#更多的核双路服务器wrk)）。

与原版 Sanic 25.12.1 在同一台机器、同样的服务端 CPU 上配对对照，两边都用 uvloop（AMD Ryzen 7 3800X，Linux 5.15，CPython 3.14，2026-12-24）：

| 场景 | 本项目 RPS | 原版 Sanic RPS | 倍数 |
|---|---:|---:|---:|
| 单进程（3 核），小 JSON | 168,329 | 75,460 | 2.23 |
| 单进程（3 核），回显 1 KiB 请求体 | 134,938 | 64,631 | 2.09 |
| 单进程（3 核），handler 等 1 ms 计时器 | 123,668 | 83,057 | 1.49 |
| 4 个 worker（4 核），小 JSON | 316,752 | 98,544 | 3.17 |
| 4 个 worker（4 核），回显 1 KiB 请求体 | 280,552 | 85,154 | 3.29 |
| 4 个 worker（4 核），handler 等 1 ms 计时器 | 202,962 | 103,056 | 1.97 |
| 2 个 worker（2 个 CPU），每个请求的网址都不同（`/user/<编号>`，wrk） | 186,838 | 56,352 | 3.32 |

与其他 Python 框架（web-frameworks-benchmark 的应用与路由，wrk，按服务端 2 个 CPU 满载时的每请求 CPU）：本项目 0.1.3 为 10.3 µs，在测过的 14 个框架里排第一，Django-Bolt 0.14 为 12.6（同步 handler）与 13.4（async handler）、wred 0.15 为 12.9、oxapy 0.11.7 为 15.5、原版 Sanic 29.4、FastAPI 78.3；不经框架的裸函数 8.7 µs，以小幅差距排第一（weft 0.3.0 为 9.0、fastpysgi 0.6 为 10.5）。

每请求 CPU、延迟、io_uring、静态文件、各阶段的变化与复现方法见[性能对照](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/benchmarks.md)。

## 安装

```sh
pip install oldman-server               # 或 uv add oldman-server
```

Linux x86_64 与 aarch64（glibc 2.28 及以上）、CPython 3.12–3.14 有原生 wheel。macOS、Windows 等其他平台装的是兼容版：没有原生主机，由 asyncio 服务器服务，供本机开发和不追求性能的小服务使用。详见[安装](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/installation.md)。

## 快速开始

```python
from oldman_server import OldmanServer
from oldman_server.response import json

app = OldmanServer("hello")


@app.get("/")
async def index(request):
    return json({"hello": "world"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)   # 加 fast=True 则每个 CPU 一个 worker
```

使用指南（路由、中间件、蓝图、信号、WebSocket、测试）是 [oldman 文档](https://alexliyu7352.github.io/oldman/)中的 oldman-server 一节，随 oldman 的下一个版本发布。应用类是 `OldmanServer`，配置环境变量前缀是 `OLDMAN_SERVER_`，日志名是 `oldman_server.*`。从 Sanic 迁移见[与 Sanic 的差异](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/differences.md)。

本包只是服务器与请求路径上的核心框架。CORS 内置，在启动时配置、由服务器自己附加（见[配置](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/configuration.md#cors)）；HEAD 与 OPTIONS 由路由层为每个路由回答（见[配置](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/configuration.md#自动-head-与-options)）；worker manager 重启事件循环不再应答的 worker（见[配置](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/configuration.md#worker-存活监视)）；模板、OpenAPI、依赖注入这类配套不在包里，由上层框架（如 oldman）或应用自己提供。

## 文档

| 页面 | 内容 |
|---|---|
| [安装](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/installation.md) | 原生 wheel 与兼容版、选择服务器、从源码构建 |
| [配置](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/configuration.md) | 各项设置在原生主机上的行为、原生主机的设置、内存分配器 |
| [原生主机](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/native-host.md) | 文件响应、监听 socket、多 worker、快速路径、固定响应与原生微缓存 |
| [部署](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/deployment.md) | 放在 nginx 之后 |
| [与 Sanic 的差异](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/differences.md) | 接口的差异、已移除的功能、行为修正、经原生主机时的差异 |
| [性能对照](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/benchmarks.md) | 与原版 Sanic 及其他 Python 框架的完整对照与复现命令 |
| [开发](https://github.com/alexliyu7352/oldman-server/blob/main/docs/zh/development.md) | 开发环境、测试与测量、发布、目录 |

## 许可证

MIT（`LICENSE`）。框架层源自 Sanic 25.12.1，`oldman_server.routing` 源自 sanic-routing 23.12.0，`oldman_server.testing` 源自 sanic-testing 24.6.0，均为 MIT（各自的许可证在包内）；发布的 wheel 所含第三方代码（Asio、pybind11、liburing）的许可证见 `LICENSES/`，包的许可证表达式因此是 `MIT AND BSD-3-Clause AND BSL-1.0`。
