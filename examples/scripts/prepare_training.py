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
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run", type=Path, help="Training task YAML")
    source.add_argument("--directory", type=Path, help="Example directory containing config/train.yaml")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, help="Client connection YAML")
    args = parser.parse_args()
    path = args.run if args.run is not None else args.directory / "config/train.yaml"
    run = yaml.safe_load(path.read_text(encoding="utf-8"))
    if run.get("purpose") != "training":
        raise ValueError("Training preparation requires purpose: training")
    output = args.output
    if output.exists():
        raise FileExistsError(f"保留已有数据，请更换输出目录：{output}")
    connection = load_client_settings(args.config)
    hub = HubClient(connection.hub)
    with UEnvClient(
        connection.server
    ) as client:
        prepared = client.prepare_hub(run, hub=hub, seed=0)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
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
    print(f"已保存 {len(prepared['episodes'])} 条训练样本：{output}")


if __name__ == "__main__":
    main()
