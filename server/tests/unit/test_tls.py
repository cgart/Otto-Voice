"""Tests for `otto_voice.webadmin.tls` — self-signed cert generation
and SSL context construction (console HTTPS / secure context)."""
from __future__ import annotations

import ssl
import stat

from cryptography import x509

from otto_voice.webadmin.tls import build_ssl_context, ensure_self_signed_cert


def test_generates_cert_and_key_when_missing(tmp_path):
    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    ensure_self_signed_cert(
        cert, key, extra_hosts=["192.0.2.5", "voice-satellite.local"]
    )
    assert cert.exists() and key.exists()
    # Private key is owner-only.
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    # The SAN carries localhost/loopback plus the extra IP + hostname.
    loaded = x509.load_pem_x509_certificate(cert.read_bytes())
    san = loaded.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns = san.get_values_for_type(x509.DNSName)
    ips = [str(ip) for ip in san.get_values_for_type(x509.IPAddress)]
    assert "localhost" in dns and "voice-satellite.local" in dns
    assert "127.0.0.1" in ips and "192.0.2.5" in ips


def test_is_noop_when_both_exist(tmp_path):
    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    ensure_self_signed_cert(cert, key)
    cert_bytes = cert.read_bytes()
    key_bytes = key.read_bytes()
    # Second call must not regenerate (stable across restarts).
    ensure_self_signed_cert(cert, key)
    assert cert.read_bytes() == cert_bytes
    assert key.read_bytes() == key_bytes


def test_build_ssl_context_loads_pair(tmp_path):
    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    ensure_self_signed_cert(cert, key)
    ctx = build_ssl_context(cert, key)
    assert isinstance(ctx, ssl.SSLContext)
