"""Workspace access policy for existing Web run routes, not a second task service."""
from .platform_identity import IdentityError

PRINCIPAL = "uenv.platform.principal"


def authorize_route(request, principal):
    resource = request.match_info.route.resource
    path = resource.canonical if resource is not None else ""
    if path in {'/api/local-trainings/{training_id}/resume','/api/local-trainings','/api/local-trainings/{training_id}',
            '/api/local-trainings/{training_id}/stop','/api/local-trainings/{training_id}/observe',
            '/api/local-trainings/{training_id}/inputs/{partition}'}:
        if principal.role not in {'member','admin'}:
            raise IdentityError('WORKSPACE_WRITE_REQUIRED',403)
        return
    read_routes = {"/api/quota", "/api/capabilities", "/api/run-catalog", "/api/submissions",
                   "/api/submissions/{submission_id}", "/api/runs/{run_id}",
                   "/api/runs/{run_id}/config", "/api/runs/{run_id}/results",
                   "/api/runs/{run_id}/observation-plan",
                   "/api/runs/{run_id}/export", "/api/datasets", "/api/datasets/catalog",
                   "/api/packages", "/api/packages/catalog", "/api/releases", "/api/hub/namespace"}
    read_routes |= {'/api/trainings/templates','/api/trainings/{training_id}','/api/trainings/{training_id}/{output}'}
    if request.method in {"GET", "HEAD"} and path in read_routes:
        return
    if request.method in {"GET", "HEAD"} and path == "/api/management/{kind}/{identifier}" and request.match_info.get("kind") == "run":
        return
    if request.method == "POST" and path in {"/api/trajectory", "/api/result-files", "/api/datasets/resolve",
            "/api/datasets/samples", "/api/packages/resolve", "/api/packages/source", "/api/hub/files/read", "/api/hub/files/check"}:
        return
    if request.method=='POST' and path in {'/api/runs/validate','/api/trainings/validate'}:
        return
    if (request.method == "POST" and path in {"/api/runs/{run_id}/cancel", "/api/runs", "/api/hub/reserve",
            "/api/hub/publications/{kind}", "/api/hub/visibility",'/api/hub/images/import','/api/trainings/{training_id}/stop'}) or (request.method == "PUT" and path == "/api/hub/files/{digest}") or (request.method == "GET" and path == "/api/model-sessions"):
        if principal.role not in {"member", "admin"}:
            raise IdentityError("WORKSPACE_WRITE_REQUIRED", 403)
        return
    raise IdentityError("PLATFORM_ROUTE_NOT_ENABLED", 403)


def can_manage_run(principal, registration):
    return principal is None or principal.role == "admin" or (
        principal.role == "member" and registration.get("submitted_by") == principal.user_id)


def owned_run(client, principal, run_id, *, write=False):
    """Check immutable Server registration, including before the first Episode."""
    if principal is None:
        return
    import grpc
    try:
        record = client.management.get("run", run_id)
    except grpc.RpcError as error:
        if error.code() == grpc.StatusCode.NOT_FOUND:
            raise IdentityError("RUN_NOT_FOUND", 404) from None
        raise
    if record.get("target") != {"kind": "run", "id": run_id} or record.get("run", {}).get("workspace_id") != principal.workspace_id:
        raise IdentityError("RUN_NOT_FOUND", 404)
    if write and not can_manage_run(principal, record["run"]):
        raise IdentityError("RUN_OWNER_OR_ADMIN_REQUIRED", 403)
    return record


def stored_result(client, principal, candidate):
    """A supplied run_id never authorizes another run's episode/file references."""
    if principal is None:
        return candidate
    owned_run(client, principal, candidate["run_id"])
    for event in client.results(candidate["run_id"], episode_id=candidate["episode_id"], limit=100):
        result = event["result"]
        if all(result[key] == candidate[key] for key in ("run_id", "episode_id", "attempt_id")):
            return result
    raise IdentityError("RESULT_NOT_FOUND", 404)
