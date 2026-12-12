"""Private mining control exercises a temporary Unix socket only."""

import asyncio
import json
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from luracoin import control
from luracoin.network.miner import MiningNode

GENESIS = "a" * 64


@pytest.fixture
def local_socket(monkeypatch):
    # Keep the path below the AF_UNIX length limit on macOS too.
    with tempfile.TemporaryDirectory(prefix="lura-", dir="/tmp") as directory:
        path = Path(directory) / "mining.sock"
        monkeypatch.setattr(control, "SOCKET_PATH", path)
        monkeypatch.setenv("LURACOIN_GENESIS_ID", GENESIS)
        yield path


def fake_miner():
    with patch("luracoin.network.miner.Node"):
        miner = MiningNode("unused", seed_nodes=[])
    miner._running = True
    miner.node.discovery.seed_nodes = []
    miner.node.ready = True
    return miner


async def test_control_private_and_persistent(local_socket):
    service = control.MiningControl()
    assert not service.paused_on_start()
    miner = fake_miner()
    await service.start(miner)
    try:
        assert stat.S_IMODE(local_socket.stat().st_mode) == 0o600
        assert await control._query("status", GENESIS) == {
            "available": True,
            "paused": False,
            "mining": True,
            "location": "remote",
        }
        for _ in range(2):
            assert await control._query("pause", GENESIS) == {
                "available": True,
                "paused": True,
                "mining": False,
                "location": "remote",
            }
        assert miner.paused
        assert stat.S_IMODE(service.marker.stat().st_mode) == 0o600
    finally:
        await service.stop()
    assert not local_socket.exists()

    restarted = control.MiningControl()
    assert restarted.paused_on_start()
    await restarted.start(miner)
    try:
        miner.node.ready = False
        for _ in range(2):
            status = await control._query("resume", GENESIS)
            assert not status["paused"] and not status["mining"]
        assert not restarted.paused_on_start()
        miner.node.ready = True
        assert (await control._query("status", GENESIS))["mining"]
    finally:
        await restarted.stop()


async def test_invalid_requests_never_change_mining(local_socket, monkeypatch):
    service = control.MiningControl()
    miner = fake_miner()
    monkeypatch.setattr(control, "_TIMEOUT", 0.1)
    await service.start(miner)
    try:
        for request in [
            b"pause " + b"b" * 64 + b"\n",
            b"pause " + GENESIS.encode() + b"extra\n",
            b"quit " + GENESIS.encode() + b"\n",
            b"pause\n",
            b"\xff\n",
            b"X" * 100,
            b"pause ",
        ]:
            reader, writer = await asyncio.open_unix_connection(local_socket)
            writer.write(request)
            await writer.drain()
            reply = await asyncio.wait_for(reader.readline(), 1)
            assert json.loads(reply) == {"available": False}
            writer.close()
            await writer.wait_closed()
        assert not miner.paused
        assert not service.marker.exists()
    finally:
        await service.stop()


async def test_cli_client_and_invalid_pin(local_socket, capsys):
    service = control.MiningControl()
    miner = fake_miner()
    await service.start(miner)
    try:
        with patch("sys.argv", ["control", "pause", GENESIS]):
            await asyncio.to_thread(control.main)
        assert json.loads(capsys.readouterr().out)["paused"]
        with patch("sys.argv", ["control", "resume", "b" * 64]):
            with pytest.raises(SystemExit) as error:
                await asyncio.to_thread(control.main)
        assert error.value.code == 1
        assert json.loads(capsys.readouterr().out) == {"available": False}
        assert miner.paused
    finally:
        await service.stop()


async def test_refuse_unsafe_directory_and_replaced_paths(local_socket):
    local_socket.parent.chmod(0o755)
    with pytest.raises(PermissionError):
        control.MiningControl()
    local_socket.parent.chmod(0o700)
    service = control.MiningControl()
    local_socket.write_text("unrelated")
    service.marker.symlink_to(local_socket)
    with pytest.raises(PermissionError):
        service.paused_on_start()
    with pytest.raises(PermissionError):
        await service.start(fake_miner())
    assert local_socket.read_text() == "unrelated"


async def test_second_listener_cannot_replace_the_first(local_socket):
    first = control.MiningControl()
    await first.start(fake_miner())
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await control.MiningControl().start(fake_miner())
        assert (await control._query("status", GENESIS))["mining"]
    finally:
        await first.stop()
