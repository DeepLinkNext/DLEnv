"""Environment lifecycle inside the task process; TaskHost owns tools."""

from uenv.sdk import task_from_wire, to_wire

from .rpc import RpcError
from .session import environment_operation


class EnvironmentHost:
    def __init__(self, package, component, registry, session, artifacts):
        # Bootstrap has verified and installed the exact package before imports.
        self.package, self.component, self.registry = package, component, registry
        self.session, self.artifacts = session, artifacts
        self.environment = None
        self._reset = False
        self._finalized = False
        self._task = None
        self._closed = False

    def bind(self, peer):
        from .session import RpcFileStore

        if self.artifacts is None:
            self.artifacts = RpcFileStore(peer)
        if self.session is not None:
            self.session._artifacts = self.artifacts
        return {
            "environment.prepare": self.prepare,
            "environment.reset": self.reset,
            "environment.finalize": self.finalize,
            "host.close": self.close,
        }

    def prepare(self, params):
        if self._closed or self.environment is not None or params["dataset_package"] != self.component:
            raise RpcError("ENVIRONMENT_PACKAGE_MISMATCH")
        if self.session is None:
            from .session import SandboxSession

            self.session = SandboxSession(params["session"], "/workspace", artifacts=self.artifacts)
        if params["session"] != self.session.identity:
            raise RpcError("ENVIRONMENT_SESSION_MISMATCH")
        self.environment = self.package["environment"](
            workspace=self.session, artifacts=self.artifacts
        )

    def reset(self, params):
        if self._closed or self.environment is None or self._reset:
            raise RpcError("ENVIRONMENT_RESET_STATE_INVALID")
        self.registry.validate("TaskSpec", params["task"])
        task = task_from_wire(params["task"], self.package["input_model"])
        self._reset = True
        self._task = task
        with environment_operation(params["remaining_timeout_ms"]):
            result = to_wire(
                self.environment.reset(task, seed=params["seed"])
            )
        self.registry.validate("Observation", result)
        return result

    def finalize(self, params):
        if self._closed or not self._reset or self._finalized:
            raise RpcError("ENVIRONMENT_FINALIZE_STATE_INVALID")
        answer = params["final_answer"]
        if not isinstance(answer, list):
            raise RpcError("INVALID_FINAL_ANSWER")
        for part in answer:
            self.registry.validate("ContentPart", part)
        self._finalized = True
        with self.session.finalization_operation(params["remaining_timeout_ms"]):
            result = to_wire(self.environment.finalize(self._task, answer))
        if not isinstance(result, list):
            raise RpcError("INVALID_FINAL_ANSWER")
        for part in result:
            self.registry.validate("ContentPart", part)
        return result

    def close(self, params=None):
        if self._closed:
            return None
        try:
            if self.session is not None:
                self.session.freeze_tools()
            if self.environment is not None:
                with environment_operation(5000):
                    self.environment.close()
        finally:
            self._closed = True
