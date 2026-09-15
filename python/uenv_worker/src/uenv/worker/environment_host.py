"""Environment lifecycle inside the task process; ComponentHost owns tools."""

import time

from uenv.sdk import EnvironmentContext, task_from_wire, to_wire

from .rpc import RpcError


class EnvironmentHost:
    def __init__(self, package, component, registry, session, artifacts):
        # Bootstrap has verified and installed the exact package before imports.
        self.package, self.component, self.registry = package, component, registry
        self.session, self.artifacts = session, artifacts
        self.environment = None
        self.context = None
        self.tools = None  # Assigned the one task ToolHost by ComponentHost.
        self._reset = False
        self._closed = False

    def bind(self, peer):
        from .session import RpcFileStore

        if self.artifacts is None:
            self.artifacts = RpcFileStore(peer)
        return {
            "environment.prepare": self.prepare,
            "environment.reset": self.reset,
            "environment.state_snapshot": self.state_snapshot,
            "host.close": self.close,
        }

    def prepare(self, params):
        if self.environment is not None or params["dataset_package"] != self.component:
            raise RpcError("ENVIRONMENT_PACKAGE_MISMATCH")
        if self.session is None:
            from .session import SandboxSession

            self.session = SandboxSession(params["session"], "/workspace")
        if params["session"] != self.session.identity:
            raise RpcError("ENVIRONMENT_SESSION_MISMATCH")
        config = params["environment"]
        expected = self.package.get("environment_config_model")
        expected = (
            expected.__schema_id__
            if expected
            else self.package["declaration"]["models"].get(
                "environment_config", "uenv://schemas/vnext/EmptyConfig"
            )
        )
        if config["schema_ref"] != expected:
            raise RpcError("ENVIRONMENT_CONFIG_SCHEMA_MISMATCH")
        self.registry.validate("TypedConfig", config)
        self.environment = self.package["environment"](config["data"])

    def _context(self, remaining, seed=None):
        seed = self.context.seed if seed is None and self.context else seed
        self.context = EnvironmentContext(
            self.registry,
            self.artifacts,
            lambda: False,
            time.monotonic() + remaining / 1000,
            seed,
            self.session,
        )
        return self.context

    def reset(self, params):
        if self.environment is None or self._reset:
            raise RpcError("ENVIRONMENT_RESET_STATE_INVALID")
        self.registry.validate("TaskSpec", params["task"])
        task = task_from_wire(params["task"], self.package["input_model"])
        self._reset = True
        result = to_wire(
            self.environment.reset(
                task, self._context(params["remaining_timeout_ms"], params["seed"])
            )
        )
        self.registry.validate("Observation", result)
        return result

    def state_snapshot(self, params):
        if self.tools is None or not self.tools.frozen:
            raise RpcError("TOOLS_NOT_FROZEN")
        state = self.environment.state_snapshot(
            self._context(params["remaining_timeout_ms"])
        )
        result = to_wire(state)
        if result is not None:
            expected = self.package.get("state_model")
            if expected is None or not isinstance(state, expected):
                raise RpcError("ENVIRONMENT_STATE_SCHEMA_MISMATCH")
            self.registry.validate("TypedConfig", result)
        return result

    def close(self, params=None):
        if self._closed:
            return None
        try:
            if self.session is not None:
                self.session.freeze_tools()
            if self.environment is not None:
                self.environment.close(
                    self._context(5000, seed=self.context.seed if self.context else 0)
                )
        finally:
            self._closed = True
