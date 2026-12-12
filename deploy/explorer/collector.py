#!/usr/bin/env python3
"""Sign public block summaries from the local, read-only Explorer API."""

import argparse
import base64
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

MAX_RESPONSE = 16_384
MAX_RECORD = 2_048
MAX_HEIGHT = 2**32 - 1
BATCH_SIZE = 64
POLL_SECONDS = 15
HEARTBEAT_SECONDS = 60
ZERO_HASH = "0" * 64


def require(condition):
    if not condition:
        raise ValueError("Invalid explorer state")


def uint(value, low=0, high=MAX_HEIGHT):
    require(type(value) is int and low <= value <= high)
    return value


def hex_text(value, digits=64):
    require(
        type(value) is str and re.fullmatch(r"[0-9a-f]{%d}" % digits, value)
    )
    return value


def compact(data):
    return json.dumps(data, separators=(",", ":"), allow_nan=False).encode(
        "ascii"
    )


def unique_fields(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result))
    return result


def decode(raw):
    result = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    require(type(result) is dict)
    return result


def read_local(path):
    """Direct loopback TCP. Neither environment proxies nor redirects apply."""
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=5)
    try:
        conn.request(
            "GET", "/api/v1/" + path, headers={"Accept": "application/json"}
        )
        with conn.getresponse() as response:
            require(response.status == 200)
            require(response.length is None or response.length <= MAX_RESPONSE)
            raw = response.read(MAX_RESPONSE + 1)
            require(len(raw) <= MAX_RESPONSE and response.length in (0, None))
            return decode(raw)
    finally:
        conn.close()


def read_status():
    data = read_local("status")
    require(data["network"] == "mainnet" and uint(data["chain_id"]) == 0)
    require(uint(data["api_version"]) == 1 and data["initialized"] is True)
    require(data["ready"] is True and data["syncing"] is False)
    return uint(data["height"]), hex_text(data["tip_id"])


def read_block(height):
    data = read_local(f"blocks/{uint(height)}")
    require(data["network"] == "mainnet")
    block = data["block"]
    require(uint(block["height"]) == height)
    reward = block["reward"]
    require(type(reward) is str and re.fullmatch(r"[1-9][0-9]{0,19}", reward))
    require(int(reward) < 2**64)
    # Construct a fresh allowlist. In particular do not export the miner,
    # transaction data, or any extra fields introduced in future API versions.
    return {
        "height": height,
        "id": hex_text(block["id"]),
        "prev_block_hash": hex_text(block["prev_block_hash"]),
        "timestamp": uint(block["timestamp"]),
        "bits": uint(int(hex_text(block["bits"], 8), 16), 1),
        "transaction_count": uint(block["transaction_count"], 1, 65_535),
        "reward": reward,
    }


def signed_record(key, data):
    payload = compact(data)
    return compact(
        {
            "payload": base64.b64encode(payload).decode("ascii"),
            "signature": base64.b64encode(key.sign(payload)).decode("ascii"),
        }
    )


def publish(path, raw, *, replace=False):
    """Fsync before publishing. A block can never replace an existing file."""
    require(len(raw) <= MAX_RECORD)
    tmp = tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".pending-", delete=False
    )
    try:
        with tmp:
            tmp.write(raw)
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o640)
            os.fsync(tmp.fileno())
        if replace:
            os.replace(tmp.name, path)
        else:
            os.link(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class Collector:
    def __init__(self, outbox, genesis, key):
        self.outbox = outbox
        self.key = key
        self.identity = {
            "network": "mainnet",
            "chain_id": 0,
            "genesis_id": hex_text(genesis),
        }
        self.heartbeat = outbox / "heartbeat.json"
        self.last_sent = None
        self.latest = None
        self.checked = False
        self.restore()

    def path(self, height):
        return self.outbox / f"{uint(height):020d}.json"

    def verified(self, path):
        require(stat.S_ISREG(path.lstat().st_mode))
        with path.open("rb") as stream:
            raw = stream.read(MAX_RECORD + 1)
        require(len(raw) <= MAX_RECORD)
        envelope = decode(raw)
        payload = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        self.key.public_key().verify(signature, payload)
        data = decode(payload)
        for field, value in self.identity.items():
            require(type(data[field]) is type(value) and data[field] == value)
        return data

    def restore(self):
        # A single metadata scan detects holes. Only read the signed anchors,
        # never replay all historic HTTP requests or load all files in memory.
        count, highest = 0, -1
        with os.scandir(self.outbox) as entries:
            for entry in entries:
                if re.fullmatch(r"[0-9]{20}\.json", entry.name):
                    require(entry.is_file(follow_symlinks=False))
                    highest = max(highest, uint(int(entry.name[:20])))
                    count += 1
        require(count == highest + 1)
        if count:
            first = self.verified(self.path(0))["block"]
            require(first["id"] == self.identity["genesis_id"])
            require(
                first["prev_block_hash"] == ZERO_HASH
                and uint(first["height"]) == 0
            )
            self.latest = self.verified(self.path(highest))["block"]
            require(uint(self.latest["height"]) == highest)
        if os.path.lexists(self.heartbeat):
            beat = self.verified(self.heartbeat)
            height = uint(beat["height"])
            require(height <= highest)
            require(
                self.verified(self.path(height))["block"]["id"]
                == beat["tip_id"]
            )
            self.last_sent = uint(beat["sent_at"])

    def poll(self):
        """Return True when another bounded catch-up batch is needed."""
        target, tip = read_status()
        last = self.latest["height"] if self.latest else -1
        require(target >= last)
        if not self.checked and self.latest:
            require(read_block(0) == self.verified(self.path(0))["block"])
            require(read_block(last) == self.latest)
        self.checked = True
        if target == last:
            require(self.latest["id"] == tip)

        pending = []
        previous = self.latest
        for height in range(last + 1, min(last + BATCH_SIZE, target) + 1):
            block = read_block(height)
            if previous is None:
                require(block["id"] == self.identity["genesis_id"])
                require(block["prev_block_hash"] == ZERO_HASH)
            else:
                require(block["prev_block_hash"] == previous["id"])
                require(block["timestamp"] > previous["timestamp"])
            if height == target:
                require(block["id"] == tip)
            pending.append(block)
            previous = block

        for block in pending:
            raw = signed_record(self.key, {**self.identity, "block": block})
            publish(self.path(block["height"]), raw)
            self.latest = block
        if self.latest["height"] < target:
            return True

        now = int(time.time())
        if self.last_sent is None or now - self.last_sent >= HEARTBEAT_SECONDS:
            # Do not advertise a stale tip after backfilling several blocks.
            if pending and read_status() != (target, tip):
                return True
            data = {
                **self.identity,
                "height": target,
                "tip_id": tip,
                "sent_at": now,
            }
            publish(
                self.heartbeat, signed_record(self.key, data), replace=True
            )
            self.last_sent = now
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox", type=Path, required=True)
    parser.add_argument("--genesis", required=True)
    parser.add_argument("--key", type=Path, required=True)
    args = parser.parse_args()
    try:
        with args.key.open("rb") as stream:
            key = Ed25519PrivateKey.from_private_bytes(stream.read(33))
        collector = Collector(args.outbox, args.genesis, key)
    except Exception:
        sys.exit("Collector initialization failed")
    while True:
        try:
            if collector.poll():
                continue
        except Exception:
            # Exceptions can contain file paths, server headers or data.
            print(
                "Collector could not verify or store this update",
                file=sys.stderr,
            )
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
