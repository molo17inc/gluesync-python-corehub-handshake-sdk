#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Secrets must not reach the logs, at any level.

Every secret here is made up, and the PKCS12 files are generated for each test.
"""

import asyncio
import datetime
import logging
import tempfile

import pytest
import websockets
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID

from gluesync_sdk import GluesyncClient
from gluesync_sdk.utils import create_ssl_context_from_jks

PASSWORD = "Made-Up-Keystore-Password"
TOKEN = "made-up-token-0123456789"
LICENSE = "made-up-license-0123456789"
MESSAGE = "made-up-message-0123456789"


@pytest.fixture
def all_logs(caplog):
    """Capture everything, with the websockets library at DEBUG as well."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="websockets")
    caplog.set_level(logging.DEBUG, logger="websockets.client")
    return caplog


@pytest.fixture
def write_pkcs12(tmp_path, monkeypatch):
    """Return a function that writes a throwaway PKCS12 file."""
    # The SDK writes PEM files to the temporary directory: keep them in tmp_path.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def write(password):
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
        path = tmp_path / "throwaway.p12"
        path.write_bytes(
            pkcs12.serialize_key_and_certificates(
                b"throwaway", key, cert, None,
                serialization.BestAvailableEncryption(password.encode()),
            )
        )
        return str(path)

    return write


# The SDK also tries the lowercase form of a password: neither form may be logged.
@pytest.mark.parametrize("file_password", [PASSWORD, PASSWORD.lower()])
def test_loaded_pkcs12_does_not_log_the_password(write_pkcs12, all_logs, file_password):
    create_ssl_context_from_jks(write_pkcs12(file_password), PASSWORD)

    assert "Successfully loaded PKCS12" in all_logs.text
    assert PASSWORD.lower() not in all_logs.text.lower()


def test_wrong_password_is_not_in_the_logs_or_the_exception(write_pkcs12, all_logs):
    path = write_pkcs12("another-made-up-password")

    with pytest.raises(Exception) as error:
        create_ssl_context_from_jks(path, PASSWORD)

    assert PASSWORD.lower() not in str(error.value).lower()
    assert PASSWORD.lower() not in all_logs.text.lower()


@pytest.mark.asyncio
async def test_connection_does_not_log_license_token_or_messages(tmp_path, all_logs):
    received_license = []

    async def core_hub(ws):
        received_license.append(ws.request.headers["Module-License"])
        await ws.recv()
        await ws.send(TOKEN)
        await ws.send(MESSAGE)
        await ws.wait_closed()

    # The fake CoreHub runs in this process: keep its own logs out of the capture.
    server_logger = logging.getLogger("fake-core-hub")
    server_logger.setLevel(logging.CRITICAL)

    license_file = tmp_path / "license.dat"
    license_file.write_text(LICENSE)

    async with websockets.serve(core_hub, "127.0.0.1", 0, logger=server_logger) as server:
        client = GluesyncClient(
            host="127.0.0.1",
            port=server.sockets[0].getsockname()[1],
            license_file_path=str(license_file),
        )
        assert await client.connect() == TOKEN
        for _ in range(100):
            if "unexpected message" in all_logs.text:
                break
            await asyncio.sleep(0.02)
        # The client reconnects on every disconnection: do not start that here.
        client._connection.on_disconnected = None
        await client.disconnect()

    # The secrets did travel, and the unexpected message is still reported.
    assert received_license == [LICENSE]
    warnings = [r.getMessage() for r in all_logs.records if r.levelno == logging.WARNING]
    assert any("unexpected message" in w and str(len(MESSAGE)) in w for w in warnings)

    for secret in (LICENSE, TOKEN, MESSAGE):
        # The library shortens long frames, so look for the start as well.
        assert secret[:16] not in all_logs.text
