import json
import os
from pathlib import Path
from uenv.bridge import UEnvClient

home = Path(os.environ["UENV_HOME"])
source = Path(os.environ.get("RESULTS_FILE", str(home / "results/evaluation.jsonl")))
output = Path(os.environ.get("TRACE_DIR", str(home / "results/trajectories")))
output.mkdir(parents=True, exist_ok=False)
index = json.loads((home / "config/catalog.json").read_text(encoding="utf-8"))

with UEnvClient(
    os.environ.get("UENV_ENDPOINT", "http://127.0.0.1:19100"),
    token=os.environ["UENV_TOKEN"],
    index=index,
) as client:
    with source.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream):
            if not line.strip():
                continue
            result = json.loads(line)
            if "trajectory_ref" not in result:
                raise ValueError(f"第 {number + 1} 条结果没有轨迹引用，请检查执行状态")
            manifest, events = client.load_trajectory(result)
            directory = output / f"episode-{number:06d}"
            directory.mkdir()
            for name, value in (("result", result), ("manifest", manifest)):
                (directory / f"{name}.json").write_text(
                    json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            with (directory / "events.jsonl").open("x", encoding="utf-8") as target:
                for event in events:
                    target.write(json.dumps(event, ensure_ascii=False) + "\n")
            print(result["episode_id"], manifest["trajectory_status"], len(events))
