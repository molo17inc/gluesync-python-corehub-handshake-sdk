#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
An intentional disconnect is final: it starts no reconnection and stops a
running one. Only a later connect() brings the connection back.

A local server plays the CoreHub; the license and the tokens are made up.
"""

import asyncio

import pytest
import pytest_asyncio
import websockets

from gluesync_sdk import GluesyncClient, GluesyncConnectionError
from gluesync_sdk.discovery import CoreHubDiscovery

# The first reconnection attempt starts at once: this is long enough to see it.
SETTLE = 0.3


class FakeCoreHub:
    """Accepts handshakes and can refuse, stall or drop connections."""

    def __init__(self):
        self.handshakes = 0
        self.open_sockets = set()
        self.answer = True
        self.server = None
        self.port = 0

    async def start(self):
        self.server = await websockets.serve(self._handle, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        """Close every connection and refuse new ones, as a stopped CoreHub does."""
        self.server.close()
        await self.server.wait_closed()

    async def drop_connections(self):
        for ws in list(self.open_sockets):
            await ws.close()

    async def _handle(self, ws):
        self.open_sockets.add(ws)
        try:
            await ws.recv()
            self.handshakes += 1
            if self.answer:
                await ws.send(f"made-up-token-{self.handshakes}")
            await ws.wait_closed()
        except websockets.ConnectionClosed:
            pass
        finally:
            self.open_sockets.discard(ws)


async def wait_until(condition):
    for _ in range(250):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the expected condition was not reached")


@pytest_asyncio.fixture
async def hub():
    core_hub = FakeCoreHub()
    await core_hub.start()
    yield core_hub
    await core_hub.stop()


@pytest_asyncio.fixture
async def client(hub, tmp_path):
    license_file = tmp_path / "license.dat"
    license_file.write_text("made-up-license")
    sdk_client = GluesyncClient(
        host="127.0.0.1", port=hub.port, license_file_path=str(license_file)
    )
    sdk_client.events = []
    sdk_client.on_disconnected = lambda reason: sdk_client.events.append(reason)
    yield sdk_client
    # Do not depend on the code under test to stop a reconnection.
    task = sdk_client._reconnect_task
    if task and not task.done():
        task.cancel()
        await asyncio.wait({task})
    if sdk_client.is_connected:
        sdk_client._connection.on_disconnected = None
        await sdk_client._connection.disconnect()


def reconnecting(client):
    return client._reconnect_task is not None and not client._reconnect_task.done()


@pytest.mark.asyncio
async def test_disconnect_starts_no_reconnection(hub, client):
    await client.connect()
    await client.disconnect()
    await asyncio.sleep(SETTLE)

    assert client.events == ["Disconnected by client"]
    assert not client.is_connected
    assert not reconnecting(client)
    assert hub.handshakes == 1


@pytest.mark.asyncio
async def test_disconnect_stops_a_reconnection_that_waits_to_retry(hub, client):
    await client.connect()
    await hub.stop()
    await wait_until(lambda: reconnecting(client))

    await client.disconnect()
    assert not reconnecting(client)

    # The CoreHub is back before the next attempt was due.
    await hub.start()
    await asyncio.sleep(1.5)
    assert hub.handshakes == 1
    # The lost connection was reported once; the disconnect adds nothing.
    assert len(client.events) == 1


@pytest.mark.asyncio
async def test_disconnect_stops_a_reconnection_in_its_handshake(hub, client):
    await client.connect()
    hub.answer = False
    await hub.drop_connections()
    await wait_until(lambda: hub.handshakes == 2)

    await client.disconnect()

    assert not reconnecting(client)
    assert not client.is_connected
    # The half-open connection is closed too.
    await wait_until(lambda: not hub.open_sockets)


@pytest.mark.asyncio
@pytest.mark.parametrize("swallows_cancellation", [False, True])
async def test_disconnect_stops_a_reconnection_in_discovery(
    hub, client, monkeypatch, swallows_cancellation
):
    discovering = asyncio.Event()

    async def discover(*_, **__):
        discovering.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # As asyncio.wait_for can do before Python 3.12
            if not swallows_cancellation:
                raise
        return "127.0.0.1"

    monkeypatch.setattr(CoreHubDiscovery, "discover_corehub", discover)
    client._host_explicitly_set = False
    await client.connect()
    await hub.stop()
    await asyncio.wait_for(discovering.wait(), 5)

    await asyncio.wait_for(client.disconnect(), 5)
    assert not reconnecting(client)

    # The known host is kept, so connect() needs no discovery.
    assert client.host == "127.0.0.1"
    await hub.start()
    await client.connect()
    assert hub.handshakes == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["on_disconnected", "on_reconnecting"])
async def test_disconnect_from_a_callback_stops_the_reconnection(hub, client, callback):
    called = []

    async def disconnect(*_):
        called.append(callback)
        await client.disconnect()

    await client.connect()
    setattr(client, callback, disconnect)
    await hub.drop_connections()
    await wait_until(lambda: called)
    await asyncio.sleep(SETTLE)

    assert not reconnecting(client)
    assert not client.is_connected
    assert hub.handshakes == 1


@pytest.mark.asyncio
async def test_disconnect_right_after_the_connection_closed(hub, client):
    """The socket is closed, but the receive loop has not reported it yet."""
    await client.connect()
    await hub.drop_connections()
    await wait_until(lambda: not client.is_connected)
    await client.disconnect()
    await asyncio.sleep(SETTLE)

    assert not reconnecting(client)
    assert not client.is_connected
    assert len(client.events) == 1


@pytest.mark.asyncio
async def test_disconnect_while_connecting(hub, client):
    hub.answer = False
    connecting = asyncio.create_task(client.connect())
    await wait_until(lambda: hub.handshakes == 1)
    await client.disconnect()
    for ws in list(hub.open_sockets):
        await ws.send("made-up-token")

    with pytest.raises(GluesyncConnectionError):
        await connecting
    await asyncio.sleep(SETTLE)
    assert not client.is_connected
    assert not reconnecting(client)


@pytest.mark.asyncio
async def test_connect_after_disconnect_restores_reconnection(hub, client):
    await client.connect()
    await client.disconnect()

    assert await client.connect() == "made-up-token-2"
    assert client.is_connected

    await hub.drop_connections()
    await wait_until(lambda: hub.handshakes == 3 and client.is_connected)
    assert client.token == "made-up-token-3"


@pytest.mark.asyncio
async def test_connect_after_a_stopped_reconnection(hub, client):
    await client.connect()
    await hub.stop()
    await wait_until(lambda: reconnecting(client))
    await client.disconnect()
    await hub.start()

    await client.connect()
    await hub.drop_connections()
    await wait_until(lambda: hub.handshakes == 3 and client.is_connected)


@pytest.mark.asyncio
async def test_lost_connection_still_reconnects(hub, client):
    await client.connect()
    await hub.drop_connections()
    await wait_until(lambda: hub.handshakes == 2 and client.is_connected)
