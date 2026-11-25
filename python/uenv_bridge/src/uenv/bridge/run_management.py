"""Durable bounded submission. Server still owns scheduling, execution and results."""
from .evaluation import window_batch, validate_window_receipt
from .management_client import run_registration
from uuid import uuid4


class RunController:
    def __init__(self, journal):
        self.journal = journal
        self.owner = "bridge-window-" + str(uuid4())

    def accept(self, client, identifier, prepared, *, name="", batch_size=100, model_credential_worker_ids=None):
        if type(batch_size) is not int or not 1 <= batch_size <= 1000:
            raise ValueError("INVALID_SUBMISSION_WINDOW")
        client.registry.validate("BatchRequest", prepared)
        # Exact prepared identities must be durable before any remote side effect.
        self.journal.save_window(identifier, prepared, batch_size,
                                 model_credential_worker_ids=model_credential_worker_ids)
        self._register(client, identifier, prepared, name, model_credential_worker_ids)

    def _register(self, client, identifier, prepared, name, model_credential_worker_ids):
        registration = {**run_registration(prepared, name=name), **self.journal.ownership(identifier),
                        **self.journal.training_link(identifier)}
        if model_credential_worker_ids is not None:
            registration["model_credential_worker_ids"] = model_credential_worker_ids
        record = client.management.register_run(registration)
        if (model_credential_worker_ids is not None
                and record.get("run", {}).get("model_credential_worker_ids") != model_credential_worker_ids):
            raise RuntimeError("SERVER_MODEL_CREDENTIAL_PLACEMENT_UNSUPPORTED")
        return record

    def advance(self, client, identifier):
        work = self.journal.read_window(identifier)
        prepared = work["prepared"]
        run_id = prepared["run_spec"]["run_id"]
        record = self._register(client, identifier, prepared, self.journal.get(identifier)["name"],
                                work["model_credential_worker_ids"])
        lease = client.management.claim("run", run_id, self.owner)
        observation = {"lease": lease, "sequence": record.get("observation", {}).get("sequence", 0) + 1, "source": "bridge"}
        try:
            complete = self._advance_window(client, identifier, work, record)
        except Exception:
            try:
                client.management.observe({**observation, "error": "WINDOW_ADVANCE_UNAVAILABLE"})
            except Exception:
                pass  # The durable journal retains the original error and retry cursor.
            raise
        client.management.observe(observation)
        self.journal.window_checkpoint(identifier, work, complete=complete)

    def _advance_window(self, client, identifier, work, record):
        prepared = work["prepared"]
        run_id = prepared["run_spec"]["run_id"]
        if record["stop_requested"]:
            # Also covers stop between registration and first submission.
            client.management.stop("run", run_id)
            return True
        pending = set(work["pending"])
        if work["next_index"]:
            for event in client.results(run_id, after_sequence=work["after"]):
                result = event["result"]
                if result["run_id"] != run_id or event["sequence"] <= work["after"]:
                    raise ValueError("RESULT_IDENTITY_MISMATCH")
                pending.discard(result["episode_id"])
                work["after"] = event["sequence"]
        work["pending"] = sorted(pending)
        self.journal.window_checkpoint(identifier, work)
        # Bound each pass. A crash before checkpoint repeats exactly the same batch.
        for _ in range(work["batch_size"]):
            start = work["next_index"]
            if start >= len(prepared["episodes"]) or len(work["pending"]) >= work["batch_size"]:
                break
            size = min(work["batch_size"], len(prepared["episodes"])) if start == 0 else 1
            chunk = window_batch(prepared, work["batch_size"], start, size)
            receipt = client.submit_prepared(chunk)
            validate_window_receipt(chunk, receipt)
            work["pending"].extend(receipt["episode_ids"])
            work["next_index"] += size
            self.journal.window_checkpoint(identifier, work)
        return work["next_index"] == len(prepared["episodes"]) and not work["pending"]
