import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

import uploader


class UploadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.outbox = base / "outbox"
        self.state = base / "state"
        self.outbox.mkdir()
        self.state.mkdir()
        self.first = self.outbox / f"{0:020d}.json"
        self.client = uploader.Uploader(self.outbox, self.state)

    def test_only_numeric_edges(self):
        for addr in [
            "localhost",
            "127.0.0.1",
            "100.64.0.1",
            "10.0.0.3",
            "::1",
            "192.168.0.10",
            "169.254.169.254",
            "8.8.8.8",
            "104.21.1.1/8",
        ]:
            with self.assertRaises(ValueError):
                uploader.edge(addr)

    def test_file_boundaries(self):
        self.first.write_bytes(b"x" * 2049)
        with self.assertRaises(ValueError):
            uploader.read_record(self.first)
        self.first.unlink()
        self.first.symlink_to(self.state / "next")
        with self.assertRaises(OSError):
            uploader.read_record(self.first)
        self.first.unlink()
        os.mkfifo(self.first)
        with self.assertRaises(ValueError):
            uploader.read_record(self.first)

    def test_backlog_before_heartbeat_and_recovery(self):
        send = Mock(side_effect=[ConnectionError(), None, None, None])
        self.first.write_bytes(b"zero")
        (self.outbox / "heartbeat.json").write_bytes(b"beat")
        with self.assertRaises(ConnectionError):
            self.client.poll(send)
        self.assertEqual(self.client.height, 0)
        self.assertTrue(self.client.poll(send))
        restarted = uploader.Uploader(self.outbox, self.state)
        self.assertEqual(restarted.height, 1)
        self.assertFalse(restarted.poll(send))
        self.assertFalse(restarted.poll(send))
        self.assertEqual(
            [x.args[0] for x in send.call_args_list],
            [b"zero", b"zero", b"beat"],
        )

    @patch("uploader.socket.socket")
    def test_fixed_target_tls_and_bounded_receipt(self, sock):
        context = MagicMock()
        tls = context.wrap_socket.return_value.__enter__.return_value
        stream = tls.makefile.return_value.__enter__.return_value
        for line in (
            b"HTTP/1.1 302 Moved\r\n",
            b"HTTP/1.1 200 OK\r\n",
            b"HTTP/1.1 204 " + b"a" * 120,
        ):
            stream.readline.return_value = line
            self.assertFalse(uploader.post("104.21.1.1", b"signed", context))
        stream.readline.return_value = b"HTTP/1.1 204 No Content\r\n"
        self.assertTrue(uploader.post("104.21.1.1", b"signed", context))
        stream.readline.assert_called_with(128)
        self.assertEqual(
            context.wrap_socket.call_args.kwargs["server_hostname"],
            "luracoin.com",
        )
        sock.return_value.__enter__.return_value.connect.assert_called_with(
            ("104.21.1.1", 443)
        )
        self.assertTrue(
            tls.sendall.call_args.args[0].startswith(
                b"POST /chain/ingest HTTP/1.1\r\nHost: luracoin.com\r\n"
            )
        )
