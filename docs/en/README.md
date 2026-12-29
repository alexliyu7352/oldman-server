English | [简体中文](../zh/README.md)

# oldman-server documentation

How to write an application (routing, requests and responses, middleware, WebSocket, testing) is described in the [user guide](https://oldman.go5.si/docs/oldman-server). These pages are the reference that belongs to each version.

| Page | Contents |
|---|---|
| [Installation](installation.md) | Native wheels and the compatibility build, choosing the server, building from source |
| [Configuration](configuration.md) | How the framework's settings behave on the native host, native host settings, the memory allocator |
| [Native host](native-host.md) | File responses, listening sockets, multiple workers, the fast path, authentication without Python, fixed responses and the native micro-cache |
| [Background tasks](background-tasks.md) | Tasks that run once or with the server, their restarts, and what happens to them at a stop |
| [Deployment](deployment.md) | Behind nginx |
| [Differences from Sanic](differences.md) | Interface differences, removed features, behavior fixes, differences under the native host |
| [Benchmarks](benchmarks.md) | The full comparison with stock Sanic and other Python frameworks, and the commands to reproduce it |
| [Development](development.md) | Development environment, tests and measurement, releases, repository layout |

The framework layer (routing, middleware, blueprints, signals and the rest) is derived from Sanic 25.12.1 (MIT); where this package differs, see [Differences from Sanic](differences.md).
