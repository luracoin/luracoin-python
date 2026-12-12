"""
Mining node: integrates P2P networking with block mining.

Runs PoW in a thread pool so it doesn't block the asyncio event loop.
When a new block arrives from a peer, mining is interrupted and restarted.
"""

import asyncio
import logging
import ssl
import threading
import time

from luracoin.blocks import Block
from luracoin.config import Config
from luracoin.exceptions import BlockNotValidError
from luracoin.genesis import initialize_chain
from luracoin.helpers import mining_reward
from luracoin.pow import proof_of_work
from luracoin.transactions import Transaction
from luracoin.network.node import Node

log = logging.getLogger(__name__)


class MiningNode:
    """
    Full node that mines blocks and participates in the P2P network.

    - Starts P2P server and connects to seeds
    - Mines blocks in a background thread (interruptible PoW)
    - Broadcasts mined blocks to peers
    - Stops mining when a peer's block arrives at our expected height
    - Listens to peers for blocks/transactions continuously
    """

    def __init__(
        self,
        address: str,
        port: int = None,
        seed_nodes: list = None,
        discovery_enabled: bool = True,
        peer_tls: ssl.SSLContext | None = None,
        host: str = "0.0.0.0",
        listen: bool = True,
        paused: bool = False,
    ):
        self.address = address
        self.node = Node(
            port=Config.PORT if port is None else port,
            seed_nodes=seed_nodes,
            discovery_enabled=discovery_enabled,
            peer_tls=peer_tls,
            host=host,
            listen=listen,
        )
        self._stop_mining_event = threading.Event()
        self._running = False
        self._paused = paused
        if paused:
            self._stop_mining_event.set()

    @property
    def paused(self) -> bool:
        """Whether the operator has paused local proof of work."""
        return self._paused

    def pause(self) -> None:
        """Interrupt the active template while keeping the node online."""
        self._paused = True
        self._stop_mining_event.set()

    def resume(self) -> None:
        """Allow the next eligible template to run on the node event loop."""
        # Only the mining loop clears the interrupt, after the previous
        # worker returned. A rapid resume must never revive its nonce.
        self._paused = False

    async def start(self) -> None:
        """Initialize chain, start P2P, and begin mining."""
        initialize_chain()

        # Stop in-flight PoW if the template or the seed connection is lost.
        self.node.on_new_block = self._on_peer_block
        self.node.on_sync_needed = self._on_sync_needed
        self.node.on_seed_lost = self._stop_mining_event.set

        await self.node.start()
        self._running = True
        if self.node.discovery.seed_nodes:
            log.info("Waiting for a configured seed and sync before mining")

        try:
            # ``start`` intentionally remains a long-running API for the CLI.
            await self._mining_loop()
        finally:
            if self._running:
                await self.stop()

    async def stop(self) -> None:
        self._running = False
        self._stop_mining_event.set()
        await self.node.stop()

    def _on_peer_block(self) -> None:
        """Called by Node when a valid block is received from a peer."""
        log.info("New block from peer, interrupting mining")
        self._stop_mining_event.set()

    def _on_sync_needed(self) -> None:
        """Interrupt stale PoW when a higher peer starts synchronization."""

        log.info("Higher peer discovered, pausing mining until synchronized")
        self._stop_mining_event.set()

    def _can_mine(self) -> bool:
        if self.paused:
            return False
        # Local readiness alone permits an isolated genesis. A configured
        # miner must first observe the network it intends to extend.
        if self.node.discovery.seed_nodes and not self.node.has_connected_seed:
            return False
        return self.node.ready

    async def _mining_loop(self) -> None:
        """Main mining loop: build block, run PoW, broadcast, repeat."""
        loop = asyncio.get_event_loop()

        while self._running:
            if not self._can_mine():
                await asyncio.sleep(0.25)
                continue
            self._stop_mining_event.clear()

            # Build the block template
            block = self._build_block_template()
            if block is None:
                await asyncio.sleep(1)
                continue

            # Run PoW in thread pool (non-blocking)
            nonce = await loop.run_in_executor(None, self._mine_block, block)

            # A matching nonce can race a disconnect or a higher peer.
            if (
                nonce == -1
                or self._stop_mining_event.is_set()
                or not self._can_mine()
            ):
                log.info("Mining interrupted, checking peers and chain tip")
                continue

            # Block mined successfully
            try:
                block.save()
            except BlockNotValidError:
                # A peer may win the height between our final PoW iteration
                # and persistence. Rebuild from the new tip instead of taking
                # the long-running miner down.
                log.info("Discarding stale mined block %s", block.height)
                continue
            log.info("Mined block %s | nonce: %s", block.height, block.nonce)

            # Broadcast to peers
            await self.node.broadcast_block(block)

    def _build_block_template(self) -> Block:
        """Create a block template ready for PoW."""
        chain = self.node.chain

        prev_block = Block.get(chain.tip)
        height = chain.tip + 1 if prev_block else 0
        prev_hash = prev_block.id if prev_block else "0" * 64

        # Select transactions from mempool
        block = Block(miner=self.address, height=height)
        try:
            block.select_transactions()
        except Exception:
            block.txns = []

        # Add coinbase
        total_fees = sum(txn.fee for txn in block.txns)
        coinbase = Transaction(
            chain=Config.CHAIN_ID,
            # Height commits each subsidy transaction to a unique txid.
            nonce=height,
            fee=0,
            value=mining_reward(height) + total_fees,
            from_address="0" * 34,
            to_address=self.address,
            unlock_sig=Config.COINBASE_UNLOCK_SIGNATURE,
        )
        block.txns.insert(0, coinbase)

        block.version = 1
        block.prev_block_hash = prev_hash
        block.timestamp = max(
            int(time.time()), (prev_block.timestamp + 1) if prev_block else 0
        )
        # Difficulty is consensus-derived; mining must fail closed when the
        # required historical context is unavailable.
        block.bits = Block.expected_bits(height)
        block.nonce = 0

        return block

    def _mine_block(self, block: Block) -> int:
        """Run PoW in a worker; return nonce or -1 when interrupted."""
        return proof_of_work(block, stop_event=self._stop_mining_event)
