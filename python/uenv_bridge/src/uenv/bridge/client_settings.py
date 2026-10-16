"""Resolve connection settings at CLI/example boundaries, never inside clients."""

from dataclasses import dataclass
from pathlib import Path
import sys
import yaml

from uenv.sdk.package_loader import load_yaml


@dataclass(frozen=True)
class ClientSettings:
    server: str | None
    hub: str | None
    management: str | None = None
    management_token_file: str | None = None
    platform: bool = False


def default_config_path():
    from .client_identity import profile_path
    selected = profile_path()
    if selected.exists() or selected.is_symlink():
        return selected
    # The installer binds this interpreter to the active configuration. A separate
    # preparation/training venv can find the same installation through its public
    # command, without reading deployment journals or SSH credentials.
    local = Path(sys.prefix) / "uenv-client.yaml"
    if local.exists() or local.is_symlink():
        return local
    command = Path("/usr/local/bin/uenv")
    if command.is_symlink():
        return command.resolve().parent.parent / "uenv-client.yaml"
    raise ValueError("No installed client configuration; select --config client.yaml")


def load_client_settings(path=None, *, server=None, hub=None,
                         require_server=True, require_hub=True, allow_platform=False):
    """Choose one source: explicit settings, selected user profile, or installed file.

    Internal files declare both services; platform profiles declare only Web. Explicit addresses remain supported for
    integrations; they never inherit missing values from another configuration.
    """
    management = token_file = None
    if path is not None and (server is not None or hub is not None):
        raise ValueError("--config cannot be combined with explicit service addresses")
    if path is not None or (server is None and hub is None):
        selected = Path(path).expanduser() if path is not None else default_config_path()
        try:
            value = load_yaml(selected)
        except (OSError, yaml.YAMLError) as error:
            raise ValueError(f"Cannot read client configuration: {selected}") from error
        if isinstance(value, dict) and "platform" in value:
            from .client_identity import platform_origin
            origin = platform_origin(value["platform"])
            if value == {"platform": value["platform"], "logged_out": True}:
                raise ValueError("PLATFORM_LOGIN_REQUIRED")
            if set(value) != {"platform", "token_file"} or not isinstance(value["token_file"], str) or not Path(value["token_file"]).is_absolute():
                raise ValueError("INVALID_PLATFORM_CONNECTION")
            if not allow_platform:
                raise ValueError("PLATFORM_COMMAND_NOT_ENABLED")
            return ClientSettings(None, None, origin, value["token_file"], True)
        if not isinstance(value, dict) or not {"server", "hub"} <= set(value) or set(value) - {"server", "hub", "management", "management_token_file"}:
            raise ValueError("Client YAML requires server and hub; optional management and management_token_file")
        server, hub = value["server"], value["hub"]
        management, token_file = value.get("management"), value.get("management_token_file")
        if token_file is not None:
            if not isinstance(token_file, str) or not Path(token_file).is_absolute() or not management:
                raise ValueError("management_token_file requires management and an absolute file path")
        if management is not None and (not isinstance(management, str) or not management.strip()):
            raise ValueError("management must be an HTTP(S) origin")
        require_server = require_hub = True
    for name, value, required in (("server", server, require_server), ("hub", hub, require_hub)):
        if value is None and not required:
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Client configuration requires {name}")
    # Origin and TLS checks remain in UEnvClient and HubClient.
    return ClientSettings(server, hub, management, token_file)
