"""Deployment transports. Credentials never enter commands, files or reports."""

from contextlib import contextmanager
import getpass
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import time


class LocalConnection:
    def __init__(self, *, sudo_password=None):
        self.sudo_password = sudo_password

    def run(self, argv, *, root=False, input=None, timeout=1800):
        command = list(map(str, argv))
        data = input or b""
        if isinstance(data, str):
            data = data.encode()
        if root and os.geteuid() != 0:
            command, data = sudo_command(command, data, self.sudo_password)
        result = subprocess.run(
            command, input=data, capture_output=True, timeout=timeout
        )
        if result.returncode:
            message = result.stderr.decode(errors="replace")[-2000:]
            if self.sudo_password:
                message = message.replace(self.sudo_password, "[redacted]")
            raise RuntimeError(
                f"Local operation failed ({result.returncode}): {message}"
            )
        return result.stdout.decode()

    def upload(self, source, target):
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.is_symlink():
            raise ValueError("Staging path is a symlink")
        shutil.copyfile(source, target)
        target.chmod(0o600)

    def close(self):
        self.sudo_password = None


class SshConnection:
    def __init__(self, host, settings, credentials, *, interactive=True):
        import paramiko

        self.client = paramiko.SSHClient()
        self.client.load_system_host_keys()
        known = settings.get("known_hosts")
        if known and Path(known).exists():
            self.client.load_host_keys(known)

        class ConfirmKey(paramiko.MissingHostKeyPolicy):
            def missing_host_key(policy, client, hostname, key):
                import base64, hashlib

                fingerprint = (
                    base64.b64encode(hashlib.sha256(key.asbytes()).digest())
                    .decode()
                    .rstrip("=")
                )
                if (
                    not interactive
                    or input(
                        f"SSH {hostname} SHA256:{fingerprint}; trust this host [y/N]? "
                    ).lower()
                    != "y"
                ):
                    raise ValueError("SSH host key is not trusted")
                client.get_host_keys().add(hostname, key.get_name(), key)
                if known:
                    client.save_host_keys(known)

        self.client.set_missing_host_key_policy(ConfirmKey())
        auth = settings.get("auth", "key")
        try:
            self.client.connect(
                settings.get("host", host),
                port=settings.get("port", 22),
                username=settings.get("user", getpass.getuser()),
                password=credentials.get("password"),
                key_filename=settings.get("identity_file"),
                passphrase=credentials.get("passphrase"),
                allow_agent=auth == "key",
                look_for_keys=auth == "key",
                timeout=15,
                auth_timeout=30,
                banner_timeout=30,
            )
            self.sftp = self.client.open_sftp()
            self.is_root = self.run(["id", "-u"]).strip() == "0"
            self.sudo_password = credentials.get("sudo_password")
        except BaseException:
            self.client.close()
            raise

    def run(self, argv, *, root=False, input=None, timeout=1800):
        command = list(map(str, argv))
        data = input or b""
        if isinstance(data, str):
            data = data.encode()
        if root and not self.is_root:
            command, data = sudo_command(command, data, self.sudo_password)
        channel = self.client.get_transport().open_session(timeout=15)
        try:
            channel.exec_command(shlex.join(command))
            channel.settimeout(30)
            if data:
                channel.sendall(data)
            channel.shutdown_write()
            output, error = bytearray(), bytearray()
            deadline = time.monotonic() + timeout if timeout is not None else None
            while True:
                for ready, receive, buffer in [
                    (channel.recv_ready, channel.recv, output),
                    (channel.recv_stderr_ready, channel.recv_stderr, error),
                ]:
                    if ready():
                        buffer.extend(receive(65536))
                        if len(buffer) > 8 * 1024 * 1024:
                            raise RuntimeError(
                                "Remote output limit exceeded; inspect node logs"
                            )
                if (
                    channel.exit_status_ready()
                    and not channel.recv_ready()
                    and not channel.recv_stderr_ready()
                ):
                    break
                if deadline is not None and time.monotonic() > deadline:
                    raise TimeoutError(
                        "Remote outcome unknown; inspect node journal before retry"
                    )
                time.sleep(0.02)
            code = channel.recv_exit_status()
            if code:
                message = error.decode(errors="replace")[-2000:]
                if self.sudo_password:
                    message = message.replace(self.sudo_password, "[redacted]")
                raise RuntimeError(f"Remote operation failed ({code}): {message}")
            return output.decode()
        finally:
            channel.close()

    def upload(self, source, target):
        self.sftp.put(str(source), str(target))
        self.sftp.chmod(str(target), 0o600)

    def close(self):
        self.sftp.close()
        self.client.close()
        self.sudo_password = None


def sudo_command(command, data, secret):
    if secret is None:
        return ["sudo", "-n", "--", *command], data
    # -k prevents a cached timestamp from leaving the password in the child's stdin.
    return [
        "sudo",
        "-k",
        "-S",
        "-p",
        "",
        "--",
        *command,
    ], secret.encode() + b"\n" + data


def password(settings, key, label, cache, *, interactive):
    env = settings.get(key + "_env")
    if env:
        if env not in os.environ:
            raise ValueError(f"Missing credential environment variable: {env}")
        return os.environ[env]
    group = (settings.get("credential_group", "default"), key)
    if group not in cache:
        if not interactive:
            raise ValueError(f"Credential required: {label}")
        cache[group] = getpass.getpass(label + ": ")
    return cache[group]


@contextmanager
def connection(node, cache, *, interactive=True, known_hosts=None):
    settings = dict(node.ssh)
    if known_hosts:
        settings.setdefault("known_hosts", str(known_hosts))
    credentials = {}
    if node.connection == "ssh" and settings.get("auth", "key") == "password":
        credentials["password"] = password(
            settings,
            "password",
            f"SSH {settings.get('credential_group', node.name)}",
            cache,
            interactive=interactive,
        )
    if settings.get("passphrase_env"):
        credentials["passphrase"] = password(
            settings,
            "passphrase",
            "Private key passphrase",
            cache,
            interactive=interactive,
        )
    if node.connection == "local":
        client = LocalConnection()
    else:
        import paramiko

        try:
            client = SshConnection(
                node.address, settings, credentials, interactive=interactive
            )
        except paramiko.PasswordRequiredException:
            credentials["passphrase"] = password(
                settings,
                "passphrase",
                "Private key passphrase",
                cache,
                interactive=interactive,
            )
            client = SshConnection(
                node.address, settings, credentials, interactive=interactive
            )
    try:
        try:
            client.run(["true"], root=True, timeout=20)
        except RuntimeError:
            client.sudo_password = password(
                settings,
                "sudo_password",
                f"sudo {node.name}",
                cache,
                interactive=interactive,
            )
            client.run(["true"], root=True, timeout=20)
        yield client
    finally:
        client.close()
