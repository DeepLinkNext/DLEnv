"""Training registration and bounded observation, independent of HTTP and Ray imports."""
import hashlib
import json
import math
import time
from uuid import uuid4

from .client import resolve_hub_run

_STATES = {"PENDING": "queued", "RUNNING": "running", "SUCCEEDED": "completed",
           "FAILED": "failed", "STOPPED": "cancelled"}
_TERMINAL = {"completed", "failed", "cancelled"}


def fingerprint(request):
    return hashlib.sha256(json.dumps(request, sort_keys=True, allow_nan=False).encode()).hexdigest()


def register_training(client, hub, identifier, body, *, submitted_at_ms=None):
    run, _ = resolve_hub_run(body["run"], hub, client.registry)
    selected = body["run"]["dataset"]
    dataset = {key: selected[key] for key in ("id", "revision", "split", "subset") if key in selected}
    registration = {
        "training_id": identifier, "name": body.get("name", ""), "mode": body["mode"],
        "dataset_package": run["dataset_package"], "datasets": [dataset],
        "fingerprint": fingerprint(body), "backend_id": identifier, "framework": body.get("framework", "verl"),
    }
    from .integrations import get_framework
    steps = get_framework(body.get("framework", "verl")).total_steps(body.get("trainer", {}))
    if submitted_at_ms is not None:
        registration["submitted_at_ms"] = submitted_at_ms
    if type(steps) is int and steps > 0:
        registration["total_steps"] = steps
    return client.management.register_training(registration)


def metric_summary(row, framework="verl"):
    from .integrations import get_framework
    return get_framework(framework).metric_summary(row)


def training_snapshot(record):
    """Detail and catalog read the same persisted backend observation."""
    observation = record.get("observation", {})
    state = observation.get("state")
    value = {"observed_at_ms": record.get("observed_at_ms")}
    if state in _STATES.values():
        value["job"] = {
            "submission_id": record["target"]["id"],
            "state": next(key for key, mapped in _STATES.items() if mapped == state),
            "start_time_ms": observation.get("started_at_ms"),
            "end_time_ms": observation.get("finished_at_ms"),
            "stop_requested": record["stop_requested"],
        }
        for key in ("sampling_cancelled", "resources_released"):
            if key in observation:
                value["job"][key] = observation[key]
    stale = state not in _TERMINAL and time.time_ns() // 1_000_000 - (record.get("observed_at_ms") or 0) > 60000
    if observation.get("error") or stale:
        value["observation_error"] = observation.get("error") or "TRAINING_OBSERVATION_STALE"
    return value


class TrainingCollector:
    """One bounded poll per job. Durable cursors advance only after Server accepts."""
    def __init__(self, journal, client_factory, training_call):
        self.journal, self.client_factory, self.training_call = journal, client_factory, training_call
        self.owner = "bridge-" + str(uuid4())
        self.sequences = {}

    def poll(self, item):
        identifier, cursor = item["id"], item["cursor"]
        with self.client_factory() as client:
            lease = client.management.claim("training", identifier, self.owner)
            key = (identifier, lease["epoch"])
            record = client.management.get("training", identifier)
            previous = record.get("observation", {})
            sequence = max(self.sequences.get(key, 0), previous.get("sequence", 0)) + 1
            self.sequences[key] = sequence
            observation = {"lease": lease, "sequence": sequence, "source": "ray"}
            complete = False
            try:
                cancellation = item.get("cancel_sampling")
                if cancellation is not None:
                    client.management.stop("training", identifier)
                if cancellation is not None or record.get("stop_requested"):
                    status = self.training_call("stop", identifier, {"cancel_sampling": bool(cancellation)})
                else:
                    status = self.training_call("status", identifier)
                observation["state"] = _STATES[status["state"]]
                for key in ("sampling_cancelled", "resources_released"):
                    if key in status:
                        observation[key] = status[key]
                for source, target in (("start_time_ms", "started_at_ms"), ("end_time_ms", "finished_at_ms")):
                    if type(status.get(source)) is int and status[source] > 0:
                        observation[target] = status[source]
                page = self.training_call("metrics", identifier, {"offset": cursor, "limit": 100})
                if page["records"]:
                    latest = max(page["records"], key=lambda row: row["step"])
                    summary = metric_summary(latest, record.get("training", {}).get("framework", "verl"))
                    if summary["step"] >= previous.get("metrics", {}).get("step", -1):
                        observation["metrics"] = summary
                cursor = page["next_offset"]
                complete = (observation["state"] in _TERMINAL and status.get("resources_released", True)
                            and not page.get("has_more") and not page.get("incomplete"))
                observation["outputs_complete"] = complete
            except Exception:
                # Never leak model text, URLs or credentials in stored read failures.
                observation["error"] = "TRAINING_OBSERVATION_UNAVAILABLE"
            client.management.observe(observation)
            self.journal.collection_checkpoint(identifier, cursor, complete=complete)
