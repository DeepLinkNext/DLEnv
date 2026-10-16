"""User-owned platform connection. Never writes installer-owned configuration."""
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from .management_gateway import ManagementGatewayClient


def profile_path():
    return Path.home() / ".config" / "uenv" / "client.yaml"


def platform_origin(value):
    manager = ManagementGatewayClient(value)
    parsed = urlsplit(manager.origin)
    try:
        local = ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        local = parsed.hostname == "localhost"
    if parsed.scheme != "https" and not local:
        raise ValueError("PLATFORM_REQUIRES_HTTPS")
    return manager.origin


def _private_root():
    root = profile_path().parent
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or (os.name != "nt" and root.stat().st_mode & 0o077):
        raise ValueError("PLATFORM_PROFILE_DIRECTORY_MUST_BE_PRIVATE")
    return root


def _write(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())


def _save(value):
    root = _private_root()
    temporary = root / (".connection-" + uuid4().hex)
    try:
        _write(temporary, json.dumps(value, ensure_ascii=False) + "\n")
        os.replace(temporary, profile_path())
    finally:
        temporary.unlink(missing_ok=True)


def login(origin, token):
    origin = platform_origin(origin)
    # Verify the remote identity before replacing any working connection.
    identity = ManagementGatewayClient(origin, token=token).request("/identity")
    if (not isinstance(identity, dict) or not all(isinstance(identity.get(key), str) and identity[key]
            for key in ("user_id", "workspace_id", "token_id", "user_name", "workspace_name"))
            or identity.get("role") not in {"reader", "member", "admin"}):
        raise ValueError("INVALID_PLATFORM_IDENTITY")
    root = _private_root()
    previous = None
    try:
        if not profile_path().is_symlink() and profile_path().stat().st_size <= 65536:
            value = json.loads(profile_path().read_text(encoding="utf-8"))
            previous = Path(value["token_file"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    token_file = root / ("token-" + uuid4().hex)
    try:
        _write(token_file, token + "\n")
        _save({"platform": origin, "token_file": str(token_file.absolute())})
    except BaseException:
        token_file.unlink(missing_ok=True)
        raise
    if previous is not None and previous.parent == root and re.fullmatch(r"token-[a-f0-9]{32}", previous.name):
        previous.unlink(missing_ok=True)
    return identity


def whoami(config=None):
    from .client_settings import load_client_settings
    connection = load_client_settings(config, allow_platform=True)
    if not connection.platform:
        raise ValueError("PLATFORM_CONNECTION_REQUIRED")
    return ManagementGatewayClient(connection.management, token_file=connection.management_token_file).request("/identity")


def logout():
    from .client_settings import load_client_settings
    connection = load_client_settings(profile_path(), allow_platform=True)
    if not connection.platform:
        raise ValueError("PLATFORM_CONNECTION_REQUIRED")
    error = None
    try:
        ManagementGatewayClient(connection.management, token_file=connection.management_token_file).request("/session/revoke", {})
    except Exception as failure:
        error = failure
    # Keep an explicit platform selection after logout: never fall back to the
    # installed shared operator configuration, even if remote revocation failed.
    _save({"platform": connection.management, "logged_out": True})
    token_path = Path(connection.management_token_file)
    if token_path.parent == profile_path().parent and token_path.name.startswith("token-"):
        token_path.unlink(missing_ok=True)
    if error is not None:
        raise ValueError("LOCAL_LOGOUT_COMPLETE_REMOTE_REVOCATION_UNCONFIRMED") from error
    return {"logged_out": True, "revoked": True}
