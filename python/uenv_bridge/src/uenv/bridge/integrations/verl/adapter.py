"""Conversion boundary for VeRL v0.9.0 AgentLoopOutput.

The caller first validates records with TrainingSampleBuilder. The ordinary
VeRL algorithm consumes the episode reward; process scores remain unchanged in
extra_fields["score"] for a Trainer which explicitly supports them.
"""

from copy import deepcopy
from uenv.sdk.training_records import parameter_version_bounds


class VerlAdapter:
    @classmethod
    async def run_batch(cls, client, run, samples, **options):
        """Compatibility batch API; use iter_batch for incremental consumption."""
        from contextlib import aclosing
        async with aclosing(cls.iter_batch(client, run, samples, **options)) as results:
            return [output async for output in results]

    @classmethod
    async def iter_batch(
        cls, client, run, samples, *, tokenizer,
        timeout=600, seed=0,
    ):
        """Convert the shared Bridge training stream to VeRL outputs."""
        from contextlib import aclosing
        from ...training import iter_training_batch

        async with aclosing(iter_training_batch(
            client, run, samples,
            tokenizer=tokenizer, timeout=timeout, seed=seed,
        )) as results:
            async for result, generations in results:
                yield cls.to_framework_output(result, generations)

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
                            "tokenizer",
                        )
                    },
                    **{key: deepcopy(generation[key]) for key in
                       ("policy_version", "parameter_version", "parameter_version_range") if key in generation},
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
                "min_global_steps": min(parameter_version_bounds(g)[0] for g in generations),
                "max_global_steps": max(parameter_version_bounds(g)[1] for g in generations),
                **{
                    key: result[key]
                    for key in ("run_id", "episode_id", "attempt_id", "dataset", "sample_id")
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
