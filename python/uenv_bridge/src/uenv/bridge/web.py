"""Browser access through UEnvClient; no script launcher or second executor."""

import argparse
import asyncio
import ipaddress
import json
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

import grpc
import yaml
from aiohttp import web
from .client import UEnvClient
from .client_settings import load_client_settings


def create_app(endpoint, *, index=None, hub=None, client_factory=UEnvClient):
    slots = asyncio.Semaphore(8)

    @web.middleware
    async def errors(request, handler):
        try:
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                raise web.HTTPForbidden(text="ORIGIN_NOT_ALLOWED")
            response = await handler(request)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        except grpc.RpcError as error:
            status = {
                grpc.StatusCode.PERMISSION_DENIED: 403,
                grpc.StatusCode.NOT_FOUND: 404,
                grpc.StatusCode.INVALID_ARGUMENT: 400,
            }.get(error.code(), 502)
            return web.json_response({"error": error.code().name}, status=status)
        except (ValueError, TypeError, KeyError, yaml.YAMLError):
            return web.json_response({"error": "INVALID_REQUEST"}, status=400)

    app = web.Application(middlewares=[errors], client_max_size=16 * 1024 * 1024)

    async def invoke(request, callback):

        def call():
            with client_factory(endpoint, index=index, **({"hub": hub} if hub is not None else {})) as client:
                return callback(client)

        async with slots:
            return await asyncio.to_thread(call)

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
        create_app(args.endpoint, hub=hub),
        host=args.listen,
        port=args.port,
        access_log=None,
    )


if __name__ == "__main__":
    main()
