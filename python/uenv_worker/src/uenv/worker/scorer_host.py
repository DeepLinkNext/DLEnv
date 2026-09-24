"""Only this role receives private scoring materials and scoring callbacks."""

import time
import threading
from copy import deepcopy

from uenv.sdk import (
    ScoreInput,
    ScoreResult,
    model_to_envelope,
    model_from_envelope,
    task_from_wire,
    to_wire,
)
from uenv.sdk.artifact_io import read_artifact
from uenv.sdk.trajectory import load_trajectory

from .rpc import RpcError


class ScorerHost:
    def __init__(self, package, component, registry):
        self.package, self.component, self.registry = package, component, registry
        self.called = False
        self.closed = False
        self._deadline = None
        self._state_lock = threading.Lock()

    def bind(self, peer):
        self.peer = peer
        return {"scorer.score": self.score, "host.close": self.close}

    def score(self, params):
        with self._state_lock:
            if self.called or self.closed or params["dataset_package"] != self.component:
                raise RpcError("SCORER_CALL_STATE_INVALID")
        request = params["request"]
        self.registry.validate("ScoreInput", request)
        values = {
            "task": task_from_wire(request["task"], self.package["input_model"]),
            "final_answer": request["final_answer"],
            "trajectory_ref": request["trajectory_ref"],
        }
        for field in ("private_data", "state"):
            if field in request:
                model = self.package.get(field + "_model")
                if model is None:
                    raise RpcError("SCORER_INPUT_SCHEMA_MISMATCH")
                values[field] = model_from_envelope(model, request[field])
        remaining = params["remaining_timeout_ms"]
        if type(remaining) is not int or remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        # Validation can overlap on RPC threads. Claim this host exactly once,
        # and recheck cancellation before invoking any author code.
        with self._state_lock:
            if self.called or self.closed:
                raise RpcError("SCORER_CALL_STATE_INVALID")
            self.called = True
            self._deadline = time.monotonic() + remaining / 1000
        try:
            # 所有数据集走同一构造/调用路径，业务规则只在包内的 Scorer.score。
            scorer = self.package["scorer"](
                sandbox=self._sandbox,
                read_artifact=self._read_artifact, read_trajectory=self._read_trajectory,
            )
            self._remaining_timeout_ms()
            result = scorer.score(ScoreInput(**values))
            self._remaining_timeout_ms()
            if not isinstance(result, ScoreResult):
                raise TypeError("Scorer.score must return ScoreResult")
            # Rust fills status/scorer and validates the complete wire result.
            return to_wire(result)
        finally:
            # 能力只在这一次评分中有效，评分结束或异常后不能继续读取/发起测试。
            with self._state_lock:
                self._deadline = None

    def _remaining_timeout_ms(self):
        with self._state_lock:
            if self.closed:
                raise RuntimeError("EPISODE_CANCELLED")
            if self._deadline is None:
                raise RuntimeError("SCORER_NOT_ACTIVE")
            remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        return max(1, int(remaining * 1000))

    def _read_artifact(self, reference):
        self._remaining_timeout_ms()
        # 沿用原有评分专用 RPC；权限和每块文件的身份检查仍由 Runtime 执行。
        result = read_artifact(self.peer, "scoring.read_artifact", reference)
        self._remaining_timeout_ms()
        return result

    def _read_trajectory(self, request):
        self._remaining_timeout_ms()
        manifest, events = load_trajectory(
            request.trajectory_ref, self._read_artifact, self.registry,
            identity={"task_id": request.task.task_id},
        )
        if manifest["trajectory_status"] != "scoring_checkpoint":
            raise ValueError("Expected this task scoring checkpoint")
        self._remaining_timeout_ms()
        return events

    def _sandbox(self, operation, **params):
        remaining = self._remaining_timeout_ms()
        result = self.peer.request("scoring.sandbox", {"operation": operation, **params}, timeout=remaining / 1000)
        self._remaining_timeout_ms()
        return result

    def close(self, params=None):
        with self._state_lock:
            self.closed = True
