"""Framework-neutral example: adapt an already normalized task and real token records."""
from contextlib import aclosing
from copy import deepcopy
from dataclasses import dataclass

from uenv.bridge.model_gateway import ModelGateway
from uenv.bridge.training import iter_training_batch
from uenv.sdk.training_records import parameter_version_bounds


@dataclass
class TaskSample:
    task: dict
    private_data: dict | None = None


@dataclass
class TokenSequence:
    generation_id: str
    input_ids: list[int]
    output_ids: list[int]
    logprobs: list[float]
    loss_mask: list[int]
    parameter_version_min: int
    parameter_version_max: int


@dataclass
class TrainingEpisode:
    episode_id: str
    task_id: str
    reward: float
    generations: list[TokenSequence]
    score: dict


def to_uenv_request(sample: TaskSample) -> dict:
    # task/private_data come from prepare_raw or exported Hub training input.
    request = {"task": deepcopy(sample.task)}
    if sample.private_data is not None:
        request["private_data"] = deepcopy(sample.private_data)
    return request


def to_framework_output(result: dict, generations: list[dict]) -> TrainingEpisode:
    # Called only after Bridge validates identity, score, tokens and versions.
    sequences = [TokenSequence(
        generation_id=g["generation_id"], input_ids=list(g["input_token_ids"]),
        output_ids=list(g["output_token_ids"]), logprobs=list(g["output_logprobs"]),
        loss_mask=list(g["loss_mask"]),
        parameter_version_min=parameter_version_bounds(g)[0],
        parameter_version_max=parameter_version_bounds(g)[1],
    ) for g in generations]
    return TrainingEpisode(result["episode_id"], result["task_id"],
                           result["score"]["reward"], sequences, deepcopy(result["score"]))


async def run_batch(client, run, samples, *, generate,
                    tokenizer, bind="127.0.0.1", port=9001, public_endpoint=None,
                    ssl_context=None, timeout=600):
    """Sample one batch. The framework updates weights after this function returns.

    generate is the framework's async real-generation callback. A remote Worker
    needs a reachable HTTPS public_endpoint and a matching TLS certificate.
    """
    if bind not in {"127.0.0.1", "localhost", "::1"} and not public_endpoint:
        raise ValueError("Remote workers require a reachable public_endpoint")
    gateway = ModelGateway(generate)
    try:
        endpoint = await gateway.start(host=bind, port=port, ssl_context=ssl_context)
        configured = deepcopy(run)
        configured["model"]["endpoint"] = public_endpoint or endpoint
        configured["model"]["credential_ref"] = ""
        async with aclosing(iter_training_batch(
            client, configured, [to_uenv_request(sample) for sample in samples],
            tokenizer=tokenizer,
            timeout=timeout,
        )) as results:
            return [to_framework_output(result, generations)
                    async for result, generations in results]
    finally:
        await gateway.close()
