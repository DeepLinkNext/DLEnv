"""Trusted model transport process; never imports or runs an Agent."""

from .openai_model_provider import OpenAIModelProvider
from .rpc import RpcError
from copy import deepcopy


class ModelHost:
    def __init__(self, registry, definitions, credential_resolver=lambda ref: "", *, authorized_model=None):
        self.registry = registry
        self.provider = OpenAIModelProvider(definitions, credential_resolver)
        self.authorized_model = deepcopy(authorized_model)
        if self.authorized_model is not None:
            registry.validate("ModelSpec", self.authorized_model)

    def bind(self, peer):
        from uenv.sdk.artifact_io import read_artifact

        self.provider.read_artifact = lambda ref: read_artifact(
            peer, "model.read_artifact", ref
        )
        self.provider.acquire_permit = lambda request: peer.request(
            "model.acquire_permit", request
        )
        self.provider.release_permit = lambda request: peer.request(
            "model.release_permit", request
        )
        return {"model.generate": self.generate, "host.close": self.close}

    def generate(self, command):
        self.registry.validate("ModelSpec", command["model"])
        if self.authorized_model is not None:
            requested = deepcopy(command["model"])
            configured = self.authorized_model["generation"]["max_output_tokens"]
            requested_limit = requested["generation"]["max_output_tokens"]
            # The existing runtime can reduce remaining output tokens. Every
            # other setting remains pinned to the accepted execution plan.
            requested["generation"]["max_output_tokens"] = configured
            if requested != self.authorized_model or requested_limit > configured:
                raise RpcError("MODEL_EXECUTION_PLAN_MISMATCH")
        for message in command["messages"]:
            self.registry.validate("Message", message)
        for binding in command["tools"]:
            self.registry.validate("ResolvedToolBinding", binding)
        return self.provider.generate(command)

    def close(self, params=None):
        return None
