"""One validated run-result cursor shared by waiting and bounded evaluation."""

from copy import deepcopy
import math
import time


class ResultReader:
    """Read known episode results, optionally activating waits after submission.

    Results for known but inactive episodes are retained: an idempotent retry
    can encounter their old results before it resubmits their child batch.
    """

    def __init__(self, client, prepared, *, timeout, poll_interval=0.2, stop_event=None, on_idle=None,
                 deadline=None, observation_plan=None):
        if (timeout is not None and (
            type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
        )) or not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("wait limits must be positive and finite")
        if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
            raise ValueError("deadline must be finite")
        if observation_plan is None:
            request = deepcopy(prepared)
            client.registry.validate("BatchRequest", request)
        else:
            from .management_client import validate_observation_plan
            plan = deepcopy(observation_plan)
            validate_observation_plan(client.registry, plan)
            request = {"run_spec": {"run_id": plan["registration"]["run_id"]},
                       "episodes": [{"episode_id": e["episode_id"], "task": {
                           "sample_id": e["sample_id"], "dataset": e["dataset"]}} for e in plan["episodes"]]}
        self.client = client
        self.run_id = request["run_spec"]["run_id"]
        self.execution_kind = request["run_spec"].get("execution_kind", "agent_episode")
        self.pending = {e["episode_id"]: e for e in request["episodes"]}
        if len(self.pending) != len(request["episodes"]):
            raise ValueError("Duplicate episode identity")
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.stop_event = stop_event
        self.on_idle = on_idle
        self.deadline = deadline
        self.active = {}
        self.ready = {}
        self.cursor = 0

    def activate(self, episode_ids):
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        for episode_id in episode_ids:
            if episode_id not in self.pending or episode_id in self.active:
                raise ValueError("Episode wait already activated or completed")
            self.active[episode_id] = deadline

    def _check_wait(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise InterruptedError("Result reader stopped")
        if self.active and self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError("Evaluation deadline exceeded; execution was not cancelled")
        deadlines = [value for value in self.active.values() if value is not None]
        if deadlines and time.monotonic() >= min(deadlines):
            raise TimeoutError("Result wait timed out; execution was not cancelled")

    def _take(self, episode_id):
        del self.active[episode_id]
        del self.pending[episode_id]
        return self.ready.pop(episode_id)

    def __iter__(self):
        while self.active:
            self._check_wait()
            while True:
                episode_id = next((eid for eid in self.active if eid in self.ready), None)
                if episode_id is None:
                    break
                yield self._take(episode_id)
                self._check_wait()
            if not self.active:
                break
            options = {} if self.deadline is None else {"timeout": self.deadline - time.monotonic()}
            self._check_wait()
            for event in self.client.results(self.run_id, after_sequence=self.cursor, **options):
                self._check_wait()
                self.cursor = event["sequence"]
                result = event["result"]
                episode_id = result["episode_id"]
                episode = self.pending.get(episode_id)
                if episode is None:
                    continue
                if result["run_id"] != self.run_id:
                    raise ValueError("Result identity does not match submitted episode")
                if (self.execution_kind != "instance_interaction"
                        and (result["sample_id"] != episode["task"]["sample_id"]
                             or result["dataset"] != episode["task"]["dataset"])):
                    raise ValueError("Result identity does not match submitted episode")
                self.ready[episode_id] = result
                if episode_id in self.active:
                    yield self._take(episode_id)
            if self.active and not self.ready.keys() & self.active.keys():
                if self.on_idle is not None:
                    self.on_idle()
                deadlines = [value for value in self.active.values() if value is not None]
                if self.deadline is not None:
                    deadlines.append(self.deadline)
                delay = self.poll_interval if not deadlines else min(
                    self.poll_interval, max(0, min(deadlines) - time.monotonic())
                )
                (self.stop_event.wait if self.stop_event is not None else time.sleep)(delay)
