"""Batch evaluation over the ordinary prepared submission and result APIs."""
from collections import Counter
from copy import deepcopy
import json
import math
from uuid import NAMESPACE_URL, uuid5
from pathlib import Path


def evaluate_prepared(client, prepared, *, batch_size=100, output=None, timeout=None,
                      on_submitted=None):
    """Return summary; optionally stream unchanged EpisodeResult JSONL to a file.

    By default wait for terminal results, including time spent in the queue.
    An explicit timeout bounds each batch's wait, not the task execution budget.
    Child batch identities are deterministic for retries of the same prepared
    request. on_submitted receives the first accepted batch receipt before
    waiting for results; later batches do not repeat the notification.
    No scoring or task execution occurs in this module.
    """
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    client.registry.validate("BatchRequest", prepared)
    counts, rewards, score_errors = Counter(), [], 0
    if output is not None:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
    stream = open(output, "x", encoding="utf-8") if output is not None else None
    try:
        episodes = prepared["episodes"]
        for start in range(0, len(episodes), batch_size):
            chunk = {key: deepcopy(value) for key, value in prepared.items() if key != "episodes"}
            chunk["batch_id"] = str(uuid5(NAMESPACE_URL,
                prepared["batch_id"] + ":" + str(start) + ":" + str(batch_size)))
            chunk["episodes"] = deepcopy(episodes[start:start + batch_size])
            for index, episode in enumerate(chunk["episodes"]):
                episode["batch_id"] = chunk["batch_id"]
                episode["sample_index"] = index
            receipt = client.submit_prepared(chunk)
            if start == 0 and on_submitted is not None:
                on_submitted(receipt)
            for result in client.iter_results(chunk, timeout=timeout):
                counts[result["execution_status"]] += 1
                score = result.get("score")
                if score and score["status"] == "error":
                    score_errors += 1
                if score and score["status"] == "ok":
                    reward = score["reward"]
                    if type(reward) not in (int, float) or not math.isfinite(reward):
                        raise ValueError("Invalid recorded reward")
                    rewards.append(reward)
                if stream is None:
                    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
                if stream:
                    stream.write(json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n")
                    stream.flush()
        return {
            "run_id": prepared["run_spec"]["run_id"],
            "episodes": sum(counts.values()),
            "execution_status_counts": dict(counts),
            "scored_episodes": len(rewards),
            "score_errors": score_errors,
            "mean_reward": math.fsum(value / len(rewards) for value in rewards) if rewards else None,
            "exit_code": int(counts["completed"] != len(episodes) or score_errors > 0
                             or (prepared["run_spec"].get("scoring", {}).get("enabled", False)
                                 and len(rewards) != len(episodes))),
        }
    finally:
        if stream:
            stream.close()
