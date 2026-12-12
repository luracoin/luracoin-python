"""Private, genesis-bound mining controls over a local Unix socket."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import json
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from luracoin.network.miner import MiningNode

SOCKET_PATH = Path("/var/lib/luracoin/mining.sock")
_COMMANDS = ("status", "pause", "resume")
_TIMEOUT = 2.0
_LIMIT = 72


def _check_path(path: Path, expected: int) -> os.stat_result:
    info = path.lstat()
    if info.st_uid != os.geteuid() or info.st_mode != expected:
        raise PermissionError(f"Unsafe owner, type or mode for {path.name}")
    return info


class MiningControl:
    """The miner and this service run on the same asyncio event loop."""

    def __init__(self) -> None:
        from luracoin.genesis import private_genesis_id

        self.genesis = private_genesis_id().hex()
        self.path = SOCKET_PATH
        _check_path(self.path.parent, stat.S_IFDIR | 0o700)
        self.marker = self.path.with_name("mining.paused")
        self.server: asyncio.AbstractServer | None = None
        self._inode: int | None = None

    def paused_on_start(self) -> bool:
        try:
            _check_path(self.marker, stat.S_IFREG | 0o600)
        except FileNotFoundError:
            return False
        return True

    async def start(self, miner: MiningNode) -> None:
        self.miner = miner
        try:
            _check_path(self.path, stat.S_IFSOCK | 0o600)
        except FileNotFoundError:
            pass
        else:
            # Distinguish an abandoned socket from a running service.
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(self.path), _TIMEOUT
                )
            except ConnectionRefusedError:
                self.path.unlink()
            else:
                writer.close()
                raise RuntimeError("Mining control is already running")
        self.server = await asyncio.start_unix_server(
            self._handle, path=self.path, limit=_LIMIT, start_serving=False
        )
        self._inode = self.path.lstat().st_ino
        self.path.chmod(0o600)
        await self.server.start_serving()

    async def stop(self) -> None:
        server, self.server = self.server, None
        if server is None:
            return
        server.close()
        await server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            if self.path.lstat().st_ino == self._inode:
                self.path.unlink()

    def _apply(self, request: bytes) -> dict:
        if self.server is None:
            raise ValueError("Control is stopped")
        command, _, pin = request.decode("ascii").partition(" ")
        if command not in _COMMANDS or not hmac.compare_digest(
            pin, self.genesis + "\n"
        ):
            raise ValueError("Invalid mining request")
        # Commit the pause state before acknowledging it or changing PoW.
        if command == "pause":
            if not self.paused_on_start():
                self.marker.touch(mode=0o600, exist_ok=False)
            self.miner.pause()
        elif command == "resume":
            if self.paused_on_start():
                self.marker.unlink()
            self.miner.resume()
        return {
            "available": True,
            "paused": self.miner.paused,
            "mining": bool(self.miner._running and self.miner._can_mine()),
            "location": "remote",
        }

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            try:
                line = await asyncio.wait_for(
                    reader.readuntil(b"\n"), _TIMEOUT
                )
                result = self._apply(line)
            except (
                OSError,
                ValueError,
                asyncio.TimeoutError,
                asyncio.LimitOverrunError,
                asyncio.IncompleteReadError,
            ):
                result = {"available": False}
            writer.write(json.dumps(result).encode("ascii") + b"\n")
            await asyncio.wait_for(writer.drain(), _TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def _query(command: str, genesis: str) -> dict:
    _check_path(SOCKET_PATH.parent, stat.S_IFDIR | 0o700)
    _check_path(SOCKET_PATH, stat.S_IFSOCK | 0o600)
    reader, writer = await asyncio.open_unix_connection(SOCKET_PATH, limit=256)
    try:
        writer.write(f"{command} {genesis}\n".encode("ascii"))
        await writer.drain()
        reply = json.loads(await reader.readuntil(b"\n"))
        if (
            not isinstance(reply, dict)
            or reply.get("available") is not True
            or reply.get("location") != "remote"
            or not isinstance(reply.get("paused"), bool)
            or not isinstance(reply.get("mining"), bool)
            or len(reply) != 4
        ):
            raise ValueError("Invalid control response")
        return reply
    finally:
        writer.close()
        await writer.wait_closed()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=_COMMANDS)
    parser.add_argument("genesis")
    args = parser.parse_args()
    if not re.fullmatch("[a-f0-9]{64}", args.genesis):
        parser.error("Expected a lowercase 64-digit genesis hash")
    try:
        result = asyncio.run(
            asyncio.wait_for(_query(args.command, args.genesis), _TIMEOUT + 1)
        )
    except (
        OSError,
        ValueError,
        asyncio.TimeoutError,
        asyncio.LimitOverrunError,
        asyncio.IncompleteReadError,
    ):
        print(json.dumps({"available": False}))
        raise SystemExit(1) from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
