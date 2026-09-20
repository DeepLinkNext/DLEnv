"""使用 Hub 数据执行一批新评测。

执行前准备服务、组件索引、Hub 数据和模型配置；与 CLI 示例二选一。
"""
import json
import os
from pathlib import Path

import yaml
from uenv.bridge import UEnvClient
from uenv.sdk.hub import HubClient


def main() -> None:
    home = Path(os.environ["UENV_HOME"]).expanduser().resolve(strict=True)
    run = yaml.safe_load((home / "config/run.yaml").read_text(encoding="utf-8"))
    index = json.loads((home / "config/catalog.json").read_text(encoding="utf-8"))
    results = home / "results"
    results.mkdir(parents=True, exist_ok=True)
    output = results / "evaluation-python.jsonl"
    if output.exists():
        raise FileExistsError(f"保留已有结果，请更换输出路径：{output}")
    hub = HubClient(os.environ["UENV_HUB_URL"], token=os.environ["UENV_HUB_TOKEN"])
    with UEnvClient(
        os.environ["UENV_ENDPOINT"], token=os.environ["UENV_TOKEN"], index=index
    ) as client:
        prepared = client.prepare_hub(run, hub=hub, seed=0)
        print("run_id:", prepared["run_spec"]["run_id"])
        summary = client.evaluate_prepared(
            prepared, batch_size=100, output=output, timeout=600
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
