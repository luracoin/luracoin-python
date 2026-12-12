import asyncio
import threading
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from luracoin.network.miner import MiningNode
from luracoin.blocks import Block
from luracoin.genesis import initialize_chain
from luracoin.helpers import mining_reward
from tests.constants import WALLET_1

# ---------------------------------------------------------------------------
# MiningNode construction
# ---------------------------------------------------------------------------


def test_mining_node_creation():
    node = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    assert node.address == WALLET_1["address"]
    assert node.node.port == 19999
    assert node._running is False


# ---------------------------------------------------------------------------
# _build_block_template
# ---------------------------------------------------------------------------


def test_build_block_template_first_block():
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    block = miner._build_block_template()

    assert block is not None
    assert block.height == 0
    assert block.prev_block_hash == "0" * 64
    assert block.version == 1
    assert block.miner == WALLET_1["address"]
    assert len(block.txns) >= 1
    assert block.txns[0].is_coinbase is True
    assert block.txns[0].value == mining_reward(0)
    assert block.txns[0].to_address == WALLET_1["address"]


def test_build_block_template_after_genesis():
    genesis = initialize_chain()

    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    block = miner._build_block_template()

    assert block.height == 1
    assert block.prev_block_hash == genesis.id


# ---------------------------------------------------------------------------
# _mine_block (interruptible PoW)
# ---------------------------------------------------------------------------


def test_mine_block_succeeds():
    """PoW with easy difficulty should succeed."""
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    block = miner._build_block_template()
    block.bits = b"\x1f\x00\xff\xff"  # easy

    nonce = miner._mine_block(block)
    assert nonce >= 0
    assert block.is_valid_proof()


def test_mine_block_interrupted():
    """Setting stop event should interrupt mining."""
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    block = miner._build_block_template()
    block.bits = b"\x14\x00\xff\xff"  # hard difficulty

    miner._stop_mining_event.set()
    nonce = miner._mine_block(block)
    assert nonce == -1


# ---------------------------------------------------------------------------
# _on_peer_block callback
# ---------------------------------------------------------------------------


def test_on_peer_block_sets_stop_event():
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    assert not miner._stop_mining_event.is_set()

    miner._on_peer_block()
    assert miner._stop_mining_event.is_set()


def test_on_sync_needed_interrupts_stale_mining():
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    assert not miner._stop_mining_event.is_set()

    miner._on_sync_needed()

    assert miner._stop_mining_event.is_set()


@pytest.mark.parametrize(
    "seeded, peer_height, should_mine",
    [
        (False, None, True),  # Deliberately isolated testnet.
        (True, None, False),  # No handshake yet.
        (True, 1, False),  # A higher seed still needs to sync.
        (True, 0, True),  # Bootstrap complete.
    ],
)
async def test_mining_waits_for_configured_seed_and_sync(
    seeded, peer_height, should_mine
):
    initialize_chain()
    seed = ("seed.example", 9999)
    miner = MiningNode(
        address=WALLET_1["address"], seed_nodes=[seed] if seeded else []
    )
    if peer_height is not None:
        miner.node.peers[seed] = MagicMock(
            connected=True, version_info={"height": peer_height}
        )

    async def end_iteration(_delay):
        miner._running = False

    miner._running = True
    with (
        patch.object(
            miner, "_build_block_template", return_value=None
        ) as build,
        patch("asyncio.sleep", side_effect=end_iteration),
    ):
        await miner._mining_loop()
    assert build.call_count == int(should_mine)


def test_unrelated_peer_does_not_replace_a_configured_seed():
    initialize_chain()
    miner = MiningNode(
        address=WALLET_1["address"], seed_nodes=[("seed.example", 9999)]
    )
    miner.node.peers[("another.example", 9999)] = MagicMock(
        connected=True, version_info={"height": 0}
    )
    assert miner.node.ready
    assert not miner._can_mine()


async def test_seed_lost_during_pow_prevents_isolated_block():
    initialize_chain()
    seed = ("seed.example", 9999)
    miner = MiningNode(address=WALLET_1["address"], seed_nodes=[seed])
    miner.node.peers[seed] = MagicMock(
        connected=True, version_info={"height": 0}
    )
    miner._running = True
    block = MagicMock()

    async def finish_after_disconnect(*args):
        miner.node.peers.clear()
        miner._running = False
        return 42

    with (
        patch.object(miner, "_build_block_template", return_value=block),
        patch.object(miner.node, "broadcast_block"),
        patch.object(
            asyncio.get_running_loop(),
            "run_in_executor",
            new=finish_after_disconnect,
        ),
    ):
        await asyncio.wait_for(miner._mining_loop(), timeout=1)
    block.save.assert_not_called()


async def test_mined_block_is_logged_once(caplog, capsys):
    initialize_chain()
    miner = MiningNode(address=WALLET_1["address"], seed_nodes=[])
    miner._running = True
    block = MagicMock(height=1, nonce=72)

    async def finish(_block):
        miner._running = False

    with (
        patch.object(miner, "_build_block_template", return_value=block),
        patch.object(miner, "_mine_block", return_value=block.nonce),
        patch.object(miner.node, "broadcast_block", side_effect=finish),
        caplog.at_level("INFO", logger="luracoin.network.miner"),
    ):
        await asyncio.wait_for(miner._mining_loop(), timeout=1)
    assert caplog.messages.count("Mined block 1 | nonce: 72") == 1
    assert "Mined block" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# stop()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_sets_running_false():
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    miner._running = True
    miner.node.stop = AsyncMock()

    await miner.stop()

    assert miner._running is False
    assert miner._stop_mining_event.is_set()
    miner.node.stop.assert_called_once()


# ---------------------------------------------------------------------------
# Node callback integration
# ---------------------------------------------------------------------------


def test_node_on_new_block_callback_is_set_on_start():
    """After constructing MiningNode, on_new_block should be None.
    It gets set during start(), but we can test the wiring manually."""
    miner = MiningNode(address=WALLET_1["address"], port=19999, seed_nodes=[])
    # Simulate what start() does
    miner.node.on_new_block = miner._on_peer_block

    assert miner.node.on_new_block is not None
    miner.node.on_new_block()
    assert miner._stop_mining_event.is_set()


# ---------------------------------------------------------------------------
# Node._handle_block calls on_new_block
# ---------------------------------------------------------------------------


def test_node_handle_block_triggers_callback():
    """When node receives a valid block, on_new_block callback fires."""
    from luracoin.network.node import Node

    node = Node(port=19999, seed_nodes=[])
    callback_called = []
    node.on_new_block = lambda: callback_called.append(True)

    # Consensus acceptance is covered in the core tests. This test isolates
    # Node's callback contract from proof-of-work and genesis fixtures.
    with patch.object(node.block_sync, "handle_block", return_value=True):
        accepted = node._handle_block(b"accepted block")
    assert accepted is True
    assert len(callback_called) == 1


def test_node_handle_block_no_callback_on_reject():
    """Callback should NOT fire when block is rejected."""
    from luracoin.network.node import Node

    node = Node(port=19999, seed_nodes=[])
    callback_called = []
    node.on_new_block = lambda: callback_called.append(True)

    # Invalid block data
    accepted = node._handle_block(b"garbage")
    assert accepted is False
    assert len(callback_called) == 0


def test_mining_node_forwards_pairing_options() -> None:
    context = MagicMock()
    with patch("luracoin.network.miner.Node") as node:
        MiningNode(
            address=WALLET_1["address"],
            port=19999,
            seed_nodes=[],
            discovery_enabled=False,
            host="127.0.0.1",
            peer_tls=context,
            listen=True,
        )
        node.assert_called_once_with(
            port=19999,
            seed_nodes=[],
            discovery_enabled=False,
            host="127.0.0.1",
            peer_tls=context,
            listen=True,
        )


async def test_paused_start_keeps_network_online() -> None:
    with patch("luracoin.network.miner.Node") as node:
        miner = MiningNode(
            address=WALLET_1["address"], seed_nodes=[], paused=True
        )
    online = asyncio.Event()
    miner.node.start = AsyncMock(side_effect=online.set)
    miner.node.stop = AsyncMock()
    miner.node.discovery.seed_nodes = []
    miner.node.ready = True
    block = MagicMock()

    async def finish(_block: Block) -> None:
        await miner.stop()

    miner.node.broadcast_block = AsyncMock(side_effect=finish)
    with (
        patch("luracoin.network.miner.initialize_chain"),
        patch.object(
            miner, "_build_block_template", return_value=block
        ) as build,
    ):
        task = asyncio.create_task(miner.start())
        await asyncio.wait_for(online.wait(), 1)
        assert miner.paused
        assert not miner._can_mine()
        build.assert_not_called()
        miner.node.stop.assert_not_awaited()
        miner.node.on_new_block()
        miner.resume()
        miner.resume()
        assert not miner.paused
        await asyncio.wait_for(task, 2)
    build.assert_called_once()
    block.save.assert_called_once()
    miner.node.broadcast_block.assert_awaited_once_with(block)
    node.return_value.stop.assert_awaited_once()


async def test_pause_interrupts_in_flight_proof_of_work() -> None:
    with patch("luracoin.network.miner.Node"):
        miner = MiningNode(address=WALLET_1["address"], seed_nodes=[])
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    block = MagicMock()

    def keep_hashing() -> bool:
        if block.nonce == 0:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(2)
        # Bound the worker even if interruption regresses.
        return block.nonce >= 1001

    block.is_valid_proof.side_effect = keep_hashing
    nonce = loop.run_in_executor(None, miner._mine_block, block)
    try:
        await asyncio.wait_for(started.wait(), 1)
        miner.pause()
        miner.pause()
    finally:
        release.set()
    assert await asyncio.wait_for(nonce, 2) == -1
    assert miner.paused
    block.save.assert_not_called()


async def test_pause_resume_discards_racing_valid_nonce() -> None:
    with patch("luracoin.network.miner.Node"):
        miner = MiningNode(address=WALLET_1["address"], seed_nodes=[])
    miner.node.discovery.seed_nodes = []
    miner.node.ready = True
    miner._running = True
    stale, fresh = MagicMock(), MagicMock()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def racing_proof() -> bool:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        return True

    async def finish(_block: Block) -> None:
        miner._running = False

    stale.is_valid_proof.side_effect = racing_proof
    fresh.is_valid_proof.return_value = True
    miner.node.broadcast_block = AsyncMock(side_effect=finish)
    with patch.object(
        miner, "_build_block_template", side_effect=[stale, fresh]
    ):
        task = asyncio.create_task(miner._mining_loop())
        try:
            await asyncio.wait_for(started.wait(), 1)
            miner.pause()
            miner.resume()
            assert not miner.paused
        finally:
            release.set()
        await asyncio.wait_for(task, 2)

    stale.save.assert_not_called()
    fresh.save.assert_called_once()
    miner.node.broadcast_block.assert_awaited_once_with(fresh)
