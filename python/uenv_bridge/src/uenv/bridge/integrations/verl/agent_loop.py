"""One native VeRL AgentLoop; UEnv executes tasks, VeRL owns training."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import random
import ssl
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakKeyDictionary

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
from .sampling import VerlSampler, validate_run, tokenizer_identity, training_agent_id


class _WorkerPreparation:
    """Fixed training inputs, owned for the lifetime of one native sampler worker.

    No channels, gateways, task IDs or sampling parameters are retained here.
    The tokenizer copy keeps its identity stable while VeRL changes padding on
    its own tokenizer during postprocessing.
    """

    def __init__(self, settings, tokenizer):
        self.settings = deepcopy(settings)
        self.tokenizer = deepcopy(tokenizer)
        self.identity = tokenizer_identity(self.tokenizer)
        self.authored = load_yaml(Path(settings["run_spec_path"]))
        self.connection = load_client_settings(settings.get("client_config"),allow_platform=True)
        self.hub = None if self.connection.platform else HubClient(self.connection.hub, cache=Path(settings["output_dir"]) / "hub-cache")
        self.output = Path(settings["output_dir"])
        self.output.mkdir(parents=True, exist_ok=True)
        self.tls = None
        if settings.get("tls"):
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.load_cert_chain(settings["tls"]["cert"], settings["tls"]["key"])
        self._catalogs = {}
        self.platform_slots = asyncio.Semaphore(4) if self.connection.platform else None

    def _resolve(self, dataset):
        authored = deepcopy(self.authored)
        if self.connection.platform:
            # The local launcher saved Web's resolved public projection. VeRL
            # never downloads Hub scoring records or constructs execution plans.
            validate_run(authored)
            return authored, None, SchemaRegistry.bundled()
        selected = authored.get("dataset")
        if selected is not None and {k: selected.get(k) for k in dataset} != dataset:
            raise ValueError("DATASET_IDENTITY_MISMATCH")
        authored["dataset"] = deepcopy(dataset)
        # Only a validation placeholder; each task receives its own live gateway.
        authored["model"]["endpoint"] = "http://127.0.0.1:1/v1"
        authored["model"]["credential_ref"] = ""
        registry = SchemaRegistry.bundled()
        run, index = resolve_hub_run(authored, self.hub, registry)
        validate_run(run)
        return run, index, registry

    async def resolve(self, dataset):
        # One in-flight resolution per exact dataset. Awaiting task cancellation
        # does not cancel preparation needed by other samples in this worker.
        key = json.dumps(dataset, sort_keys=True)
        pending = self._catalogs.get(key)
        if pending is None:
            pending = asyncio.create_task(asyncio.to_thread(self._resolve, deepcopy(dataset)))
            self._catalogs[key] = pending
        try:
            return await asyncio.shield(pending)
        except BaseException:
            if pending.done() and not pending.cancelled() and pending.exception() is not None:
                if self._catalogs.get(key) is pending:
                    del self._catalogs[key]
            raise


# VeRL 0.7.1 constructs an AgentLoop per sample, but injects the same native
# server manager throughout one worker's lifetime, in sync and fully async mode.
# Weak keys bound reuse to that owner; values never reference the manager.
_worker_preparations = WeakKeyDictionary()


class UEnvAgentLoop(AgentLoopBase):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A text task can use a model which also ships an image processor. UEnv
        # renders its real messages with the tokenizer; VerlSampler still rejects
        # non-text content before invoking the native model manager.
        # Do not mutate VeRL's processor or imply support for multimodal tasks.
        preparation = _worker_preparations.get(self.server_manager)
        if preparation is None:
            preparation = _WorkerPreparation(
                OmegaConf.to_container(self.config.uenv, resolve=True), self.tokenizer,
            )
            _worker_preparations[self.server_manager] = preparation
        self.preparation = preparation

    async def run(self, sampling_params, *, task, private_data=None, **framework_fields):
        preparation = self.preparation
        settings = preparation.settings
        template, index, registry = await preparation.resolve(task["dataset"])
        run = deepcopy(template)
        continuous_builder = None
        if training_agent_id(run) == "agents/openhands":
            continuous = self.data_config.get("continuous_token", {})
            if not continuous.get("enable", False):
                raise ValueError("OpenHands training requires data.continuous_token.enable")
            from verl.utils.tokenizer.continuous_token_wiring import create_continuous_token_builder
            continuous_builder = create_continuous_token_builder(
                preparation.tokenizer, model_family=continuous.get("model_family", "auto"),
                model_path=self.config.actor_rollout_ref.model.path,
                chat_template_kwargs=self.apply_chat_template_kwargs)
        sampler = VerlSampler(self.server_manager, preparation.tokenizer, identity=preparation.identity,
            model_id=self.config.actor_rollout_ref.model.path,
            prompt_length=self.rollout_config.prompt_length,
            response_length=self.rollout_config.response_length, sampling_params=sampling_params,
            chat_template_kwargs=self.apply_chat_template_kwargs,
            tool_parser_format=getattr(getattr(self.rollout_config, "multi_turn", None), "format", "hermes"),
            continuous_token_builder=continuous_builder)
        gateway = ModelGateway(sampler.generate, max_concurrent=1)
        client = None
        outbound = None
        slot_acquired = False
        try:
            if preparation.platform_slots is not None:
                await preparation.platform_slots.acquire()
                slot_acquired = True
            bound = await gateway.start(host='127.0.0.1' if preparation.connection.platform else settings["listen_host"],
                ssl_context=None if preparation.connection.platform else preparation.tls)
            host = settings["advertise_host"]
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            endpoint = f"{'https' if preparation.tls else 'http'}://{host}:{urlsplit(bound).port}/v1"
            run["model"]["endpoint"] = endpoint
            for key in ("temperature", "top_p"):
                run["model"]["generation"][key] = sampling_params[key]
            if run["model"]["model_id"] != sampler.model_id:
                raise ValueError("UEnv model_id must equal actor_rollout_ref.model.path")
            if run["model"]["generation"]["max_output_tokens"] > self.rollout_config.response_length:
                raise ValueError("UEnv output budget exceeds VeRL response_length")
            run["run_id"] = str(uuid4())
            sample = {"task": deepcopy(task)}
            if preparation.connection.platform:
                if private_data is not None:
                    raise ValueError('PLATFORM_PRIVATE_DATA_NOT_ACCEPTED')
                from uenv.bridge.model_sessions import OutboundModelSession
                from uenv.bridge.management_gateway import ManagementGatewayClient
                from uenv.bridge.gateway_training import GatewayTrainingClient
                manager = ManagementGatewayClient(preparation.connection.management,
                    token_file=preparation.connection.management_token_file)
                outbound = await OutboundModelSession(manager,bound).__aenter__()
                client = GatewayTrainingClient(preparation.connection,
                    session_id=outbound.descriptor['session_id'],training_id=settings['training_id'],training_attempt_id=settings.get('training_attempt_id'))
                # The registered task template retains its original endpoint.
                # Web replaces it with the session route after authorization.
                run['model']['endpoint'] = template['model']['endpoint']
                results = await outbound.wait(VerlAdapter.run_batch(client,run,[sample],tokenizer=sampler.identity,
                    timeout=settings['timeout'],seed=random.getrandbits(31)))
                if len(results)!=1: raise ValueError('VERL_EPISODE_RESULT_COUNT_MISMATCH')
                return results[0]
            if private_data is not None:
                sample["private_data"] = deepcopy(private_data)
            # The verified catalog already contains this exact dataset. Without
            # a Hub client, prepare still validates each sample but does not
            # reread/reassemble the same publications on every rollout.
            client = UEnvClient(preparation.connection.server, registry=registry, index=index)
            training_id = settings.get("training_id")
            if training_id:
                await asyncio.to_thread(client.management.register_run, {
                    "run_id": run["run_id"], "name": "", "purpose": "training",
                    "dataset_package": run["dataset_package"], "datasets": [task["dataset"]],
                    "planned_episodes": 1, "training_id": training_id,
                })
            else:
                # Explicit legacy direct VeRL launch: retained solely for CLI export compatibility.
                with (preparation.output/f"run-{run['run_id']}.json").open("x", encoding="utf-8") as stream:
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
                try:
                    if outbound is not None: await outbound.__aexit__(None,None,None)
                finally:
                    await gateway.close()
                    if slot_acquired: preparation.platform_slots.release()
