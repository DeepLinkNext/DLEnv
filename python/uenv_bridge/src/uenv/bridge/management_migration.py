"""Explicit, repeatable migration of completed legacy training records."""
from .training_management import register_training


def migrate_training(journal, client, hub, identifier, training_call, *, apply=False):
    kind, body = journal.operation_request(identifier)
    if kind != "training":
        raise ValueError("NOT_A_TRAINING_OPERATION")
    # jobs.status verifies both fixed Ray identity and the original fingerprint.
    # Running trainers keep their original owner and file-based sampling path.
    status = training_call("status", identifier)
    if status["state"] not in {"SUCCEEDED", "FAILED", "STOPPED"}:
        raise ValueError("MIGRATION_REQUIRES_TERMINAL_TRAINING")
    children, offset = [], 0
    while True:
        page = training_call("runs", identifier, {"offset":offset,"limit":100})
        for run_id in page["run_ids"]:
            record = client.management.get("run", run_id)
            registration = record["run"]
            if registration["purpose"] != "training":
                raise ValueError("MIGRATION_SAMPLING_PURPOSE_CONFLICT")
            previous = registration.get("training_id")
            if previous and previous != identifier:
                raise ValueError("MIGRATION_SAMPLING_OWNER_CONFLICT")
            children.append({**registration,"training_id":identifier})
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    # Fully validate identities before mutating. Missing evidence is an error,
    # never an invitation to match names or times.
    from .client import resolve_hub_run
    run, _ = resolve_hub_run(body["run"], hub, client.registry)
    if any(row["dataset_package"] != run["dataset_package"] for row in children):
        raise ValueError("MIGRATION_DATASET_PACKAGE_CONFLICT")
    selected = {key: body["run"]["dataset"][key] for key in ("id","revision","split","subset") if key in body["run"]["dataset"]}
    if any(dataset != selected for row in children for dataset in row["datasets"]):
        raise ValueError("MIGRATION_DATASET_IDENTITY_CONFLICT")
    if apply:
        register_training(client, hub, identifier, body,
                          submitted_at_ms=journal.get_operation(identifier).get("created_at_ms"))
        for row in children:
            client.management.register_run(row)
        journal.collect_training(identifier)
    return {"training_id":identifier,"sampling_runs":len(children),"applied":apply,
            "created_time_policy":"preserve_existing_or_unknown"}
