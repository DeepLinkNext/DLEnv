"""An independent loopback sshd for deployment transport tests."""

from contextlib import AbstractContextManager
from pathlib import Path
import os
import shlex
import shutil
import socket
import subprocess
import tempfile
import time


class SSHDeploymentEndpoint(AbstractContextManager):
    def __init__(self, parent):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="deployment-ssh-", dir=parent
        )
        self.directory = Path(self.temporary.name)
        self.process = None
        self.log = None
        self.target = "uenv-deployment-test"
        self.identity = self.directory / "client_key"

    def __enter__(self):
        try:
            host_key = self.directory / "host_key"
            for path in (host_key, self.identity):
                subprocess.run(
                    [
                        "/usr/bin/ssh-keygen",
                        "-q",
                        "-t",
                        "ed25519",
                        "-N",
                        "",
                        "-f",
                        str(path),
                    ],
                    check=True,
                )
            authorized = self.directory / "authorized_keys"
            authorized.write_text(
                "restrict " + self.identity.with_suffix(".pub").read_text()
            )
            authorized.chmod(0o600)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            config = self.directory / "sshd_config"
            config.write_text(
                f"Port {port}\nListenAddress 127.0.0.1\nHostKey {host_key}\n"
                f"PidFile {self.directory / 'sshd.pid'}\n"
                f"AuthorizedKeysFile {authorized}\n"
                "AllowUsers root\nPermitRootLogin prohibit-password\n"
                "PasswordAuthentication no\nKbdInteractiveAuthentication no\n"
                "UsePAM no\nAllowTcpForwarding no\nX11Forwarding no\n"
                "PermitTunnel no\nLogLevel ERROR\n"
            )
            self.log = (self.directory / "sshd.log").open("w+")
            self.process = subprocess.Popen(
                ["/usr/sbin/sshd", "-D", "-e", "-f", str(config)],
                stdout=self.log,
                stderr=self.log,
            )
            deadline = time.monotonic() + 5
            while True:
                if self.process.poll() is not None:
                    raise RuntimeError("Dedicated test sshd failed to start")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Dedicated test sshd did not listen")
                    time.sleep(0.05)
            known_hosts = self.directory / "known_hosts"
            fields = host_key.with_suffix(".pub").read_text().split()
            known_hosts.write_text(f"[127.0.0.1]:{port} {fields[0]} {fields[1]}\n")
            self.client_config = self.directory / "ssh_config"
            self.client_config.write_text(
                f"Host {self.target}\n HostName 127.0.0.1\n Port {port}\n User root\n"
                f" UserKnownHostsFile {known_hosts}\n GlobalKnownHostsFile /dev/null\n"
                " StrictHostKeyChecking yes\n IdentitiesOnly yes\n BatchMode yes\n"
                " ConnectTimeout 3\n"
            )
            wrapper = self.directory / "ssh"
            wrapper.write_text(
                "#!/bin/sh\nexec /usr/bin/ssh -F "
                + shlex.quote(str(self.client_config))
                + ' "$@"\n'
            )
            wrapper.chmod(0o700)
            self.environment = {
                "PATH": str(self.directory) + os.pathsep + os.environ["PATH"]
            }
            # Both probes use the actual SSH client; host-key checks remain on.
            base = [
                "/usr/bin/ssh",
                "-F",
                str(self.client_config),
                "-i",
                str(self.identity),
            ]
            subprocess.run(
                base + [self.target, "/bin/true"],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            empty = self.directory / "empty_known_hosts"
            empty.write_text("")
            result = subprocess.run(
                base + ["-o", f"UserKnownHostsFile={empty}", self.target, "/bin/true"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            if result.returncode == 0:
                raise AssertionError("Unknown SSH host key was accepted")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if self.log is not None:
            self.log.close()
        self.temporary.cleanup()
