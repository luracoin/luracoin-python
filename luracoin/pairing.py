"""Mutual TLS for two explicitly paired private-chain nodes."""

import ssl
import stat
from pathlib import Path


def _read_leaf(path: Path) -> str:
    """Accept a single PEM certificate, never a CA bundle or a symlink."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"{path.name} must be a regular file")
    pem = path.read_text(encoding="ascii").strip()
    if (
        not pem.startswith("-----BEGIN CERTIFICATE-----")
        or not pem.endswith("-----END CERTIFICATE-----")
        or pem.count("-----BEGIN") != 1
        or pem.count("-----END") != 1
    ):
        raise ValueError(f"{path.name} must contain exactly one certificate")
    return pem


def _context(directory: Path, *, server: bool) -> ssl.SSLContext:
    cert = directory / "identity.crt"
    key = directory / "identity.key"
    mode = key.lstat().st_mode
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
        raise ValueError("identity.key must be a regular file with mode 0600")

    # SSLContext starts empty. create_default_context() would implicitly
    # permit public CAs. Only the exact paired end-entity certificate may
    # terminate the verification path.
    context = ssl.SSLContext(
        ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT
    )
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.maximum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.verify_flags |= (
        ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
    )
    if not server:
        context.check_hostname = True
        context.hostname_checks_common_name = False

    peer = _read_leaf(directory / "peer.crt")
    context.load_verify_locations(cadata=peer)
    store = context.cert_store_stats()
    if store["x509"] != 1 or store["x509_ca"] != 0:
        raise ValueError("peer.crt must pin one non-CA leaf certificate")

    if _read_leaf(cert) == peer:
        raise ValueError("Identity and peer certificates must differ")
    # Empty password disables interactive prompts for a misconfigured key.
    context.load_cert_chain(cert, key, password="")
    return context


def client_context(directory: Path) -> ssl.SSLContext:
    """Build the outbound context. Connect with SNI lura-miner.internal."""
    return _context(directory, server=False)


def server_context(directory: Path) -> ssl.SSLContext:
    """Build the listener context requiring the paired client certificate."""
    return _context(directory, server=True)
