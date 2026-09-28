"""Batch evaluation over the ordinary prepared submission and result APIs."""
from collections import Counter
from copy import deepcopy
import json
import math
from uuid import NAMESPACE_URL, uuid5
from pathlib import Path

from .result_reader import ResultReader


def evaluate_prepared(client, prepared, *, batch_size=100, output=None, timeout=None,
                      on_submitted=None):
    """Return summary; optionally stream unchanged EpisodeResult JSONL to a file.

    By default wait for terminal results, including time spent in the queue.
    batch_size bounds submitted episodes awaiting results; each result frees a slot.
    An explicit timeout bounds each submitted episode's wait, not its task budget.
    Child batch identities are deterministic for retries of the same prepared
    request. on_submitted receives the first accepted batch receipt before
    waiting for results; later batches do not repeat the notification.
    No scoring or task execution occurs in this module.
    """
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    reader = ResultReader(client, prepared, timeout=timeout)
    counts, rewards, score_errors = Counter(), [], 0
    if output is not None:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
    stream = open(output, "x", encoding="utf-8") if output is not None else None
    try:
        episodes = prepared["episodes"]
        def submit(start, size):
            chunk = {key: deepcopy(value) for key, value in prepared.items() if key != "episodes"}
            # Initial fill and subsequent single-episode batches have stable
            # membership even when completions arrive in a different order.
            chunk["batch_id"] = str(uuid5(NAMESPACE_URL,
                prepared["batch_id"] + ":window:" + str(batch_size) + ":" + str(start)))
            chunk["episodes"] = deepcopy(episodes[start:start + size])
            for index, episode in enumerate(chunk["episodes"]):
                episode["batch_id"] = chunk["batch_id"]
                episode["sample_index"] = index
            receipt = client.submit_prepared(chunk)
            reader.activate(e["episode_id"] for e in chunk["episodes"])
            if start == 0 and on_submitted is not None:
                on_submitted(receipt)

        submitted = min(batch_size, len(episodes))
        if submitted:
            submit(0, submitted)
        for result in reader:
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
            if submitted < len(episodes):
                submit(submitted, 1)
                submitted += 1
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
