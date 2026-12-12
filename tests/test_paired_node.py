"""Exercise the paired transports with in-memory streams and no live peers."""

import asyncio
import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from luracoin.network.node import Node
from luracoin.network.protocol import (
    CMD_VERACK,
    CMD_VERSION,
    HEADER_SIZE,
    PROTOCOL_VERSION,
    build_version_payload,
    parse_version_payload,
    serialize_message,
)

SEED = ("127.0.0.1", 9999)
SOCKET = "/local-only/peer.sock"


def client(**changes):
    kwargs = dict(
        peer_tls=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
        peer_socket=SOCKET,
        seed_nodes=[SEED],
        discovery_enabled=False,
    )
    kwargs.update(changes)
    return Node(**kwargs)


def server_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def listener(**changes):
    kwargs = dict(
        host=SEED[0],
        port=SEED[1],
        peer_tls=server_context(),
        seed_nodes=[],
        discovery_enabled=False,
    )
    kwargs.update(changes)
    return Node(**kwargs)


@pytest.mark.parametrize(
    "changes",
    [
        {"peer_socket": ""},
        {"peer_tls": None},
        {"peer_tls": server_context()},
        {"discovery_enabled": True},
        {"seed_nodes": []},
        {"seed_nodes": [("127.0.0.1", 1234)]},
        {"seed_nodes": [SEED, SEED]},
        {"seed_nodes": [("example.invalid", 9999)]},
        {"max_peers": 2},
        {"port": 9999},
    ],
)
def test_paired_client_rejects_unsafe_settings(changes):
    with pytest.raises(ValueError):
        client(**changes)


def test_client_requires_verified_hostname_and_certificate():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    with pytest.raises(ValueError):
        client(peer_tls=context)
    context.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError):
        client(peer_tls=context)


@pytest.mark.parametrize(
    "changes",
    [
        {"host": "0.0.0.0"},
        {"host": "::"},
        {"peer_tls": ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)},
        {"peer_tls": ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)},
        {"seed_nodes": [SEED]},
        {"discovery_enabled": True},
        {"max_peers": 2},
        {"max_inbound_peers": 2},
        {"listen": False},
    ],
)
def test_paired_server_rejects_unsafe_settings(changes):
    with pytest.raises(ValueError):
        listener(**changes)


async def test_standalone_node_neither_listens_nor_dials():
    with pytest.raises(ValueError):
        Node(listen=False, seed_nodes=[SEED])
    node = Node(listen=False)
    with (
        patch("asyncio.start_server") as bind,
        patch("asyncio.open_connection") as tcp,
        patch("asyncio.open_unix_connection") as unix,
    ):
        await node.start()
        try:
            assert node.running and not node.discovery_enabled
            assert node.max_peers == node.max_inbound_peers == 0
            assert not node._inbound_capacity_available()
            assert node._maintenance_task is None
            assert not await node.connect_to_peer(*SEED)
        finally:
            await node.stop()
        bind.assert_not_awaited()
        tcp.assert_not_awaited()
        unix.assert_not_awaited()
        assert not node.running


async def test_paired_client_uses_only_tls_unix_and_advertises_logical_port(
    caplog,
):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    node = client(peer_tls=context)
    node.chain = node.block_sync.chain = MagicMock(tip=0)
    reader = asyncio.StreamReader()
    version = build_version_payload(PROTOCOL_VERSION, 0, 1_800_000_000, 9999)
    reader.feed_data(serialize_message(CMD_VERSION, version))
    reader.feed_data(serialize_message(CMD_VERACK))
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    writer.get_extra_info.side_effect = {
        "sockname": "",
        "peername": SOCKET,
    }.get

    async def connected():
        while not node.has_connected_seed:
            await asyncio.sleep(0)

    with (
        patch("asyncio.start_server") as bind,
        patch("asyncio.open_connection") as tcp,
        patch(
            "asyncio.open_unix_connection", return_value=(reader, writer)
        ) as unix,
        caplog.at_level("INFO", logger="luracoin.network.node"),
    ):
        await node.start()
        try:
            await asyncio.wait_for(connected(), 2)
            assert node._server is None and not node.listen
            assert node.max_peers == 1 and node.max_inbound_peers == 0
            assert node._ping_task and node._maintenance_task
            assert node.connected_addresses == {SEED}
            assert node.peers[SEED].address == SEED
            assert node.discovery.known_peers == {SEED}
            unix.assert_awaited_once_with(
                SOCKET,
                ssl=context,
                server_hostname="lura-miner.internal",
                ssl_handshake_timeout=5.0,
            )
            sent, ack = [c.args[0] for c in writer.write.call_args_list]
            assert (
                parse_version_payload(sent[HEADER_SIZE:])["listening_port"]
                == 19999
            )
            assert ack == serialize_message(CMD_VERACK)
            assert SOCKET.encode() not in sent
        finally:
            await node.stop()
        assert SOCKET not in caplog.text
        bind.assert_not_awaited()
        tcp.assert_not_awaited()
        writer.close.assert_called_once()


async def test_failed_unix_dial_keeps_seed_without_tcp_fallback(caplog):
    node = client()
    with (
        patch("asyncio.open_connection") as tcp,
        patch(
            "asyncio.open_unix_connection", side_effect=ssl.SSLError(SOCKET)
        ) as unix,
    ):
        assert not await node.connect_to_peer("example.invalid", 9999)
        assert not await node.connect_to_peer("127.0.0.1", 1234)
        unix.assert_not_awaited()
        await node.connect_to_seeds()
        await node.connect_to_seeds()
        assert unix.await_count == 2
        assert not node.peers and not node._pending_outbound
        tcp.assert_not_awaited()
        assert SOCKET not in caplog.text


async def test_paired_server_listens_only_on_loopback_with_mutual_tls():
    context = server_context()
    node = listener(peer_tls=context)
    server = MagicMock(sockets=[])
    server.wait_closed = AsyncMock()
    with (
        patch("asyncio.start_server", return_value=server) as bind,
        patch("asyncio.open_connection") as tcp,
    ):
        await node.start()
        try:
            bind.assert_awaited_once_with(
                node._handle_inbound,
                *SEED,
                ssl=context,
                ssl_handshake_timeout=5.0,
            )
            assert node.max_peers == node.max_inbound_peers == 1
            assert not await node.connect_to_peer("127.0.0.1", 19999)
            tcp.assert_not_awaited()
        finally:
            await node.stop()
        server.close.assert_called_once()
        node.host = "0.0.0.0"
        with pytest.raises(ValueError):
            await node.start()
        assert bind.await_count == 1
