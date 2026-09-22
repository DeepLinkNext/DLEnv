"""从 Hub 准备标准化训练样本和已校验的公共 YAML；不调用模型。"""
import argparse
import json
import os
from pathlib import Path

import yaml
from uenv.bridge import UEnvClient
from uenv.bridge.client_settings import load_client_settings
from uenv.sdk.hub import HubClient


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(os.environ.get("UENV_HOME", ".")))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path, help="Client connection YAML")
    args = parser.parse_args()
    home = args.directory.expanduser().resolve(strict=True)
    run = yaml.safe_load((home / "config/train.yaml").read_text(encoding="utf-8"))
    output = args.output or home / "training-input"
    if output.exists():
        raise FileExistsError(f"保留已有数据，请更换输出目录：{output}")
    connection = load_client_settings(args.config)
    hub = HubClient(connection.hub)
    with UEnvClient(
        connection.server
    ) as client:
        prepared = client.prepare_hub(run, hub=hub, seed=0)
    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    with (output / "train.yaml").open("x", encoding="utf-8") as stream:
        os.chmod(output / "train.yaml", 0o600)
        stream.write(yaml.safe_dump(prepared["run_spec"], allow_unicode=True, sort_keys=False))
    with (output / "samples.jsonl").open("x", encoding="utf-8") as stream:
        os.chmod(output / "samples.jsonl", 0o600)
        for episode in prepared["episodes"]:
            sample = {"task": episode["task"]}
            if "private_data" in episode:
                sample["private_data"] = episode["private_data"]
            stream.write(json.dumps(sample, ensure_ascii=False) + "\n")
    print("已保存训练中间数据：", output)


if __name__ == "__main__":
    main()
