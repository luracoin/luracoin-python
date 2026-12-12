"""Private mainnet vectors. The synthetic recipient has no wallet or key."""

import json
from unittest.mock import patch

import pytest

from luracoin.chain import Chain
from luracoin.config import Config
from luracoin.exceptions import BlockNotValidError
from luracoin.genesis import (
    GENESIS_ADDRESS,
    build_genesis_block,
    initialize_chain,
    validate_genesis_manifest,
)
from luracoin.network.protocol import (
    CMD_VERSION,
    build_version_payload,
    parse_version_payload,
    payload_is_valid,
)
from luracoin.private_genesis import main

VECTOR = {
    "chain_id": 0,
    "address": "LSeqLnM8EkFiwfuVwt13nN7GzjtXfTGnaL",
    "timestamp": 1_750_000_000,
    "nonce": 5_915_582,
    "id": "000000f517a6c4de697bd48951fc1464b75596d6d5fc4f8f95fbace2dabc3fd2",
}


@pytest.fixture
def private_chain(tmp_path, monkeypatch):
    manifest = tmp_path / "genesis.json"
    manifest.write_text(json.dumps(VECTOR))
    monkeypatch.setattr(Config, "NETWORK", "mainnet")
    monkeypatch.setattr(Config, "CHAIN_ID", 0)
    monkeypatch.setenv("LURACOIN_PRIVATE_GENESIS", str(manifest))
    monkeypatch.setenv("LURACOIN_GENESIS_ID", VECTOR["id"])
    return manifest


def test_private_genesis_is_pinned_and_applied_once(private_chain):
    block = initialize_chain()
    assert block.id == VECTOR["id"]
    assert block.is_valid_proof()
    assert block.txns[0].chain == 0
    assert block.txns[0].value == 10_000_000_000_000
    assert initialize_chain().serialize() == block.serialize()
    assert Chain().get_account(block.miner)["balance"] == Config.COINS_TO_FORGE
    block.txns[0].value -= 1
    with pytest.raises(BlockNotValidError, match="does not match"):
        validate_genesis_manifest(block)


@pytest.mark.parametrize(
    "change",
    [
        {"address": GENESIS_ADDRESS},
        {"address": "not-an-address"},
        {"nonce": -1},
        {"nonce": 1},
        {"chain_id": 1},
        {"chain_id": False},
        {"timestamp": "1750000000"},
        {"timestamp": 2**32},
        {"id": "0" * 64},
        {"unexpected": True},
    ],
)
def test_private_manifest_rejected_before_db_access(private_chain, change):
    private_chain.write_text(json.dumps({**VECTOR, **change}))
    with patch("luracoin.blocks.Block.get") as get:
        with pytest.raises(BlockNotValidError):
            initialize_chain()
        get.assert_not_called()


def test_private_manifest_and_pin_both_required(private_chain, monkeypatch):
    monkeypatch.delenv("LURACOIN_GENESIS_ID")
    with pytest.raises(BlockNotValidError):
        build_genesis_block()
    monkeypatch.setenv("LURACOIN_GENESIS_ID", VECTOR["id"])
    private_chain.unlink()
    with pytest.raises(BlockNotValidError):
        build_genesis_block()


def test_private_handshake_rejects_other_genesis(private_chain):
    payload = build_version_payload(2, 0, VECTOR["timestamp"], 9999)
    assert len(payload) == 50
    assert payload[18:] == bytes.fromhex(VECTOR["id"])
    assert parse_version_payload(payload)["chain_id"] == 0
    assert payload_is_valid(CMD_VERSION, payload)
    assert not payload_is_valid(CMD_VERSION, payload[:18])
    assert not payload_is_valid(CMD_VERSION, payload[:18] + bytes(32))


def test_ceremony_refuses_existing_file_and_development_key(private_chain):
    with pytest.raises(SystemExit):
        main(["--address", VECTOR["address"], "--output", str(private_chain)])
    assert json.loads(private_chain.read_text()) == VECTOR
    private_chain.unlink()
    with pytest.raises(SystemExit):
        main(["--address", GENESIS_ADDRESS, "--output", str(private_chain)])
    assert not private_chain.exists()


def test_ceremony_creates_verified_manifest(private_chain, monkeypatch):
    private_chain.unlink()
    monkeypatch.setattr(
        "luracoin.private_genesis.time.time", lambda: VECTOR["timestamp"]
    )

    def find_proof(block):
        block.nonce = VECTOR["nonce"]
        return block.nonce

    monkeypatch.setattr("luracoin.private_genesis.proof_of_work", find_proof)
    main(["--address", VECTOR["address"], "--output", str(private_chain)])
    assert json.loads(private_chain.read_text()) == VECTOR
    assert build_genesis_block().id == VECTOR["id"]
