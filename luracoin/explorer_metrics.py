"""Protocol-sized blocks and bounded, read-only local mempool snapshots."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import time
from typing import Optional

import redis

from luracoin.blocks import BLOCK_HEADER_SIZE
from luracoin.config import Config
from luracoin.exceptions import TransactionNotValid
from luracoin.transactions import Transaction

POOL_LIMIT = 128
SCAN_LIMIT = 2048
SAMPLE_INTERVAL = 5
MAX_AGE = 45


def serialized_bytes(blocks: int, transactions: int) -> int:
    """Canonical wire bytes. Both counts include genesis and all rewards."""
    return (
        blocks * BLOCK_HEADER_SIZE + transactions * Config.TRANSACTION_LENGTH
    )


class PoolUnavailable(Exception):
    """The node could not produce a bounded, coherent sample."""


@dataclass(frozen=True)
class Payment:
    id: str
    amount: str
    fee: str

    def public(self):
        return {"id": self.id, "amount": self.amount, "fee": self.fee}


@dataclass(frozen=True)
class Snapshot:
    sampled_at: int
    tip_id: str
    payments: tuple[Payment, ...]

    def public(self):
        return {
            "available": True,
            "tip_id": self.tip_id,
            "sampled_at": self.sampled_at,
            "pending_count": len(self.payments),
            "items": [p.public() for p in self.payments[:POOL_LIMIT]],
        }


def pool_items(client, *, confirmed=None) -> list[Payment]:
    """Read a dedicated Redis DB. Never return raw transactions."""
    if client.dbsize() > 2 * SCAN_LIMIT:
        raise PoolUnavailable()
    deadline = time.monotonic() + 2
    keys = set()
    cursor = 0
    for _ in range(128):
        cursor, batch = client.scan(cursor, match=b"?" * 64, count=128)
        keys.update(k for k in batch if re.fullmatch(b"[a-f0-9]{64}", k))
        if len(keys) > SCAN_LIMIT or time.monotonic() > deadline:
            raise PoolUnavailable()
        if not cursor:
            break
    else:
        raise PoolUnavailable()
    payments = []
    ordered = sorted(keys)
    for start in range(0, len(ordered), 128):
        if time.monotonic() > deadline:
            raise PoolUnavailable()
        batch = ordered[start : start + 128]
        with client.pipeline(transaction=False) as pipe:
            for key in batch:
                # Read one extra byte to reject oversized values.
                pipe.getrange(key, 0, Config.TRANSACTION_LENGTH)
            values = pipe.execute()
        candidates = []
        for key, raw in zip(batch, values, strict=True):
            if not raw:
                continue  # Disappeared between SCAN and GETRANGE.
            if len(raw) != Config.TRANSACTION_LENGTH:
                raise PoolUnavailable()
            tx = Transaction().deserialize(raw)
            if (
                tx.is_coinbase
                or tx.chain != Config.CHAIN_ID
                or tx.id.encode("ascii") != key
                or not tx.validate_fields()
            ):
                raise PoolUnavailable()
            candidates.append(tx)
        # A competing confirmation can remove the nonce reservation before
        # deleting its old payload. Such an orphan is no longer pending.
        with client.pipeline(transaction=False) as pipe:
            for tx in candidates:
                pipe.getrange(tx.mempool_nonce_key, 0, 64)
            claims = pipe.execute()
        for tx, claim in zip(candidates, claims, strict=True):
            if claim != tx.id.encode("ascii"):
                continue
            if confirmed is None or not confirmed(tx.id):
                payments.append(Payment(tx.id, str(tx.value), str(tx.fee)))
    if time.monotonic() > deadline:
        raise PoolUnavailable()
    return sorted(payments, key=lambda x: (-int(x.fee), x.id))


def committed_tip(chain) -> Optional[str]:
    # Read the committed marker and verify the corresponding chainstate
    # mapping. Sampling should not deserialize a large tip every five seconds.
    height = chain.tip
    digest = chain.get_applied_block_id(height)
    if digest and chain.get_block_height(digest) == height:
        return digest
    return None


def sample(chain) -> Snapshot:
    """A sample is local and best-effort. Never mix two different tips."""
    if chain.get_block_file_number(0) is None:
        raise PoolUnavailable()
    digest = committed_tip(chain)
    if not digest:
        raise PoolUnavailable()
    try:
        with redis.Redis(
            **Config.redis_options(),
            socket_timeout=1,
            socket_connect_timeout=1,
        ) as client:
            items = pool_items(
                client,
                confirmed=lambda txid: chain.get_transaction_location(txid)
                is not None,
            )
    except (redis.RedisError, ValueError, TransactionNotValid, OSError) as exc:
        raise PoolUnavailable() from exc
    if committed_tip(chain) != digest:
        raise PoolUnavailable()
    return Snapshot(int(time.time()), digest, tuple(items))


class Mempool:
    """A single background reader per node, independent of HTTP traffic."""

    def __init__(self, chain):
        self.chain = chain
        self.snapshot: Optional[Snapshot] = None
        self._stop = asyncio.Event()
        self._task = None

    def current(self, tip_id) -> Optional[Snapshot]:
        snapshot = self.snapshot
        if (
            snapshot
            and snapshot.tip_id == tip_id
            and 0 <= time.time() - snapshot.sampled_at < MAX_AGE
        ):
            return snapshot
        return None

    async def start(self):
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._run())

    async def _run(self):
        while not self._stop.is_set():
            try:
                self.snapshot = await asyncio.to_thread(sample, self.chain)
            except Exception:
                # Redis, a partial block or a malformed entry must never
                # stop the node or be reported as an empty pool.
                self.snapshot = None
            try:
                await asyncio.wait_for(self._stop.wait(), SAMPLE_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        self._stop.set()
        if self._task:
            await self._task
        self.snapshot = self._task = None
