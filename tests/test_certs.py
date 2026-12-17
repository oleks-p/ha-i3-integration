"""Checking, storing and removing the client certificate and key."""
from __future__ import annotations

import os
import pathlib
import stat

import pytest

from custom_components.i3_atom import certs
from tests.conftest import _make_cert


def _pem(tmp_path, cn="Self-Signed ESP32 TCP SSL", stem="a"):
    cert, key = _make_cert(cn, tmp_path, stem)
    return pathlib.Path(cert).read_bytes(), pathlib.Path(key).read_bytes()


def test_a_matching_pair_is_accepted(tmp_path):
    certs.validate_pair(*_pem(tmp_path))


def test_something_that_is_not_pem_is_unreadable(tmp_path):
    cert, key = _pem(tmp_path)
    with pytest.raises(certs.CertError) as err:
        certs.validate_pair(b"not a certificate", key)
    assert err.value.reason == "unreadable"
    with pytest.raises(certs.CertError) as err:
        certs.validate_pair(cert, b"not a key")
    assert err.value.reason == "unreadable"


def test_the_files_swapped_are_unreadable_not_a_crash(tmp_path):
    cert, key = _pem(tmp_path)
    with pytest.raises(certs.CertError) as err:
        certs.validate_pair(key, cert)
    assert err.value.reason == "unreadable"


def test_a_key_that_belongs_to_another_certificate_is_a_mismatch(tmp_path):
    cert, _ = _pem(tmp_path, stem="a")
    _, other_key = _pem(tmp_path, stem="b")
    with pytest.raises(certs.CertError) as err:
        certs.validate_pair(cert, other_key)
    assert err.value.reason == "key_mismatch"


def test_a_password_protected_key_is_unreadable(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    cert, _ = _pem(tmp_path)
    locked = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.BestAvailableEncryption(b"secret"))
    with pytest.raises(certs.CertError) as err:
        certs.validate_pair(cert, locked)
    assert err.value.reason == "unreadable"


def test_a_stored_pair_is_private_to_this_host(tmp_path):
    cert, key = _pem(tmp_path)
    cert_path, key_path = certs.store_pair(str(tmp_path / "config"), cert, key)
    assert os.path.dirname(cert_path) == str(tmp_path / "config" / ".storage" / "i3_atom")
    assert pathlib.Path(cert_path).read_bytes() == cert
    assert pathlib.Path(key_path).read_bytes() == key
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(cert_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(key_path)).st_mode) == 0o700


def test_two_stored_pairs_do_not_overwrite_each_other(tmp_path):
    cert, key = _pem(tmp_path)
    first = certs.store_pair(str(tmp_path), cert, key)
    second = certs.store_pair(str(tmp_path), cert, key)
    assert set(first).isdisjoint(second)


def test_removing_only_touches_what_it_stored(tmp_path):
    cert, key = _pem(tmp_path)
    cert_path, key_path = certs.store_pair(str(tmp_path), cert, key)
    elsewhere = tmp_path / "keep.pem"
    elsewhere.write_text("mine")
    certs.remove_pair(str(tmp_path), [cert_path, key_path, str(elsewhere)])
    assert not os.path.exists(cert_path) and not os.path.exists(key_path)
    assert elsewhere.read_text() == "mine"


def test_removing_what_is_already_gone_is_fine(tmp_path):
    certs.remove_pair(str(tmp_path), [str(tmp_path / ".storage" / "i3_atom" / "nope.pem")])


# ── a pair made on this host, for enrolling ─────────────────────────────────

def test_a_generated_pair_is_valid_and_named_as_the_controller_asks():
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    cert_pem, key_pem = certs.generate_pair()
    certs.validate_pair(cert_pem, key_pem)
    cert = x509.load_pem_x509_certificate(cert_pem)
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == (
        "Self-Signed ESP32 TCP SSL")
    assert cert.subject == cert.issuer                       # self-signed
    assert cert.public_key().key_size == 2048
    assert (cert.not_valid_after_utc - cert.not_valid_before_utc).days >= 3650


def test_every_generated_pair_is_new():
    assert certs.generate_pair()[1] != certs.generate_pair()[1]


def test_the_certificate_text_carries_no_key():
    cert_pem, _ = certs.generate_pair()
    assert b"PRIVATE KEY" not in cert_pem
