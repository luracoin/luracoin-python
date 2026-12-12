# Mining on a controlled testnet

Run `luracoin mine --network testnet --address <reward-address>` to start
a full node and a miner together. Without seeds the miner can extend the local
chain from genesis in isolation.

To join an existing chain, supply `--seed HOST:PORT` on the first launch and
every restart. Repeat the flag for additional trusted endpoints. The miner
waits for at least one configured seed to complete the P2P handshake and for
the node to catch up with the advertised heights. Losing the last configured
seed interrupts mining. The node retries unreachable seeds on subsequent
peer maintenance cycles, subject to synchronization cooldowns.

The RPC `ready` field reports local chain readiness. It can be true while
the miner waits for a seed. Check the peer list and the `Mined block` log
entries to verify progress. A matching height alone cannot establish that two
nodes agree on a block hash. This alpha has no fork choice or reorganizations.
