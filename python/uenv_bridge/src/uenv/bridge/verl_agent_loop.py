"""VeRL's AgentLoop hook for the unified UEnv episode service.

VeRL owns sampling services, weight updates and the current-version reader.
The selected UEnv Agent owns interaction. No local model or dataset-specific
agent loop runs in this hook.
"""

import asyncio
from copy import deepcopy
from pathlib import Path

from verl.experimental.agent_loop.agent_loop import AgentLoopBase

from uenv.sdk import SchemaRegistry
from uenv.sdk.package_loader import load_yaml
from uenv.sdk.run_config import prepare_run
from uenv.bridge import UEnvClient
from uenv.bridge.verl_adapter import VerlAdapter
from uenv.bridge.client_settings import load_client_settings


class UEnvAgentLoop(AgentLoopBase):
    def __init__(
        self,
        *args,
        endpoint=None,
        run_spec_path,
        tokenizer_identity,
        current_parameter_version,
        timeout=600,
        index=None,
        hub_endpoint=None,
        client_config=None,
        registry=None,
        **kwargs,
    ):
        # VeRL passes its own tokenizer/processor/server manager through here.
        super().__init__(*args, **kwargs)
        self.registry = registry or SchemaRegistry.bundled()
        if index is not None and not isinstance(index, dict):
            from omegaconf import OmegaConf
            index = OmegaConf.to_container(index, resolve=True)
        self.index = deepcopy(index)
        for schema in (index or {}).get("schemas", []):
            self.registry.register(schema)
        from uenv.sdk.hub import HubClient
        authored_run = load_yaml(Path(run_spec_path))
        connection = load_client_settings(client_config, server=endpoint, hub=hub_endpoint,
            require_hub=self.index is None and "schema_version" not in authored_run)
        self.hub = HubClient(connection.hub) if connection.hub else None
        if self.index is None and self.hub is not None:
            from .client import resolve_hub_run
            self.run_spec, self.index = resolve_hub_run(authored_run, self.hub, self.registry)
        else:
            self.run_spec = prepare_run(authored_run, self.index, self.registry)
        if self.run_spec["purpose"] != "training":
            raise ValueError("TRAINING_PURPOSE_REQUIRED")
        if not callable(current_parameter_version):
            raise TypeError(
                "Trainer must supply a callable current_parameter_version reader"
            )
        # Hydra may provide DictConfig; resolve only this identity, never flatten
        # arbitrary configuration or use a metadata dictionary for execution.
        if not isinstance(tokenizer_identity, dict):
            from omegaconf import OmegaConf

            tokenizer_identity = OmegaConf.to_container(
                tokenizer_identity, resolve=True
            )
        self.registry.validate("ResolvedComponent", tokenizer_identity)
        self.tokenizer_identity = deepcopy(tokenizer_identity)
        self.current_parameter_version = current_parameter_version
        self.endpoint = connection.server
        self.timeout = timeout

    def check_sampling(self, sampling_params):
        """Reject a second effective sampling source instead of overriding RunSpec."""
        if not isinstance(sampling_params, dict):
            raise TypeError("VeRL sampling_params must be an object")
        generation = self.run_spec["model"]["generation"]
        expected = {
            "temperature": generation["temperature"],
            "top_p": generation["top_p"],
            "top_k": -1,
            "repetition_penalty": 1.0,
            "logprobs": True,
        }
        if (
            set(sampling_params) != set(expected)
            or any(
                type(sampling_params[key]) is bool
                if key != "logprobs"
                else type(sampling_params[key]) is not bool
                for key in expected
            )
            or sampling_params != expected
        ):
            raise ValueError("VERL_SAMPLING_DIFFERS_FROM_RUNSPEC")

    async def run(
        self, sampling_params, *, task, private_data=None, **framework_fields
    ):
        """VeRL supplies canonical task/private_data columns from prepared samples.

        Framework fields such as raw_prompt/index are bookkeeping only. They
        cannot replace task data, ground truth or any RunSpec configuration.
        """
        self.check_sampling(sampling_params)
        sample = {"task": deepcopy(task)}
        if private_data is not None:
            sample["private_data"] = deepcopy(private_data)
        client = UEnvClient(
            self.endpoint, registry=self.registry, index=self.index,
            **({"hub":self.hub} if self.hub is not None else {})
        )
        try:
            outputs = await VerlAdapter.run_batch(
                client,
                deepcopy(self.run_spec),
                [sample],
                current_parameter_version=self.current_parameter_version,
                tokenizer=self.tokenizer_identity,
                timeout=self.timeout,
            )
            if len(outputs) != 1:
                raise ValueError("VERL_EPISODE_RESULT_COUNT_MISMATCH")
            return outputs[0]
        finally:
            await asyncio.to_thread(client.close)
