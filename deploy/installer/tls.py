"""Persistent deployment CA and per-role certificates; no service or SSH logic."""

from datetime import datetime, timedelta, timezone
import ipaddress
from pathlib import Path
from deploy.installer.node import atomic


def certificates(cluster, directory):
    if cluster.tls["mode"] == "disabled":
        return
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    ca_path = directory / "ca.crt"
    key_path = directory / "ca.key"
    if cluster.tls["mode"] == "provided":
        ca = Path(cluster.tls["ca_certificate"]).read_bytes()
        x509.load_pem_x509_certificate(ca)
    else:
        if ca_path.exists() != key_path.exists():
            raise ValueError("Incomplete cluster CA; restore state before continuing")
        if ca_path.exists():
            ca = ca_path.read_bytes()
            authority = x509.load_pem_x509_certificate(ca)
            key = serialization.load_pem_private_key(
                key_path.read_bytes(), password=None
            )
            if (
                authority.public_key().public_numbers()
                != key.public_key().public_numbers()
            ):
                raise ValueError("Cluster CA certificate/private key mismatch")
            if authority.not_valid_after_utc <= datetime.now(timezone.utc):
                raise ValueError("Cluster CA expired; explicit renewal required")
        else:
            key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            name = x509.Name(
                [
                    x509.NameAttribute(
                        NameOID.COMMON_NAME, cluster.name + " deployment CA"
                    )
                ]
            )
            now = datetime.now(timezone.utc)
            authority = (
                x509.CertificateBuilder()
                .subject_name(name)
                .issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=3650))
                .add_extension(
                    x509.BasicConstraints(ca=True, path_length=0), critical=True
                )
                .sign(key, hashes.SHA256())
            )
            ca = authority.public_bytes(serialization.Encoding.PEM)
            atomic(
                key_path,
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ),
            )
            atomic(ca_path, ca)
    for node in cluster.nodes:
        for role in node.roles:
            folder = directory / node.name / role
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            cert = folder / "certificate.pem"
            private = folder / "private-key.pem"
            if cluster.tls["mode"] == "provided":
                files = cluster.tls.get("certificates", {}).get(node.name, {}).get(role)
                if not files:
                    raise ValueError(
                        f"Missing provided TLS certificate: {node.name}/{role}"
                    )
                atomic(cert, Path(files["certificate"]).read_bytes())
                atomic(private, Path(files["private_key"]).read_bytes())
            elif not cert.exists() and not private.exists():
                leaf_key = rsa.generate_private_key(
                    public_exponent=65537, key_size=2048
                )
                try:
                    san = x509.IPAddress(ipaddress.ip_address(node.address))
                except ValueError:
                    san = x509.DNSName(node.address)
                now = datetime.now(timezone.utc)
                leaf = (
                    x509.CertificateBuilder()
                    .subject_name(
                        x509.Name(
                            [x509.NameAttribute(NameOID.COMMON_NAME, node.address)]
                        )
                    )
                    .issuer_name(authority.subject)
                    .public_key(leaf_key.public_key())
                    .serial_number(x509.random_serial_number())
                    .not_valid_before(now - timedelta(minutes=5))
                    .not_valid_after(now + timedelta(days=365))
                    .add_extension(x509.SubjectAlternativeName([san]), critical=False)
                    .add_extension(
                        x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                        critical=False,
                    )
                    .add_extension(
                        x509.BasicConstraints(ca=False, path_length=None), critical=True
                    )
                    .sign(key, hashes.SHA256())
                )
                atomic(
                    private,
                    leaf_key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    ),
                )
                atomic(cert, leaf.public_bytes(serialization.Encoding.PEM))
            if not cert.is_file() or not private.is_file():
                raise ValueError(
                    "Incomplete node certificate; restore deployment state"
                )
            leaf = x509.load_pem_x509_certificate(cert.read_bytes())
            leaf_key = serialization.load_pem_private_key(
                private.read_bytes(), password=None
            )
            if (
                leaf.public_key().public_numbers()
                != leaf_key.public_key().public_numbers()
            ):
                raise ValueError("Certificate/private key mismatch")
            if cluster.tls["mode"] == "managed":
                leaf.verify_directly_issued_by(authority)
            if leaf.not_valid_before_utc > datetime.now(timezone.utc):
                raise ValueError("Certificate is not valid yet")
            if leaf.not_valid_after_utc <= datetime.now(timezone.utc):
                raise ValueError("Certificate expired; explicit renewal required")
            names = leaf.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value
            try:
                match = ipaddress.ip_address(node.address) in names.get_values_for_type(
                    x509.IPAddress
                )
            except ValueError:
                match = node.address in names.get_values_for_type(x509.DNSName)
            if not match:
                raise ValueError(
                    "Certificate address changed; explicit renewal required"
                )
            atomic(folder / "ca.crt", ca)
