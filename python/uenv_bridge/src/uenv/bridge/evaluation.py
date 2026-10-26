"""Batch evaluation over the ordinary prepared submission and result APIs."""
from collections import Counter
from copy import deepcopy
import json
import math
import time
import grpc
from .management_gateway import GatewayError
from uuid import NAMESPACE_URL, uuid5
from pathlib import Path

from .result_reader import ResultReader


def window_batch(prepared, batch_size, start, size, *, submission_batch_size=None):
    """Stable batch membership shared by direct evaluation and durable management."""
    chunk = {key: deepcopy(value) for key, value in prepared.items() if key != "episodes"}
    identity = prepared["batch_id"] + ":window:" + str(batch_size)
    if submission_batch_size is not None and submission_batch_size < batch_size:
        identity += ":submission:" + str(submission_batch_size)
    chunk["batch_id"] = str(uuid5(NAMESPACE_URL, identity + ":" + str(start)))
    chunk["episodes"] = deepcopy(prepared["episodes"][start:start + size])
    for index, episode in enumerate(chunk["episodes"]):
        episode["batch_id"], episode["sample_index"] = chunk["batch_id"], index
    return chunk


def validate_window_receipt(chunk, receipt):
    """Keep the same acceptance identity check for direct and durable windows."""
    if (not isinstance(receipt, dict)
            or receipt.get("batch_id") != chunk["batch_id"]
            or receipt.get("episode_ids") != [e["episode_id"] for e in chunk["episodes"]]):
        raise ValueError("SUBMISSION_RECEIPT_MISMATCH")


def evaluate_prepared(client, prepared, *, batch_size=100, output=None, timeout=None,
                      on_submitted=None, on_event=None, overall_timeout=None,
                      submission_batch_size=None, poll_interval=0.2, _observe_only=False, _observation_plan=None, stop_event=None):
    """Return summary; optionally stream unchanged EpisodeResult JSONL to a file.

    By default wait for terminal results, including time spent in the queue.
    batch_size bounds submitted episodes awaiting results; each result frees a slot.
    An explicit timeout bounds each submitted episode's wait, not its task budget.
    Child batch identities are deterministic for retries of the same prepared
    request. on_submitted receives the first accepted batch receipt before
    waiting for results; later batches do not repeat the notification.
    overall_timeout optionally bounds this whole observation, including capacity
    retries and RPCs, without changing task budgets or cancelling execution.
    submission_batch_size caps individual initial submissions, not the window.
    on_event receives isolated measurement snapshots before submission, after
    validated acceptance, and after a terminal result is written and flushed.
    Observer exceptions propagate without further submission or automatic cancel.
    No scoring or task execution occurs in this module.
    """
    if _observation_plan is not None and not _observe_only:
        raise ValueError("An observation plan cannot submit work")
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    if submission_batch_size is not None and (
            type(submission_batch_size) is not int or submission_batch_size < 1):
        raise ValueError("submission_batch_size must be a positive integer")
    if overall_timeout is not None and (
            type(overall_timeout) not in (int, float)
            or not math.isfinite(overall_timeout) or overall_timeout <= 0):
        raise ValueError("overall_timeout must be positive and finite")
    if on_event is not None and not callable(on_event):
        raise ValueError("on_event must be callable")
    started = time.monotonic() if on_event is not None or overall_timeout is not None else None
    deadline = None if overall_timeout is None else started + overall_timeout

    def remaining_budget():
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Evaluation deadline exceeded; execution was not cancelled")
        return remaining

    def emit(kind, **values):
        if on_event is not None:
            on_event(deepcopy({"event": kind, "elapsed_seconds": time.monotonic() - started,
                               **values}))

    next_check = 0
    def check_managed_stop():
        nonlocal next_check
        if time.monotonic() >= next_check:
            next_check = time.monotonic() + 2
            record = client.management.get("run", prepared["run_spec"]["run_id"])
            if record["stop_requested"]:
                raise InterruptedError("Managed run stopped; any received results remain in the output file")
    reader = ResultReader(client, prepared, timeout=timeout, deadline=deadline,
                          poll_interval=poll_interval, stop_event=stop_event,
                          on_idle=check_managed_stop if _observe_only else None,
                          observation_plan=_observation_plan)
    counts, rewards, score_errors = Counter(), [], 0
    if output is not None:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
    stream = open(output, "x", encoding="utf-8") if output is not None else None
    try:
        episodes = prepared["episodes"]
        def submit(start, size):
            remaining_budget()
            chunk = window_batch(prepared, batch_size, start, size,
                                 submission_batch_size=submission_batch_size)
            ids = [e["episode_id"] for e in chunk["episodes"]]
            emit("submission_started", batch_id=chunk["batch_id"], episode_ids=ids)
            remaining = remaining_budget()
            receipt = client.submit_prepared(chunk, **({} if remaining is None else {"timeout": remaining}))
            validate_window_receipt(chunk, receipt)
            reader.activate(ids)
            emit("accepted", receipt=receipt, episode_ids=ids, outstanding=len(reader.active))
            if start == 0 and on_submitted is not None:
                on_submitted(receipt)

        submitted = min(batch_size, len(episodes))
        if _observe_only:
            submitted = len(episodes)
            reader.activate(e["episode_id"] for e in episodes)
        elif submitted:
            maximum = submitted if submission_batch_size is None else submission_batch_size
            for start in range(0, submitted, maximum):
                submit(start, min(maximum, submitted - start))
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
            emit("terminal", result=result, outstanding=len(reader.active))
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


def observe_prepared(client, prepared, *, output=None, timeout=None):
    """Observe only; disconnecting never stops management or submits a new batch."""
    # Durable registration precedes the background controller's first SubmitBatch.
    # Wait only for that confirmed registration, never for an arbitrary missing Run.
    from .management_client import run_registration

    client.registry.validate("BatchRequest", prepared)
    run_id = prepared["run_spec"]["run_id"]
    registration = run_registration(prepared)
    remaining = wait_for_initial_run(client, registration, prepared["run_spec"]["limits"]["total_timeout_ms"], timeout)
    return evaluate_prepared(client, prepared, output=output, timeout=remaining, _observe_only=True)


def observe_run(client, run_id, *, output=None, timeout=None, stop_event=None):
    """Reuse the ordinary result reader using only Web's fixed identity projection."""
    from .management_client import validate_observation_plan
    plan = client.observation_plan(run_id)
    validate_observation_plan(client.registry, plan)
    if plan["registration"]["run_id"] != run_id:
        raise ValueError("RUN_OBSERVATION_IDENTITY_MISMATCH")
    remaining = wait_for_initial_run(client, plan["registration"], plan["total_timeout_ms"], timeout,stop_event=stop_event)
    # This is observation state, deliberately not a valid BatchRequest. It never
    # contains task input, private_data, resolved artifacts, or submit identities.
    selection = {"run_spec": {"run_id": run_id, "scoring": {"enabled": plan["scoring_enabled"]}},
                 "episodes": plan["episodes"]}
    return evaluate_prepared(client, selection, output=output, timeout=remaining,
                             _observe_only=True, _observation_plan=plan,stop_event=stop_event)


def wait_for_initial_run(client, registration, total_timeout_ms, timeout, *, stop_event=None):
    """Wait for a registered controller's first execution window, without submitting."""
    run_id = registration["run_id"]
    started = time.monotonic()
    initial_budget = min(60.0, total_timeout_ms / 1000)
    if timeout is not None:
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("wait limits must be positive and finite")
        initial_budget = min(initial_budget, timeout)
    deadline = started + initial_budget
    while True:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError('RESULT_WAIT_STOPPED')
        record = client.management.get("run", run_id)
        if record["stop_requested"]:
            raise InterruptedError("Managed run stopped; any received results remain in the output file")
        actual = record.get("run", {})
        if (record.get("target") != {"kind": "run", "id": run_id}
                or any(actual.get(key) != value for key, value in registration.items() if key != "name")):
            raise ValueError("Managed run registration does not match prepared request")
        if time.monotonic() >= deadline:
            raise TimeoutError("Managed Run initial submission wait timed out; execution was not cancelled")
        try:
            client.run_status(run_id)
        except (grpc.RpcError, GatewayError) as error:
            missing = (error.status == 404 and error.code == "RUN_NOT_FOUND") if isinstance(error, GatewayError) else (error.code() == grpc.StatusCode.NOT_FOUND and error.details() == "RUN_NOT_FOUND")
            if not missing:
                raise
            if record.get("observation", {}).get("state") in {"failed", "cancelled", "completed"}:
                raise RuntimeError("Managed run ended before initial episode submission")
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        else:
            break
    remaining = None if timeout is None else timeout - (time.monotonic() - started)
    if remaining is not None and remaining <= 0:
        raise TimeoutError("Managed Run initial submission wait timed out; execution was not cancelled")
    return remaining
