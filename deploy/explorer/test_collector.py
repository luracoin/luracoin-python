"""Synthetic, offline checks for the stand-alone block collector."""

import base64
import http.client
from io import BytesIO
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, call, patch

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
except ModuleNotFoundError:
    raise unittest.SkipTest("The deployment environment requires cryptography")

if __package__:
    from . import collector
else:
    import collector


GENESIS = f"{1:064x}"
NOW = 1_800_000_000
IDENTITY = {"network": "mainnet", "chain_id": 0, "genesis_id": GENESIS}


def block(height):
    return {
        "height": height,
        "id": f"{height + 1:064x}",
        "prev_block_hash": f"{height:064x}",
        "timestamp": NOW - 1000 + height,
        "bits": "1dffffff",
        "transaction_count": 1,
        "reward": "5000000000" if height else "10000000000000",
        "miner": "must stay local",
        "extra": {"transport": "must stay local"},
    }


class CollectorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.outbox = Path(temp.name)
        self.key = Ed25519PrivateKey.generate()
        self.blocks = [block(0), block(1)]
        self.status = {
            "network": "mainnet",
            "chain_id": 0,
            "api_version": 1,
            "initialized": True,
            "ready": True,
            "syncing": False,
            "height": 1,
            "tip_id": self.blocks[1]["id"],
            "data_dir": "must stay local",
        }
        source = patch.object(collector, "read_local", side_effect=self.local)
        self.read = source.start()
        self.addCleanup(source.stop)
        clock = patch.object(collector.time, "time", return_value=NOW)
        self.time = clock.start()
        self.addCleanup(clock.stop)
        self.worker = self.restart()

    def restart(self):
        return collector.Collector(self.outbox, GENESIS, self.key)

    def local(self, path):
        if path == "status":
            return self.status.copy()
        index = int(path.removeprefix("blocks/"))
        return {"network": "mainnet", "block": self.blocks[index].copy()}

    def unpack(self, filename):
        path = self.outbox / filename
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        envelope = json.loads(path.read_bytes())
        self.assertEqual(set(envelope), {"payload", "signature"})
        data = base64.b64decode(envelope["payload"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        self.key.public_key().verify(signature, data)
        self.assertNotIn(b"must stay local", data)
        self.assertEqual(
            data, json.dumps(json.loads(data), separators=(",", ":")).encode()
        )
        return json.loads(data)

    def test_exact_public_schema_signatures_heartbeat_and_permissions(self):
        self.assertFalse(self.worker.poll())
        self.assertEqual(len(list(self.outbox.iterdir())), 3)
        for height in range(2):
            expected = block(height)
            del expected["miner"], expected["extra"]
            expected["bits"] = 0x1DFFFFFF
            self.assertEqual(
                self.unpack(f"{height:020d}.json"),
                {**IDENTITY, "block": expected},
            )
        self.assertEqual(
            self.unpack("heartbeat.json"),
            {
                **IDENTITY,
                "height": 1,
                "tip_id": self.status["tip_id"],
                "sent_at": NOW,
            },
        )
        self.time.return_value = NOW + 59
        self.restart().poll()
        self.assertEqual(self.unpack("heartbeat.json")["sent_at"], NOW)
        self.time.return_value = NOW + 60
        self.worker.poll()
        self.assertEqual(self.unpack("heartbeat.json")["sent_at"], NOW + 60)

    def test_backfill_resumes_without_replaying_history(self):
        self.blocks.extend(block(h) for h in range(2, 70))
        self.status.update(height=69, tip_id=self.blocks[69]["id"])
        self.assertTrue(self.worker.poll())
        self.assertFalse(self.worker.heartbeat.exists())
        self.read.reset_mock()
        self.assertFalse(self.restart().poll())
        requests = [item.args[0] for item in self.read.call_args_list]
        self.assertEqual(
            [path for path in requests if path != "status"],
            [f"blocks/{i}" for i in [0, 63, *range(64, 70)]],
        )
        self.assertEqual(self.unpack("heartbeat.json")["height"], 69)

    def test_rejects_bad_status_or_block_without_publishing(self):
        for original, field, invalid in [
            (self.status, "network", "testnet"),
            (self.status, "chain_id", False),
            (self.status, "syncing", True),
            (self.status, "tip_id", GENESIS),
            (self.blocks[0], "id", "f" * 64),
            (self.blocks[1], "prev_block_hash", "f" * 64),
            (self.blocks[1], "reward", "100ms"),
            (self.blocks[1], "reward", str(2**64)),
            (self.blocks[1], "bits", "0x1dffffff"),
            (self.blocks[1], "transaction_count", True),
            (self.blocks[1], "height", 2),
            (self.blocks[1], "timestamp", self.blocks[0]["timestamp"]),
        ]:
            with self.subTest(field=field, invalid=invalid):
                with (
                    patch.dict(original, {field: invalid}),
                    self.assertRaises(ValueError),
                ):
                    self.worker.poll()
                self.assertEqual(list(self.outbox.iterdir()), [])

    def test_rejects_reorg_and_rollback_across_restart(self):
        self.worker.poll()
        self.time.return_value = NOW + 60
        with patch.dict(self.status, height=0, tip_id=GENESIS):
            with self.assertRaises(ValueError):
                self.restart().poll()
        self.blocks[1]["id"] = "f" * 64
        self.status["tip_id"] = self.blocks[1]["id"]
        with self.assertRaises(ValueError):
            self.restart().poll()
        self.assertEqual(self.unpack("heartbeat.json")["sent_at"], NOW)

    def test_immutable_files_and_authenticated_recovery(self):
        self.worker.poll()
        anchor = self.worker.path(1)
        original = anchor.read_bytes()
        with self.assertRaises(FileExistsError):
            collector.publish(anchor, b"overwrite")
        self.assertEqual(anchor.read_bytes(), original)
        with self.assertRaises(InvalidSignature):
            collector.Collector(
                self.outbox, GENESIS, Ed25519PrivateKey.generate()
            )
        self.worker.path(0).unlink()
        with self.assertRaises(ValueError):
            self.restart()

    def test_status_changes_during_backfill(self):
        newer = dict(self.status, height=2, tip_id=block(2)["id"])
        self.read.side_effect = [
            self.status,
            self.local("blocks/0"),
            self.local("blocks/1"),
            newer,
        ]
        self.assertTrue(self.worker.poll())
        self.assertFalse(self.worker.heartbeat.exists())


class LocalHttpTest(unittest.TestCase):
    def test_http_is_fixed_local_capped_and_never_redirects(self):
        for response, ok in [
            (b"200 OK\r\nContent-Length: 2\r\n\r\n{}", True),
            (b"302 Found\r\nLocation: https://example.invalid\r\n\r\n", False),
            (b"200 OK\r\nContent-Length: 100000\r\n\r\n{}", False),
            (b"200 OK\r\n\r\n{}" + b" " * collector.MAX_RESPONSE, False),
            (b'200 OK\r\n\r\n{"height":0,"height":1}', False),
        ]:
            socket = Mock()
            socket.makefile.return_value = BytesIO(b"HTTP/1.1 " + response)
            reply = http.client.HTTPResponse(socket)
            reply.begin()
            with patch.object(http.client, "HTTPConnection") as ctor:
                conn = ctor.return_value
                conn.getresponse.return_value = reply
                if ok:
                    self.assertEqual(collector.read_local("status"), {})
                else:
                    with self.assertRaises(ValueError):
                        collector.read_local("status")
                self.assertTrue(reply.closed)
                ctor.assert_called_once_with("127.0.0.1", 8000, timeout=5)
                self.assertEqual(
                    conn.request.call_args_list,
                    [
                        call(
                            "GET",
                            "/api/v1/status",
                            headers={"Accept": "application/json"},
                        )
                    ],
                )
                conn.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
