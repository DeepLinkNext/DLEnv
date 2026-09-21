"""UEnv service trust. System roots remain valid alongside the deployment CA."""

import os
from pathlib import Path
import ssl
import sys


def ca_file():
    explicit = os.environ.get("UENV_CA_CERT")
    if explicit:
        return Path(explicit)
    installed = Path(sys.prefix) / "uenv-ca.crt"
    return installed if installed.is_file() else None


def context():
    result = ssl.create_default_context()
    path = ca_file()
    if path:
        result.load_verify_locations(cafile=path)
    return result


def grpc_roots():
    if ca_file() is None:
        return None
    return "".join(
        ssl.DER_cert_to_PEM_cert(cert)
        for cert in context().get_ca_certs(binary_form=True)
    ).encode()
