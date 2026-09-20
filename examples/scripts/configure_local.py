# 手动部署示例：生成配置；rootfs、cgroup 和服务启动按正文分别准备。
# 需要先准备已验证的组件、索引和实际运行资源。
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

home = Path(os.environ["UENV_HOME"]).resolve()
platform_rootfs = Path(os.environ["PLATFORM_ROOTFS"]).resolve(strict=True)
task_rootfs = Path(os.environ["TASK_ROOTFS"]).resolve(strict=True)
cgroup = Path(os.environ["UENV_CGROUP_PARENT"]).resolve(strict=True)
bwrap = shutil.which("bwrap")
if bwrap is None:
    raise RuntimeError("请先安装 bubblewrap")
if not (platform_rootfs / "opt/uenv/runtime/bin/python3").is_file():
    raise RuntimeError("平台角色运行库尚未准备完成")
locations = json.loads((home / "config/locations.json").read_text())
if not (home / "config/catalog.json").is_file():
    raise RuntimeError("请先生成组件索引")

def write_new(path, content, *, private=False):
    path = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600 if private else 0o644)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content if isinstance(content, bytes) else content.encode())

client_token = secrets.token_hex(32)
worker_token = secrets.token_hex(32)
write_new(home / "secrets/client.token", client_token + "\n", private=True)
write_new(home / "secrets/worker-1.token", worker_token + "\n", private=True)
write_new(home / "secrets/dispatch.key", secrets.token_bytes(32), private=True)

server = {
    "listen": "127.0.0.1:19100",
    "database": str(home / "server/server.db"),
    "files": str(home / "server/files"),
    "catalog": str(home / "config/catalog.json"),
    "clients": {"local-user": client_token},
    "workers": {"worker-1": worker_token},
    "dispatch_key_file": str(home / "secrets/dispatch.key"),
    "epoch": 1,
    "queue_capacity": 1000,
    "tls": None,
}
worker = {
    "worker_id": "worker-1",
    "listen": "127.0.0.1:19110",
    "endpoint": "http://127.0.0.1:19110",
    "server_endpoint": "http://127.0.0.1:19100",
    "database": str(home / "worker-1/worker.db"),
    "files": str(home / "worker-1/files"),
    "catalog": str(home / "config/catalog.json"),
    "token_file": str(home / "secrets/worker-1.token"),
    "dispatch_key_file": str(home / "secrets/dispatch.key"),
    "epoch": 1,
    "capacity": 1,
    "capabilities": ["internet_access.v1", "exec.v1", "filesystem.v1"],
    "resource_capacity": {
        "cpu_cores": 2,
        "memory_bytes": 4294967296,
        "process_limit": 256,
        "disk_bytes": 4294967296,
    },
    "runtime": {
        "python": sys.executable,
        "role_python": "/opt/uenv/runtime/bin/python3",
        "platform_rootfs": str(platform_rootfs),
        "session_directory": str(home / "worker-1/sessions"),
        "process_profiles": {
            "tutorial": {
                "rootfs": str(task_rootfs),
                "bubblewrap": bwrap,
                "cgroup_parent": str(cgroup),
            }
        },
        "component_packages": locations,
    },
    "tls": None,
}
for name, value in (("server", server), ("worker-1", worker)):
    write_new(home / f"config/{name}.json",
              json.dumps(value, indent=2) + "\n", private=True)
# Hub uses an independent bootstrap credential. Use JSON string escaping for
# the TOML strings below, which also makes paths with quotes safe to serialize.
hub_token = secrets.token_hex(32)
write_new(home / "secrets/hub-admin.token", hub_token + "\n", private=True)
hub_config = f'''[server]
host = "127.0.0.1"
port = 8080

[database]
url = {json.dumps("sqlite://" + str(home / "hub/hub.db"))}
max_connections = 16

[auth]
require_token = true
bootstrap_admin_token_file = {json.dumps(str(home / "secrets/hub-admin.token"))}

[rate_limit]
enabled = true
requests_per_second = 100
burst = 200

[cors]
allow_origins = ["http://127.0.0.1:8090"]

[packages]
artifact_dir = {json.dumps(str(home / "hub/artifacts"))}
'''
write_new(home / "config/hub.toml", hub_config, private=True)
print("已生成 Server、Worker 和 Hub 配置。下一步分别启动服务并初始化 Hub 内容。")
