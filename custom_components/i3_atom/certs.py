"""The client certificate and key the local connection presents.

They are kept inside Home Assistant's own `.storage` folder, readable by nobody
else, and the config entry remembers where - so nobody ever types a path.
"""
from __future__ import annotations

import contextlib
import datetime
import os
import pathlib
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

STORAGE = (".storage", "i3_atom")
#: The name the controller asks a client certificate to carry.
COMMON_NAME = "Self-Signed ESP32 TCP SSL"
VALID_YEARS = 10


class CertError(Exception):
    """A certificate or key that cannot be used, with a reason for the form."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_pair(cert_pem: bytes, key_pem: bytes) -> None:
    """Raise CertError unless this is a readable certificate and its own key.

    `unreadable`: not PEM, the files swapped, or a key that needs a password
    (there is nobody to ask at startup). `key_mismatch`: both readable, but the
    key is not the certificate's.
    """
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
    except (ValueError, TypeError, x509.UnsupportedGeneralNameType) as exc:
        raise CertError("unreadable") from exc
    public = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if cert.public_key().public_bytes(*public) != key.public_key().public_bytes(*public):
        raise CertError("key_mismatch")


def _storage_dir(config_dir: str) -> pathlib.Path:
    return pathlib.Path(config_dir).joinpath(*STORAGE)


def _write_private(path: pathlib.Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def store_pair(config_dir: str, cert_pem: bytes, key_pem: bytes) -> tuple[str, str]:
    """Write the pair under `.storage/i3_atom`, mode 0600, and return its paths."""
    where = _storage_dir(config_dir)
    where.mkdir(mode=0o700, parents=True, exist_ok=True)
    where.chmod(0o700)
    stem = f"client-{uuid.uuid4().hex}"
    cert_path, key_path = where / f"{stem}.pem", where / f"{stem}.key"
    _write_private(cert_path, cert_pem)
    try:
        _write_private(key_path, key_pem)
    except BaseException:
        cert_path.unlink(missing_ok=True)
        raise
    return str(cert_path), str(key_path)


def remove_pair(config_dir: str, paths: list[str]) -> None:
    """Delete stored files - and only files inside this integration's own folder."""
    where = _storage_dir(config_dir).resolve()
    for raw in paths:
        path = pathlib.Path(raw)
        with contextlib.suppress(OSError, ValueError):
            if path.resolve().parent == where:
                path.unlink(missing_ok=True)


def generate_pair() -> tuple[bytes, bytes]:
    """A new RSA-2048 key and a self-signed certificate for it, both as PEM.

    Made on this host so the private key never leaves it: only the certificate
    is sent to the controller. Blocking (key generation): run it in an executor.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, COMMON_NAME)])
    now = datetime.datetime.now(datetime.UTC)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=365 * VALID_YEARS))
            .sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM,
                              serialization.PrivateFormat.TraditionalOpenSSL,
                              serialization.NoEncryption()))
