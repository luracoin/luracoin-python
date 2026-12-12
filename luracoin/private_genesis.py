"""One-off ceremony for the first node of an educational private mainnet."""

import argparse
import json
import time
from pathlib import Path

from luracoin.genesis import GENESIS_ADDRESS, genesis_template
from luracoin.pow import proof_of_work
from luracoin.wallet import is_valid_address


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True, help="New public address")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if not is_valid_address(args.address) or args.address == GENESIS_ADDRESS:
        parser.error("Use a fresh Luracoin reward address.")
    if args.output.exists() or args.output.is_symlink():
        parser.error("Refusing to overwrite an existing genesis.")
    block = genesis_template(
        chain_id=0, address=args.address, timestamp=int(time.time()), nonce=0
    )
    if proof_of_work(block) == -1 or not block.is_valid_proof():
        raise SystemExit("No valid proof found. Retry with a fresh timestamp.")
    manifest = {
        "chain_id": 0,
        "address": block.miner,
        "timestamp": block.timestamp,
        "nonce": block.nonce,
        "id": block.id,
    }
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, indent=2)
        stream.write("\n")
    print(f"LURACOIN_GENESIS_ID={block.id}")


if __name__ == "__main__":
    main()
