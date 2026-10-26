"""Resolve administrator warmup intents; Server and Worker own their lifecycle."""
import time

from uenv.sdk.component_registry import (Publications, builtin_backends,
                                         selection_catalog, warmup_selections)


def warm_resource(client, hub, intent_id, body, progress):
    role = {"dataset": "datasets", "agent": "agents", "tools": "tools"}.get(body["role"])
    if role is None:
        raise ValueError("PACKAGE_ROLE_MISMATCH")
    entry = ({**body["dataset"], "process_profiles": body.get("process_profiles", [])}
             if role == "datasets" else body["component"])
    components = {role: [entry]}
    backend = builtin_backends()
    metadata = selection_catalog(Publications(hub), components, backend)
    if role == "datasets" and metadata["datasets"][0]["manifest"]["dataset_package"] != body["component"]:
        raise ValueError("DATASET_PACKAGE_MISMATCH")
    selections = warmup_selections(metadata, components, backend)
    reports = []
    # Transport-sized batches share the Server queue; this observer owns no retries.
    for offset in range(0, len(selections), 128):
        batch_id = intent_id if len(selections) <= 128 else f"{intent_id}-{offset // 128}"
        request = {"intent_id": batch_id, "worker_ids": body["worker_ids"],
                   "selections": selections[offset:offset + 128]}
        client.registry.validate("ResourceWarmupRequest", request)
        current = client.management.warm_resources(request)
        while any(item["state"] in {"pending", "preparing"} for item in current["preparations"]):
            progress("preparing_resources")
            time.sleep(1)
            current = client.management.warmup_status(batch_id)
        reports.extend(current["preparations"])
    workers = []
    for worker in body["worker_ids"]:
        selected = [item for item in reports if item["worker_id"] == worker]
        errors = [item.get("error_code", item["state"]) for item in selected if item["state"] != "ready"]
        workers.append({"worker_id": worker, "state": "failed" if errors else "succeeded",
                        **({"error": "; ".join(errors)} if errors else {})})
    return {"workers": workers}
