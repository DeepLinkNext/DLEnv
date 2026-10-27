"""Native per-sample callback; UEnv executes and validates complete episodes."""
import asyncio
from contextlib import aclosing
from copy import deepcopy
import json
from pathlib import Path
import random
import ssl
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakKeyDictionary

from uenv.sdk import SchemaRegistry
from uenv.sdk.hub import HubClient
from uenv.sdk.package_loader import load_yaml
from ...client import UEnvClient, resolve_hub_run
from ...client_settings import load_client_settings
from ...model_gateway import ModelGateway
from ...training import iter_training_batch
from ...training_data import PreparedTrainingInput
from ..sampling import tokenizer_identity
from .configuration import validate_run
from .dataset import read_sample
from .sampling import SlimeSampler
from .adapter import to_sample


class Preparation:
    """Immutable inputs shared only within one native rollout owner's event loop."""
    def __init__(self, args):
        from slime.utils.processing_utils import load_tokenizer
        self.tokenizer = load_tokenizer(args.hf_checkpoint, trust_remote_code=False)
        self.identity = tokenizer_identity(self.tokenizer, identifier="tokenizers/slime")
        self.connection = load_client_settings(args.uenv["client_config"], allow_platform=True)
        self.registry = SchemaRegistry.bundled()
        self.rows, self.templates, self.indices = {}, {}, {}
        hub = None if self.connection.platform else HubClient(
            self.connection.hub, cache=Path(args.uenv["output_dir"]) / "hub-cache")
        for partition, setting in (("train", "run_spec_path"), ("validation", "validation_run_spec_path")):
            path = Path(args.uenv[setting])
            self.rows[partition] = PreparedTrainingInput(path.parent / "samples.jsonl")
            authored = load_yaml(path)
            if self.connection.platform:
                template, index = authored, None
            else:
                # Prepared RunSpec no longer contains the authored dataset selector.
                # Reattach its exact task identity so resolve_hub_run installs the
                # publication metadata required by UEnvClient.prepare, as in verl.
                authored["dataset"] = deepcopy(self.rows[partition][0]["task"]["dataset"])
                template, index = resolve_hub_run(authored, hub, self.registry)
            validate_run(template)
            self.templates[partition], self.indices[partition] = template, index
        self.tls = None
        if args.uenv.get("tls") and not self.connection.platform:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.load_cert_chain(args.uenv["tls"]["cert"], args.uenv["tls"]["key"])


_preparations = WeakKeyDictionary()


async def generate(args, sample, sampling_params, evaluation=False):
    loop = asyncio.get_running_loop()
    owners = _preparations.setdefault(loop, {})
    key = (args.hf_checkpoint, json.dumps(args.uenv, sort_keys=True))
    pending = owners.get(key)
    if pending is None:
        pending = asyncio.create_task(asyncio.to_thread(Preparation, args))
        owners[key] = pending
    try:
        preparation = await asyncio.shield(pending)
    except BaseException:
        if pending.done() and not pending.cancelled() and pending.exception() is not None:
            owners.pop(key, None)
        raise
    row = read_sample(preparation.rows, sample, evaluation=evaluation)
    partition = "validation" if evaluation else "train"
    template = preparation.templates[partition]
    run = deepcopy(template)
    sampler = SlimeSampler(args, preparation.tokenizer, preparation.identity, sampling_params)
    gateway = ModelGateway(sampler.generate, max_concurrent=1)
    client = outbound = None
    try:
        bound = await gateway.start(
            host="127.0.0.1" if preparation.connection.platform else args.uenv["listen_host"],
            ssl_context=preparation.tls)
        for name in ("temperature", "top_p"):
            run["model"]["generation"][name] = sampling_params[name]
        run["run_id"] = str(uuid4())
        if preparation.connection.platform:
            if set(row) != {"task"}:
                raise ValueError("PLATFORM_PRIVATE_DATA_NOT_ACCEPTED")
            from ...model_sessions import OutboundModelSession
            from ...management_gateway import ManagementGatewayClient
            from ...gateway_training import GatewayTrainingClient
            manager = ManagementGatewayClient(preparation.connection.management,
                token_file=preparation.connection.management_token_file)
            outbound = await OutboundModelSession(manager, bound).__aenter__()
            client = GatewayTrainingClient(preparation.connection,
                session_id=outbound.descriptor["session_id"], training_id=args.uenv["training_id"],
                training_attempt_id=args.uenv.get("training_attempt_id"))
            run["model"]["endpoint"] = template["model"]["endpoint"]
        else:
            host = args.uenv["advertise_host"]
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            run["model"]["endpoint"] = f"{'https' if preparation.tls else 'http'}://{host}:{urlsplit(bound).port}/v1"
            run["model"]["credential_ref"] = ""
            client = UEnvClient(preparation.connection.server, registry=preparation.registry,
                                index=preparation.indices[partition])
            await asyncio.to_thread(client.management.register_run, {
                "run_id": run["run_id"], "name": "", "purpose": "training",
                "dataset_package": run["dataset_package"], "datasets": [row["task"]["dataset"]],
                "planned_episodes": 1, "training_id": args.uenv["training_id"]})

        async def collect():
            async with aclosing(iter_training_batch(client, run, [row], tokenizer=preparation.identity,
                    timeout=args.uenv["timeout"], seed=random.getrandbits(31))) as outputs:
                return [value async for value in outputs]

        results = await outbound.wait(collect()) if outbound else await collect()
        if len(results) != 1:
            raise ValueError("SLIME_EPISODE_RESULT_COUNT_MISMATCH")
        return to_sample(sample, *results[0], preparation.tokenizer)
    finally:
        # collect() closes and waits for iter_training_batch before releasing model resources.
        try:
            await sampler.close()
        finally:
            try:
                if outbound:
                    await outbound.__aexit__(None, None, None)
            finally:
                try:
                    await gateway.close()
                finally:
                    if client:
                        client.close()


generate.abort_mode = "request"
