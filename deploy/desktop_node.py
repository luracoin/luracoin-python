#!/usr/bin/env python3
"""Private wallet child. The parent owns the runtime directory and stdin."""

import argparse
import asyncio
from contextlib import contextmanager, suppress
import json
import logging
import os
from pathlib import Path
import re
import signal
import stat
import sys

from aiohttp import web


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("data-dir", "runtime", "redis-server"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument(
        "--network", required=True, choices=["mainnet", "testnet"]
    )
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--genesis")
    parser.add_argument("--peer-socket", type=Path)
    args = parser.parse_args(argv)
    pairing = (args.identity, args.genesis, args.peer_socket)
    if args.network == "mainnet":
        if not all(pairing) or not re.fullmatch(r"[0-9a-f]{64}", args.genesis):
            parser.error(
                "Mainnet requires a paired identity, genesis ID and socket"
            )
    elif any(value is not None for value in pairing):
        parser.error("Local testnet does not accept a pairing")
    return args


def configure(args):
    # Config reads environment variables at import time. Do not inherit the
    # operator's node settings in a process dedicated to this wallet.
    for name in list(os.environ):
        if name.startswith("LURACOIN_"):
            del os.environ[name]
    args.runtime = args.runtime.absolute()
    args.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = args.runtime.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or any(
            os.path.lexists(args.runtime / name)
            for name in ("redis.sock", "rpc.sock", "rpc.token")
        )
    ):
        raise ValueError("A fresh private runtime directory is required")
    os.environ["LURACOIN_REDIS_SOCKET"] = str(args.runtime / "redis.sock")
    os.environ["LURACOIN_NETWORK"] = args.network
    os.environ["LURACOIN_DATA_DIR"] = str(args.data_dir.absolute())
    if args.network == "mainnet":
        os.environ["LURACOIN_PRIVATE_GENESIS"] = str(
            args.identity.absolute() / "genesis.json"
        )
        os.environ["LURACOIN_GENESIS_ID"] = args.genesis

    from luracoin.config import Config

    Config.configure(network=args.network, data_dir=str(args.data_dir))
    Config.REDIS_SOCKET = os.environ["LURACOIN_REDIS_SOCKET"]
    Config.ensure_data_dirs()


def make_node(args):
    if args.network == "mainnet":
        from luracoin.genesis import initialize_chain
        from luracoin.network.node import Node
        from luracoin.pairing import client_context

        class PairedValidator(Node):
            @property
            def ready(self):
                # Both RPC status and transaction admission consult this.
                return self.has_connected_seed and super().ready

        node = PairedValidator(
            host="127.0.0.1",
            port=19999,
            seed_nodes=[("127.0.0.1", 9999)],
            discovery_enabled=False,
            listen=False,
            peer_socket=str(args.peer_socket.absolute()),
            peer_tls=client_context(args.identity),
        )
        initialize_chain()  # Verifies the pinned manifest and existing chain.
        return node, None

    from luracoin.network.miner import MiningNode

    # No usable reward address until an authenticated resume supplies one.
    miner = MiningNode(
        address="",
        host="127.0.0.1",
        listen=False,
        discovery_enabled=False,
        seed_nodes=[],
        paused=True,
    )
    return miner.node, miner


def mining_routes(app, miner):
    from luracoin.wallet import is_valid_address

    async def status(_request):
        return web.json_response(
            {
                "available": True,
                "paused": miner.paused,
                "mining": not miner.paused and miner.node.ready,
                "location": "local",
            }
        )

    async def update(request):
        try:
            if request.content_type != "application/json":
                raise ValueError
            raw = await request.read()
            if len(raw) > 512:
                raise ValueError
            body = json.loads(raw.decode("utf-8"))
            if (
                not isinstance(body, dict)
                or set(body) != {"paused", "address"}
                or type(body["paused"]) is not bool
                or not is_valid_address(body["address"])
            ):
                raise ValueError
        except (ValueError, web.HTTPRequestEntityTooLarge):
            return web.json_response(
                {"error": "invalid_mining_request"}, status=400
            )
        if body["paused"]:
            miner.pause()
        else:
            if not miner.paused and miner.address != body["address"]:
                miner.pause()  # Discard work targeting the previous wallet.
            miner.address = body["address"]
            miner.resume()
        return await status(request)

    app.router.add_get("/v1/mining", status, allow_head=False)
    app.router.add_post("/v1/mining", update)


def rpc_app(node, miner, runtime):
    from luracoin.rpc import RpcServer

    rpc = RpcServer(node=node, token_path=str(runtime / "rpc.token"))
    app = rpc.create_app()
    if miner is not None:
        mining_routes(app, miner)
    return app


@contextmanager
def watch_parent(stop):
    """stdin is a liveness pipe. EOF covers abrupt Electron termination."""
    loop = asyncio.get_running_loop()
    fd = sys.stdin.fileno()

    def consume():
        try:
            if os.read(fd, 4096):
                return
        except OSError:
            pass
        loop.remove_reader(fd)
        stop.set()

    loop.add_reader(fd, consume)
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        yield
    finally:
        loop.remove_reader(fd)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


async def spawn_redis(args):
    null = asyncio.subprocess.DEVNULL
    return await asyncio.create_subprocess_exec(
        str(args.redis_server.absolute()),
        "--port",
        "0",
        "--unixsocket",
        str(args.runtime / "redis.sock"),
        "--unixsocketperm",
        "700",
        "--dir",
        str(args.runtime),
        "--save",
        "",
        "--appendonly",
        "no",
        "--daemonize",
        "no",
        "--loglevel",
        "warning",
        stdin=null,
        stdout=null,
        stderr=null,
    )


async def wait_for_redis(process, runtime, stop):
    while not stop.is_set():
        if process.returncode is not None:
            raise RuntimeError("Local mempool exited")
        try:
            reader, writer = await asyncio.open_unix_connection(
                str(runtime / "redis.sock")
            )
        except (FileNotFoundError, ConnectionRefusedError):
            await asyncio.sleep(0.05)
            continue
        try:
            writer.write(b"*1\r\n$4\r\nPING\r\n")
            await writer.drain()
            if await reader.readexactly(7) != b"+PONG\r\n":
                raise RuntimeError("Local mempool was not ready")
            return
        finally:
            writer.close()


async def stop_redis(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=4)
        except asyncio.TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def serve(args, stop, process):
    node, miner = make_node(args)
    tasks = {
        asyncio.create_task(stop.wait()),
        asyncio.create_task(process.wait()),
    }
    runner = None
    try:
        if miner is None:
            await node.start()
        else:
            mining = asyncio.create_task(miner.start())
            tasks.add(mining)
            while not node.running:
                if mining.done():
                    await mining
                    raise RuntimeError("Local miner exited")
                if stop.is_set():
                    return
                await asyncio.sleep(0.01)

        app = rpc_app(node, miner, args.runtime)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await runner.setup()
        path = args.runtime / "rpc.sock"
        await web.UnixSite(runner, str(path)).start()
        path.chmod(0o600)
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            raise RuntimeError("Desktop dependency exited")
    finally:
        try:
            if runner is not None:
                await runner.cleanup()
        finally:
            try:
                await (miner or node).stop()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def run(args):
    stop = asyncio.Event()
    with watch_parent(stop):
        configure(args)
        from luracoin.chain import close_databases

        process = await spawn_redis(args)
        try:
            await asyncio.wait_for(
                wait_for_redis(process, args.runtime, stop), timeout=10
            )
            if not stop.is_set():
                await serve(args, stop, process)
        finally:
            try:
                await stop_redis(process)
            finally:
                close_databases()


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    args = parse_args()
    try:
        asyncio.run(run(args))
    except Exception:
        # The parent receives a stable failure without paths or credentials.
        sys.exit("Desktop node could not start or continue")


if __name__ == "__main__":
    main()
