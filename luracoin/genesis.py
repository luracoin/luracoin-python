"""Network-specific genesis manifests.

The historical address below is present in public test fixtures and its key is
therefore not secret.  It is retained only for testnet/devnet compatibility;
there is no built-in public mainnet. An operator can explicitly pin a
separate, private educational mainnet using its own genesis and block ID.
"""

from __future__ import annotations

import json
import os
import warnings
from pathlib import Path

from luracoin.config import Config
from luracoin.exceptions import BlockNotValidError
from luracoin.transactions import Transaction
from luracoin.wallet import is_valid_address

GENESIS_ADDRESS = "LM6jpRVE2TYoZKc1onms6d6N9rXh16r38N"
GENESIS_TIMESTAMP = 1_623_168_442

# These nonces and ids were mined over Block._canonical_hash_bytes. They are
# fixed consensus vectors, not values to regenerate at node startup.
GENESIS_MANIFESTS = {
    "testnet": {
        "chain_id": 1,
        "address": GENESIS_ADDRESS,
        "timestamp": GENESIS_TIMESTAMP,
        "nonce": 14_121_310,
        "id": (
            "0000009e2bcc8e56cee8b5e0fbdac9ed"
            "c04513542af5c5791ea6165179c468bf"
        ),
    },
    "devnet": {
        "chain_id": 2,
        "address": GENESIS_ADDRESS,
        "timestamp": GENESIS_TIMESTAMP,
        "nonce": 11_943_016,
        "id": (
            "00000033e4111007fd85423c7a527595"
            "e8efefe158a1250db62a32870857ef91"
        ),
    },
}

_warned_networks = set()


def private_genesis_id() -> bytes:
    """Return the operator's independent pin for a private mainnet."""
    pin = os.environ.get("LURACOIN_GENESIS_ID", "")
    if len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
        raise ValueError("Expected a lowercase 32-byte genesis ID")
    return bytes.fromhex(pin)


def _private_manifest(path: str) -> dict:
    try:
        with Path(path).open("rb") as stream:
            data = stream.read(4097)
        if len(data) > 4096:
            raise ValueError("Genesis manifest is too large")
        manifest = json.loads(data)
        if (
            not isinstance(manifest, dict)
            or set(manifest)
            != {"chain_id", "address", "timestamp", "nonce", "id"}
            or any(
                type(manifest[key]) is not int
                or not 0 <= manifest[key] <= 0xFFFFFFFF
                for key in ("chain_id", "timestamp", "nonce")
            )
            or manifest["chain_id"] != 0
            or manifest["address"] == GENESIS_ADDRESS
            or not is_valid_address(manifest["address"])
            or manifest["id"] != private_genesis_id().hex()
        ):
            raise ValueError("Unexpected private genesis fields or pin")
    except (OSError, ValueError, RecursionError) as exc:
        raise BlockNotValidError("Invalid private mainnet genesis") from exc
    return manifest


def _active_manifest() -> dict:
    manifest = GENESIS_MANIFESTS.get(Config.NETWORK)
    if Config.NETWORK == "mainnet" and os.getenv("LURACOIN_PRIVATE_GENESIS"):
        manifest = _private_manifest(os.environ["LURACOIN_PRIVATE_GENESIS"])
    if manifest is None:
        raise BlockNotValidError(
            "Mainnet genesis is intentionally undefined by default. "
            "For a private chain see docs/PRIVATE_MAINNET.md."
        )
    if Config.CHAIN_ID != manifest["chain_id"]:
        raise BlockNotValidError(
            "Configured network and chain id are inconsistent."
        )
    if Config.NETWORK == "mainnet":
        return manifest
    if Config.NETWORK not in _warned_networks:
        warnings.warn(
            "The development genesis address has a publicly known key; "
            "never use this manifest for assets of value.",
            RuntimeWarning,
            stacklevel=2,
        )
        _warned_networks.add(Config.NETWORK)
    return manifest


def genesis_template(
    *, chain_id: int, address: str, timestamp: int, nonce: int
):
    """Construct the single canonical height-zero coinbase and header."""
    from luracoin.blocks import Block

    coinbase = Transaction(
        chain=chain_id,
        nonce=0,
        fee=0,
        value=Config.COINS_TO_FORGE,
        from_address="0" * 34,
        to_address=address,
        unlock_sig=Config.COINBASE_UNLOCK_SIGNATURE,
    )
    return Block(
        version=1,
        height=0,
        miner=address,
        prev_block_hash="0" * 64,
        timestamp=timestamp,
        bits=Config.STARTING_DIFFICULTY,
        nonce=nonce,
        txns=[coinbase],
    )


def build_genesis_block():
    """Rebuild and verify the active manifest before using any chain data."""
    manifest = _active_manifest()
    block = genesis_template(
        chain_id=manifest["chain_id"],
        address=manifest["address"],
        timestamp=manifest["timestamp"],
        nonce=manifest["nonce"],
    )
    if block.id != manifest["id"] or not block.is_valid_proof():
        raise BlockNotValidError("Genesis manifest is internally invalid.")
    return block


def validate_genesis_manifest(block) -> None:
    """Reject any height-zero block that differs from the active manifest."""
    if block.serialize() != build_genesis_block().serialize():
        raise BlockNotValidError(
            "Block does not match the active genesis manifest."
        )


def initialize_chain():
    """Persist the canonical genesis once, or verify the existing one."""
    from luracoin.blocks import Block

    genesis = build_genesis_block()
    existing = Block.get(0)
    if existing is not None:
        existing._validate_or_raise(check_state=False)
        return existing

    genesis.save()
    return genesis
