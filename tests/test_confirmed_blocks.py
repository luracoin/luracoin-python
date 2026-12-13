import sqlite3

import pytest

from deploy.explorer.confirmed_blocks import export
from luracoin.blocks import Block
from luracoin.config import Config
from luracoin.exceptions import BlockNotValidError
from luracoin.genesis import build_genesis_block
from luracoin.helpers import mining_reward
from luracoin.transactions import Transaction
from tests.constants import WALLET_1, WALLET_2


def payment():
    return Transaction(
        chain=Config.CHAIN_ID,
        nonce=1,
        fee=8,
        value=100,
        from_address=WALLET_1["address"],
        to_address=WALLET_2["address"],
    ).sign(bytes.fromhex(WALLET_1["private_key"]))


def next_block(tip, tx):
    reward = Transaction(
        chain=Config.CHAIN_ID,
        nonce=tip.height + 1,
        fee=0,
        value=mining_reward(tip.height + 1) + tx.fee,
        from_address="0" * 34,
        to_address=tip.miner,
        unlock_sig=Config.COINBASE_UNLOCK_SIGNATURE,
    )
    block = Block(
        height=tip.height + 1,
        version=1,
        prev_block_hash=tip.id,
        timestamp=tip.timestamp + 1,
        bits=bytes.fromhex("207fffff"),
        miner=tip.miner,
        nonce=0,
        txns=[reward, tx],
    )
    while not block.is_valid_proof():
        block.nonce += 1
    return block


def frame(b):
    wire = b.serialize()
    return len(wire).to_bytes(4, "little") + wire


def test_confirmed_export_resume_rotate_and_reject_duplicate_signature(
    tmp_path,
):
    genesis = build_genesis_block()
    b = next_block(genesis, payment())
    duplicate = next_block(b, payment())
    idx = tmp_path / "index.sqlite"
    with sqlite3.connect(idx) as db:
        db.execute("create table blocks(height integer primary key,id text)")
        db.executemany(
            "insert into blocks values(?,?)", [(0, genesis.id), (1, b.id)]
        )
    (tmp_path / "blk000000.dat").write_bytes(frame(genesis))
    (tmp_path / "blk000001.dat").write_bytes(frame(b) + frame(duplicate))
    dest = tmp_path / "published"
    args = (tmp_path, idx, dest, genesis.id)
    directory = dest / "chain" / "raw"
    assert export(*args, limit=1) == 0
    assert (directory / genesis.id).read_bytes() == genesis.serialize()
    assert export(*args) == export(*args) == 1
    assert (directory / b.id).read_bytes() == b.serialize()
    assert len(list(directory.iterdir())) == 2
    with sqlite3.connect(idx) as db:
        db.execute("insert into blocks values(2,?)", (duplicate.id,))
    with pytest.raises(sqlite3.IntegrityError):
        export(*args)
    assert not (directory / duplicate.id).exists()
    with sqlite3.connect(idx) as db:
        db.execute("update blocks set id='changed' where height=1")
    with pytest.raises(ValueError, match="Checkpoint"):
        export(*args)


def test_confirmed_export_rejects_bad_pin_tampering_and_incomplete_data(
    tmp_path,
):
    genesis = build_genesis_block()
    dbfile = tmp_path / "index.sqlite"
    with sqlite3.connect(dbfile) as db:
        db.execute("create table blocks(height integer primary key,id text)")
        db.execute("insert into blocks values(0,?)", (genesis.id,))
    dest = tmp_path / "published"
    with pytest.raises(ValueError, match="genesis"):
        export(tmp_path, dbfile, dest, "0" * 64)
    data = frame(genesis)
    for payload in (data[:-1], data[:12] + bytes([data[12] ^ 1]) + data[13:]):
        (tmp_path / "blk000000.dat").write_bytes(payload)
        with pytest.raises((ValueError, BlockNotValidError)):
            export(tmp_path, dbfile, dest, genesis.id)
        assert not list((dest / "chain" / "raw").iterdir())
