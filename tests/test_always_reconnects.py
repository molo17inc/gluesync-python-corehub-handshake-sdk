#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Unless the application disconnected, the client always gets back: however the
connection ended, however long the CoreHub is away, and with one connection and
one reconnection at a time.

A local server plays the CoreHub; the license and the tokens are made up.
"""

import asyncio
import logging
import socket
import struct

import pytest
import pytest_asyncio
import websockets
from websockets.asyncio.server import serve

from gluesync_sdk import GluesyncClient, GluesyncConnectionError
from gluesync_sdk import client as client_module

LICENSE = "made-up-license"
REFUSED = "License not valid or expired"


class FakeCoreHub:
    def __init__(self):
        self.server = None
        self.port = 0
        self.handshakes = 0  # accepted
        self.attempts = 0  # hellos received
        self.sockets = set()
        self.most_sockets = 0
        self.accepted_license = LICENSE
        self.answers_hello = True
        self.answers_ping = True
        self.closes_after_token = False

    async def start(self):
        self.server = await serve(self._handle, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, ws):
        self.sockets.add(ws)
        self.most_sockets = max(self.most_sockets, len(self.sockets))
        try:
            async for message in ws:
                if message == "hello":
                    self.attempts += 1
                    if not self.answers_hello:
                        continue
                    if ws.request.headers["Module-License"] != self.accepted_license:
                        await ws.close(1008, REFUSED)
                        return
                    self.handshakes += 1
                    await ws.send(f"made-up-token-{self.handshakes}")
                    if self.closes_after_token:
                        return
                elif self.answers_ping:
                    await ws.send("pong")
        except websockets.ConnectionClosed:
            pass
        finally:
            self.sockets.discard(ws)

    async def close_all(self, code=1000, reason=""):
        for ws in list(self.sockets):
            await ws.close(code, reason)

    def reset_all(self):
        """End every TCP connection with a RST."""
        for ws in list(self.sockets):
            sock = ws.transport.get_extra_info("socket")
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            ws.transport.abort()


async def wait_until(condition, seconds=6):
    for _ in range(int(seconds / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the expected condition was not reached")


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    """The waits between attempts, a hundred times shorter."""
    monkeypatch.setattr(client_module, "FIRST_RETRY_DELAY", 0.01, raising=False)
    monkeypatch.setattr(client_module, "MAX_RETRY_DELAY", 0.3, raising=False)
    monkeypatch.setattr(client_module, "CALLBACK_WAIT", 0.3, raising=False)


@pytest_asyncio.fixture
async def hub():
    core_hub = FakeCoreHub()
    await core_hub.start()
    yield core_hub
    await core_hub.stop()


@pytest.fixture
def license_file(tmp_path):
    path = tmp_path / "license.dat"
    path.write_text(LICENSE)
    return path


@pytest_asyncio.fixture
async def client(hub, license_file):
    sdk_client = GluesyncClient(
        host="127.0.0.1", port=hub.port, license_file_path=str(license_file),
        ping_interval=0.1, timeout=0.5,
    )
    sdk_client.lost = []
    sdk_client.on_disconnected = lambda reason: sdk_client.lost.append(reason)
    await sdk_client.connect()
    yield sdk_client
    await asyncio.wait_for(sdk_client.disconnect(), 5)
    assert not reconnecting(sdk_client)


def reconnecting(client):
    return client._reconnect_task is not None and not client._reconnect_task.done()


async def back_with_one_connection(hub, client):
    await wait_until(lambda: client.is_connected and not reconnecting(client))
    await wait_until(lambda: len(hub.sockets) == 1)
    assert client.token == f"made-up-token-{hub.handshakes}"


# --- however the connection ended ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1000, 1001, 1008, 1011, 1012, 3000, 4999])
async def test_any_close_code(hub, client, code):
    await hub.close_all(code)
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1


@pytest.mark.asyncio
async def test_tcp_reset(hub, client):
    hub.reset_all()
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1


@pytest.mark.asyncio
async def test_silence(hub, client):
    """The CoreHub answers no ping: the connection is given up, not leaked."""
    old = client._connection
    old.pong_timeout = 0.3
    hub.answers_ping = False
    await wait_until(lambda: client.lost)
    hub.answers_ping = True
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1
    await wait_until(lambda: old._receive_task.done() and old._ping_task.done())


@pytest.mark.asyncio
@pytest.mark.parametrize("loop_step", ["send", "recv"])
async def test_exception_inside_a_loop(hub, client, monkeypatch, loop_step):
    async def fail(*_, **__):
        raise RuntimeError("unexpected")

    old = client._connection
    monkeypatch.setattr(old.ws, loop_step, fail)
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1
    await wait_until(lambda: old._receive_task.done() and old._ping_task.done())


# --- however the application's callbacks behave -----------------------------

CALLBACKS = [
    "on_disconnected", "on_reconnecting", "on_connected", "on_reconnected", "on_token_updated",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", CALLBACKS)
@pytest.mark.parametrize("error", [RuntimeError("unexpected"), asyncio.CancelledError()], ids=repr)
async def test_callback_that_fails(hub, client, callback, error):
    async def fail(*_):
        raise error

    setattr(client, callback, fail)
    for handshakes in (2, 3):
        await hub.close_all()
        await wait_until(lambda: hub.handshakes == handshakes)
        await back_with_one_connection(hub, client)


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", CALLBACKS)
async def test_callback_that_never_returns(hub, client, callback):
    forever = asyncio.Event()

    async def hang(*_):
        await forever.wait()

    setattr(client, callback, hang)
    for handshakes in (2, 3):
        await hub.close_all()
        await wait_until(lambda: hub.handshakes == handshakes)
        await back_with_one_connection(hub, client)
    forever.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["on_connected", "on_reconnected", "on_token_updated"])
async def test_lost_again_while_the_reconnection_is_reported(hub, client, callback):
    calls = []

    async def lose_it_once(*_):
        calls.append(callback)
        if len(calls) == 1:
            await hub.close_all()
            await wait_until(lambda: len(client.lost) == 2, 2)

    setattr(client, callback, lose_it_once)
    await hub.close_all()
    await wait_until(lambda: hub.handshakes == 3)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 2


@pytest.mark.asyncio
async def test_disconnect_during_the_first_callback_does_not_stop_later_reconnections(hub, client):
    """A reconnection cancelled at its very start must not count as running."""
    started = asyncio.Event()

    async def wait(*_):
        started.set()
        await asyncio.sleep(0.2)

    client.on_reconnecting = wait
    await hub.close_all()
    await started.wait()
    await client.disconnect()
    client.on_reconnecting = None

    await client.connect()
    await hub.close_all()
    await wait_until(lambda: hub.handshakes == 3)
    await back_with_one_connection(hub, client)


# --- however long, and whatever each attempt meets --------------------------


@pytest.mark.asyncio
async def test_long_outage(hub, client, caplog):
    """Refused connections: it goes on, with one attempt at a time."""
    caplog.set_level(logging.INFO)
    await hub.stop()
    await asyncio.sleep(4)
    tries = [r for r in caplog.records if r.getMessage().startswith("Reconnection attempt")]
    # Waits of 0.15 to 0.3 s once at the cap, and short ones before it.
    assert 12 <= len(tries) <= 35
    assert reconnecting(client)

    await hub.start()
    await wait_until(lambda: hub.handshakes == 2, 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1
    assert hub.most_sockets == 1


@pytest.mark.asyncio
async def test_outages_during_a_reconnection(hub, client):
    """The CoreHub comes back, answers nothing, goes away again, then recovers."""
    for _ in range(3):
        await hub.stop()
        await asyncio.sleep(0.4)
        hub.answers_hello = False
        await hub.start()
        attempts = hub.attempts
        await wait_until(lambda: hub.attempts > attempts)
    await hub.stop()
    hub.answers_hello = True
    await hub.start()
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1


@pytest.mark.asyncio
async def test_handshakes_without_an_answer_leave_no_socket_open(hub, client):
    hub.answers_hello = False
    await hub.close_all()
    await wait_until(lambda: hub.attempts >= 4)
    assert len(hub.sockets) <= 1
    assert hub.most_sockets == 1


@pytest.mark.asyncio
async def test_expired_license_replaced_later(hub, client, license_file, caplog):
    caplog.set_level(logging.DEBUG)
    hub.accepted_license = "made-up-new-license"
    await hub.close_all(1008, REFUSED)
    await wait_until(lambda: hub.attempts >= 6)
    assert hub.handshakes == 1

    license_file.write_text("made-up-new-license")
    await wait_until(lambda: hub.handshakes == 2, 2)
    await back_with_one_connection(hub, client)
    # The fake CoreHub logs through websockets.server, the client through these.
    logged = "\n".join(
        r.getMessage() for r in caplog.records
        if r.name.startswith(("Gluesync", "gluesync_sdk", "websockets.client"))
    )
    assert REFUSED in logged
    for secret in (LICENSE, "made-up-new-license", "made-up-token"):
        assert secret not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, b"", b"\xff\xfe\x00", b"two\nlines"], ids=repr)
async def test_license_file_missing_or_unreadable_for_a_while(hub, client, license_file, content, caplog):
    if content is None:
        license_file.unlink()
    else:
        license_file.write_bytes(content)
    await hub.close_all()
    await wait_until(lambda: caplog.text.count("Reconnection attempt failed") >= 3)
    license_file.write_text(LICENSE)
    await wait_until(lambda: hub.handshakes == 2, 2)
    await back_with_one_connection(hub, client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [socket.gaierror(8, "name not known"), OSError("no route"), TimeoutError()], ids=repr
)
async def test_network_errors(hub, client, monkeypatch, error):
    connect = websockets.connect
    failures = []

    def fail(*args, **kwargs):
        if len(failures) < 4:
            failures.append(error)
            raise error
        return connect(*args, **kwargs)

    monkeypatch.setattr(websockets, "connect", fail)
    await hub.close_all()
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)
    assert len(client.lost) == 1


@pytest.mark.asyncio
async def test_connections_that_do_not_hold_are_spaced_out(hub, client, monkeypatch):
    """A CoreHub that accepts and closes at once is not flooded."""
    monkeypatch.setattr(client_module, "FIRST_RETRY_DELAY", 0.2)
    monkeypatch.setattr(client_module, "MAX_RETRY_DELAY", 0.8)
    hub.closes_after_token = True
    await hub.close_all()
    await asyncio.sleep(3)
    assert 4 <= hub.handshakes <= 12
    hub.closes_after_token = False
    handshakes = hub.handshakes
    await wait_until(lambda: hub.handshakes > handshakes)
    await back_with_one_connection(hub, client)


def test_waits_grow_to_a_cap_with_jitter_and_reset(monkeypatch):
    monkeypatch.setattr(client_module, "FIRST_RETRY_DELAY", 1.0)
    monkeypatch.setattr(client_module, "MAX_RETRY_DELAY", 30.0)
    client = GluesyncClient(host="127.0.0.1")
    waits = [client._next_delay() for _ in range(3000)]
    assert waits[0] == 0
    for wait, longest in zip(waits[1:], [1, 2, 4, 8, 16] + [30] * 2994):
        assert longest / 2 <= wait <= longest
    assert len(set(waits[100:])) > 100

    client._connection_ended(held_for=client_module.HELD_LONG_ENOUGH - 1)
    assert client._next_delay() > 0
    client._connection_ended(held_for=client_module.HELD_LONG_ENOUGH)
    assert client._next_delay() == 0


# --- one at a time ----------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_during_a_reconnection_joins_it(hub, client):
    await hub.stop()
    await wait_until(lambda: reconnecting(client))
    with pytest.raises(GluesyncConnectionError):
        await client.connect()
    await hub.start()
    results = await asyncio.gather(
        *[client.connect() for _ in range(5)], return_exceptions=True
    )
    await back_with_one_connection(hub, client)
    assert client.token in results
    assert hub.handshakes == 2
    assert hub.most_sockets == 1


@pytest.mark.asyncio
async def test_failed_connect_does_not_end_a_reconnection(hub, client):
    await hub.stop()
    await wait_until(lambda: reconnecting(client))
    with pytest.raises(GluesyncConnectionError):
        await client.connect()
    assert reconnecting(client)
    await hub.start()
    await wait_until(lambda: hub.handshakes == 2)
    await back_with_one_connection(hub, client)


@pytest.mark.asyncio
async def test_no_task_is_left_after_many_reconnections(hub, client):
    before = len(asyncio.all_tasks())
    for handshakes in range(2, 12):
        await hub.close_all()
        await wait_until(lambda: hub.handshakes == handshakes)
        await back_with_one_connection(hub, client)
    await asyncio.sleep(0.3)
    assert len(asyncio.all_tasks()) <= before + 2
    assert hub.most_sockets == 1
