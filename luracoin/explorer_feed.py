"""Website feed with an explicit allowlist of public columns."""

from __future__ import annotations

import re
import sqlite3

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

PAGE = 20
BLOCK = (
    "height,id,prev_block_hash,timestamp,bits,transaction_count,"
    "reward,version,nonce,size_bytes,chain_bytes"
)
TX = (
    "id,block_height AS height,tx_index AS position,"
    "CASE WHEN tx_index>0 THEN 'transfer' WHEN block_height=0 "
    "THEN 'genesis' ELSE 'reward' END AS kind,value AS amount,fee"
)


def _height(text):
    return (
        bool(re.fullmatch("0|[1-9][0-9]{0,9}", text))
        and int(text) <= 0xFFFFFFFF
    )


def _digest(text):
    return bool(re.fullmatch("[a-f0-9]{64}", text))


def _block(row):
    summary = dict(row)
    summary["bits"] = int(summary["bits"], 16)
    return summary


def _read(db, path, query, *, network, chain_id, last_success, pool):
    if path in ("status", "mempool") and not query:
        tip = db.execute(
            "SELECT height,id AS tip_id,chain_bytes,"
            "(SELECT id FROM blocks WHERE height=0) AS genesis_id "
            "FROM blocks ORDER BY height DESC LIMIT 1"
        ).fetchone()
        if tip is None:
            return None
        sample = pool.current(tip["tip_id"]) if pool else None
        if path == "mempool":
            return sample.public() if sample else {"available": False}
        return dict(
            tip,
            network=network,
            chain_id=chain_id,
            last_received=last_success,
            pending_count=len(sample.payments) if sample else None,
            sampled_at=sample.sampled_at if sample else None,
        )
    if path == "blocks":
        before = query.removeprefix("before=")
        if query and (not query.startswith("before=") or not _height(before)):
            return None
        rows = db.execute(
            f"SELECT {BLOCK} FROM blocks WHERE height<? "
            "ORDER BY height DESC LIMIT ?",
            (int(before) if query else 2**32, PAGE),
        )
        return {"items": [_block(row) for row in rows]}
    if path == "transactions" and not query:
        rows = db.execute(
            f"SELECT {TX} FROM transactions "
            "ORDER BY block_height DESC,tx_index DESC LIMIT ?",
            (PAGE,),
        )
        return {"items": [dict(row) for row in rows]}
    parts = path.split("/")
    if len(parts) == 3 and parts[0] == "blocks" and parts[2] == "transactions":
        start = query.removeprefix("start=")
        if not _height(parts[1]) or (
            query
            and (
                not query.startswith("start=")
                or not _height(start)
                or int(start) > 65534
            )
        ):
            return None
        rows = db.execute(
            f"SELECT {TX} FROM transactions WHERE block_height=? "
            "AND tx_index>=? ORDER BY tx_index LIMIT ?",
            (int(parts[1]), int(start or 0), PAGE),
        )
        return {"items": [dict(row) for row in rows]}
    if len(parts) != 2 or query:
        return None
    kind, ref = parts
    if kind == "transactions" and _digest(ref):
        row = db.execute(
            f"SELECT {TX} FROM transactions WHERE id=?", (ref,)
        ).fetchone()
        return dict(row) if row else None
    if kind == "blocks" and (_height(ref) or _digest(ref)):
        field = "height" if _height(ref) else "id"
        row = db.execute(
            f"SELECT {BLOCK} FROM blocks WHERE {field}=?", (ref,)
        ).fetchone()
        return {"block": _block(row)} if row else None
    return None


def create_feed_app(index, indexer, pool=None):
    """Serve /chain/ using the index and a node-owned snapshot."""
    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["GET"]
    )

    @app.get("/chain/{path:path}")
    def get(path: str, request: Request):
        raw = request.scope["query_string"]
        if len(path) > 128 or len(raw) > 32 or not raw.isascii():
            return JSONResponse({}, status_code=404)
        if (
            indexer is None
            or not indexer.last_success
            or indexer.last_error is not None
        ):
            return JSONResponse({}, status_code=503)
        try:
            with index.reader() as db:
                result = _read(
                    db,
                    path,
                    raw.decode("ascii"),
                    network=index.network,
                    chain_id=index.chain_id,
                    last_success=indexer.last_success,
                    pool=pool,
                )
        except sqlite3.Error:
            return JSONResponse({}, status_code=503)
        if result is None:
            return JSONResponse({}, status_code=404)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    return app
