"""Public management HTTP client. Does not run orchestration in the caller."""
import json
import hashlib
import math
from pathlib import Path
from urllib.parse import urlsplit, quote, urlencode
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError
from uenv.sdk.tls import context
from uenv.sdk import SchemaRegistry


class GatewayError(ValueError):
    def __init__(self, status, code=None):
        self.status, self.code = status, code
        super().__init__("MANAGEMENT_HTTP_" + str(status) + (": " + code if code in {"RESULT_FILES_EXPIRED","TRAJECTORY_EXPIRED","WORKSPACE_IMAGE_STORAGE_QUOTA","WORKSPACE_RESULT_STORAGE_QUOTA"} else ""))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ManagementGatewayClient:
    def __init__(self, origin, *, token_file=None, token=None, registry=None):
        parsed = urlsplit(origin or "")
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.port == 0):
            raise ValueError("MANAGEMENT_ORIGIN_REQUIRED")
        if token_file is not None and token is not None:
            raise ValueError("ONE_TOKEN_SOURCE_REQUIRED")
        self.origin, self.token_file = origin.rstrip("/"), token_file
        self._token = token
        self.registry = registry or SchemaRegistry.bundled()
        self.rpc_timeout = 120
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context()), _NoRedirect())

    def authorization_headers(self):
        headers = {}
        token = self._token
        if self.token_file:
            path_token = Path(self.token_file)
            if path_token.is_symlink() or not path_token.is_file() or path_token.stat().st_size > 4096:
                raise ValueError("INVALID_MANAGEMENT_TOKEN_FILE")
            token = path_token.read_text().strip()
        if token is not None:
            import re
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{32,4096}", token):
                raise ValueError("INVALID_MANAGEMENT_TOKEN")
            headers["Authorization"] = "Bearer " + token
        return headers

    def _open(self, path, body=None, *, identifier=None, timeout=None, raw=False, method=None, headers=None):
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "#" in path:
            raise ValueError("INVALID_MANAGEMENT_PATH")
        headers = {"Accept": "application/json", **(headers or {})}
        if body is not None and not raw:
            headers["Content-Type"] = "application/json"
        if identifier:
            headers["Idempotency-Key"] = identifier
        headers.update(self.authorization_headers())
        request = Request(self.origin + "/api" + path, headers=headers,
                          data=body if raw else (None if body is None else json.dumps(body, allow_nan=False).encode()), method=method)
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("RPC timeout override must be positive and finite")
        try:
            return self.opener.open(request, timeout=min(120, timeout) if timeout is not None else 120)
        except HTTPError as error:
            # Only a stable, explicitly recognized reason changes retry behavior.
            with error:
                raw = error.read(8193)
            code = None
            try:
                value = json.loads(raw) if len(raw) <= 8192 else {}
                if isinstance(value, dict) and value.get("reason") == "RUN_NOT_FOUND" and error.code == 404:
                    code = "RUN_NOT_FOUND"
                if isinstance(value, dict) and isinstance(value.get("error"),str) and (error.code, value["error"]) in {
                    (404,"RESULT_FILES_EXPIRED"),(404,"TRAJECTORY_EXPIRED"),
                    (429,"WORKSPACE_IMAGE_STORAGE_QUOTA"),(409,"WORKSPACE_RESULT_STORAGE_QUOTA"),
                }:
                    code = value["error"]
            except ValueError:
                pass
            raise GatewayError(error.code, code) from None

    def request(self, path, body=None, *, identifier=None, timeout=None, attempt_timeout=None):
        # These existing POST routes only resolve metadata; HTTP method alone
        # cannot distinguish them from mutations. Never retry submission/publication.
        metadata_read = path in {'/packages/resolve', '/datasets/resolve'}
        retryable_read = body is None or metadata_read
        # Input preparation keeps its full attempt budget; short metadata reads
        # reserve time for reconnection within the unchanged total deadline.
        import time
        from urllib.error import URLError
        from http.client import IncompleteRead
        if timeout is not None and (type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("RPC timeout override must be positive and finite")
        if attempt_timeout is not None:
            if not retryable_read or type(attempt_timeout) not in (int,float) or not math.isfinite(attempt_timeout) or attempt_timeout <= 0:
                raise ValueError("INVALID_READ_ATTEMPT_TIMEOUT")
        attempt_budget = attempt_timeout or (10 if metadata_read else 120)
        deadline = time.monotonic() + (120 if timeout is None else timeout)
        while True:
            try:
                with self._open(path, body, identifier=identifier,
                                timeout=timeout if not retryable_read else min(attempt_budget,max(.001,deadline-time.monotonic()))) as response:
                    data = response.read(16 * 1024 * 1024 + 1)
                    if len(data) > 16 * 1024 * 1024:
                        raise ValueError("MANAGEMENT_RESPONSE_TOO_LARGE")
                    return json.loads(data)
            except (URLError,ConnectionError,TimeoutError,IncompleteRead,GatewayError) as error:
                if not retryable_read or (isinstance(error,GatewayError) and error.status not in {429,502,503,504}):
                    raise
                if time.monotonic() >= deadline: raise
                time.sleep(min(.5,max(0,deadline-time.monotonic())))

    @property
    def management(self):
        return _GatewayManagement(self)

    def run_status(self, run_id):
        self.registry.validate("RunQuery", {"run_id": run_id})
        value = self.request("/runs/" + quote(run_id, safe=""))
        self.registry.validate("RunStatus", value)
        if value["run_id"] != run_id:
            raise ValueError("Run status identity mismatch")
        return value

    def run_spec(self, run_id):
        self.registry.validate("RunQuery", {"run_id": run_id})
        response = self.request("/runs/" + quote(run_id, safe="") + "/config")
        for schema in response.get('schemas', []):
            self.registry.register(schema)
        result = response["run_spec"]
        self.registry.validate('RunSpec', result)
        if result.get("run_id") != run_id:
            raise ValueError("Run configuration identity mismatch")
        return result

    def results(self, run_id, *, after_sequence=0, episode_id=None, limit=100, timeout=None):
        query = {"run_id": run_id, "after_sequence": after_sequence, "limit": limit}
        if episode_id is not None:
            query["episode_id"] = episode_id
        self.registry.validate("CursorRequest", query)
        del query["run_id"]
        values = self.request("/runs/" + quote(run_id, safe="") + "/results?" + urlencode(query), timeout=timeout, attempt_timeout=10)
        if not isinstance(values, list) or len(values) > limit:
            raise ValueError("Invalid result page")
        cursor = after_sequence
        for value in values:
            self.registry.validate("ResultEvent", value)
            result = value["result"]
            if (value["sequence"] <= cursor or result["run_id"] != run_id
                    or (episode_id is not None and result["episode_id"] != episode_id)):
                raise ValueError("Result cursor or identity mismatch")
            cursor = value["sequence"]
        return values

    def load_trajectory(self, result):
        self.registry.validate("EpisodeResult", result)
        response = self.request("/trajectory", {"result": result})
        manifest, events = response["manifest"], response["events"]
        if (any(manifest.get(key) != result[key] for key in ("run_id", "episode_id", "attempt_id", "dataset", "sample_id"))
                or not isinstance(events, list) or manifest.get("event_count") != len(events)):
            raise ValueError("Trajectory identity mismatch")
        return response["manifest"], response["events"]

    def read_result_file(self, result, reference):
        self.registry.validate("EpisodeResult", result)
        self.registry.validate("ArtifactRef", reference)
        digest, data = hashlib.sha256(), bytearray()
        with self._open("/result-files", {"result": result, "reference": reference}) as response:
            while chunk := response.read(min(1024 * 1024, reference["size_bytes"] - len(data) + 1)):
                if len(data) + len(chunk) > reference["size_bytes"]:
                    raise ValueError("Invalid result file stream")
                digest.update(chunk)
                data.extend(chunk)
        if len(data) != reference["size_bytes"] or "sha256:" + digest.hexdigest() != reference["digest"]:
            raise ValueError("Trajectory artifact integrity mismatch")
        return bytes(data)

    def submit_prepared(self, prepared, *, name="", batch_size=100, identifier=None):
        return self.request("/managed-runs", {"prepared": prepared, "name": name, "batch_size": batch_size},
                            identifier=identifier or prepared["run_spec"]["run_id"])

    def submit_run(self, run, *, identifier, name="", batch_size=100, seed=0, model_session_id=None, training_id=None, training_attempt_id=None):
        """Send authored configuration; only Web prepares private Hub samples."""
        body = {"run": run, "name": name, "batch_size": batch_size}
        if type(seed) is not int or seed != 0:
            body["seed"] = seed
        if model_session_id is not None:
            body["model_session_id"] = model_session_id
        if training_id is not None:
            body['training_id'] = training_id
            if training_attempt_id is not None: body['training_attempt_id'] = training_attempt_id
        return self.request("/runs", body, identifier=identifier)

    def observation_plan(self, run_id):
        from .management_client import validate_observation_plan
        self.registry.validate("RunQuery", {"run_id": run_id})
        plan = self.request("/runs/" + quote(run_id, safe="") + "/observation-plan")
        validate_observation_plan(self.registry, plan)
        if plan["registration"]["run_id"] != run_id:
            raise ValueError("RUN_OBSERVATION_IDENTITY_MISMATCH")
        return plan

    def submission(self, identifier, *, retry=False):
        path = "/submissions/" + quote(identifier, safe="")
        return self.request(path + "/retry", {}) if retry else self.request(path)

    def wait_submission(self, operation, *, stop_event=None, timeout=900):
        import time
        deadline = time.monotonic()+timeout
        identifier, run_id = operation["id"], operation.get("run_id")
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('SUBMISSION_WAIT_STOPPED')
            if time.monotonic()>=deadline:
                raise TimeoutError('SUBMISSION_OUTCOME_UNKNOWN')
            if operation.get("id") != identifier or (run_id is not None and operation.get("run_id") != run_id):
                raise ValueError("SUBMISSION_IDENTITY_MISMATCH")
            if operation["state"] == "accepted":
                if not operation.get("run_id"):
                    raise ValueError("SUBMISSION_RUN_ID_MISSING")
                # Acceptance freezes a durable window before its first batch
                # reaches Server. Reuse this wait budget until the exact locked
                # RunSpec is readable; never resubmit work or retry authorization.
                try:
                    self.run_spec(operation["run_id"])
                except GatewayError as error:
                    if error.status != 404:
                        raise
                else:
                    return operation["run_id"]
            elif operation["state"] not in {"preparing", "submitting"}:
                raise RuntimeError("Submission did not reach acceptance: " + identifier + " (" + operation["state"] + ")")
            (stop_event.wait if stop_event is not None else time.sleep)(0.2)
            operation = self.submission(identifier)

    def create_training(self, identifier, run, trainer, *, mode="sync", name="", framework="verl"):
        from .training_configuration import launch_request
        body = launch_request(run, trainer, mode=mode)
        return self.request("/trainings", {**body, "name": name, "framework": framework}, identifier=identifier)


class _GatewayManagement:
    """HTTP transport of the existing Server management record and stop action."""
    def __init__(self, gateway):
        self.gateway = gateway

    def get(self, kind, identifier):
        target = {"kind": kind, "id": identifier}
        self.gateway.registry.validate("ManagedQuery", target)
        value = self.gateway.request("/management/" + kind + "/" + quote(identifier, safe=""))
        self.gateway.registry.validate("ManagedRecord", value)
        if value["target"] != target:
            raise ValueError("Managed target identity mismatch")
        return value

    def stop(self, kind, identifier):
        self.gateway.registry.validate("ManagedQuery", {"kind": kind, "id": identifier})
        path, action = {"run": ("runs", "cancel"), "training": ("trainings", "stop")}[kind]
        value = self.gateway.request("/" + path + "/" + quote(identifier, safe="") + "/" + action,
                                     {"cancel_sampling": True} if kind == "training" else {})
        if kind == "run" and (value.get("accepted") is not True or value.get("run_id") != identifier):
            raise ValueError("Run stop receipt mismatch")
        return value
