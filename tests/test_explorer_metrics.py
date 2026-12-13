import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import redis

from luracoin.chain import Chain
from luracoin.cli import _explorer_api_for_args, build_parser, cli
from luracoin.config import Config
from luracoin.explorer_api import create_explorer_app
from luracoin.explorer_feed import create_feed_app
from luracoin.explorer_index import ExplorerIndex, ExplorerIndexer
from luracoin import explorer_metrics as metrics
from luracoin.genesis import initialize_chain
from luracoin.transactions import Transaction
from tests.constants import WALLET_1, WALLET_2


def payment(nonce=1, fee=8):
    return Transaction(
        chain=Config.CHAIN_ID,
        nonce=nonce,
        fee=fee,
        value=2**63 + 1,
        from_address=WALLET_1["address"],
        to_address=WALLET_2["address"],
    ).sign(bytes.fromhex(WALLET_1["private_key"]))


def client_for(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def test_deduplicates_sorts_and_filters_before_projection():
    a, b, c = payment(), payment(2, 10), payment(3, 14)
    db = MagicMock()
    db.dbsize.return_value = 6
    keys = [t.id.encode() for t in (a, b, c)]
    db.scan.side_effect = [(1, keys), (0, [keys[0], b"nonce:ignored"])]
    pipe = db.pipeline.return_value.__enter__.return_value
    ordered = sorted((a, b, c), key=lambda t: t.id)
    pipe.execute.side_effect = [
        [t.serialize() for t in ordered],
        [t.id.encode() for t in ordered],
    ]
    result = metrics.pool_items(db, confirmed=lambda digest: digest == c.id)
    assert [row.id for row in result] == [b.id, a.id]
    assert pipe.getrange.call_count == 6
    assert result[0].public() == {
        "id": b.id,
        "amount": str(b.value),
        "fee": "10",
    }
    db.keys.assert_not_called()
    db.delete.assert_not_called()


def test_bounds_and_malformed_records_are_unavailable():
    db = MagicMock()
    db.dbsize.return_value = 4097
    with pytest.raises(metrics.PoolUnavailable):
        metrics.pool_items(db)
    db.scan.assert_not_called()
    db.dbsize.return_value = 1
    db.scan.return_value = (1, [])
    with pytest.raises(metrics.PoolUnavailable):
        metrics.pool_items(db)
    assert db.scan.call_count == 128
    db.scan.return_value = (0, [b"a" * 64])
    pipe = db.pipeline.return_value.__enter__.return_value
    for raw in [b"bad", b"x" * 214, payment().serialize()]:
        pipe.execute.return_value = [raw]
        with pytest.raises(metrics.PoolUnavailable):
            metrics.pool_items(db)
    pipe.execute.side_effect = [[b""], []]
    assert metrics.pool_items(db) == []


def test_snapshot_is_bounded_and_expires():
    pool = metrics.Mempool(Chain())
    items = tuple(metrics.Payment(f"{i:064x}", "10", "0") for i in range(200))
    now = int(time.time())
    pool.snapshot = metrics.Snapshot(now, "a" * 64, items)
    assert pool.current("b" * 64) is None
    data = pool.current("a" * 64).public()
    assert data["pending_count"] == 200 and len(data["items"]) == 128
    assert len(json.dumps(data)) < 32768
    pool.snapshot = metrics.Snapshot(now - 46, "a" * 64, items)
    assert pool.current("a" * 64) is None


async def test_core_api_opt_in_and_sizes(tmp_path):
    genesis = initialize_chain()
    async with client_for(create_explorer_app()) as api:
        disabled = await api.get("/api/v1/mempool")
        assert (
            disabled.status_code == 503
            and disabled.json()["error"] == "mempool_disabled"
        )
        assert "chain_bytes" not in (await api.get("/api/v1/status")).json()
    with ExplorerIndex(tmp_path / "data.sqlite3") as index:
        index.backfill()
        pool = metrics.Mempool(Chain())
        async with client_for(
            create_explorer_app(index=index, mempool=pool)
        ) as api:
            status = (await api.get("/api/v1/status")).json()
            assert status["capabilities"]["mempool"]
            assert status["chain_bytes"] == len(genesis.serialize()) == 331
            assert (await api.get("/api/v1/blocks")).json()["items"][0][
                "chain_bytes"
            ] == 331
            assert (await api.get("/api/v1/blocks/0")).json()["block"][
                "chain_bytes"
            ] == 331
            assert (await api.get("/api/v1/stats")).json()["stats"][
                "chain_bytes"
            ] == 331
            pool.snapshot = metrics.Snapshot(int(time.time()), "f" * 64, ())
            assert (await api.get("/api/v1/mempool")).status_code == 503
            pool.snapshot = metrics.Snapshot(int(time.time()), genesis.id, ())
            resp = await api.get("/api/v1/mempool")
            assert resp.headers["cache-control"] == "no-store"
            assert resp.json()["pending_count"] == 0


async def test_website_feed_is_allowlisted_and_read_only(tmp_path):
    genesis = initialize_chain()
    pool = metrics.Mempool(Chain())
    with ExplorerIndex(tmp_path / "index #1.sqlite3") as index:
        follower = ExplorerIndexer(index)
        async with client_for(create_feed_app(index, follower, pool)) as api:
            assert (await api.get("/chain/status")).status_code == 503
            await follower.run_once()
            assert (await api.get("/chain/mempool")).json() == {
                "available": False
            }
            tx = payment()
            pool.snapshot = metrics.Snapshot(
                int(time.time()),
                genesis.id,
                (metrics.Payment(tx.id, str(tx.value), str(tx.fee)),),
            )
            status = (await api.get("/chain/status")).json()
            assert (
                status["network"] == Config.NETWORK
                and status["chain_id"] == Config.CHAIN_ID
            )
            assert status["tip_id"] == status["genesis_id"] == genesis.id
            assert (
                status["chain_bytes"] == 331 and status["pending_count"] == 1
            )
            assert status["last_received"] == follower.last_success
            pending = (await api.get("/chain/mempool")).json()
            assert pending["items"] == [
                {"id": tx.id, "amount": str(tx.value), "fee": "8"}
            ]
            page = (await api.get("/chain/blocks?before=1")).json()
            block = page["items"][0]
            assert block["bits"] == int.from_bytes(genesis.bits, "big")
            for ref in ("0", genesis.id):
                assert (await api.get("/chain/blocks/" + ref)).json()[
                    "block"
                ] == block
            item = (
                await api.get("/chain/blocks/0/transactions?start=0")
            ).json()["items"][0]
            assert item["kind"] == "genesis"
            assert set(item) == set(
                "position height kind fee amount id".split()
            )
            assert (
                await api.get("/chain/transactions/" + item["id"])
            ).json() == item
            assert (await api.get("/chain/transactions")).json()["items"] == [
                item
            ]
            raw = json.dumps([page, pending, item, status])
            for private in (
                tx.to_address,
                tx.from_address,
                genesis.miner,
                tx.unlock_sig.hex(),
                "miner",
                "from_address",
                "signature",
            ):
                assert private not in raw
            for path in (
                "/api/v1/blocks",
                "/docs",
                "/openapi.json",
                "/v1/status",
                "/chain/addresses",
                "/chain/mempool?raw=1",
                "/chain/blocks?before=-1",
                "/chain/blocks/0/transactions?start=65535",
            ):
                assert (await api.get(path)).status_code == 404
            assert (await api.post("/chain/transactions")).status_code == 405
            follower.last_error = ValueError("private data")
            assert (await api.get("/chain/status")).status_code == 503


async def test_background_poll_is_shared_and_failure_is_not_empty(monkeypatch):
    genesis = initialize_chain()
    result = metrics.Snapshot(int(time.time()), genesis.id, ())
    reader = MagicMock(side_effect=[result, redis.ConnectionError("hidden")])
    monkeypatch.setattr(metrics, "sample", reader)
    monkeypatch.setattr(metrics, "SAMPLE_INTERVAL", 0.3)
    pool = metrics.Mempool(Chain())
    await pool.start()
    try:
        for _ in range(100):
            if pool.snapshot:
                break
            await asyncio.sleep(0.01)
        assert pool.snapshot is result
        async with client_for(create_explorer_app(mempool=pool)) as api:
            requests = [api.get("/api/v1/mempool") for _ in range(5)]
            assert all(
                r.status_code == 200 for r in await asyncio.gather(*requests)
            )
            assert reader.call_count == 1
            for _ in range(100):
                if pool.snapshot is None:
                    break
                await asyncio.sleep(0.01)
            unavailable = await api.get("/api/v1/mempool")
            assert unavailable.status_code == 503
            assert "hidden" not in unavailable.text
    finally:
        await pool.stop()
    assert pool.snapshot is None


def test_flags_opt_in_explicitly():
    for command in ["node", "mine"]:
        opts = ["--address", WALLET_1["address"]] if command == "mine" else []
        default = build_parser().parse_args([command, *opts])
        assert not default.explorer_mempool and not default.explorer_feed_only
        args = build_parser().parse_args(
            [
                command,
                *opts,
                "--explorer-index",
                "--explorer-mempool",
                "--explorer-feed-only",
            ]
        )
        service = _explorer_api_for_args(args, SimpleNamespace(chain=Chain()))
        assert service.mempool and service.index_enabled and service.feed_only
    for opts in [
        ["--no-explorer-api", "--explorer-mempool"],
        ["--explorer-feed-only"],
    ]:
        with pytest.raises(SystemExit):
            cli(["node", *opts])


def test_sample_rejects_change_of_tip(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(metrics.redis, "Redis", lambda **kwargs: client)
    client.__enter__.return_value.scan.return_value = (0, [])
    client.__enter__.return_value.dbsize.return_value = 0
    chain = MagicMock(tip=42)
    chain.get_applied_block_id.side_effect = ["a" * 64, "b" * 64]
    chain.get_block_height.return_value = 42
    with pytest.raises(metrics.PoolUnavailable):
        metrics.sample(chain)


async def test_feed_flag_fails_closed_before_start_and_after_stop(tmp_path):
    service = _explorer_api_for_args(
        build_parser().parse_args(
            [
                "node",
                "--explorer-index",
                "--explorer-feed-only",
                "--explorer-db",
                str(tmp_path / "db"),
            ]
        ),
        SimpleNamespace(chain=Chain()),
    )
    for _ in range(2):
        async with client_for(service.app) as api:
            assert (await api.get("/api/v1/status")).status_code == 404
            assert (await api.get("/openapi.json")).status_code == 404
            assert (await api.get("/chain/status")).status_code == 503
        await service._prepare_index()
        await service.stop()
