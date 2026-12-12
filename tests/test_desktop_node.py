"""Offline tests for the wallet child, using simulated RPC requests."""

import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import ssl
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request
import pytest

from deploy import desktop_node as desktop
from luracoin.config import Config

ADDRESS = "LSeqLnM8EkFiwfuVwt13nN7GzjtXfTGnaL"
PIN = "a" * 64


def argv(root, network="testnet"):
    return [
        "--network",
        network,
        "--data-dir",
        str(root / "chain"),
        "--runtime",
        str(root / "runtime"),
        "--redis-server",
        str(root / "valkey-server"),
    ]


def pairing(root):
    return [
        "--identity",
        str(root / "identity"),
        "--genesis",
        PIN,
        "--peer-socket",
        str(root / "transport.sock"),
    ]


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    for name in (
        "NETWORK",
        "CHAIN_ID",
        "MAGIC_BYTES",
        "DATA_PATH",
        "DATA_DIR",
        "BLOCKS_DIR",
        "WALLET_PATH",
        "EXPLORER_DB_PATH",
        "REDIS_DB",
        "EXPLORER_API_PORT",
        "REDIS_SOCKET",
    ):
        monkeypatch.setattr(Config, name, getattr(Config, name))
    with (
        patch.dict(os.environ, LURACOIN_REDIS_DB="4"),
        patch("redis.Redis", side_effect=AssertionError("unexpected Redis")),
        patch("asyncio.open_connection", side_effect=AssertionError("TCP")),
        patch("asyncio.start_server", side_effect=AssertionError("TCP")),
    ):
        yield


def test_network_options_fail_closed(tmp_path):
    paired = pairing(tmp_path)
    for arguments in (
        argv(tmp_path, "mainnet"),
        argv(tmp_path, "mainnet") + paired[:-2],
        argv(tmp_path, "mainnet") + paired + ["--genesis", PIN.upper()],
        argv(tmp_path) + paired,
        argv(tmp_path)[:-2],
    ):
        with pytest.raises(SystemExit):
            desktop.parse_args(arguments)


def test_private_fresh_runtime_and_isolated_redis(tmp_path):
    args = desktop.parse_args(argv(tmp_path))
    args.runtime.mkdir(mode=0o700)
    args.runtime.chmod(0o755)
    with pytest.raises(ValueError):
        desktop.configure(args)
    args.runtime.chmod(0o700)
    desktop.configure(args)
    assert Config.network_summary()["chain_id"] == 1
    assert Config.redis_options() == {
        "unix_socket_path": str(args.runtime / "redis.sock"),
        "db": 1,
    }
    assert "LURACOIN_PRIVATE_GENESIS" not in os.environ
    (args.runtime / "rpc.token").touch()
    with pytest.raises(ValueError):
        desktop.configure(args)


async def request(app, runtime, path, body=None, *, auth=True):
    headers = {"Content-Type": "application/json"}
    if auth:
        token = (runtime / "rpc.token").read_text().strip()
        headers["Authorization"] = "Bearer " + token
    payload = MagicMock()
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    payload.readany = AsyncMock(side_effect=[raw, b""])
    req = make_mocked_request(
        "GET" if body is None else "POST",
        path,
        headers=headers,
        payload=payload,
        app=app,
    )
    return await app._handle(req)


def local_app(root):
    args = desktop.parse_args(argv(root))
    desktop.configure(args)
    node, miner = desktop.make_node(args)
    node.chain = MagicMock(tip=0)
    app = desktop.rpc_app(node, miner, args.runtime)
    app.freeze()
    return args.runtime, app, miner


async def test_mining_requires_authenticated_explicit_address(tmp_path):
    runtime, app, miner = local_app(tmp_path)
    assert miner.paused and not miner.address
    assert not miner.node.listen and not miner.node.discovery_enabled
    assert not (tmp_path / "chain" / "rpc.token").exists()
    assert (runtime / "rpc.token").stat().st_mode & 0o777 == 0o600
    route = "/v1/mining"
    resume = {"paused": False, "address": ADDRESS}
    for body in (None, resume):
        with pytest.raises(web.HTTPUnauthorized):
            await request(app, runtime, route, body, auth=False)
    initial = await request(app, runtime, route)
    assert json.loads(initial.text) == {
        "available": True,
        "location": "local",
        "paused": True,
        "mining": False,
    }
    active = await request(app, runtime, route, resume)
    assert miner.address == ADDRESS and not miner.paused
    assert json.loads(active.text) == {
        "available": True,
        "location": "local",
        "paused": False,
        "mining": True,
    }
    stopped = await request(app, runtime, route, dict(resume, paused=True))
    assert miner.paused and stopped.text == initial.text


@pytest.mark.parametrize(
    "body",
    [
        b"malformed",
        b" " * 513,
        [],
        {},
        {"paused": False},
        {"paused": False, "address": "invalid"},
        {"paused": 0, "address": ADDRESS},
        {"paused": False, "address": ADDRESS, "extra": 1},
    ],
)
async def test_invalid_mining_inputs_never_change_state(tmp_path, body):
    runtime, app, miner = local_app(tmp_path)
    response = await request(app, runtime, "/v1/mining", body)
    assert response.status == 400
    assert json.loads(response.text) == {"error": "invalid_mining_request"}
    assert miner.paused and not miner.address


async def test_mainnet_has_no_miner_and_rejects_disconnected_submissions(
    tmp_path,
):
    args = desktop.parse_args(argv(tmp_path, "mainnet") + pairing(tmp_path))
    desktop.configure(args)
    assert os.environ["LURACOIN_PRIVATE_GENESIS"] == str(
        args.identity / "genesis.json"
    )
    assert os.environ["LURACOIN_GENESIS_ID"] == PIN
    assert Config.redis_options()["db"] == 0
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with (
        patch("luracoin.genesis.initialize_chain") as initialize,
        patch("luracoin.pairing.client_context", return_value=context) as tls,
    ):
        node, miner = desktop.make_node(args)
    tls.assert_called_once_with(args.identity)
    initialize.assert_called_once_with()
    assert miner is None and not node.listen
    node.chain = MagicMock(tip=1)
    app = desktop.rpc_app(node, miner, args.runtime)
    app.freeze()
    with pytest.raises(web.HTTPNotFound):
        await request(app, args.runtime, "/v1/mining")
    result = await request(app, args.runtime, "/v1/status")
    assert json.loads(result.text)["ready"] is False
    with pytest.raises(web.HTTPServiceUnavailable) as error:
        await request(
            app, args.runtime, "/v1/transactions", {"raw": "00" * 213}
        )
    assert json.loads(error.value.text)["error"] == "node_not_ready"
    peer = MagicMock(connected=True, version_info={"height": 1})
    node.peers[("127.0.0.1", 9999)] = peer
    assert node.ready
    peer.version_info["height"] = 2
    assert not node.ready
    peer.connected = False
    assert not node.ready


async def test_foreground_redis_uses_only_private_unix_and_checks_ping(
    tmp_path,
):
    args = desktop.parse_args(argv(tmp_path))
    with patch("asyncio.create_subprocess_exec") as spawn:
        await desktop.spawn_redis(args)
    cmd = spawn.await_args.args
    assert Path(cmd[0]) == args.redis_server
    assert dict(zip(cmd[1::2], cmd[2::2])) == {
        "--port": "0",
        "--unixsocket": str(args.runtime / "redis.sock"),
        "--unixsocketperm": "700",
        "--dir": str(args.runtime),
        "--save": "",
        "--appendonly": "no",
        "--daemonize": "no",
        "--loglevel": "warning",
    }
    for key in ("stdin", "stdout", "stderr"):
        assert spawn.await_args.kwargs[key] == asyncio.subprocess.DEVNULL
    reader = AsyncMock()
    reader.readexactly.return_value = b"+PONG\r\n"
    writer = MagicMock()
    writer.drain = AsyncMock()
    process = MagicMock(returncode=None)
    with patch(
        "asyncio.open_unix_connection", return_value=(reader, writer)
    ) as dial:
        await desktop.wait_for_redis(process, args.runtime, asyncio.Event())
    dial.assert_awaited_once_with(str(args.runtime / "redis.sock"))
    writer.write.assert_called_once_with(b"*1\r\n$4\r\nPING\r\n")
    writer.close.assert_called_once()


async def test_parent_pipe_eof_requests_shutdown():
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as pipe, patch("sys.stdin", pipe):
        stop = asyncio.Event()
        with desktop.watch_parent(stop):
            os.close(write_fd)
            await asyncio.wait_for(stop.wait(), timeout=1)


async def test_failed_start_reaps_redis_even_if_termination_times_out(
    tmp_path,
):
    args = desktop.parse_args(argv(tmp_path))
    process = MagicMock(returncode=None)
    process.wait = AsyncMock(side_effect=[asyncio.TimeoutError(), 0])
    with (
        patch.object(desktop, "watch_parent", return_value=nullcontext()),
        patch.object(desktop, "spawn_redis", return_value=process),
        patch.object(
            desktop, "wait_for_redis", side_effect=RuntimeError("failed")
        ),
        patch("luracoin.chain.close_databases") as close,
        pytest.raises(RuntimeError, match="failed"),
    ):
        await desktop.run(args)
    process.terminate.assert_called_once_with()
    process.kill.assert_called_once_with()
    assert process.wait.await_count == 2
    close.assert_called_once()
