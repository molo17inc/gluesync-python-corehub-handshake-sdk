#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Loading a certificate must not leave temporary files behind.

The passwords are made up, and the certificates are generated for each test.
"""

import datetime
import os
import tempfile
from types import SimpleNamespace

import jks
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from gluesync_sdk import utils

PASSWORD = "made-up-password"


@pytest.fixture
def temp_dir(tmp_path, monkeypatch):
    """Give the SDK an empty temporary directory of its own."""
    path = tmp_path / "temp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.fixture
def key_and_cert():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, cert


@pytest.fixture
def pkcs12_file(tmp_path, key_and_cert):
    path = tmp_path / "throwaway.p12"
    path.write_bytes(
        pkcs12.serialize_key_and_certificates(
            b"throwaway", *key_and_cert, None,
            serialization.BestAvailableEncryption(PASSWORD.encode()),
        )
    )
    return str(path)


def test_nothing_is_left_after_loading_pkcs12(pkcs12_file, temp_dir):
    _, detected = utils.create_ssl_context_with_cryptography(pkcs12_file, PASSWORD)

    assert detected == utils.CERT_FORMAT_PKCS12
    assert os.listdir(temp_dir) == []


@pytest.mark.parametrize("encoding", ["DER", "PEM"])
def test_nothing_is_left_after_loading_a_certificate(tmp_path, key_and_cert, temp_dir, encoding):
    path = tmp_path / "certificate"
    path.write_bytes(key_and_cert[1].public_bytes(getattr(serialization.Encoding, encoding)))

    _, detected = utils.create_ssl_context_with_cryptography(str(path))

    assert detected == encoding
    assert os.listdir(temp_dir) == []


def test_nothing_is_left_after_a_wrong_password(pkcs12_file, temp_dir):
    with pytest.raises(Exception):
        utils.create_ssl_context_with_cryptography(pkcs12_file, "another-made-up-password")

    assert os.listdir(temp_dir) == []


def test_key_file_is_removed_when_the_certificate_file_cannot_be(pkcs12_file, temp_dir, monkeypatch):
    unlink = os.unlink

    def fail_on_certificate(path, *args, **kwargs):
        if str(path).endswith(".pem"):
            raise PermissionError("made-up failure")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(utils.os, "unlink", fail_on_certificate)
    utils.create_ssl_context_with_cryptography(pkcs12_file, PASSWORD)

    assert [name for name in os.listdir(temp_dir) if name.endswith(".key")] == []


def test_nothing_is_left_when_a_jks_certificate_cannot_be_loaded(tmp_path, temp_dir, monkeypatch):
    path = tmp_path / "throwaway.jks"
    path.write_bytes(b"not a certificate")
    store = SimpleNamespace(certs={"throwaway": SimpleNamespace(cert=b"not a certificate")})
    monkeypatch.setattr(jks.KeyStore, "load", lambda *args, **kwargs: store)

    with pytest.raises(Exception):
        utils.create_ssl_context_from_jks(str(path), PASSWORD)

    assert os.listdir(temp_dir) == []
