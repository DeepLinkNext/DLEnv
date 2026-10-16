"""使用 Hub 数据执行一批新评测。

执行前准备服务、Hub 数据和模型配置；与 CLI 示例二选一。
"""
import argparse
import json
import os
from pathlib import Path

import yaml
from uenv.bridge import UEnvClient
from uenv.bridge.client_settings import load_client_settings
from uenv.bridge.management_gateway import ManagementGatewayClient
from uenv.bridge.evaluation import observe_prepared
from uenv.sdk.hub import HubClient


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Client connection YAML")
    parser.add_argument("--directory", type=Path, default=Path(os.environ.get("UENV_HOME", ".")))
    args = parser.parse_args()
    home = args.directory.expanduser().resolve(strict=True)
    run = yaml.safe_load((home / "config/evaluation.yaml").read_text(encoding="utf-8"))
    results = home / "results"
    results.mkdir(parents=True, exist_ok=True)
    output = results / "evaluation-python.jsonl"
    if output.exists():
        raise FileExistsError(f"保留已有结果，请更换输出路径：{output}")
    connection = load_client_settings(args.config)
    hub = HubClient(connection.hub)
    with UEnvClient(
        connection.server
    ) as client:
        prepared = client.prepare_hub(run, hub=hub, seed=0)
        print("run_id:", prepared["run_spec"]["run_id"])
        manager = ManagementGatewayClient(connection.management, token_file=connection.management_token_file, registry=client.registry)
        manager.submit_prepared(prepared, batch_size=100)
        summary = observe_prepared(manager, prepared, output=output)
        print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
