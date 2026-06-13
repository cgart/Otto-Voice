"""Self-signed TLS for the Control Web Console.

The console can be served over HTTPS so the browser treats it as a
*secure context* — which is required for `getUserMedia` (the microphone
injection) on a LAN IP, where plain `http://` is blocked. A self-signed
certificate is generated on first use and persisted next to the runtime
config; the operator accepts the browser's one-time "untrusted
certificate" warning, after which the origin is secure.

This is LAN-trust convenience tooling, not a substitute for a real CA
certificate — provide your own cert/key paths to use one instead.
"""
from __future__ import annotations

import datetime
import ipaddress
import os
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def _subject_alt_names(extra_hosts: list[str]) -> x509.SubjectAlternativeName:
    """Build the SAN list: always localhost + loopback, plus any extra
    hostnames/IPs (e.g. the server's LAN address)."""
    names: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    for host in extra_hosts:
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            names.append(x509.DNSName(host))
    return x509.SubjectAlternativeName(names)


def ensure_self_signed_cert(
    cert_path: Path, key_path: Path, *, extra_hosts: list[str] | None = None
) -> None:
    """Generate a self-signed cert/key pair at the given paths if either
    is missing. The private key is written owner-only (0600). A no-op
    when both files already exist (so the cert is stable across
    restarts)."""
    cert_path = Path(cert_path)
    key_path = Path(key_path)
    if cert_path.exists() and key_path.exists():
        return

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "otto-voice-console")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(_subject_alt_names(extra_hosts or []), critical=False)
        .sign(key, hashes.SHA256())
    )

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    # Write the key 0600 from creation so it is never world-readable.
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )


def build_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Return a server `SSLContext` loaded with the cert/key."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx
