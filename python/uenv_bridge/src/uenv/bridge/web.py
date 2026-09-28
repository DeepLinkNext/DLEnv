"""Browser access through UEnvClient; no script launcher or second executor."""

import argparse
import asyncio
import ipaddress
import json
import re
from http.client import HTTPException as UpstreamHTTPError
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

import grpc
import yaml
from aiohttp import ClientError, ClientSession, ClientTimeout, web
from jsonschema import ValidationError
from uenv.sdk import SchemaRegistry
from uenv.sdk.tls import context as tls_context
from .client import UEnvClient
from .client_settings import load_client_settings


def create_app(endpoint, *, index=None, hub=None, client_factory=UEnvClient,
               metrics_endpoint=None):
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

    @web.middleware
    async def errors(request, handler):
        try:
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                raise web.HTTPForbidden(text="ORIGIN_NOT_ALLOWED")
            response = await handler(request)
        except grpc.RpcError as error:
            status = {
                grpc.StatusCode.PERMISSION_DENIED: 403,
                grpc.StatusCode.NOT_FOUND: 404,
                grpc.StatusCode.INVALID_ARGUMENT: 400,
            }.get(error.code(), 502)
            response = web.json_response({"error": error.code().name}, status=status)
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

    app = web.Application(middlewares=[errors], client_max_size=16 * 1024 * 1024)

    async def management_session(application):
        nonlocal session
        if metrics_endpoint is None:
            yield
            return
        async with ClientSession(timeout=ClientTimeout(total=15), trust_env=False) as session:
            yield
        session = None

    app.cleanup_ctx.append(management_session)

    async def offload(callback):
        # Cancelling an HTTP request does not stop its synchronous SDK call.
        # Release the slot when the thread actually finishes, not at disconnect.
        await slots.acquire()
        task = asyncio.create_task(asyncio.to_thread(callback))

        def finished(completed):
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
        if value < (1 if name == "limit" else 0) or (maximum and value > maximum):
            raise ValueError("Invalid pagination")
        return value

    async def datasets(request):
        query_fields(request, {"id", "search", "offset", "limit"})
        query = {"search": request.query.get("search", ""),
                 "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 50, 100)}
        if "id" in request.query:
            query["id"] = request.query["id"]
        registry.validate("HubDatasetQuery", query)
        result = await invoke_hub(lambda client: client.list_datasets(**query))
        return web.json_response(result)

    async def releases(request):
        query_fields(request, {"kind", "id", "offset", "limit"})
        query = {"kind": request.query["kind"], "id": request.query["id"],
                 "offset": page_number(request, "offset", 0),
                 "limit": page_number(request, "limit", 50, 100)}
        registry.validate("HubReleaseQuery", query)
        result = await invoke_hub(lambda client: client.list_releases(**query))
        return web.json_response(result)

    async def dataset_manifest(request):
        dataset = await request.json()
        registry.validate("DatasetRef", dataset)
        return web.json_response(await invoke_hub(lambda client: client.data(dataset)))

    async def dataset_samples(request):
        body = await request.json()
        if not isinstance(body, dict) or set(body) - {"dataset", "offset", "limit"}:
            raise ValueError("Expected a dataset and page")
        query = {"dataset": body["dataset"], "offset": body.get("offset", 0),
                 "limit": body.get("limit", 20)}
        registry.validate("HubSampleQuery", query)
        if type(query["limit"]) is not int or not 1 <= query["limit"] <= 100:
            raise ValueError("Preview limit must be in 1..100")
        rows = await invoke_hub(lambda client: client.samples(**query))
        # The current Web service has no policy for granting scoring-material
        # access. Only the task projection is returned, even on direct requests.
        return web.json_response([{"task": row["task"]} for row in rows])

    async def package_manifest(request):
        component = await request.json()
        registry.validate("ComponentRef", component)
        manifest, identity = await invoke_hub(lambda client: client.package(component))
        return web.json_response({"manifest": manifest, "component": identity})

    async def workers(request):
        query_fields(request, set())
        if session is None:
            raise web.HTTPServiceUnavailable(text="METRICS_NOT_CONFIGURED")
        try:
            # Refuse redirects and bound decompressed bytes independently of
            # Content-Length. The upstream owns readiness and reservations.
            async with slots, session.get(
                metrics_endpoint + "/workers", allow_redirects=False,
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
            if not isinstance(snapshot, list):
                raise ValueError("Expected a WorkerStatus array")
            identifiers = set()
            for worker in snapshot:
                registry.validate("WorkerStatus", worker)
                identifier = worker["registration"]["worker_id"]
                if identifier in identifiers:
                    raise ValueError("Duplicate Worker identity")
                identifiers.add(identifier)
            return web.json_response(snapshot)
        except (ClientError, OSError, ValueError, TypeError, KeyError, ValidationError):
            raise web.HTTPBadGateway(text="WORKER_STATUS_UNAVAILABLE") from None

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

    async def list_runs(request):
        result = await invoke(
            request,
            lambda client: client.list_runs(
                limit=int(request.query.get("limit", 50)),
                offset=int(request.query.get("offset", 0)),
            ),
        )
        return web.json_response(result)

    async def submit(request):
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"run", "samples"}:
            raise ValueError("expected run and samples")
        run = (
            yaml.safe_load(body["run"]) if isinstance(body["run"], str) else body["run"]
        )
        result = await invoke(
            request, lambda client: client.submit(run, body["samples"])
        )
        return web.json_response(result)

    async def status(request):
        return web.json_response(
            await invoke(
                request, lambda client: client.run_status(request.match_info["run_id"])
            )
        )

    async def results(request):
        return web.json_response(
            await invoke(
                request,
                lambda client: client.results(
                    request.match_info["run_id"],
                    after_sequence=int(request.query.get("after_sequence", 0)),
                    limit=int(request.query.get("limit", 100)),
                ),
            )
        )

    async def cancel(request):
        return web.json_response(
            await invoke(
                request, lambda client: client.cancel_run(request.match_info["run_id"])
            )
        )

    async def trajectory(request):
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"result"}:
            raise ValueError("expected stored result")

        def read(client):
            client.registry.validate("EpisodeResult", body["result"])
            manifest, events = client.load_trajectory(body["result"])
            return {"manifest": manifest, "events": events}

        return web.json_response(await invoke(request, read))

    app.router.add_get("/", static)
    app.router.add_get("/assets/{name}", static)
    app.router.add_get("/api/datasets", datasets)
    app.router.add_get("/api/releases", releases)
    app.router.add_post("/api/datasets/resolve", dataset_manifest)
    app.router.add_post("/api/datasets/samples", dataset_samples)
    app.router.add_post("/api/packages/resolve", package_manifest)
    app.router.add_get("/api/workers", workers)
    app.router.add_get("/api/runs", list_runs)
    app.router.add_post("/api/runs", submit)
    app.router.add_get("/api/runs/{run_id}", status)
    app.router.add_get("/api/runs/{run_id}/results", results)
    app.router.add_post("/api/runs/{run_id}/cancel", cancel)
    app.router.add_post("/api/trajectory", trajectory)
    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint", help="UEnv Server origin, same as UEnvClient"
    )
    parser.add_argument("--config", type=Path, help="Client connection YAML")
    parser.add_argument("--hub", help="Hub used to resolve task component publications")
    parser.add_argument("--metrics-endpoint", help="Server management HTTP(S) origin for read-only Worker status")
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args(argv)
    if not ipaddress.ip_address(args.listen).is_loopback:
        parser.error(
            "Bind a loopback address; expose remotely through your TLS proxy"
        )
    connection = load_client_settings(args.config, server=args.endpoint, hub=args.hub)
    args.endpoint, args.hub = connection.server, connection.hub
    from uenv.sdk.hub import HubClient
    hub = HubClient(args.hub) if args.hub else None
    web.run_app(
        create_app(args.endpoint, hub=hub,
                   **({"metrics_endpoint": args.metrics_endpoint} if args.metrics_endpoint else {})),
        host=args.listen,
        port=args.port,
        access_log=None,
    )


if __name__ == "__main__":
    main()
