#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
A connection that the CoreHub closes is always reported, once, and restored.

When a module's license ends, the CoreHub answers its next ping with a close
frame and leaves the TCP connection open. The websockets library then considers
the connection "closing", and a recv() on it waits for good.

A local server plays the CoreHub; the license and the tokens are made up. It
speaks through the library's Sans-I/O protocol, because websockets.serve()
always ends the TCP connection after a close frame.
"""

import asyncio
import logging

import pytest
import pytest_asyncio
from websockets.frames import Opcode
from websockets.http11 import Request
from websockets.server import ServerProtocol

from gluesync_sdk import GluesyncClient

PING_INTERVAL = 0.1
REASON = "License not valid or expired"


class FakeCoreHub:
    """Answers handshakes and pings, and can close the connection at a ping."""

    def __init__(self):
        self.handshakes = 0
        self.open_sockets = 0
        # What the next ping gets; the pings after it are answered again.
        self.close_at_next_ping = False
        self.pong_before_close = False
        self.ends_tcp = False
        self.server = None
        self.port = 0

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer):
        self.open_sockets += 1
        protocol = ServerProtocol()
        closing = False
        try:
            while not (closing and self.ends_tcp):
                data = await reader.read(65536)
                if not data:
                    break
                protocol.receive_data(data)
                for event in protocol.events_received():
                    if isinstance(event, Request):
                        protocol.send_response(protocol.accept(event))
                    elif event.opcode is Opcode.TEXT and not closing:
                        closing = self._answer(protocol, bytes(event.data))
                # One write: a pong and the close frame after it arrive together.
                writer.write(b"".join(protocol.data_to_send()))
                if protocol.close_rcvd is not None and not closing:
                    break  # Closed by the client: ends TCP, as a server should.
        except ConnectionError:
            pass
        finally:
            self.open_sockets -= 1
            writer.close()

    def _answer(self, protocol, message):
        if message == b"hello":
            self.handshakes += 1
            protocol.send_text(f"made-up-token-{self.handshakes}".encode())
            return False
        if not self.close_at_next_ping:
            protocol.send_text(b"pong")
            return False
        self.close_at_next_ping = False
        if self.pong_before_close:
            protocol.send_text(b"pong")
        protocol.send_close(1008, REASON)
        return True


async def wait_until(condition):
    for _ in range(150):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the expected condition was not reached")


@pytest_asyncio.fixture
async def hub():
    core_hub = FakeCoreHub()
    await core_hub.start()
    yield core_hub
    core_hub.server.close()


@pytest_asyncio.fixture
async def client(hub, tmp_path):
    license_file = tmp_path / "license.dat"
    license_file.write_text("made-up-license")
    sdk_client = GluesyncClient(
        host="127.0.0.1",
        port=hub.port,
        license_file_path=str(license_file),
        ping_interval=PING_INTERVAL,
    )
    sdk_client.events = []
    sdk_client.on_disconnected = lambda reason: sdk_client.events.append(reason)
    await sdk_client.connect()
    # How long the library waits for the CoreHub to end the TCP connection.
    sdk_client._connection.ws.close_timeout = 0.2
    yield sdk_client
    await sdk_client.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("ends_tcp", [False, True], ids=["tcp-left-open", "tcp-ended"])
@pytest.mark.parametrize("pong_before_close", [False, True], ids=["close", "pong-and-close"])
async def test_close_by_corehub_is_reported_once_and_restored(
    hub, client, caplog, pong_before_close, ends_tcp
):
    hub.pong_before_close = pong_before_close
    hub.ends_tcp = ends_tcp
    with caplog.at_level(logging.ERROR, logger="Gluesync.connection"):
        hub.close_at_next_ping = True
        await wait_until(lambda: hub.handshakes == 2 and client.is_connected)
        # Long enough for the other loop, and the closed socket, to end too.
        await asyncio.sleep(0.5)

    assert client.token == "made-up-token-2"
    assert client.events == [REASON]
    assert [r.getMessage() for r in caplog.records] == [f"Connection closed: {REASON}"]
    assert hub.handshakes == 2


@pytest.mark.asyncio
async def test_socket_closed_by_corehub_is_not_left_open(hub, client):
    closed = client._connection
    hub.close_at_next_ping = True
    await wait_until(lambda: hub.handshakes == 2 and client.is_connected)

    await wait_until(lambda: hub.open_sockets == 1)
    await wait_until(lambda: closed._receive_task.done() and closed._ping_task.done())


@pytest.mark.asyncio
async def test_disconnect_after_a_close_by_corehub_starts_no_reconnection(hub, client):
    """The CoreHub closed the connection, but nothing has reported it yet."""
    hub.close_at_next_ping = True
    await wait_until(lambda: not client.is_connected)
    await client.disconnect()
    await asyncio.sleep(0.5)

    assert client.events == [REASON]
    assert not client.is_connected
    assert hub.handshakes == 1


@pytest.mark.asyncio
async def test_connect_after_a_close_by_corehub_connects_once(hub, client):
    """The late report of the old connection does not touch the new one."""
    hub.close_at_next_ping = True
    await wait_until(lambda: not client.is_connected)
    await client.connect()
    await asyncio.sleep(0.5)

    assert client.is_connected
    assert client.token == "made-up-token-2"
    assert hub.handshakes == 2


@pytest.mark.asyncio
async def test_disconnect_by_client_is_reported_once(hub, client):
    await client.disconnect()
    await asyncio.sleep(0.5)

    assert client.events == ["Disconnected by client"]
    assert hub.handshakes == 1
