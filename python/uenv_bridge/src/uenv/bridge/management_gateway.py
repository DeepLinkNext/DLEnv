"""Public management HTTP client. Does not run orchestration in the caller."""
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler
from urllib.error import HTTPError
from uenv.sdk.tls import context


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ManagementGatewayClient:
    def __init__(self, origin, *, token_file=None):
        parsed = urlsplit(origin or "")
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError("MANAGEMENT_ORIGIN_REQUIRED")
        self.origin, self.token_file = origin.rstrip("/"), token_file
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context()), _NoRedirect())

    def request(self, path, body=None, *, identifier=None):
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if identifier:
            headers["Idempotency-Key"] = identifier
        if self.token_file:
            path_token = Path(self.token_file)
            if not path_token.is_file() or path_token.stat().st_size > 4096:
                raise ValueError("INVALID_MANAGEMENT_TOKEN_FILE")
            headers["Authorization"] = "Bearer " + path_token.read_text().strip()
        request = Request(self.origin + "/api" + path, headers=headers,
                          data=None if body is None else json.dumps(body, allow_nan=False).encode())
        try:
            with self.opener.open(request, timeout=120) as response:
                data = response.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError("MANAGEMENT_RESPONSE_TOO_LARGE")
                return json.loads(data)
        except HTTPError as error:
            raise ValueError("MANAGEMENT_HTTP_" + str(error.code)) from None

    def submit_prepared(self, prepared, *, name="", batch_size=100, identifier=None):
        return self.request("/managed-runs", {"prepared": prepared, "name": name, "batch_size": batch_size},
                            identifier=identifier or prepared["run_spec"]["run_id"])

    def create_training(self, identifier, run, trainer, *, mode="sync", name=""):
        return self.request("/trainings", {"run": run, "trainer": trainer, "mode": mode, "name": name}, identifier=identifier)
