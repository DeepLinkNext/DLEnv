"""Exercise the real Paramiko wire protocol against a bounded local SSH fixture."""

from contextlib import contextmanager
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from deployment_ssh import SshConnection


@contextmanager
def ssh_fixture(folder, host_key, login_key=None):
    class Server(paramiko.ServerInterface):
        def get_allowed_auths(self, username):
            return "publickey,password"

        def check_auth_password(self, username, password):
            return (
                paramiko.AUTH_SUCCESSFUL
                if (username, password) == ("test", "fixture-password")
                else paramiko.AUTH_FAILED
            )

        def check_auth_publickey(self, username, key):
            return (
                paramiko.AUTH_SUCCESSFUL
                if username == "test" and login_key is not None and key == login_key
                else paramiko.AUTH_FAILED
            )

        def check_channel_request(self, kind, chanid):
            return (
                paramiko.OPEN_SUCCEEDED
                if kind == "session"
                else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
            )

        def check_channel_exec_request(self, channel, command):
            def execute():
                data = bytearray()
                while chunk := channel.recv(65536):
                    data.extend(chunk)
                result = subprocess.run(
                    shlex.split(command.decode()),
                    input=data,
                    capture_output=True,
                    timeout=10,
                )
                if result.stdout:
                    channel.sendall(result.stdout)
                if result.stderr:
                    channel.sendall_stderr(result.stderr)
                channel.send_exit_status(result.returncode)
                channel.close()

            threading.Thread(target=execute, daemon=True).start()
            return True

    class Sftp(paramiko.SFTPServerInterface):
        def path(self, path):
            target = Path(path).resolve()
            if not target.is_relative_to(folder):
                raise PermissionError("Outside fixture")
            return target

        def open(self, path, flags, attr):
            handle = paramiko.SFTPHandle(flags)
            handle.writefile = self.path(path).open("wb")
            return handle

        def stat(self, path):
            return paramiko.SFTPAttributes.from_stat(self.path(path).stat())

        def chattr(self, path, attr):
            self.path(path).chmod(attr.st_mode)
            return paramiko.SFTP_OK

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.2)
    stop = threading.Event()
    transports = []

    def serve():
        while not stop.is_set():
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            transport = paramiko.Transport(client)
            transports.append(transport)
            transport.add_server_key(host_key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, Sftp)
            try:
                transport.start_server(server=Server())
                while transport.is_active() and not stop.wait(0.05):
                    pass
            except (EOFError, paramiko.SSHException):
                pass
            finally:
                transport.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        for transport in transports:
            transport.close()
        thread.join(3)
        listener.close()


@unittest.skipUnless(sys.platform == "linux", "Deployment targets are Linux")
class SshTests(unittest.TestCase):
    def test_password_upload_stdin_and_persistent_host_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            with ssh_fixture(folder, paramiko.RSAKey.generate(2048)) as port:
                settings = {
                    "user": "test",
                    "port": port,
                    "auth": "password",
                    "known_hosts": str(folder / "known_hosts"),
                }
                with patch("builtins.input", return_value="y"):
                    client = SshConnection(
                        "127.0.0.1", settings, {"password": "fixture-password"}
                    )
                try:
                    source = folder / "source"
                    source.write_bytes(b"verified transfer")
                    client.upload(source, str(folder / "uploaded"))
                    self.assertEqual(
                        (folder / "uploaded").read_bytes(), source.read_bytes()
                    )
                    self.assertEqual(
                        (folder / "uploaded").stat().st_mode & 0o777, 0o600
                    )
                    result = client.run(
                        [
                            sys.executable,
                            "-c",
                            "import json,sys;print(json.load(sys.stdin)['value'])",
                        ],
                        input='{"value":42}',
                    )
                    self.assertEqual(result.strip(), "42")
                finally:
                    client.close()
                self.assertTrue((folder / "known_hosts").is_file())
                with self.assertRaises(paramiko.AuthenticationException):
                    SshConnection(
                        "127.0.0.1",
                        settings,
                        {"password": "incorrect"},
                        interactive=False,
                    )

    def test_encrypted_private_key_and_unknown_host_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            key = paramiko.RSAKey.generate(2048)
            key.write_private_key_file(
                str(folder / "identity"), password="fixture-passphrase"
            )
            with ssh_fixture(folder, paramiko.RSAKey.generate(2048), key) as port:
                settings = {
                    "user": "test",
                    "port": port,
                    "auth": "key",
                    "identity_file": str(folder / "identity"),
                    "known_hosts": str(folder / "known_hosts"),
                }
                with self.assertRaisesRegex(ValueError, "not trusted"):
                    SshConnection("127.0.0.1", settings, {}, interactive=False)
                with patch("builtins.input", return_value="y"):
                    client = SshConnection(
                        "127.0.0.1", settings, {"passphrase": "fixture-passphrase"}
                    )
                client.close()


if __name__ == "__main__":
    unittest.main()
