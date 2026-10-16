"""Validate existing episode/trajectory records before a Trainer consumes them.

No rewards, token IDs, probabilities or policy versions are reconstructed here.
The Trainer owns policy freshness and batch scheduling; this module verifies records.
"""

import asyncio
from copy import deepcopy
from uenv.sdk.training_records import parameter_version_bounds
import math


class TrainingSampleBuilder:
    def __init__(self, registry):
        self.registry = registry

    def build(
        self,
        run_spec,
        result,
        manifest,
        events,
        *,
        tokenizer,
    ):
        for name, value in (
            ("RunSpec", run_spec),
            ("EpisodeResult", result),
            ("TrajectoryManifest", manifest),
            ("ResolvedComponent", tokenizer),
        ):
            self.registry.validate(name, value)
        if run_spec["purpose"] != "training":
            raise ValueError("TRAINING_PURPOSE_REQUIRED")
        if result["run_id"] != run_spec["run_id"]:
            raise ValueError("TRAINING_RUN_IDENTITY_MISMATCH")
        if (
            result["execution_status"] != "completed"
            or manifest["trajectory_status"] != "final_complete"
        ):
            raise ValueError("TRAINING_EPISODE_INCOMPLETE")
        keys = ("run_id", "episode_id", "attempt_id", "dataset", "sample_id")
        if any(result[key] != manifest[key] for key in keys):
            raise ValueError("TRAINING_TRAJECTORY_IDENTITY_MISMATCH")
        score = result.get("score", {})
        if score.get("status") != "ok" or not math.isfinite(score["reward"]):
            raise ValueError("TRAINING_SCORE_UNAVAILABLE")
        if len(events) != manifest["event_count"]:
            raise ValueError("TRAINING_TRAJECTORY_INCOMPLETE")
        generations, identifiers, event_ids = [], set(), set()
        terminal, recorded_scores = [], []
        training = run_spec["training"]
        for sequence, event in enumerate(events):
            self.registry.validate("TrajectoryEvent", event)
            if (
                event["sequence"] != sequence
                or event["event_id"] in event_ids
                or any(event[key] != result[key] for key in keys)
            ):
                raise ValueError("TRAINING_EVENT_IDENTITY_MISMATCH")
            event_ids.add(event["event_id"])
            if event["kind"] == "terminal":
                terminal.append(sequence)
            if event["kind"] == "score":
                recorded_scores.append(event["payload"])
            if event["kind"] != "generation":
                continue
            generation = event["payload"]
            if generation["generation_id"] in identifiers:
                raise ValueError("TRAINING_DUPLICATE_GENERATION")
            identifiers.add(generation["generation_id"])
            if generation["source"] != "real" or run_spec["model"]["source"] != "real":
                raise ValueError("SIMULATED_GENERATION_NOT_TRAINABLE")
            if generation["model_id"] != run_spec["model"]["model_id"]:
                raise ValueError("TRAINING_MODEL_IDENTITY_MISMATCH")
            for field in (
                "tokenizer",
                "input_token_ids",
                "output_token_ids",
                "output_logprobs",
                "loss_mask",
            ):
                if field not in generation:
                    raise ValueError("TRAINING_TOKEN_TRACE_REQUIRED:" + field)
            parameter_version_bounds(generation)
            if generation["tokenizer"] != tokenizer:
                raise ValueError("TRAINING_TOKENIZER_OR_POLICY_MISMATCH")
            count = generation["output_token_count"]
            if any(
                len(generation[field]) != count
                for field in ("output_token_ids", "output_logprobs", "loss_mask")
            ):
                raise ValueError("TRAINING_TOKEN_ALIGNMENT_MISMATCH")
            if not all(math.isfinite(value) for value in generation["output_logprobs"]):
                raise ValueError("TRAINING_LOGPROB_INVALID")
            if generation["finish_reason"] not in {"stop", "tool_calls", "length", "completed"}:
                raise ValueError("TRAINING_GENERATION_INCOMPLETE")
            generations.append(deepcopy(generation))
        if (
            terminal != [len(events) - 1]
            or events[-1]["payload"]["execution_status"] != "completed"
        ):
            raise ValueError("TRAINING_TERMINAL_MISMATCH")
        if recorded_scores != [score]:
            raise ValueError("TRAINING_SCORE_IDENTITY_MISMATCH")
        rewarded = set()
        for item in score.get("generation_rewards", []):
            identity = item["generation_id"]
            if (
                identity not in identifiers
                or identity in rewarded
                or not math.isfinite(item["reward"])
            ):
                raise ValueError("TRAINING_GENERATION_REWARD_MISMATCH")
            rewarded.add(identity)
        if not generations or not any(any(g["loss_mask"]) for g in generations):
            raise ValueError("TRAINING_HAS_NO_LOSS_TOKENS")
        return generations


async def iter_training_batch(
    client, run, samples, *, tokenizer,
    timeout=600, seed=0,
):
    """Yield validated (result, generations) pairs with bounded async consumption.

    The caller closes with contextlib.aclosing. Early close/cancellation stops
    the reader and cancels only this batch, including uncertain submissions.
    Weight updates and framework conversion remain owned by the caller.
    """
    import threading
    stop = threading.Event()
    prepared = None
    submission_started = False

    def prepare_and_submit():
        nonlocal prepared, submission_started
        if stop.is_set():
            return
        if callable(getattr(type(client), 'submit_training', None)):
            submission_started = True
            prepared = client.submit_training(run,samples,seed=seed,stop_event=stop)
            return
        prepared = client.prepare(run, samples, seed=seed)
        if prepared["run_spec"]["purpose"] != "training":
            raise ValueError("TRAINING_PURPOSE_REQUIRED")
        if not stop.is_set():
            # A ready batch submits in the same worker, rather than queuing
            # behind other batches' preparation a second time.
            submission_started = True
            client.submit_prepared(prepared)

    submission = asyncio.create_task(asyncio.to_thread(prepare_and_submit))
    reader = pending = None
    complete = False
    failure = None
    sentinel = object()
    try:
        await asyncio.shield(submission)
        reader = iter(client.training_results(
            prepared,
            tokenizer=tokenizer, timeout=timeout, stop_event=stop,
        ))
        while True:
            pending = asyncio.create_task(asyncio.to_thread(next, reader, sentinel))
            item = await asyncio.shield(pending)
            pending = None
            if item is sentinel:
                complete = True
                return
            yield item
    except BaseException as error:
        failure = error
        raise
    finally:
        stop.set()
        # Finish thread access before its caller closes the client channel.
        if pending is not None:
            try:
                await asyncio.shield(pending)
            except Exception:
                pass
        if reader is not None and hasattr(reader, "close"):
            reader.close()
        if not complete:
            try:
                await asyncio.shield(submission)
            except Exception as error:
                if failure is not None and submission_started:
                    failure.add_note("Submission outcome uncertain: " + type(error).__name__)
            def cancel_batch():
                if callable(getattr(type(client),'cancel_training_batch',None)):
                    return client.cancel_training_batch(prepared)
                errors = []
                for episode in prepared["episodes"]:
                    try:
                        client.cancel(episode["episode_id"], reason="Trainer cancelled its rollout")
                    except Exception as error:
                        errors.append(type(error).__name__)
                if errors:
                    raise RuntimeError("Episode cancellation not confirmed: " + ", ".join(errors))
            try:
                if submission_started:
                    await asyncio.to_thread(cancel_batch)
            except Exception as error:
                if failure is None or isinstance(failure, GeneratorExit):
                    raise
                failure.add_note(str(error))
