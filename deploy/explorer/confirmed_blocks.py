"""Publish canonical, confirmed blocks for an explicitly public explorer.

Run separately from the HTTP server. The only output to serve is chain/raw.
The source is a trusted, local, append-only index and its block files.
"""

import argparse
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from luracoin.blocks import Block
from luracoin.config import Config
from luracoin.transactions import is_valid_unlocking_script


def record(folder, number, offset):
    """Read exactly one framed block. Never copy a file or an unindexed tail."""
    while True:
        path = folder / f"blk{number:06d}.dat"
        with path.open("rb") as source:
            source.seek(offset)
            prefix = source.read(4)
            if not prefix and offset and source.tell() == source.seek(0, 2):
                number, offset = number + 1, 0
                continue
            size = int.from_bytes(prefix, "little")
            if (
                len(prefix) != 4
                or not 331 <= size <= Config.MAX_BLOCK_SERIALIZED_SIZE
            ):
                raise ValueError("Invalid block framing")
            raw = source.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete block")
            return raw, number, source.tell()


def verify(raw, height, digest, previous, state):
    block = Block().deserialize(raw)
    if (
        block.height != height
        or block.id != digest
        or block.prev_block_hash != previous
        or block.serialize() != raw
        or not block.is_valid_proof()
    ):
        raise ValueError("Block does not match the confirmed index")
    block._validate_fields()
    block._validate_coinbase()
    if block.txns[0].unlock_sig != bytes(128):
        raise ValueError("Invalid reward padding")
    for tx in block.txns[1:]:
        proof = tx.unlock_sig
        if (
            tx.chain != Config.CHAIN_ID
            or tx.is_coinbase
            or len(proof) != 128
            or not is_valid_unlocking_script(
                proof, tx.serialize(to_sign=True), tx.from_address
            )
        ):
            raise ValueError("Invalid payment proof")
        # Fail before publication on a repeated ECDSA r for a signer.
        key = hashlib.sha256(proof[:96]).digest()
        state.execute("INSERT INTO signers VALUES(?)", (key,))


def publish(folder, digest, raw):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid block identifier")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
        try:
            out.write(raw)
            out.flush()
            os.fchmod(out.fileno(), 0o644)
            os.fsync(out.fileno())
            os.replace(out.name, folder / digest)
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(out.name).unlink(missing_ok=True)


def export(blocks, index, output, genesis, limit=1000):
    """Resume after the last published record, even across file rotations."""
    public = output / "chain" / "raw"
    public.mkdir(parents=True, exist_ok=True)
    private = output / "state"
    private.mkdir(mode=0o700, exist_ok=True)
    uri = index.resolve().as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True)) as src,
        closing(sqlite3.connect(private / "progress.sqlite")) as state,
    ):
        src.execute("PRAGMA query_only=ON")
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("BEGIN")
        if src.execute("SELECT id FROM blocks WHERE height=0").fetchone() != (
            genesis,
        ):
            raise ValueError("Unpinned genesis")
        state.executescript("""
            CREATE TABLE IF NOT EXISTS cursor(
              singleton INTEGER PRIMARY KEY CHECK(singleton=1), height INTEGER,
              id TEXT, number INTEGER, offset INTEGER
            );
            CREATE TABLE IF NOT EXISTS signers(key BLOB PRIMARY KEY);
        """)
        row = state.execute(
            "SELECT height,id,number,offset FROM cursor"
        ).fetchone()
        height, previous, number, offset = row or (-1, "0" * 64, 0, 0)
        if row and (
            src.execute(
                "SELECT id FROM blocks WHERE height=?", (height,)
            ).fetchone()
            != (previous,)
            or not (public / previous).is_file()
        ):
            raise ValueError(
                "Checkpoint changed. Rebuild in a fresh directory."
            )
        results = src.execute(
            "SELECT height,id FROM blocks WHERE height>? ORDER BY height LIMIT ?",
            (height, limit),
        )
        for h, digest in results:
            if h != height + 1:
                raise ValueError("Noncontiguous index")
            raw, number, offset = record(blocks, number, offset)
            with state:
                verify(raw, h, digest, previous, state)
                state.execute(
                    "INSERT OR REPLACE INTO cursor VALUES(1,?,?,?,?)",
                    (h, digest, number, offset),
                )
                publish(public, digest, raw)
            height, previous = h, digest
        return height


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("blocks", "index", "output", "genesis-id-file"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    pin = args.genesis_id_file.read_text(encoding="ascii").strip()
    if not re.fullmatch("[0-9a-f]{64}", pin):
        parser.error("Expected a lowercase genesis ID")
    print(
        "Published through height",
        export(args.blocks, args.index, args.output, pin),
    )
