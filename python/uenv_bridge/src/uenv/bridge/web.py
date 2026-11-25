"""Browser HTTP adapters for existing clients, publisher, installer and VeRL jobs."""

import argparse
import asyncio
import hashlib
import ipaddress
import hmac
import os
import shutil
import stat
import subprocess
import sys
from uuid import uuid4
import json
import logging
import re
import tempfile
import zipfile
from http.client import HTTPException as UpstreamHTTPError
from importlib.resources import files
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, unquote

import grpc
import yaml
from aiohttp import ClientError, ClientSession, ClientTimeout, web
from jsonschema import ValidationError
from uenv.sdk import SchemaRegistry
from uenv.sdk.hub import ImageStorageQuotaExceeded
from uenv.sdk.tls import context as tls_context
from .client import UEnvClient, resolve_hub_run
from .client_settings import load_client_settings
from .platform_identity import IdentityError, IdentityStore
from .web_access import PRINCIPAL, authorize_route, owned_run, stored_result, can_manage_run
from .web_identity import bearer, install_identity_routes, SESSION_COOKIE
from .web_github_login import GitHubLogin, AUTH_PATHS
from .web_identity import IDENTITY_PATHS
from .web_hub_access import scope_query, require_resource, install_resource_routes



def load_console_settings(path):
    """Operator-owned targets; the browser cannot choose hosts, interpreters or commands."""
    if path is None:
        return None
    path = Path(path).expanduser().absolute()
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) - {"authentication", "token_file", "publication_enabled", "publication_image_prefixes", "release_directory", "cluster_config", "deployment_python", "training", "training_gateways", "model_sessions", "github_login"}:
        raise ValueError("INVALID_CONSOLE_SETTINGS")
    value = dict(value)
    if 'github_login' in value:
        value['github_login'] = dict(value['github_login'])
        value['github_login']['client_secret_file'] = str((path.parent / value['github_login']['client_secret_file']).absolute())
    for key in ("token_file", "release_directory", "cluster_config", "deployment_python"):
        if key in value:
            target = path.parent / value[key]
            # Resolving a venv's executable symlink loses its pyvenv.cfg and dependencies.
            value[key] = os.path.abspath(target) if key == "deployment_python" else str(target.resolve())
    if "training" in value:
        from .training_settings import load_training_settings
        value["training"] = load_training_settings(value["training"], path.parent)
    if "model_sessions" in value:
        value["model_sessions"] = dict(value["model_sessions"])
        value["model_sessions"]["token_file"] = str((path.parent / value["model_sessions"]["token_file"]).absolute())
    if "training_gateways" in value:
        from .web_training_routing import gateway_settings
        value["training_gateways"] = gateway_settings(value["training_gateways"], path.parent)
    return value


def management_identity(settings, hub_origin):
    return {"settings": {key: value for key, value in settings.items() if key not in {"token_file", "authentication", "training_gateways", "publication_image_prefixes", "model_sessions", "github_login"}},
            "hub": hub_origin}


def _management_token(settings):
    path = Path(settings["token_file"])
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 or path.stat().st_size > 4096:
        raise ValueError("MANAGEMENT_TOKEN_FILE_MUST_BE_PRIVATE")
    token = path.read_text(encoding="utf-8").strip()
    if not 32 <= len(token) <= 4096 or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
        raise ValueError("INVALID_MANAGEMENT_TOKEN")
    return token


def _process_environment(*, service_credentials=False):
    # Do not hand the Web process's API tokens to publication/build subprocesses.
    # This is not an OS sandbox: publishing code remains an administrator action.
    allowed = {"PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "UENV_CA_CERT"}
    # Only the installed, operator-owned training entrypoint may use internal
    # service credentials. Uploaded package/build subprocesses keep the default.
    if service_credentials:
        allowed.update({"UENV_SERVICE_AUTH_FILE", "RAY_AUTH_MODE", "RAY_AUTH_TOKEN_PATH", "RAY_AUTH_TOKEN"})
    return {key: value for key, value in os.environ.items() if key in allowed}


def _python_operation(command, payload, *, timeout, environment=None):
    # argv contains only fixed installed entrypoints and administrator paths.
    # Model secrets travel through stdin, never command lines or log files.
    with tempfile.TemporaryFile() as output:
        process = subprocess.run(command, input=json.dumps(payload, allow_nan=False).encode(),
                                 stdout=output, stderr=subprocess.DEVNULL,
                                 env=_process_environment() if environment is None else environment, timeout=timeout, check=False)
        if output.tell() > 8 * 1024 * 1024:
            raise ValueError("OPERATION_RESPONSE_TOO_LARGE")
        output.seek(0)
        try:
            result = json.load(output)
        except (ValueError, UnicodeError):
            raise RuntimeError("MANAGEMENT_PROCESS_FAILED") from None
    if process.returncode:
        code = result.get("error") if isinstance(result, dict) else None
        raise RuntimeError(code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", code) else "MANAGEMENT_PROCESS_FAILED")
    return result


def _extract_upload(path, destination):
    """Bound compressed input and every extracted member; no supplied path escapes."""
    destination = Path(destination)
    destination.mkdir(mode=0o700)
    total, seen = 0, set()
    with zipfile.ZipFile(path) as archive:
        if len(archive.infolist()) > 4096:
            raise ValueError("UPLOAD_HAS_TOO_MANY_FILES")
        for entry in archive.infolist():
            raw = entry.filename.rstrip("/")
            relative = PurePosixPath(raw)
            mode = entry.external_attr >> 16
            if (not raw or "\\" in raw or relative.is_absolute() or relative.as_posix() != raw
                    or any(part in {".", "..", ""} for part in raw.split("/"))
                    or raw in seen or stat.S_ISLNK(mode)
                    or stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}):
                raise ValueError("UNSAFE_UPLOAD_PATH")
            seen.add(raw)
            total += entry.file_size
            if total > 256 * 1024 * 1024 or entry.flag_bits & 1:
                raise ValueError("UPLOAD_EXPANSION_LIMIT")
            target = destination.joinpath(*relative.parts)
            if entry.is_dir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with archive.open(entry) as source, target.open("xb") as output:
                os.chmod(target, 0o600)
                size = 0
                while chunk := source.read(64 * 1024):
                    size += len(chunk)
                    if size > entry.file_size:
                        raise ValueError("UPLOAD_SIZE_MISMATCH")
                    output.write(chunk)
            if size != entry.file_size:
                raise ValueError("UPLOAD_SIZE_MISMATCH")


def _author_directory(state, identifier, body, marker):
    """Freeze one source project or declared data directory in the private operation."""
    root = state.owned_directory("operations", identifier)
    source = root / "source"
    if source.exists():
        candidates = list(source.rglob(marker))
    else:
        with tempfile.TemporaryDirectory(prefix="input-", dir=root) as temporary:
            stage = Path(temporary) / "source"
            if "upload_id" in body:
                upload = state.upload(body["upload_id"])
                path = state.owned_directory("uploads", upload["id"]) / "input.zip"
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    while chunk := stream.read(64 * 1024):
                        digest.update(chunk)
                if "sha256:" + digest.hexdigest() != upload["digest"]:
                    raise ValueError("UPLOAD_INTEGRITY_MISMATCH")
                _extract_upload(path, stage)
            else:
                stage.mkdir(mode=0o700)
                for name, content in body["files"].items():
                    target = stage.joinpath(*PurePosixPath(name).parts)
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with target.open("x", encoding="utf-8") as stream:
                        os.chmod(target, 0o600)
                        stream.write(content)
            stage.rename(source)
        candidates = list(source.rglob(marker))
    if len(candidates) != 1:
        raise ValueError("UPLOAD_REQUIRES_ONE_PROJECT_ROOT")
    return candidates[0].parent

def create_app(endpoint, *, index=None, hub=None, client_factory=UEnvClient,
               metrics_endpoint=None, state_dir=None, console_settings=None):
    if console_settings is not None and "training" in console_settings:
        from .training_settings import load_training_settings
        console_settings = {**console_settings, "training": load_training_settings(console_settings["training"], Path.cwd())}
    if console_settings is not None:
        if console_settings.get("authentication", "token") not in {"token", "loopback", "platform"}:
            raise ValueError("INVALID_CONSOLE_AUTHENTICATION")
        if console_settings.get("authentication", "token") in {"token", "platform"}:
            _management_token(console_settings)
        if state_dir is None:
            raise ValueError("Management requires a private state directory")
        if type(console_settings.get("publication_enabled", False)) is not bool:
            raise ValueError("publication_enabled must be boolean")
        if ("cluster_config" in console_settings or "training" in console_settings) and "release_directory" not in console_settings:
            raise ValueError("Management needs the installed release directory")
        if "training" in console_settings:
            parsed = urlsplit(next(iter(console_settings["training"]["environments"].values()))["ray_endpoint"])
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError("Ray endpoint must be an HTTP(S) origin")
    slots = asyncio.Semaphore(8)
    registry = SchemaRegistry.bundled()
    # Management targets are operator configuration, never a request parameter.
    if metrics_endpoint is not None:
        parsed = urlsplit(metrics_endpoint)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or parsed.port == 0):
            raise ValueError("metrics_endpoint must be an HTTP(S) origin")
        metrics_endpoint = metrics_endpoint.rstrip("/")
    session = None
    journal = None
    identities = None
    platform_mode = bool(console_settings and console_settings.get("authentication") == "platform")
    submissions = set()
    threads = set()

    async def model_run_record(run_id):
        def read():
            with client_factory(endpoint) as client:
                return client.management.get("run",run_id)
        return await offload(read)
    async def model_run_stop(run_id):
        def stop():
            with client_factory(endpoint) as client:
                return client.management.stop("run",run_id)
        return await offload(stop)
    from .web_model_sessions import ModelSessions
    model_sessions = ModelSessions(console_settings.get("model_sessions") if platform_mode else None,
        lambda: identities, registry, model_run_record, model_run_stop)
    github_login = GitHubLogin(console_settings.get('github_login') if platform_mode else None, lambda: identities)

    @web.middleware
    async def errors(request, handler):
        try:
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                raise web.HTTPForbidden(text="ORIGIN_NOT_ALLOWED")
            cookie_auth = bool(request.cookies.get(SESSION_COOKIE) and not request.headers.getall('Authorization', []))
            if cookie_auth and request.method not in {'GET', 'HEAD', 'OPTIONS'}:
                if origin != 'https://' + request.host:
                    raise IdentityError('SESSION_ORIGIN_REQUIRED', 403)
            public_login = platform_mode and request.path in AUTH_PATHS
            worker_model_request = model_sessions.worker_route(request)
            if worker_model_request:
                model_sessions.authorize_worker(request)
            if platform_mode and request.path.startswith("/api/") and not worker_model_request and not public_login:
                identity_paths = IDENTITY_PATHS
                if request.path not in identity_paths and not (request.path == "/api/capabilities" and not request.headers.getall("Authorization", []) and not cookie_auth):
                    supplied = request.headers.getall("Authorization", [])
                    operator = len(supplied) == 1 and hmac.compare_digest(supplied[0], "Bearer " + _management_token(console_settings))
                    if not operator:
                        try:
                            principal = identities.authenticate(bearer(request))
                        except IdentityError:
                            if not (cookie_auth and request.path == '/api/capabilities'):
                                raise
                        else:
                            request[PRINCIPAL] = principal
                            authorize_route(request, principal)
            query_posts = {"/api/datasets/resolve", "/api/datasets/samples", "/api/packages/resolve", "/api/packages/source", "/api/runs/validate", "/api/trajectory"}
            if not worker_model_request and PRINCIPAL not in request and console_settings is not None and request.method not in {"GET", "HEAD", "OPTIONS"} and request.path.startswith("/api/") and request.path not in query_posts and request.path not in IDENTITY_PATHS:
                require_management(request)
            response = await handler(request)
        except IdentityError as error:
            response = web.json_response({"error": error.code}, status=error.status)
        except grpc.RpcError as error:
            status = {
                grpc.StatusCode.PERMISSION_DENIED: 403,
                grpc.StatusCode.RESOURCE_EXHAUSTED: 429,
                grpc.StatusCode.FAILED_PRECONDITION: 409,
                grpc.StatusCode.ABORTED: 409,
                grpc.StatusCode.NOT_FOUND: 404,
                grpc.StatusCode.INVALID_ARGUMENT: 400,
            }.get(error.code(), 502)
            details = {"error": error.code().name}
            if error.details() in {"WORKSPACE_PENDING_QUOTA","WORKSPACE_QUEUE_QUOTA","STALE_TRAINING_ATTEMPT","TRAINING_RECOVERY_CONFIG_CONFLICT","PREVIOUS_TRAINER_TERMINATION_UNCONFIRMED","RESULT_FILES_EXPIRED","TRAJECTORY_EXPIRED","WORKSPACE_RESULT_STORAGE_QUOTA"}:
                details["error"] = error.details()
            if error.code() == grpc.StatusCode.NOT_FOUND and error.details() == "RUN_NOT_FOUND":
                details["reason"] = "RUN_NOT_FOUND"
            response = web.json_response(details, status=status)
        except FileExistsError:
            response = web.json_response({"error": "IDEMPOTENCY_CONFLICT"}, status=409)
        except (OSError, UpstreamHTTPError):
            response = web.json_response({"error": "UPSTREAM_UNAVAILABLE"}, status=502)
        except web.HTTPException as error:
            response = error
        except (ValueError, TypeError, KeyError, yaml.YAMLError, ValidationError):
            response = web.json_response({"error": "INVALID_REQUEST"}, status=400)
        # Error responses must not become cacheable successful snapshots either.
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if isinstance(response, web.HTTPException):
            raise response
        return response

    from .web_training_routing import owner_routing
    routing = owner_routing(console_settings, lambda request, feature=None: require_management(request, feature), _management_token, slots)
    app = web.Application(middlewares=[errors, routing], client_max_size=16 * 1024 * 1024)
    github_login.install(app)

    async def management_session(application):
        nonlocal session
        if metrics_endpoint is None:
            yield
            return
        async with ClientSession(timeout=ClientTimeout(total=15), trust_env=False) as session:
            yield
        session = None

    app.cleanup_ctx.append(management_session)

    async def reconcile_training_stops():
        from .training_management import TrainingCollector
        collector = None
        while True:
            await asyncio.sleep(5)
            if journal is None or not console_settings or "training" not in console_settings or len(submissions) >= 8:
                continue
            if collector is None:
                collector = TrainingCollector(journal, lambda: client_factory(endpoint), training_call)
            for item in journal.collection_page():
                operation = journal.get_operation(item["id"])
                if operation["state"] == "running":
                    continue
                if operation["state"] == "unknown" and operation.get("error") == "OPERATION_INTERRUPTED":
                    if journal.retry_operation(item["id"]):
                        launch_submission(lambda identifier=item["id"]: perform_operation(identifier))
                    continue
                try:
                    await offload(lambda item=item: collector.poll(item))
                except Exception:
                    # Retain the durable intent; live status reports the actual
                    # transport error instead of converting it into completion.
                    journal.collection_deferred(item["id"])
                    continue

    async def submission_lifecycle(application):
        nonlocal journal, identities
        if state_dir is not None:
            from .web_state import SubmissionJournal
            journal = SubmissionJournal(state_dir, endpoint)
            if console_settings is not None:
                journal.bind_management(management_identity(console_settings, hub.origin.geturl() if hub is not None else None))
        if platform_mode:
            try:
                identities = IdentityStore(state_dir)
            except BaseException:
                if journal is not None:
                    journal.close()
                    journal = None
                raise
        reconciler = asyncio.create_task(reconcile_training_stops())
        run_reconciler = asyncio.create_task(reconcile_runs())
        try:
            yield
        finally:
            await model_sessions.close(application)
            reconciler.cancel()
            run_reconciler.cancel()
            await asyncio.gather(reconciler, run_reconciler, return_exceptions=True)
            # SDK calls cannot safely be abandoned while their journal is closing.
            if submissions:
                await asyncio.gather(*submissions, return_exceptions=True)
            if threads:
                await asyncio.gather(*threads, return_exceptions=True)
            if identities is not None:
                identities.close()
                identities = None
            if journal is not None:
                journal.close()
                journal = None

    app.cleanup_ctx.append(submission_lifecycle)

    async def reconcile_runs():
        from .run_management import RunController
        manager = None
        while True:
            await asyncio.sleep(1)
            if journal is None:
                continue
            if manager is None:
                manager = RunController(journal)
            for identifier in journal.window_page():
                def advance(identifier=identifier):
                    with client_factory(endpoint, hub=hub) as client:
                        work = journal.read_window(identifier)
                        if hub is not None:
                            resolve_hub_run(work["prepared"]["run_spec"], hub, client.registry)
                        manager.advance(client, identifier)
                try:
                    await offload(advance)
                except Exception:
                    # Exact IDs and last committed window remain available for retry.
                    # Record the bounded failure without declaring execution failed.
                    journal.window_error(identifier, "WINDOW_ADVANCE_UNAVAILABLE")

    async def offload(callback):
        # Cancelling an HTTP request does not stop its synchronous SDK call.
        # Release the slot when the thread actually finishes, not at disconnect.
        await slots.acquire()
        task = asyncio.create_task(asyncio.to_thread(callback))
        threads.add(task)

        def finished(completed):
            threads.discard(completed)
            slots.release()
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def invoke(request, callback):

        def call():
            with client_factory(endpoint, index=index, **({"hub": hub} if hub is not None else {})) as client:
                return callback(client)

        return await offload(call)

    async def invoke_hub(callback):
        if hub is None:
            raise web.HTTPServiceUnavailable(text="HUB_NOT_CONFIGURED")
        try:
            return await offload(lambda: callback(hub))
        except ImageStorageQuotaExceeded:
            # A typed, payload-free admission refusal is handled by publication.
            raise
        except ValueError as error:
            # HubClient exposes a stable HTTP code; never disclose its payload,
            # exception text, server paths or credentials to the browser.
            match = re.match(r"^HUB_HTTP_(\d{3})(?::|$)", str(error))
            status = int(match.group(1)) if match else 502
            exception = {
                400: web.HTTPBadRequest, 401: web.HTTPUnauthorized,
                403: web.HTTPForbidden, 404: web.HTTPNotFound,
                409: web.HTTPConflict, 422: web.HTTPUnprocessableEntity,
                429: web.HTTPTooManyRequests,
            }.get(status, web.HTTPBadGateway)
            raise exception(text="HUB_REQUEST_FAILED") from None
        except (OSError, UpstreamHTTPError, ValidationError, KeyError, TypeError):
            raise web.HTTPBadGateway(text="HUB_UNAVAILABLE") from None

    def query_fields(request, allowed):
        if set(request.query) - allowed or any(
            len(request.query.getall(key)) != 1 for key in request.query
        ):
            raise ValueError("Unexpected or duplicate query parameter")

    def page_number(request, name, default, maximum=None):
        value = int(request.query.get(name, default))
        if value < (1 if name == "limit" else 0) or value > 2**63 - 1 or (maximum and value > maximum):
            raise ValueError("Invalid pagination")
        return value

    async def dataset_directory(request):
        query_fields(request, {"id", "search", "offset", "limit", "view"})
        query = {"search": request.query.get("search", ""),
                 "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 20, 100)}
        if "id" in request.query:
            query["id"] = request.query["id"]
        scope_query(request, identities, query, 'data')
        registry.validate("HubDatasetQuery", query)
        return web.json_response(await invoke_hub(lambda client: client.dataset_directory(**query)))

    async def datasets(request):
        query_fields(request, {"id", "search", "offset", "limit", "view"})
        query = {"search": request.query.get("search", ""),
                 "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 50, 100)}
        if "id" in request.query:
            query["id"] = request.query["id"]
        scope_query(request, identities, query, 'data')
        registry.validate("HubDatasetQuery", query)
        result = await invoke_hub(lambda client: client.list_datasets(**query))
        return web.json_response(result)

    async def releases(request):
        query_fields(request, {"kind", "id", "offset", "limit", "view"})
        query = {"kind": request.query["kind"], "id": request.query["id"],
                 "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 50, 100)}
        scope_query(request, identities, query, query["kind"])
        registry.validate("HubReleaseQuery", query)
        result = await invoke_hub(lambda client: client.list_releases(**query))
        return web.json_response(result)

    async def dataset_manifest(request):
        dataset = await request.json()
        registry.validate("DatasetRef", dataset)
        require_resource(request, identities, "data", dataset, permission="discover")
        return web.json_response(await invoke_hub(lambda client: client.data(dataset)))

    async def dataset_samples(request):
        body = await request.json()
        if not isinstance(body, dict) or set(body) - {"dataset", "offset", "limit"}:
            raise ValueError("Expected a dataset and page")
        query = {"dataset": body["dataset"], "offset": body.get("offset", 0),
                 "limit": body.get("limit", 20)}
        registry.validate("HubSampleQuery", query)
        require_resource(request, identities, "data", query["dataset"], permission="inputs")
        if type(query["limit"]) is not int or not 1 <= query["limit"] <= 100:
            raise ValueError("Preview limit must be in 1..100")
        rows = await invoke_hub(lambda client: client.samples(**query))
        # The current Web service has no policy for granting scoring-material
        # access. Only the task projection is returned, even on direct requests.
        return web.json_response([{"task": row["task"]} for row in rows])

    async def package_manifest(request):
        component = await request.json()
        registry.validate("ComponentRef", component)
        require_resource(request, identities, "package", component, permission="discover")
        manifest, identity = await invoke_hub(lambda client: client.package(component))
        return web.json_response({"manifest": manifest, "component": identity})

    async def load_workers(page=None):
        if session is None:
            raise web.HTTPServiceUnavailable(text="METRICS_NOT_CONFIGURED")
        try:
            # Refuse redirects and bound decompressed bytes independently of
            # Content-Length. The upstream owns readiness and reservations.
            async with slots, session.get(
                metrics_endpoint + ("/workers" if page is None else "/workers/page"),
                params=page, allow_redirects=False,
                ssl=tls_context() if metrics_endpoint.startswith("https:") else None,
            ) as response:
                if response.status != 200:
                    raise web.HTTPBadGateway(text="WORKER_STATUS_UNAVAILABLE")
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(data) + len(chunk) > 32 * 1024 * 1024:
                        raise web.HTTPBadGateway(text="WORKER_STATUS_TOO_LARGE")
                    data.extend(chunk)
            snapshot = json.loads(data)
            if page is not None:
                registry.validate("WorkerPage", snapshot)
                rows = snapshot["workers"]
                if (len(rows) > page["limit"] or snapshot["matched_count"] > snapshot["total_workers"]
                        or ("next_offset" in snapshot and (not rows or snapshot["next_offset"] != page["offset"] + len(rows)))):
                    raise ValueError("Invalid Worker page")
            else:
                if not isinstance(snapshot, list):
                    raise ValueError("Expected a WorkerStatus array")
                rows = snapshot
            identifiers = set()
            for worker in rows:
                registry.validate("WorkerStatus", worker)
                identifier = worker["registration"]["worker_id"]
                if identifier in identifiers:
                    raise ValueError("Duplicate Worker identity")
                identifiers.add(identifier)
            return snapshot
        except (ClientError, OSError, ValueError, TypeError, KeyError, ValidationError,
                web.HTTPBadGateway) as error:
            code = ("WORKER_STATUS_TOO_LARGE" if isinstance(error, web.HTTPBadGateway)
                    and error.text == "WORKER_STATUS_TOO_LARGE" else "WORKER_STATUS_UNAVAILABLE")
            # Log contract location only: exception text/instances can contain
            # private Worker fields or upstream response bodies.
            logging.getLogger(__name__).warning(
                "Worker status unavailable: cause=%s validator=%s schema_path=%s",
                type(error).__name__, getattr(error, "validator", None),
                list(getattr(error, "absolute_schema_path", ())))
            raise web.HTTPBadGateway(
                text=json.dumps({"error": code}), content_type="application/json") from None

    async def workers(request):
        query_fields(request, set())
        return web.json_response(await load_workers())

    async def workers_page(request):
        query_fields(request, {"search", "state", "offset", "limit"})
        query = {"search": request.query.get("search", ""), "state": request.query.get("state", "all"),
                 "offset": page_number(request, "offset", 0), "limit": page_number(request, "limit", 20, 100)}
        registry.validate("WorkerPageQuery", query)
        return web.json_response(await load_workers(query))

    async def static(request):
        name = request.match_info.get("name", "index.html")
        if name not in {"index.html", "app.js", "style.css"}:
            raise web.HTTPNotFound()
        content = (
            files("uenv.bridge")
            .joinpath("web_assets", name)
            .read_text(encoding="utf-8")
        )
        kind = {
            "index.html": "text/html",
            "app.js": "text/javascript",
            "style.css": "text/css",
        }[name]
        return web.Response(text=content, content_type=kind)

    def run_document(value):
        run = yaml.safe_load(value) if isinstance(value, str) else value
        if not isinstance(run, dict):
            raise ValueError("Run configuration must be an object")
        # Model credentials belong to the existing credential_ref delivery path.
        # Never persist inline secrets supplied through a configuration editor.
        model = run.get("model", {})
        if not isinstance(model, dict) or set(model) & {"api_key", "headers", "password", "token"}:
            raise ValueError("Use credential_ref")
        target = model.get("endpoint", "")
        if not isinstance(target, str):
            raise ValueError("Invalid model endpoint")
        if urlsplit(target).username is not None or urlsplit(target).password is not None:
            raise ValueError("Use credential_ref")
        json.dumps(run, allow_nan=False)  # Reject YAML-only values before persistence.
        return run

    def require_journal():
        if journal is None:
            raise web.HTTPServiceUnavailable(text="SUBMISSION_STATE_NOT_CONFIGURED")
        return journal

    def safe_error(error):
        if isinstance(error, grpc.RpcError):
            if error.details() in {"WORKSPACE_PENDING_QUOTA","WORKSPACE_QUEUE_QUOTA","STALE_TRAINING_ATTEMPT"}: return error.details()
            return error.code().name
        if isinstance(error, (ValidationError, ValueError, TypeError, KeyError)):
            return "CONFIG_OR_SAMPLE_INVALID"
        return "SUBMISSION_UNAVAILABLE"

    def perform_submission(identifier, run=None, samples=None, prepared=None, batch_size=100, seed=0,
                           principal=None, model_session_id=None, training_id=None, training_attempt_id=None,
                           model_credential_worker_ids=None):
        try:
            with client_factory(endpoint, index=index, **({"hub": hub} if hub is not None else {})) as client:
                selected_hub = hub
                if principal is not None:
                    from .authorized_hub import AuthorizedHub
                    identities.submission_owner(journal.ownership(identifier))
                    selected_hub = AuthorizedHub(hub,identities.resources,principal)
                if prepared is None:
                    prepared = (client.prepare_hub(run, hub=selected_hub, seed=seed) if samples is None
                                else client.prepare(run, samples, seed=seed))
                    # Commit BEFORE the first network submission. All future
                    # attempts reuse these exact batch/episode/request identities.
                    journal.save_prepared(identifier, prepared)
                elif hub is not None:
                    # A restarted Web process has a new schema registry. Resolve
                    # pinned metadata, not task samples or fresh episode identities.
                    restored, _ = resolve_hub_run(prepared["run_spec"], hub, client.registry)
                    if restored != prepared["run_spec"]:
                        raise ValueError("Saved configuration changed")
                from .run_management import RunController
                RunController(journal).accept(
                    client, identifier, prepared, name=journal.get(identifier)["name"], batch_size=batch_size,
                    model_credential_worker_ids=model_credential_worker_ids,
                )
        except Exception as error:
            journal.failed(identifier, safe_error(error))

    def launch_submission(callback):
        task = asyncio.create_task(offload(callback))
        submissions.add(task)
        def finished(done):
            submissions.discard(done)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)

    async def invoke_run(request, identifier, callback, *, write=False):
        def read(client):
            owned_run(client, request.get(PRINCIPAL), identifier, write=write)
            return callback(client)
        return await invoke(request, read)

    def submission_ownership(request, body):
        principal = request.get(PRINCIPAL)
        if principal is not None:
            if "owner" in body:
                raise IdentityError("SUBMISSION_OWNER_IS_SERVER_ASSIGNED", 403)
            return {"workspace_id": principal.workspace_id, "submitted_by": principal.user_id}
        if "owner" not in body:
            return None
        if not platform_mode:
            raise ValueError("OWNER_REQUIRES_PLATFORM")
        require_management(request)
        return identities.submission_owner(body["owner"])

    async def list_runs(request):
        query_fields(request, {"limit", "offset"})
        limit, offset = page_number(request, "limit", 50, 100), page_number(request, "offset", 0)
        registry.validate("RunListRequest", {"limit": limit, "offset": offset})
        return web.json_response(await invoke(request, lambda client: client.list_runs(limit=limit, offset=offset)))

    def public_management_record(record):
        run = record.get("run")
        if run is None or "model_credential_worker_ids" not in run:
            return record
        return {**record, "run": {key: value for key, value in run.items() if key != "model_credential_worker_ids"}}

    def public_management_catalog(page):
        return {**page, "items": [
            {**item, "record": public_management_record(item["record"])} for item in page["items"]
        ]}

    async def run_catalog(request):
        query_fields(request, {"limit", "offset", "sort", "search", "purpose", "state", "training_id"})
        query = {"limit": page_number(request, "limit", 20, 100), "offset": page_number(request, "offset", 0),
                 "sort": request.query.get("sort", "newest")}
        query.update({key: request.query[key] for key in ("search", "purpose", "state", "training_id") if request.query.get(key)})
        if PRINCIPAL in request:
            query["workspace_id"] = request[PRINCIPAL].workspace_id
        registry.validate("RunCatalogQuery", query)
        def read(client):
            page = client.management.catalog(**query)
            if PRINCIPAL in request:
                workspace = request[PRINCIPAL].workspace_id
                if page.get("workspace_id") != workspace or any(
                    item["record"].get(item["record"]["target"]["kind"], {}).get("workspace_id") != workspace
                    for item in page["items"]):
                    # An older Server ignores unknown protobuf fields. Never return
                    # its unscoped totals/page during a partial rolling upgrade.
                    raise IdentityError("WORKSPACE_QUERY_NOT_SUPPORTED", 502)
            return public_management_catalog(page)
        return web.json_response(await invoke(request, read))

    async def managed_run(request):
        query_fields(request, set())
        body = await request.json()
        if not isinstance(body, dict) or set(body) - {"prepared", "name", "batch_size", "owner"} or "prepared" not in body:
            raise ValueError("EXPECTED_PREPARED_RUN")
        state = require_journal()
        identifier = request.headers.get("Idempotency-Key", "")
        if len(request.headers.getall("Idempotency-Key", [])) != 1:
            raise ValueError("Expected one submission identity")
        state.validate_id(identifier)
        name = body.get("name", "")
        if not isinstance(name, str) or len(name) > 200:
            raise ValueError("INVALID_RUN_NAME")
        ownership = submission_ownership(request, body)
        identifier = state.scoped_identifier(identifier, "prepared_run", ownership)
        prepared = body["prepared"]
        await credential_ready(prepared["run_spec"])
        def accept(client):
            from .run_management import RunController
            from .training_management import fingerprint
            if hub is not None:
                resolved, _ = resolve_hub_run(prepared["run_spec"], hub, client.registry)
                if resolved != prepared["run_spec"]:
                    raise ValueError("PREPARED_CONFIG_CHANGED")
            client.registry.validate("BatchRequest", prepared)
            try:
                state.begin(identifier, fingerprint(body), name, ownership=ownership)
            except FileExistsError:
                raise web.HTTPConflict(text="IDEMPOTENCY_CONFLICT") from None
            RunController(state).accept(client, identifier, prepared, name=name, batch_size=body.get("batch_size", 100))
            return state.get(identifier)
        return web.json_response(await invoke(request, accept), status=202)

    async def credential_ready(run, *, scoped=False):
        reference = run.get("model", {}).get("credential_ref", "")
        if not isinstance(reference, str) or not reference.startswith("console_"):
            return  # Existing operator-managed credential refs keep their contract.
        try:
            record = require_journal().get_operation(reference[len("console_"):])
        except (KeyError, ValueError):
            raise web.HTTPConflict(text="CREDENTIAL_DELIVERY_NOT_CONFIRMED") from None
        confirmed_states = {"succeeded", "partial_failed"} if scoped else {"succeeded"}
        if record["kind"] != "credential_register" or record["state"] not in confirmed_states or record.get("result", {}).get("credential_ref") != reference:
            raise web.HTTPConflict(text="CREDENTIAL_DELIVERY_NOT_CONFIRMED")
        # Installer brings future nodes up with its credential store. A newly
        # observed candidate outside the confirmed set requires an explicit sync.
        covered = {worker["worker_id"] for worker in record["result"]["workers"] if worker["state"] == "succeeded"}
        snapshot = await load_workers()
        online = {w["registration"]["worker_id"] for w in snapshot if w["state"] != "offline"}
        if scoped:
            if not covered & online:
                raise web.HTTPConflict(text="MODEL_CREDENTIAL_WORKER_UNAVAILABLE")
            return sorted(covered)
        if not online <= covered:
            raise web.HTTPConflict(text="CREDENTIAL_DELIVERY_REFRESH_REQUIRED")

    async def validate_run(request):
        query_fields(request, set())
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"run"}:
            raise ValueError("Expected run")
        run = run_document(body["run"])
        if hub is None:
            raise web.HTTPServiceUnavailable(text="HUB_NOT_CONFIGURED")
        def validate(client):
            from .authorized_hub import AuthorizedHub
            selected = AuthorizedHub(hub,identities.resources,request[PRINCIPAL]) if PRINCIPAL in request else hub
            resolved, _ = resolve_hub_run(run, selected, client.registry)
            return {"run_spec": resolved}
        return web.json_response(await invoke(request, validate))

    async def submit(request):
        query_fields(request, set())
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Expected a request object")
        key = request.headers.get("Idempotency-Key")
        if PRINCIPAL in request and (key is None or "samples" in body or "model_session_id" not in body):
            raise IdentityError("PLATFORM_SESSION_AND_HUB_RUN_REQUIRED",403)
        if key is None:
            # Existing CLI/simple-page callers keep the exact original contract.
            if set(body) != {"run", "samples"}:
                raise ValueError("expected run and samples")
            run = run_document(body["run"])
            await credential_ready(run)
            return web.json_response(await invoke(request, lambda client: client.submit(run, body["samples"])))
        if len(request.headers.getall("Idempotency-Key")) != 1:
            raise ValueError("Duplicate submission identity")
        state = require_journal()
        state.validate_id(key)
        if "run" not in body or set(body) - {"run", "samples", "name", "owner", "batch_size", "seed", "model_session_id", "training_id", "training_attempt_id"}:
            raise ValueError("Unexpected submission fields")
        seed = body.get("seed", 0)
        if type(seed) is not int or seed < 0:
            raise ValueError("INVALID_EPISODE_SEED")
        run = run_document(body["run"])
        principal = request.get(PRINCIPAL)
        if principal is not None:
            quota_policy = identities.quotas.get(principal.workspace_id)
            await invoke(request,lambda c:c.management.workspace_quota(principal.workspace_id,quota_policy))
            if run.get("purpose") == "training":
                if not body.get("training_id"):
                    raise IdentityError("LOCAL_TRAINING_REGISTRATION_REQUIRED",403)
                await local_training.authorize_rollout(request,body['training_id'],run,body.get('training_attempt_id'))
            elif 'training_id' in body:
                raise ValueError('TRAINING_PURPOSE_REQUIRED')
            if model_sessions.settings is None:
                raise IdentityError("MODEL_SESSIONS_NOT_CONFIGURED",503)
            if run.get("model",{}).get("credential_ref") or run.get("model",{}).get("tokenization"):
                raise IdentityError("LOCAL_MODEL_SESSION_REQUIRES_NO_PLATFORM_SECRET_OR_TOKENIZER",403)
            from .authorized_hub import AuthorizedHub
            selected_hub = AuthorizedHub(hub,identities.resources,principal)
            resolved,_ = await offload(lambda: resolve_hub_run(run, selected_hub, SchemaRegistry.bundled()))
            credential_worker_ids = await credential_ready(
                {"model": {"credential_ref": model_sessions.settings["credential_ref"]}}, scoped=True,
            )
        else:
            if "model_session_id" in body or "training_id" in body:
                raise IdentityError("WORKSPACE_IDENTITY_REQUIRED",403)
            await credential_ready(run)
        name = body.get("name", "")
        if not isinstance(name, str) or len(name) > 200:
            raise ValueError("Invalid display name")
        samples = body.get("samples")
        if "samples" in body and (not isinstance(samples, list) or not samples):
            raise ValueError("Expected nonempty standardized samples")
        if samples is None and (hub is None or "dataset" not in run):
            raise web.HTTPBadRequest(text="HUB_DATASET_REQUIRED")
        ownership = submission_ownership(request, body)
        key = state.scoped_identifier(key, "run", ownership)
        if ownership and "run_id" in run:
            raise ValueError("OWNED_RUN_ID_IS_SERVER_ASSIGNED")
        batch_size = body.get("batch_size", 100)
        if type(batch_size) is not int or not 1 <= batch_size <= 1000:
            raise ValueError("INVALID_SUBMISSION_WINDOW")
        value = {"run": run, "name": name}
        # Omitted and explicit zero preserve the original submission identity.
        if seed != 0:
            value["seed"] = seed
        if principal is not None:
            value["model_session_id"] = body["model_session_id"]
            if 'training_id' in body:
                value['training_id'] = body['training_id']
                value['training_attempt_id'] = body['training_attempt_id']
        if batch_size != 100:
            value["batch_size"] = batch_size
        if ownership:
            value["owner"] = ownership
        if samples is not None:
            value["samples"] = samples
        fingerprint = hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()
        # Bound admitted background work rather than creating an unlimited queue.
        if len(submissions) >= 8:
            try:
                current = state.get(key)
            except KeyError:
                raise web.HTTPServiceUnavailable(text="SUBMISSION_CAPACITY") from None
        try:
            intent = {"run": run, "batch_size": batch_size}
            if seed != 0:
                intent["seed"] = seed
            if principal is not None:
                intent["model_session_id"] = body["model_session_id"]
                intent["model_credential_worker_ids"] = credential_worker_ids
                if 'training_id' in body:
                    intent['training_id'] = body['training_id']
                    intent['training_attempt_id'] = body['training_attempt_id']
            if samples is not None:
                intent["samples"] = samples
            current, created = state.begin(key, fingerprint, name, ownership=ownership, intent=intent, pending_limit=quota_policy["max_pending_runs"] if principal else None)
        except FileExistsError:
            raise web.HTTPConflict(text="IDEMPOTENCY_CONFLICT") from None
        if principal is not None:
            try:
                routed_model = model_sessions.bind(principal,body["model_session_id"],current["run_id"],resolved["model"],resolved.get('training'))
                if 'training_id' in body:
                    state.training_link(key,body['training_id'],body['training_attempt_id'])
            except Exception:
                if created: state.failed(key,"MODEL_SESSION_NOT_BOUND")
                raise
        if created:
            work = state.preparation(key)
            if principal is not None:
                work["run"]["model"] = routed_model
            launch_submission(lambda: perform_submission(key, **work, principal=principal))
        return web.json_response(current, status=200 if current["state"] == "accepted" else 202)

    async def submission_status(request):
        query_fields(request, set())
        try:
            state = require_journal()
            identifier = request.match_info["submission_id"]
            if PRINCIPAL in request and state.ownership(identifier).get("workspace_id") != request[PRINCIPAL].workspace_id:
                raise KeyError(identifier)
            return web.json_response(state.get(identifier))
        except KeyError:
            raise web.HTTPNotFound(text="SUBMISSION_NOT_FOUND") from None

    async def submission_list(request):
        query_fields(request, {"limit", "offset"})
        return web.json_response(require_journal().list(
            page_number(request, "limit", 20, 100), page_number(request, "offset", 0),
            workspace_id=request[PRINCIPAL].workspace_id if PRINCIPAL in request else None))

    async def retry_submission(request):
        query_fields(request, set())
        if await request.json() != {}:
            raise ValueError("Retry takes no replacement configuration")
        if len(submissions) >= 8:
            raise web.HTTPServiceUnavailable(text="SUBMISSION_CAPACITY")
        state = require_journal()
        identifier = request.match_info["submission_id"]
        try:
            owner = state.ownership(identifier)
            if platform_mode and owner:
                identities.submission_owner(owner)
            current, work = state.retry(identifier)
        except KeyError:
            raise web.HTTPNotFound(text="SUBMISSION_NOT_FOUND") from None
        if work is not None:
            try:
                await credential_ready(work["prepared"]["run_spec"] if "prepared" in work else work["run"])
            except Exception as error:
                state.failed(identifier, safe_error(error))
                raise
            launch_submission(lambda: perform_submission(identifier, **work))
        return web.json_response(current, status=200 if current["state"] == "accepted" else 202)

    async def run_config(request):
        query_fields(request, set())
        identifier = request.match_info["run_id"]
        registry.validate("RunQuery", {"run_id": identifier})
        def read(client):
            principal = request.get(PRINCIPAL)
            record = owned_run(client, principal, identifier)
            spec = client.run_spec(identifier)
            return {"run_spec": spec, "schemas": (client.index or {}).get('schemas', []),
                    "can_cancel": can_manage_run(principal, record["run"] if record else {})}
        response = await invoke(request, read)
        if journal is not None:
            response["name"] = journal.name(identifier)
        return web.json_response(response)

    async def run_observation_plan(request):
        query_fields(request, set())
        identifier = request.match_info["run_id"]
        registry.validate("RunQuery", {"run_id": identifier})
        def read(client):
            owned_run(client, request.get(PRINCIPAL), identifier)
            try:
                plan = require_journal().observation_plan(identifier)
            except KeyError:
                raise web.HTTPNotFound(text="RUN_OBSERVATION_NOT_FOUND") from None
            registry.validate("RunObservationPlan", plan)
            content = json.dumps(plan, allow_nan=False)
            if len(content.encode()) > 16 * 1024 * 1024:
                raise web.HTTPRequestEntityTooLarge(max_size=16 * 1024 * 1024, actual_size=len(content.encode()))
            return content
        return web.Response(text=await invoke(request, read), content_type="application/json")

    async def export_run(request):
        query_fields(request, {"attachments"})
        attachments = request.query.get("attachments", "false")
        if attachments not in {"true", "false"}:
            raise ValueError("Invalid attachments flag")
        from .result_export import export_results, iter_run_results, training_results
        if "training_id" in request.match_info:
            state = require_management(request, "training")
            identifier = request.match_info["training_id"]
            kind, _ = state.operation_request(identifier)
            if kind != "training":
                raise web.HTTPNotFound(text="TRAINING_NOT_FOUND")
            read_results = lambda client: training_results(client, training_id=identifier)
        else:
            identifier = request.match_info["run_id"]
            registry.validate("RunQuery", {"run_id": identifier})
            read_results = lambda client: iter_run_results(client, identifier)
        temporary = tempfile.TemporaryDirectory(prefix="uenv-export-")
        root = Path(temporary.name)
        def archive(client):
            try:
                owned_run(client, request.get(PRINCIPAL), identifier)
                report = export_results(client, read_results(client),
                                        root / "results", attachments=attachments == "true",
                                        max_bytes=256 * 1024 * 1024)
                with zipfile.ZipFile(root / "results.zip", "w", compression=zipfile.ZIP_DEFLATED) as output:
                    for file in sorted((root / "results").rglob("*")):
                        if file.is_file():
                            output.write(file, file.relative_to(root / "results"))
                return report
            except BaseException:
                temporary.cleanup()
                raise
        # Shielding inside invoke keeps the synchronous export alive until it
        # finishes. Cleanup belongs to its real lifetime, including disconnects.
        task = asyncio.create_task(invoke(request, archive))
        try:
            report = await asyncio.shield(task)
        except asyncio.CancelledError:
            def cleanup_export(done):
                try:
                    if not done.cancelled():
                        done.exception()
                finally:
                    temporary.cleanup()
            task.add_done_callback(cleanup_export)
            raise
        except OverflowError:
            raise web.HTTPInsufficientStorage(text="EXPORT_SIZE_LIMIT") from None
        except BaseException:
            temporary.cleanup()
            raise
        response = web.StreamResponse(headers={
            "Content-Type": "application/zip",
            "Content-Disposition": 'attachment; filename="uenv-results.zip"',
            "Content-Length": str((root / "results.zip").stat().st_size),
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-UEnv-Export-Partial": "true" if report["exit_code"] else "false",
            "X-UEnv-Export-Snapshot": "true",
        })
        try:
            await response.prepare(request)
            with (root / "results.zip").open("rb") as source:
                while chunk := source.read(64 * 1024):
                    await response.write(chunk)
            await response.write_eof()
            return response
        finally:
            temporary.cleanup()

    async def status(request):
        query_fields(request, set())
        registry.validate("RunQuery", {"run_id": request.match_info["run_id"]})
        return web.json_response(
            await invoke_run(
                request, request.match_info["run_id"], lambda client: client.run_status(request.match_info["run_id"])
            )
        )

    async def results(request):
        query_fields(request, {"after_sequence", "limit", "episode_id"})
        query = {"run_id": request.match_info["run_id"],
                 "after_sequence": page_number(request, "after_sequence", 0),
                 "limit": page_number(request, "limit", 100, 100)}
        if "episode_id" in request.query:
            query["episode_id"] = request.query["episode_id"]
        registry.validate("CursorRequest", query)
        return web.json_response(await invoke_run(request, query["run_id"], lambda client: client.results(query["run_id"], **{key: value for key, value in query.items() if key != "run_id"})))

    async def cancel(request):
        query_fields(request, set())
        registry.validate("RunQuery", {"run_id": request.match_info["run_id"]})
        if request.can_read_body and await request.json() != {}:
            raise ValueError("Cancellation does not take execution parameters")
        identifier = request.match_info["run_id"]
        await invoke_run(request, identifier, lambda client: client.management.stop("run", identifier), write=True)
        return web.json_response({"run_id": identifier, "accepted": True})

    async def management_record(request):
        if console_settings is not None and PRINCIPAL not in request:
            require_management(request)
        query_fields(request, set())
        kind, identifier = request.match_info["kind"], request.match_info["identifier"]
        def read(client):
            owned_run(client, request.get(PRINCIPAL), identifier)
            return public_management_record(client.management.get(kind, identifier))
        return web.json_response(await invoke(request, read))

    async def result_file(request):
        query_fields(request, set())
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"result", "reference"}:
            raise ValueError("Expected stored result and file reference")
        registry.validate("EpisodeResult", body["result"])
        registry.validate("ArtifactRef", body["reference"])
        # Existing gRPC reader proves membership and checks digest/size. Bound
        # this bytes-returning adapter; large archives use the existing exporter.
        if body["reference"]["size_bytes"] > 16 * 1024 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=16 * 1024 * 1024, actual_size=body["reference"]["size_bytes"])
        content = await invoke(request, lambda client: client.read_result_file(
            stored_result(client, request.get(PRINCIPAL), body["result"]), body["reference"]))
        return web.Response(body=content, content_type="application/octet-stream")

    async def trajectory(request):
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"result"}:
            raise ValueError("expected stored result")

        def read(client):
            client.registry.validate("EpisodeResult", body["result"])
            manifest, events = client.load_trajectory(stored_result(client, request.get(PRINCIPAL), body["result"]))
            return {"manifest": manifest, "events": events}

        return web.json_response(await invoke(request, read))

    def require_management(request, feature=None):
        if console_settings is None:
            raise web.HTTPServiceUnavailable(text="MANAGEMENT_NOT_CONFIGURED")
        if console_settings.get("authentication", "token") == "loopback":
            try:
                local = ipaddress.ip_address(request.remote).is_loopback
                host = urlsplit("http://" + request.host).hostname
                local_host = host == "localhost" or ipaddress.ip_address(host).is_loopback
            except (ValueError, TypeError):
                local = local_host = False
            if not local or not local_host:
                raise web.HTTPForbidden(text="LOCAL_MANAGEMENT_ONLY")
        else:
            supplied = request.headers.get("Authorization", "")
            if len(request.headers.getall("Authorization", [])) != 1 or not hmac.compare_digest(supplied, "Bearer " + _management_token(console_settings)):
                raise web.HTTPForbidden(text="MANAGEMENT_AUTH_REQUIRED")
        if feature == "publication" and not console_settings.get("publication_enabled", False):
            raise web.HTTPServiceUnavailable(text="PUBLICATION_NOT_ENABLED")
        if feature == "deployment" and "cluster_config" not in console_settings:
            raise web.HTTPServiceUnavailable(text="DEPLOYMENT_NOT_CONFIGURED")
        if feature == "training" and "training" not in console_settings:
            raise web.HTTPServiceUnavailable(text="TRAINING_NOT_CONFIGURED")
        return require_journal()

    def training_settings(framework="verl", identifier=None):
        if journal is not None and identifier is not None:
            binding = journal.training_environment(identifier)
            if binding is not None:
                return binding
        from .training_settings import select_environment
        control, target = select_environment(console_settings["training"], framework)
        return {**target, "control_python": control, "release_directory": console_settings["release_directory"],
                "server": endpoint, "hub": hub.origin.geturl()}

    def deployment_call(action, body=None):
        result = _python_operation([console_settings.get("deployment_python", sys.executable),
            str(Path(console_settings["release_directory"]) / "deploy/installer/cluster.py"),
            "--cluster", console_settings["cluster_config"], "--action", action],
            body or {}, timeout=3900 if action != "targets" else 30, environment=dict(os.environ))
        if action == "targets" and (result.get("server", "").rstrip("/") != endpoint.rstrip("/") or hub is None or result.get("hub", "").rstrip("/") != hub.origin.geturl().rstrip("/")):
            raise ValueError("DEPLOYMENT_CONNECTION_MISMATCH")
        return result

    def training_call(action, identifier, body=None):
        state = require_journal()
        kind, saved = state.operation_request(identifier)
        if kind == 'local_training':
            raise web.HTTPConflict(text='LOCAL_LAUNCH_CANNOT_BE_REPLAYED')
        if kind != "training":
            raise ValueError("NOT_A_TRAINING_OPERATION")
        settings = state.training_environment(identifier)
        if settings is None:
            raise ValueError("TRAINING_EXECUTION_BINDING_UNKNOWN")
        fingerprint = hashlib.sha256(json.dumps(saved, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return _python_operation([settings["control_python"], "-m", "uenv.bridge.training_jobs", action],
            {"settings": settings, "id": identifier, "fingerprint": fingerprint,
             "request": {key: saved[key] for key in ("run", "trainer", "mode", "validation_run", "framework") if key in saved}, **(body or {})},
            timeout=3900 if action == "create" else 120,
            environment=_process_environment(service_credentials=True))

    def operation_error(error):
        value = str(error)
        if re.fullmatch(r"[A-Z][A-Z0-9_]{2,80}", value):
            return value
        if isinstance(error, grpc.RpcError):
            if error.details() in {"WORKSPACE_PENDING_QUOTA","WORKSPACE_QUEUE_QUOTA","STALE_TRAINING_ATTEMPT"}: return error.details()
            return error.code().name
        return type(error).__name__

    def perform_operation(identifier, secret=None):
        state = require_journal()
        kind, body = state.operation_request(identifier)
        uncertain = False
        try:
            root = state.owned_directory("operations", identifier)
            if kind in {"package_validate", "package_publish"}:
                from uenv.sdk.package_release import build_source_release, verify_release
                from uenv.sdk.schema_registry import canonical_bytes
                from uenv.sdk.package_loader import package_role
                state.update_operation(identifier, stage="building")
                release = root / "release"
                if not release.exists():
                    source = _author_directory(state, identifier, body, "pyproject.toml")
                    build_source_release(source, release, environment=_process_environment())
                manifest = json.loads((release / "manifest.json").read_bytes())
                component = {"id": manifest["id"], "version": manifest["version"],
                             "digest": "sha256:" + hashlib.sha256(canonical_bytes(manifest)).hexdigest()}
                verify_release(release, component)
                if package_role(manifest) != body["role"]:
                    raise ValueError("PACKAGE_ROLE_MISMATCH")
                result = {"component": component, "role": body["role"]}
                if kind == "package_publish":
                    state.update_operation(identifier, stage="publishing")
                    uncertain = True
                    actual = hub.publish_package(release, component)
                    if actual != component:
                        raise ValueError("PACKAGE_IDENTITY_MISMATCH")
                result["published"] = kind == "package_publish"
            elif kind == "dataset_publish":
                from uenv.sdk.data_publication import prepare_dataset_directory, publish_prepared_directory
                state.update_operation(identifier, stage="preparing_data")
                prepared = root / "data"
                if not prepared.exists():
                    source = _author_directory(state, identifier, body, "dataset.yaml")
                    prepare_dataset_directory(hub, source, body["component"], prepared, environment=_process_environment())
                state.update_operation(identifier, stage="publishing_data")
                uncertain = True
                releases = publish_prepared_directory(hub, prepared, body["component"])
                result = {"component": body["component"], "datasets": [entry["data"]["dataset"] for entry in releases]}
            elif kind == "resource_enable":
                from .resource_preparation import warm_resource
                state.update_operation(identifier, stage="preparing_resources")
                uncertain = True
                with client_factory(endpoint, hub=hub) as client:
                    result = warm_resource(client, hub, identifier, body,
                        lambda stage: state.update_operation(identifier, stage=stage))
            elif kind == "credential_register":
                state.update_operation(identifier, stage="delivering_credential")
                uncertain = True
                result = deployment_call("credentials", {**body, **({"secret": secret} if secret is not None else {})})
            elif kind == "training":
                from .training_management import register_training
                with client_factory(endpoint, hub=hub) as client:
                    register_training(client, hub, identifier, body,
                                      submitted_at_ms=state.get_operation(identifier)["created_at_ms"])
                state.update_operation(identifier, stage="preparing_and_submitting")
                uncertain = True
                result = training_call("create", identifier)
            else:
                raise ValueError("UNSUPPORTED_OPERATION")
            if kind in {"resource_enable", "credential_register"}:
                deliveries = result.get("workers")
                expected = body["worker_ids"] if kind == "resource_enable" else [w["worker_id"] for w in deployment_call("targets")["workers"]]
                if (not isinstance(deliveries, list) or not deliveries or len(deliveries) != len(expected)
                        or {item.get("worker_id") for item in deliveries} != set(expected)
                        or any(item.get("state") not in {"succeeded", "failed"} for item in deliveries)):
                    raise ValueError("INVALID_WORKER_DELIVERY_RESULT")
                if kind == "credential_register" and result.get("credential_ref") != body["reference"]:
                    raise ValueError("CREDENTIAL_REFERENCE_MISMATCH")
            partial = any(item.get("state") != "succeeded" for item in result.get("workers", []))
            # Hub now owns published bytes. Cleanup cannot turn an acknowledged
            # publication into an unknown external result; leave private residue
            # on a filesystem error rather than repeat the business operation.
            if not partial and kind in {"package_validate", "package_publish", "dataset_publish"}:
                shutil.rmtree(root, ignore_errors=True)
            state.update_operation(identifier, stage="submitted" if kind == "training" else "finished",
                                   state="partial_failed" if partial else "succeeded", result=result)
        except Exception as error:
            state.update_operation(identifier, state="unknown" if uncertain else "failed", error=operation_error(error))
        finally:
            secret = None

    def start_operation(request, kind, body, *, secret=None):
        state = require_journal()
        key = request.headers.get("Idempotency-Key", "")
        if len(request.headers.getall("Idempotency-Key", [])) != 1:
            raise ValueError("IDEMPOTENCY_KEY_REQUIRED")
        state.validate_id(key)
        fingerprint_input = {"kind": kind, "request": body}
        if secret is not None:
            fingerprint_input["secret_digest"] = hashlib.sha256((key + secret).encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(fingerprint_input, sort_keys=True, allow_nan=False).encode()).hexdigest()
        if len(submissions) >= 8:
            try:
                state.get_operation(key)
            except KeyError:
                raise web.HTTPServiceUnavailable(text="OPERATION_CAPACITY") from None
        current, created = state.begin_operation(key, kind, fingerprint, body,
            training_environment=training_settings(body.get("framework", "verl"), key) if kind == "training" else None)
        if created:
            launch_submission(lambda: perform_operation(key, secret))
        elif secret is not None and current["state"] in {"failed", "unknown", "partial_failed"} and state.retry_operation(key):
            launch_submission(lambda: perform_operation(key, secret))
            current = state.get_operation(key)
        return web.json_response(current, status=200 if current["state"] == "succeeded" else 202)

    async def capabilities(request):
        available = {"verl": ["sync", "async"], "slime": ["sync"]}
        if not platform_mode:
            configured = (console_settings or {}).get("training", {}).get("environments", {})
            available = {name:modes for name,modes in available.items() if name in configured}
        if platform_mode and (PRINCIPAL in request or not request.headers.getall("Authorization", [])):
            return web.json_response({"platform": True, "github_login": bool(github_login.settings), "session_authenticated": PRINCIPAL in request, "training_frameworks": available, "local_training": bool(PRINCIPAL in request and request[PRINCIPAL].role in {'member','admin'} and model_sessions.settings),
                "environment_publication": bool(PRINCIPAL in request and request[PRINCIPAL].role in {"member", "admin"} and console_settings.get("publication_enabled") and hub is not None),
                "submissions": bool(PRINCIPAL in request and request[PRINCIPAL].role in {"admin","member"} and model_sessions.settings), "management": False, "publication": False,
                "deployment": False, "training": False, "authorization_required": True})
        return web.json_response({"submissions": journal is not None, "management": console_settings is not None,
            "publication": bool(console_settings and console_settings.get("publication_enabled")),
            "deployment": bool(console_settings and "cluster_config" in console_settings),
            "training_frameworks": available, "training": bool(console_settings and "training" in console_settings), "authorization_required": bool(console_settings and console_settings.get("authentication", "token") in {"token", "platform"})})

    async def packages(request):
        query_fields(request, {"role", "search", "offset", "limit", "view"})
        query = {"search": request.query.get("search", ""), "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 20, 100)}
        if "role" in request.query:
            query["role"] = request.query["role"]
        scope_query(request, identities, query, 'package')
        registry.validate("HubPackageListQuery", query)
        return web.json_response(await invoke_hub(lambda client: client.list_packages(**query)))

    async def package_catalog(request):
        query_fields(request, {"role", "search", "offset", "limit", "view"})
        query = {"search": request.query.get("search", ""), "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 20, 100)}
        if "role" in request.query:
            query["role"] = request.query["role"]
        scope_query(request, identities, query, 'package')
        registry.validate("HubPackageListQuery", query)
        return web.json_response(await invoke_hub(lambda client: client.package_catalog(**query)))

    async def package_source(request):
        reference = await request.json()
        registry.validate("ResolvedComponent", reference)
        require_resource(request, identities, "package", reference, permission="source")
        def read(client):
            try:
                return client.package_sources(reference)
            except FileNotFoundError:
                return None
        result = await invoke_hub(read)
        if result is None:
            raise web.HTTPNotFound(text="PUBLISHED_SOURCE_NOT_AVAILABLE")
        return web.json_response(result)

    async def upload(request):
        state = require_management(request, "publication")
        query_fields(request, set())
        if request.content_type not in {"application/zip", "application/octet-stream"}:
            raise web.HTTPUnsupportedMediaType(text="UPLOAD_ZIP_REQUIRED")
        if request.content_length is not None and request.content_length > 256 * 1024 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=256*1024*1024, actual_size=request.content_length)
        identifier = uuid4().hex
        root = state.owned_directory("uploads", identifier)
        size, digest = 0, hashlib.sha256()
        try:
            with (root / "input.zip").open("xb") as output:
                os.chmod(root / "input.zip", 0o600)
                async for chunk in request.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > 256 * 1024 * 1024:
                        raise web.HTTPRequestEntityTooLarge(max_size=256*1024*1024, actual_size=size)
                    digest.update(chunk)
                    output.write(chunk)
            if not zipfile.is_zipfile(root / "input.zip"):
                raise ValueError("UPLOAD_ZIP_REQUIRED")
            name = unquote(request.headers.get("X-Filename", "upload.zip"))
            if not name or len(name) > 200 or any(c in name for c in "\r\n\x00"):
                raise ValueError("INVALID_UPLOAD_NAME")
            return web.json_response(state.register_upload(identifier, name, size, "sha256:"+digest.hexdigest()), status=201)
        except BaseException:
            shutil.rmtree(root)
            raise

    async def delete_upload(request):
        state = require_management(request, "publication")
        identifier = request.match_info["upload_id"]
        state.delete_upload(identifier)
        shutil.rmtree(state.owned_directory("uploads", identifier))
        return web.json_response({"deleted": True})

    def author_input(body):
        if not isinstance(body, dict) or body.get("role") not in {"dataset", "agent", "tools"} or set(body) not in ({"role", "files"}, {"role", "upload_id"}):
            raise ValueError("EXPECTED_ONE_AUTHOR_INPUT")
        if "upload_id" in body:
            require_journal().upload(body["upload_id"])
        else:
            inputs = body["files"]
            if not isinstance(inputs, dict) or not 1 <= len(inputs) <= 1024:
                raise ValueError("INVALID_SOURCE_FILES")
            total = 0
            for name, value in inputs.items():
                path = PurePosixPath(name)
                if not name or path.is_absolute() or path.as_posix() != name or "\\" in name or any(p in {"", ".", ".."} for p in name.split("/")) or not isinstance(value, str):
                    raise ValueError("UNSAFE_SOURCE_PATH")
                total += len(value.encode())
            if total > 16 * 1024 * 1024:
                raise ValueError("PACKAGE_SOURCE_TOO_LARGE")
        return body

    async def publish_package(request):
        require_management(request, "publication")
        if hub is None:
            raise web.HTTPServiceUnavailable(text="HUB_NOT_CONFIGURED")
        body = author_input(await request.json())
        kind = "package_validate" if request.path.endswith("/validate") else "package_publish"
        return start_operation(request, kind, body)

    async def publish_dataset(request):
        state = require_management(request, "publication")
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"upload_id", "component"}:
            raise ValueError("EXPECTED_DATA_UPLOAD_AND_COMPONENT")
        state.upload(body["upload_id"])
        registry.validate("ResolvedComponent", body["component"])
        from uenv.sdk.package_loader import package_role
        manifest, resolved = await invoke_hub(lambda client: client.package(body["component"]))
        if resolved != body["component"] or package_role(manifest) != "dataset":
            raise ValueError("DATASET_PACKAGE_REQUIRED")
        return start_operation(request, "dataset_publish", body)

    async def deployment_targets(request):
        require_management(request, "deployment")
        return web.json_response(await offload(lambda: deployment_call("targets")))

    async def enable_resource(request):
        require_management(request, "deployment")
        body = await request.json()
        if not isinstance(body, dict) or not {"role", "component", "worker_ids"} <= set(body) or set(body) - {"role", "component", "worker_ids", "dataset", "process_profiles"}:
            raise ValueError("INVALID_RESOURCE_SELECTION")
        registry.validate("ResolvedComponent", body["component"])
        targets = body["worker_ids"]
        if not isinstance(targets, list) or not 1 <= len(targets) <= 100 or any(not isinstance(v, str) or not v for v in targets) or len(set(targets)) != len(targets):
            raise ValueError("INVALID_WORKER_SELECTION")
        from uenv.sdk.package_loader import package_role
        manifest, resolved = await invoke_hub(lambda client: client.package(body["component"]))
        if package_role(manifest) != body["role"] or resolved != body["component"]:
            raise ValueError("PACKAGE_ROLE_MISMATCH")
        if body["role"] == "dataset":
            registry.validate("DatasetRef", body["dataset"])
            data = await invoke_hub(lambda client: client.data(body["dataset"]))
            if data["dataset_package"] != resolved:
                raise ValueError("DATASET_PACKAGE_MISMATCH")
        elif "dataset" in body or "process_profiles" in body:
            raise ValueError("DATASET_OPTIONS_REQUIRE_DATASET")
        configured = await offload(lambda: deployment_call("targets"))
        if not set(targets) <= {node["worker_id"] for node in configured["workers"]}:
            raise ValueError("WORKER_NOT_MANAGED")
        return start_operation(request, "resource_enable", body)

    async def register_credential(request):
        require_management(request, "deployment")
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"secret"} or not isinstance(body["secret"], str) or not 1 <= len(body["secret"]) <= 16384 or any(c in body["secret"] for c in "\n\r\x00"):
            raise ValueError("INVALID_MODEL_CREDENTIAL")
        key = request.headers.get("Idempotency-Key", "")
        require_journal().validate_id(key)
        if len(key) > 110:
            raise ValueError("INVALID_CREDENTIAL_OPERATION_ID")
        targets = await offload(lambda: deployment_call("targets"))
        if not targets["workers"]:
            raise ValueError("NO_MANAGED_WORKERS")
        snapshot = await load_workers()
        if not {w["registration"]["worker_id"] for w in snapshot if w["state"] != "offline"} <= {w["worker_id"] for w in targets["workers"]}:
            raise ValueError("UNMANAGED_WORKER_CREDENTIAL_DELIVERY")
        return start_operation(request, "credential_register", {"reference": "console_"+key}, secret=body["secret"])

    async def operation_list(request):
        state = require_management(request)
        query_fields(request, {"limit", "offset", "kind"})
        return web.json_response(state.list_operations(limit=page_number(request, "limit", 20, 100),
            offset=page_number(request, "offset", 0), kind=request.query.get("kind")))

    async def operation_detail(request):
        state = require_management(request)
        try:
            return web.json_response(state.get_operation(request.match_info["operation_id"]))
        except KeyError:
            raise web.HTTPNotFound(text="OPERATION_NOT_FOUND") from None

    async def operation_retry(request):
        state = require_management(request)
        if await request.json() != {}:
            raise ValueError("RETRY_CANNOT_REPLACE_INPUT")
        identifier = request.match_info["operation_id"]
        kind, saved = state.operation_request(identifier)
        if kind == 'local_training':
            raise web.HTTPConflict(text='LOCAL_LAUNCH_CANNOT_BE_REPLAYED')
        if kind == 'image_import':
            raise web.HTTPConflict(text='RETRY_IMAGE_THROUGH_PUBLICATION')
        require_management(request, "publication" if kind.startswith("package_") or kind == "dataset_publish" else "training" if kind == "training" else "deployment")
        if len(submissions) >= 8:
            raise web.HTTPServiceUnavailable(text="OPERATION_CAPACITY")
        if state.retry_operation(identifier):
            launch_submission(lambda: perform_operation(identifier))
        return web.json_response(state.get_operation(identifier), status=202)

    async def training_templates(request):
        if PRINCIPAL not in request: require_management(request)
        query_fields(request, {"mode", "framework"})
        from .training_jobs import template
        return web.json_response({"trainer": template({}, request.query.get("mode", "sync"), request.query.get("framework", "verl"))})

    async def validated_training(request):
        if hub is None:
            raise web.HTTPServiceUnavailable(text="HUB_NOT_CONFIGURED")
        body = await request.json()
        if not isinstance(body, dict) or not {"run", "trainer", "mode"} <= set(body) or set(body) - {"run", "trainer", "mode", "name", "validation_run", "framework"}:
            raise ValueError("EXPECTED_TRAINING_CONFIG")
        from .training_configuration import launch_request
        authored = launch_request(body["run"], body["trainer"], mode=body["mode"], validation_run=body.get("validation_run"))
        body = {**body, **authored}
        body["run"] = run_document(body["run"])
        if PRINCIPAL not in request:
            await credential_ready(body["run"])
        elif body['run'].get('model',{}).get('credential_ref') or body['run'].get('model',{}).get('tokenization'):
            raise IdentityError('LOCAL_MODEL_MUST_OWN_TOKENIZATION',403)
        if not isinstance(body.get("name", ""), str) or len(body.get("name", "")) > 200:
            raise ValueError("INVALID_TRAINING_NAME")
        from .training_jobs import validate_config
        if "validation_run" in body:
            body["validation_run"] = run_document(body["validation_run"])
        try:
            settings = training_settings(body.get("framework", "verl"), request.headers.get("Idempotency-Key")) if console_settings and "training" in console_settings else {}
            validate_config(settings, {key: body[key] for key in ("run", "trainer", "mode", "validation_run", "framework") if key in body})
        except ValueError as error:
            # Only stable configuration codes are public, never exception payloads.
            code = str(error)
            if code in {"HELD_OUT_VALIDATION_INPUT_REQUIRED", "INVALID_VALIDATION_INPUT",
                        "VALIDATION_RUN_MISMATCH", "TRAIN_VALIDATION_OVERLAP",
                        "TRAINING_MODEL_REQUIRED", "TRAINING_MODEL_MISMATCH",
                        "UNKNOWN_TRAINING_SETTING", "INVALID_TRAINING_SETTING_TYPE",
                        "INVALID_TRAINING_RESOURCES"}:
                raise web.HTTPBadRequest(text=json.dumps({"error": code}), content_type="application/json") from None
            raise
        # Resolve both partitions through the same official package/schema rules.
        from .authorized_hub import AuthorizedHub
        selected_hub = AuthorizedHub(hub,identities.resources,request[PRINCIPAL]) if PRINCIPAL in request else hub
        await invoke(request, lambda client: resolve_hub_run(body["run"], selected_hub, client.registry))
        if "validation_run" in body:
            await invoke(request, lambda client: resolve_hub_run(body["validation_run"], selected_hub, client.registry))
        return body

    async def validate_training(request):
        if PRINCIPAL not in request: require_management(request)
        query_fields(request, set())
        await validated_training(request)
        return web.json_response({"valid": True})

    async def create_training(request):
        require_management(request, "training")
        body = await validated_training(request)
        return start_operation(request, "training", body)

    async def training_list(request):
        require_management(request, "training")
        query_fields(request, {"offset", "limit"})
        return web.json_response(await invoke(request, lambda client: public_management_catalog(client.management.catalog(
            purpose="training", limit=page_number(request, "limit", 20, 100), offset=page_number(request, "offset", 0)))))

    async def training_detail(request):
        if PRINCIPAL in request:
            return await local_training.detail(request)
        state = require_management(request, "training")
        identifier = request.match_info["training_id"]
        try:
            operation = state.get_operation(identifier)
        except KeyError as error:
            if error.args != (identifier,):
                raise
            raise web.HTTPNotFound(text="TRAINING_NOT_FOUND") from None
        kind, body = state.operation_request(identifier)
        if kind != "training":
            raise web.HTTPNotFound(text="TRAINING_NOT_FOUND")
        result = {"operation": operation, "name": body.get("name", ""), "run": body["run"], "trainer": body["trainer"], "mode": body["mode"], "framework": body.get("framework", "verl"), **({"validation_run": body["validation_run"]} if "validation_run" in body else {})}
        # Read the same persisted Ray observation used by the catalog; output
        # details remain lazy. A failed refresh does not erase a confirmed state.
        if operation["state"] != "running":
            try:
                from .training_management import training_snapshot
                record = await invoke(request, lambda client: client.management.get("training", identifier))
                result.update(training_snapshot(record))
            except Exception as error:
                result["status_error"] = operation_error(error)
            try:
                saved = await offload(lambda: training_call("configuration", identifier))
                result["execution_config"] = saved["execution_config"]
            except Exception as error:
                result["configuration_error"] = operation_error(error)
        return web.json_response(result)

    async def stop_training(request):
        if PRINCIPAL in request:
            return await local_training.stop(request,from_console=True)
        require_management(request, "training")
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"cancel_sampling"} or type(body["cancel_sampling"]) is not bool:
            raise ValueError("EXPECTED_CANCEL_SAMPLING_FLAG")
        identifier = request.match_info["training_id"]
        if require_journal().get_operation(identifier)["state"] == "running":
            raise web.HTTPConflict(text="TRAINING_SUBMISSION_IN_PROGRESS")
        require_journal().request_training_stop(identifier, body["cancel_sampling"])
        await invoke(request, lambda client: client.management.stop("training", identifier))
        return web.json_response(await offload(lambda: training_call("stop", identifier, body)))

    async def training_output(request):
        if PRINCIPAL in request:
            return await local_training.output(request)
        require_management(request, "training")
        query_fields(request, {"offset", "limit"})
        action = request.match_info["output"]
        if action not in {"metrics", "logs", "checkpoints", "runs"}:
            raise web.HTTPNotFound()
        body = {"offset": page_number(request, "offset", 0), "limit": page_number(request, "limit", 100, 100)}
        if action == "runs":
            page = await invoke(request, lambda client: client.management.catalog(
                training_id=request.match_info["training_id"], **body))
            return web.json_response({"run_ids": [item["record"]["target"]["id"] for item in page["items"]],
                                      **({"next_offset": page["next_offset"]} if "next_offset" in page else {})})
        return web.json_response(await offload(lambda: training_call(action, request.match_info["training_id"], body)))

    async def migrate_management(request):
        state = require_management(request, "training")
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"training_id", "apply"} or type(body["apply"]) is not bool:
            raise ValueError("EXPECTED_TRAINING_MIGRATION")
        from .management_migration import migrate_training
        return web.json_response(await invoke(request, lambda client: migrate_training(
            state, client, hub, body["training_id"], training_call, apply=body["apply"])))

    install_identity_routes(app, lambda: identities, require_management)
    from .platform_quota import install_quota_routes
    install_quota_routes(app, lambda: identities, invoke, require_management, invoke_hub)
    install_resource_routes(app, lambda: identities, require_management, invoke_hub, registry)
    from .web_publication import install_publication_routes
    install_publication_routes(app, lambda: identities, require_journal, invoke_hub, registry,
        lambda: bool(console_settings and console_settings.get("publication_enabled") and hub is not None),
        (console_settings or {}).get("publication_image_prefixes"))
    from .web_local_training import LocalTraining
    local_training = LocalTraining(lambda:identities,require_journal,hub,invoke,lambda:bool(model_sessions.settings))
    local_training.install(app)
    app.router.add_get("/api/model-sessions",model_sessions.connect)
    app.router.add_post(ModelSessions.relay_route,model_sessions.relay)
    app.router.add_get("/api/capabilities", capabilities)
    app.router.add_get("/api/packages", packages)
    app.router.add_get("/api/packages/catalog", package_catalog)
    app.router.add_post("/api/packages/source", package_source)
    app.router.add_post("/api/packages/validate", publish_package)
    app.router.add_post("/api/packages/publish", publish_package)
    app.router.add_post("/api/datasets/publish", publish_dataset)
    app.router.add_post("/api/uploads", upload)
    app.router.add_delete("/api/uploads/{upload_id}", delete_upload)
    app.router.add_get("/api/deployment/targets", deployment_targets)
    app.router.add_post("/api/resources/enable", enable_resource)
    app.router.add_post("/api/credentials", register_credential)
    app.router.add_get("/api/operations", operation_list)
    app.router.add_get("/api/operations/{operation_id}", operation_detail)
    app.router.add_post("/api/operations/{operation_id}/retry", operation_retry)
    app.router.add_get("/api/trainings/templates", training_templates)
    app.router.add_post("/api/trainings/validate", validate_training)
    app.router.add_get("/api/trainings", training_list)
    app.router.add_post("/api/trainings", create_training)
    app.router.add_get("/api/trainings/{training_id}", training_detail)
    app.router.add_post("/api/trainings/{training_id}/stop", stop_training)
    app.router.add_get("/api/trainings/{training_id}/export", export_run)
    app.router.add_get("/api/trainings/{training_id}/{output}", training_output)

    app.router.add_get("/", static)
    app.router.add_get("/assets/{name}", static)
    app.router.add_get("/api/datasets", datasets)
    app.router.add_get("/api/datasets/catalog", dataset_directory)
    app.router.add_get("/api/releases", releases)
    app.router.add_post("/api/datasets/resolve", dataset_manifest)
    app.router.add_post("/api/datasets/samples", dataset_samples)
    app.router.add_post("/api/packages/resolve", package_manifest)
    app.router.add_get("/api/workers", workers)
    app.router.add_get("/api/workers/page", workers_page)
    app.router.add_get("/api/submissions", submission_list)
    app.router.add_get("/api/submissions/{submission_id}", submission_status)
    app.router.add_post("/api/submissions/{submission_id}/retry", retry_submission)
    app.router.add_get("/api/runs/{run_id}/observation-plan", run_observation_plan)
    app.router.add_post("/api/runs/validate", validate_run)
    app.router.add_get("/api/runs/{run_id}/config", run_config)
    app.router.add_get("/api/runs/{run_id}/export", export_run)
    app.router.add_get("/api/run-catalog", run_catalog)
    app.router.add_post("/api/management/migrate-training", migrate_management)
    app.router.add_post("/api/managed-runs", managed_run)
    app.router.add_get("/api/runs", list_runs)
    app.router.add_post("/api/runs", submit)
    app.router.add_get("/api/runs/{run_id}", status)
    app.router.add_get("/api/runs/{run_id}/results", results)
    app.router.add_post("/api/runs/{run_id}/cancel", cancel)
    app.router.add_post("/api/trajectory", trajectory)
    app.router.add_post("/api/result-files", result_file)
    app.router.add_get("/api/management/{kind:run|training}/{identifier}", management_record)
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint", help="UEnv Server origin, same as UEnvClient"
    )
    parser.add_argument("--config", type=Path, help="Client connection YAML")
    parser.add_argument("--hub", help="Hub used to resolve task component publications")
    parser.add_argument("--metrics-endpoint", help="Server management HTTP(S) origin for read-only Worker status")
    parser.add_argument("--state-dir", type=Path, default=Path.home() / ".local/state/uenv/web",
                        help="Private submission journal directory (0700), one Web process per directory")
    parser.add_argument("--console-config", type=Path, help="Operator-owned publication/deployment/training settings")
    parser.add_argument("--relocate-console-from", type=Path,
                        help="While Web is stopped and idle, relocate local program paths from this old console config to --console-config, then exit")
    parser.add_argument('--attach-cluster', action='store_true',
                        help='With offline relocation, attach the first installer topology after verifying the same Server and Hub')
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args(argv)
    if args.attach_cluster and args.relocate_console_from is None:
        parser.error('--attach-cluster requires --relocate-console-from')
    if not ipaddress.ip_address(args.listen).is_loopback:
        parser.error(
            "Bind a loopback address; expose remotely through your TLS proxy"
        )
    connection = load_client_settings(args.config, server=args.endpoint, hub=args.hub)
    args.endpoint, args.hub = connection.server, connection.hub
    from uenv.sdk.hub import HubClient
    hub = HubClient(args.hub) if args.hub else None
    if args.relocate_console_from is not None:
        if args.console_config is None or not (args.state_dir / "submissions.sqlite3").is_file():
            parser.error("Relocation requires --console-config and an existing --state-dir")
        from .web_state import SubmissionJournal
        origin = hub.origin.geturl() if hub is not None else None
        previous = management_identity(load_console_settings(args.relocate_console_from), origin)
        replacement = management_identity(load_console_settings(args.console_config), origin)
        targets = None
        if args.attach_cluster:
            settings = replacement['settings']
            if 'cluster_config' not in settings:
                parser.error('--attach-cluster requires cluster_config')
            targets = _python_operation([settings.get('deployment_python', sys.executable),
                str(Path(settings['release_directory']) / 'deploy/installer/cluster.py'),
                '--cluster', settings['cluster_config'], '--action', 'targets'], {}, timeout=30,
                environment=dict(os.environ))
        journal = SubmissionJournal(args.state_dir, args.endpoint, recover_interrupted=False)
        try:
            journal.relocate_management(previous, replacement, cluster_targets=targets)
        finally:
            journal.close()
        print(json.dumps({"relocated": True}))
        return
    settings=load_console_settings(args.console_config)
    if settings and settings.get("authentication")=="platform":
        from uenv.sdk.service_auth import credentials,authorization
        if credentials() is None: parser.error("Platform mode requires UENV_SERVICE_AUTH_FILE for internal services")
        authorization(args.endpoint)
        if args.hub: authorization(args.hub)
    web.run_app(
        create_app(args.endpoint, hub=hub, state_dir=args.state_dir, console_settings=settings,
                   **({"metrics_endpoint": args.metrics_endpoint} if args.metrics_endpoint else {})),
        host=args.listen,
        port=args.port,
        access_log=None,
    )


if __name__ == "__main__":
    main()
