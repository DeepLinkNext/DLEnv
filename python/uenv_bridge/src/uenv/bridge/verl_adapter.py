"""Conversion boundary for VeRL v0.7.1 AgentLoopOutput.

The caller first validates records with TrainingSampleBuilder. The ordinary
VeRL algorithm consumes the episode reward; process scores remain unchanged in
extra_fields["score"] for a Trainer which explicitly supports them.
"""

from copy import deepcopy
import asyncio


class VerlAdapter:
    @classmethod
    async def run_batch(
        cls,
        client,
        run,
        samples,
        *,
        current_parameter_version,
        tokenizer,
        timeout=600,
        seed=0,
    ):
        """Trainer entrypoint using the same prepare/submit/read APIs as evaluation.

        Run blocking gRPC reads off the Trainer event loop so its ModelGateway
        can continue serving the Worker during execution.
        """
        prepared = await asyncio.to_thread(client.prepare, run, samples, seed=seed)
        if prepared["run_spec"]["purpose"] != "training":
            raise ValueError("TRAINING_PURPOSE_REQUIRED")
        # A cancelled await must not race a still-running submit thread.
        submission = asyncio.create_task(
            asyncio.to_thread(client.submit_prepared, prepared)
        )

        def consume():
            return [
                cls.to_framework_output(result, generations)
                for result, generations in client.training_results(
                    prepared,
                    current_parameter_version=current_parameter_version,
                    tokenizer=tokenizer,
                    timeout=timeout,
                )
            ]

        try:
            await asyncio.shield(submission)
            return await asyncio.to_thread(consume)
        except asyncio.CancelledError as cancelled:
            try:
                await asyncio.shield(submission)
            except Exception as error:
                cancelled.add_note(
                    "Submission outcome uncertain: " + type(error).__name__
                )

            # Only this batch's episodes are cancelled, never every episode in
            # a shared RunSpec. A transport failure is reported, not hidden.
            def cancel_batch():
                for episode in prepared["episodes"]:
                    client.cancel(
                        episode["episode_id"], reason="Trainer cancelled its rollout"
                    )

            try:
                await asyncio.to_thread(cancel_batch)
            except Exception as error:
                cancelled.add_note(
                    "Episode cancellation not confirmed: " + type(error).__name__
                )
            raise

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
