#!/usr/bin/env python3
"""Send signed, public summaries to one HTTPS endpoint. No DNS, proxies or redirect handling."""

import argparse
import ipaddress
import os
from pathlib import Path
import socket
import ssl
import stat
import sys
import time

HOST = "luracoin.com"
PATH = "/chain/ingest"
MAX_RECORD = 2048
# Only the two public Cloudflare edge ranges used by the deployment.
# systemd separately restricts the service to the selected /32s.
NETWORKS = (
    ipaddress.ip_network("104.16.0.0/13"),
    ipaddress.ip_network("172.64.0.0/13"),
)


def edge(text):
    ip = ipaddress.IPv4Address(text)
    if not any(ip in network for network in NETWORKS):
        raise ValueError("Unexpected edge")
    return str(ip)


def read_record(path):
    # The collector publishes regular files via atomic links and replacements.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or not 1 <= info.st_size <= MAX_RECORD
        ):
            raise ValueError("Invalid signed file")
        data = stream.read(MAX_RECORD + 1)
        if len(data) != info.st_size:
            raise ValueError("Incomplete record")
        return data


def post(address, record, context):
    header = (
        f"POST {PATH} HTTP/1.1\r\nHost: {HOST}\r\n"
        "Content-Type: application/json\r\nConnection: close\r\n"
        f"Content-Length: {len(record)}\r\n\r\n"
    ).encode("ascii")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
        tcp.settimeout(8)
        tcp.connect((edge(address), 443))
        with context.wrap_socket(tcp, server_hostname=HOST) as tls:
            tls.sendall(header + record)
            # Ignore all response headers, URLs and bodies. A peer can at
            # most acknowledge the current record or delay this copy.
            with tls.makefile("rb") as stream:
                status = stream.readline(128)
                return status.startswith(b"HTTP/1.1 204 ") and status.endswith(
                    b"\r\n"
                )


def deliver(edges, record, context):
    for address in edges:
        try:
            if post(address, record, context):
                return
        except OSError:
            pass
    raise ConnectionError("Publication failed")


class Uploader:
    def __init__(self, outbox, state):
        self.outbox = outbox
        self.cursor = state / "next"
        self.height = (
            int(self.cursor.read_text("ascii")) if self.cursor.exists() else 0
        )
        if not 0 <= self.height <= 2**32:
            raise ValueError("Invalid progress")
        self.sent_beat = None

    def advance(self):
        # Idempotent inserts permit replay after a crash. Never accept a remote cursor.
        tmp = self.cursor.with_suffix(".tmp")
        tmp.write_text(str(self.height + 1), encoding="ascii")
        tmp.replace(self.cursor)
        self.height += 1

    def poll(self, send):
        record = read_record(self.outbox / f"{self.height:020d}.json")
        if record is not None:
            send(record)
            self.advance()
            return True
        beat = read_record(self.outbox / "heartbeat.json")
        if beat and beat != self.sent_beat:
            send(beat)
            self.sent_beat = beat
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outbox", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--edges", type=edge, nargs=2, required=True)
    args = parser.parse_args()
    client = Uploader(args.outbox, args.state)
    context = ssl.create_default_context(
        cafile="/etc/ssl/certs/ca-certificates.crt"
    )
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    delay = 5
    while True:
        try:
            backlog = client.poll(
                lambda data: deliver(args.edges, data, context)
            )
            delay = 5
            time.sleep(1 if backlog else 4)
        except (OSError, ValueError):
            print(
                "Public copy delayed. Retaining local progress.",
                file=sys.stderr,
            )
            time.sleep(delay)
            delay = min(delay * 2, 60)


if __name__ == "__main__":
    main()
