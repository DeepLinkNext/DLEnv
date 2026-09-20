"""Conversion boundary for VeRL v0.7.1 AgentLoopOutput.

The caller first validates records with TrainingSampleBuilder. The ordinary
VeRL algorithm consumes the episode reward; process scores remain unchanged in
extra_fields["score"] for a Trainer which explicitly supports them.
"""

from copy import deepcopy
import asyncio


class VerlAdapter:
    @classmethod
    async def run_batch(cls, client, run, samples, **options):
        """Compatibility batch API; use iter_batch for incremental consumption."""
        from contextlib import aclosing
        async with aclosing(cls.iter_batch(client, run, samples, **options)) as results:
            return [output async for output in results]

    @classmethod
    async def iter_batch(
        cls, client, run, samples, *, current_parameter_version, tokenizer,
        timeout=600, seed=0,
    ):
        """Yield validated outputs with backpressure; close with contextlib.aclosing.

        One outstanding read, no unbounded queue or background prefetch. sync
        retains the batch barrier; other modes yield ready episodes. Closing or
        cancelling stops the reader and cancels only this submission's episodes.
        Model updates and further submissions remain owned by the Trainer.
        """
        import threading
        prepared = await asyncio.to_thread(client.prepare, run, samples, seed=seed)
        if prepared["run_spec"]["purpose"] != "training":
            raise ValueError("TRAINING_PURPOSE_REQUIRED")
        submission = asyncio.create_task(asyncio.to_thread(client.submit_prepared, prepared))
        stop = threading.Event()
        reader = pending = None
        complete = False
        failure = None
        sentinel = object()
        try:
            await asyncio.shield(submission)
            reader = iter(client.training_results(
                prepared, current_parameter_version=current_parameter_version,
                tokenizer=tokenizer, timeout=timeout, stop_event=stop,
            ))
            while True:
                pending = asyncio.create_task(asyncio.to_thread(next, reader, sentinel))
                item = await asyncio.shield(pending)
                pending = None
                if item is sentinel:
                    complete = True
                    return
                yield cls.to_framework_output(*item)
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
                    if failure is not None:
                        failure.add_note("Submission outcome uncertain: " + type(error).__name__)
                def cancel_batch():
                    errors = []
                    for episode in prepared["episodes"]:
                        try:
                            client.cancel(episode["episode_id"], reason="Trainer cancelled its rollout")
                        except Exception as error:
                            errors.append(type(error).__name__)
                    if errors:
                        raise RuntimeError("Episode cancellation not confirmed: " + ", ".join(errors))
                try:
                    await asyncio.to_thread(cancel_batch)
                except Exception as error:
                    if failure is None or isinstance(failure, GeneratorExit):
                        raise
                    failure.add_note(str(error))

    @staticmethod
    def output_fields(result, generations):
        if not generations:
            raise ValueError("TRAINING_HAS_NO_GENERATIONS")
        prompt_ids = list(generations[0]["input_token_ids"])
        combined = list(prompt_ids)
        response_ids, response_mask, response_logprobs = [], [], []
        generation_positions = []
        for generation in generations:
            actual_prompt = generation["input_token_ids"]
            if actual_prompt[: len(combined)] != combined:
                raise ValueError("VERL_NONCONTIGUOUS_TOKEN_HISTORY")
            context = actual_prompt[len(combined) :]
            response_ids.extend(context)
            response_mask.extend([0] * len(context))
            # VeRL requires a dense array. These positions are environment/input
            # tokens with mask=0, not synthesized model-generation probabilities.
            response_logprobs.extend([0.0] * len(context))
            output = generation["output_token_ids"]
            generation_positions.append(
                {
                    **{
                        key: deepcopy(generation[key])
                        for key in (
                            "generation_id",
                            "policy_version",
                            "parameter_version",
                            "tokenizer",
                        )
                    },
                    "response_token_start": len(response_ids),
                    "response_token_end": len(response_ids) + len(output),
                }
            )
            response_ids.extend(output)
            response_mask.extend(generation["loss_mask"])
            response_logprobs.extend(generation["output_logprobs"])
            combined = list(actual_prompt) + output
        return {
            "prompt_ids": prompt_ids,
            "response_ids": response_ids,
            "response_mask": response_mask,
            "response_logprobs": response_logprobs,
            "reward_score": result["score"]["reward"],
            "num_turns": sum(
                message["role"] != "system" for message in generations[-1]["messages"]
            )
            + 1,
            "extra_fields": {
                **{
                    key: result[key]
                    for key in ("run_id", "episode_id", "attempt_id", "task_id")
                },
                "score": deepcopy(result["score"]),
                "trajectory_ref": deepcopy(result["trajectory_ref"]),
                "generations": generation_positions,
            },
        }

    @classmethod
    def to_framework_output(cls, result, generations):
        # Optional framework imports do not affect evaluation, tools or datasets.
        from verl.experimental.agent_loop.agent_loop import (
            AgentLoopMetrics,
            AgentLoopOutput,
        )

        fields = cls.output_fields(result, generations)
        return AgentLoopOutput(
            **fields,
            metrics=AgentLoopMetrics(
                generate_sequences=sum(g["duration_ms"] for g in generations) / 1000
            ),
        )
