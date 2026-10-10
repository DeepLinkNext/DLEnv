# 离线角色运行环境

`prepare_runtime.py` 校验可信 CPython 归档，并从本地 wheelhouse 将平台角色所需的解释器和 Python 库安装到指定 rootfs。它不修改任务镜像，也不启动 Worker。

发行构建的 `scripts/build_deployment.py` 复用 `prepare()` 和 `checked_archive()`；管理员手工准备环境时使用同一脚本入口。`requirements-openhands.txt` 固定可选 OpenHands 角色环境的依赖，由发行构建收集到独立 wheelhouse。

完整参数和准备步骤见[自定义部署与源码构建](../../docs/user/维护者说明/自定义部署与源码构建.md)。

# Runtime compatibility

Runtime preparation requires Linux CPython 3.12+ and `readelf` (binutils).
The administrator-prepared platform rootfs supplies the interpreter's dynamic
loader and system libraries. Preparation copies their dependency closure into
the versioned role runtime, records SHA-256 hashes, and validates imports before
publication. The launcher preserves `sys.executable` for nested Python calls.
Task images need a POSIX `/bin/sh`; their libc and command PATH remain independent
of the role runtime. Use a fresh rootfs for each prepared runtime.
