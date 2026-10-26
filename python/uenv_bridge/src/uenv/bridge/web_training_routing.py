"""Route training HTTP requests to their existing submission-journal owner.

Server remains the catalog/status authority. Peers only resolve private launch
configuration and outputs through the same authenticated management API.
"""
import asyncio
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from .web_access import PRINCIPAL
from uenv.sdk.tls import context as tls_context

LOCAL_HEADER = "X-UEnv-Owner-Local"


def gateway_settings(value, directory):
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("INVALID_TRAINING_GATEWAYS")
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {"url", "token_file"}:
            raise ValueError("INVALID_TRAINING_GATEWAYS")
        parsed = urlsplit(item["url"])
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except (ValueError, TypeError):
            loopback = parsed.hostname == "localhost"
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                or parsed.port == 0 or (parsed.scheme == "http" and not loopback)):
            raise ValueError("INVALID_TRAINING_GATEWAY_ORIGIN")
        url = item["url"].rstrip("/")
        if url in seen:
            raise ValueError("DUPLICATE_TRAINING_GATEWAY")
        seen.add(url)
        result.append({"url": url, "token_file": str((Path(directory) / item["token_file"]).resolve())})
    return result


def owner_routing(settings, require_management, read_token, slots):
    peers = gateway_settings((settings or {}).get("training_gateways", []), Path.cwd())

    @web.middleware
    async def route(request, handler):
        identifier = request.match_info.get("training_id") or request.match_info.get("operation_id")
        # Workspace handlers own local-training identity and permission checks.
        # Only operator-managed jobs participate in peer owner discovery.
        if PRINCIPAL in request or not peers or identifier is None:
            return await handler(request)
        # Authorize before probing another gateway, including on GET requests.
        state = require_management(request)
        state.validate_id(identifier)
        try:
            state.get_operation(identifier)
        except KeyError:
            pass
        else:
            return await handler(request)
        # A probe or forwarded request must never recurse into peer discovery.
        if request.headers.get(LOCAL_HEADER):
            raise web.HTTPNotFound(text="OPERATION_NOT_FOUND")
        require_management(request, "training")
        timeout = ClientTimeout(total=3900, connect=5, sock_read=150)
        async with slots, ClientSession(timeout=timeout, trust_env=False) as session:
            owners = []
            for peer in peers:
                headers = {"Authorization": "Bearer " + read_token(peer), LOCAL_HEADER: "1"}
                ssl = tls_context() if peer["url"].startswith("https:") else None
                try:
                    async with session.get(peer["url"] + "/api/operations/" + identifier,
                                           headers=headers, ssl=ssl, allow_redirects=False,
                                           timeout=ClientTimeout(total=5)) as response:
                        if response.status == 404:
                            continue
                        if response.status != 200:
                            raise web.HTTPBadGateway(text="TRAINING_OWNER_UNAVAILABLE")
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(8192):
                            data.extend(chunk)
                            if len(data) > 65536:
                                raise web.HTTPBadGateway(text="INVALID_TRAINING_OWNER_RESPONSE")
                        operation = json.loads(data)
                        if not isinstance(operation, dict) or operation.get("id") != identifier:
                            raise web.HTTPBadGateway(text="INVALID_TRAINING_OWNER_RESPONSE")
                        if operation.get("kind") == "training":
                            owners.append((peer, headers, ssl))
                except (ClientError, asyncio.TimeoutError, ValueError):
                    raise web.HTTPBadGateway(text="TRAINING_OWNER_UNAVAILABLE") from None
            if not owners:
                raise web.HTTPNotFound(text="TRAINING_NOT_FOUND")
            if len(owners) != 1:
                raise web.HTTPConflict(text="TRAINING_OWNER_AMBIGUOUS")
            peer, headers, ssl = owners[0]
            for key in ("Content-Type", "Idempotency-Key"):
                if key in request.headers:
                    headers[key] = request.headers[key]
            # No retries: stop/retry semantics and their durable intent belong
            # to the owner. Never copy journals or infer ownership from ID names.
            body = await request.read() if request.can_read_body else None
            try:
                async with session.request(request.method, peer["url"] + str(request.rel_url),
                                           headers=headers, data=body, ssl=ssl,
                                           allow_redirects=False) as upstream:
                    if 300 <= upstream.status < 400:
                        raise web.HTTPBadGateway(text="TRAINING_OWNER_REDIRECT_REFUSED")
                    response = web.StreamResponse(status=upstream.status, headers={
                        key: value for key, value in upstream.headers.items()
                        if key.lower() in {"content-type", "content-disposition",
                                           "x-uenv-export-partial", "x-uenv-export-snapshot"}})
                    response.headers["Cache-Control"] = "no-store"
                    response.headers["X-Content-Type-Options"] = "nosniff"
                    await response.prepare(request)
                    async for chunk in upstream.content.iter_chunked(65536):
                        await response.write(chunk)
                    await response.write_eof()
                    return response
            except (ClientError, asyncio.TimeoutError):
                raise web.HTTPBadGateway(text="TRAINING_OWNER_UNAVAILABLE") from None

    return route
