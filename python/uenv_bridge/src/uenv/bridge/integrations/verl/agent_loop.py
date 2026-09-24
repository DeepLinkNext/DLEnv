"""One native VeRL AgentLoop; UEnv executes tasks, VeRL owns training."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import random
import ssl
from urllib.parse import urlsplit
from uuid import uuid4

from omegaconf import OmegaConf
from verl.experimental.agent_loop.agent_loop import AgentLoopBase

from uenv.sdk import SchemaRegistry
from uenv.sdk.hub import HubClient
from uenv.sdk.package_loader import load_yaml
from uenv.bridge import UEnvClient
from uenv.bridge.client import resolve_hub_run
from uenv.bridge.client_settings import load_client_settings
from uenv.bridge.model_gateway import ModelGateway
from .adapter import VerlAdapter
from .sampling import VerlSampler, validate_run


class UEnvAgentLoop(AgentLoopBase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.settings = OmegaConf.to_container(self.config.uenv, resolve=True)
        if self.processor is not None:
            raise ValueError("Current UEnv VeRL integration supports text-only models")

    async def run(self, sampling_params, *, task, private_data=None, **framework_fields):
        settings = self.settings
        sampler = VerlSampler(self.server_manager, self.tokenizer,
            model_id=self.config.actor_rollout_ref.model.path,
            prompt_length=self.rollout_config.prompt_length,
            response_length=self.rollout_config.response_length, sampling_params=sampling_params)
        gateway = ModelGateway(sampler.generate, max_concurrent=1)
        client = None
        try:
            context = None
            if settings.get("tls"):
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(settings["tls"]["cert"], settings["tls"]["key"])
            bound = await gateway.start(host=settings["listen_host"], ssl_context=context)
            host = settings["advertise_host"]
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            endpoint = f"{'https' if context else 'http'}://{host}:{urlsplit(bound).port}/v1"
            authored = load_yaml(Path(settings["run_spec_path"]))
            authored["model"]["endpoint"] = endpoint
            authored["model"]["credential_ref"] = ""
            for key in ("temperature", "top_p"):
                authored["model"].setdefault("generation", {})[key] = sampling_params[key]
            connection = load_client_settings(settings.get("client_config"))
            registry = SchemaRegistry.bundled()
            hub = HubClient(connection.hub)
            if "schema_version" in authored:
                # UEnvClient.prepare loads the dataset's schemas from Hub before
                # validating this resolved RunSpec and the supplied sample.
                run = authored
                index = None
            else:
                run, index = resolve_hub_run(authored, hub, registry)
            validate_run(run)
            if run["model"]["model_id"] != sampler.model_id:
                raise ValueError("UEnv model_id must equal actor_rollout_ref.model.path")
            if run["model"]["generation"]["max_output_tokens"] > self.rollout_config.response_length:
                raise ValueError("UEnv output budget exceeds VeRL response_length")
            run["run_id"] = str(uuid4())
            sample = {"task": deepcopy(task)}
            if private_data is not None:
                sample["private_data"] = deepcopy(private_data)
            client = UEnvClient(connection.server, registry=registry, index=index, hub=hub)
            output = Path(settings["output_dir"])
            output.mkdir(parents=True, exist_ok=True)
            with (output/f"run-{run['run_id']}.json").open("x", encoding="utf-8") as stream:
                json.dump({"run_id":run["run_id"]},stream)
            results = await VerlAdapter.run_batch(client, run, [sample], tokenizer=sampler.identity,
                timeout=settings["timeout"], seed=random.getrandbits(31))
            if len(results) != 1:
                raise ValueError("VERL_EPISODE_RESULT_COUNT_MISMATCH")
            return results[0]
        finally:
            # iter_training_batch owns cancellation of submitted UEnv tasks.
            # Upstream creates one AgentLoop per call and has no close hook.
            try:
                if client is not None:
                    await asyncio.to_thread(client.close)
            finally:
                await gateway.close()
