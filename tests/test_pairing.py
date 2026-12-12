"""TLS pair tests use only ephemeral keys and in-memory TLS records."""

import shutil
import ssl
import subprocess
from pathlib import Path

import pytest

from luracoin.pairing import client_context, server_context

SERVER = "lura-miner.internal"
CLIENT = "lura-mac.internal"


def _identity(directory: Path, name: str, *, ca: bool = False) -> Path:
    directory.mkdir()
    key = directory / "identity.key"
    purpose = "serverAuth" if name == SERVER else "clientAuth"
    constraints = "CA:TRUE" if ca else "CA:FALSE"
    usage = "keyCertSign" if ca else "digitalSignature"
    subprocess.run(
        [
            "openssl",
            "req",
            "-new",
            "-x509",
            "-nodes",
            "-days",
            "1",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-subj",
            f"/CN={name}",
            "-addext",
            f"basicConstraints=critical,{constraints}",
            "-addext",
            f"keyUsage=critical,{usage}",
            "-addext",
            f"extendedKeyUsage={purpose}",
            "-addext",
            f"subjectAltName=DNS:{name}",
            "-keyout",
            str(key),
            "-out",
            str(directory / "identity.crt"),
        ],
        capture_output=True,
        check=True,
    )
    key.chmod(0o600)
    return directory


@pytest.fixture
def pair(tmp_path: Path) -> tuple[Path, Path]:
    client = _identity(tmp_path / "client", CLIENT)
    server = _identity(tmp_path / "server", SERVER)
    shutil.copyfile(client / "identity.crt", server / "peer.crt")
    shutil.copyfile(server / "identity.crt", client / "peer.crt")
    return client, server


def _handshake(
    client: ssl.SSLContext,
    server: ssl.SSLContext,
    hostname: str = SERVER,
) -> None:
    to_client = ssl.MemoryBIO()
    to_server = ssl.MemoryBIO()
    outgoing, incoming = ssl.MemoryBIO(), ssl.MemoryBIO()
    left = client.wrap_bio(to_client, outgoing, server_hostname=hostname)
    right = server.wrap_bio(to_server, incoming, server_side=True)

    # In TLS 1.3 the client may finish before the server verifies its
    # certificate. Require both sides to finish the handshake.
    for _ in range(10):
        for endpoint, output, target in [
            (left, outgoing, to_server),
            (right, incoming, to_client),
        ]:
            try:
                endpoint.do_handshake()
            except ssl.SSLWantReadError:
                pass
            if output.pending:
                target.write(output.read())
        if left.version() and right.version():
            assert left.version() == right.version() == "TLSv1.3"
            return
    pytest.fail("TLS pairing handshake did not finish")


def test_mutual_leaf_only_tls(
    pair: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, server = pair
    monkeypatch.setenv("SSL_CERT_FILE", str(client / "identity.crt"))
    left = client_context(client)
    right = server_context(server)
    for context in (left, right):
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
        assert context.minimum_version == ssl.TLSVersion.TLSv1_3
        assert context.maximum_version == ssl.TLSVersion.TLSv1_3
        assert context.cert_store_stats()["x509"] == 1
        assert context.cert_store_stats()["x509_ca"] == 0
    assert left.check_hostname
    assert not left.hostname_checks_common_name
    _handshake(left, right)


@pytest.mark.parametrize("bad_client", [True, False])
def test_same_name_new_identity_fails(
    pair: tuple[Path, Path], tmp_path: Path, bad_client: bool
) -> None:
    client, server = pair
    new = _identity(tmp_path / "other", CLIENT if bad_client else SERVER)
    original = client if bad_client else server
    shutil.copyfile(original / "peer.crt", new / "peer.crt")
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(
            client_context(new if bad_client else client),
            server_context(server if bad_client else new),
        )


def test_missing_client_certificate_fails(pair: tuple[Path, Path]) -> None:
    client, server = pair
    anonymous = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    anonymous.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    anonymous.load_verify_locations(cafile=client / "peer.crt")
    with pytest.raises(ssl.SSLError, match="PEER_DID_NOT_RETURN"):
        _handshake(anonymous, server_context(server))


def test_wrong_server_name_fails(pair: tuple[Path, Path]) -> None:
    client, server = pair
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname"):
        _handshake(
            client_context(client), server_context(server), "wrong.test"
        )


def test_rejects_ca_and_bundles(
    pair: tuple[Path, Path], tmp_path: Path
) -> None:
    client, server = pair
    ca = _identity(tmp_path / "ca", SERVER, ca=True)
    pin = client / "peer.crt"
    shutil.copyfile(ca / "identity.crt", pin)
    with pytest.raises(ValueError, match="non-CA"):
        client_context(client)
    pin.write_bytes((server / "identity.crt").read_bytes() * 2)
    with pytest.raises(ValueError, match="exactly one"):
        client_context(client)


def test_rejects_shared_or_symlink_key(pair: tuple[Path, Path]) -> None:
    client, _ = pair
    key = client / "identity.key"
    key.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        client_context(client)
    key.chmod(0o600)
    target = key.rename(client / "other.key")
    key.symlink_to(target)
    with pytest.raises(ValueError, match="regular file"):
        client_context(client)
