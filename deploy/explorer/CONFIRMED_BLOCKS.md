# Optional confirmed block archive

Choose this mode only for a public ledger. It reveals the entire confirmed
history, including reward destinations, payment addresses, sequences, public
keys and signatures. Anyone can keep a copy. The pending queue remains separate.

The exporter works with the standard SQLite index from `--explorer-index`
or a local read-only projection with the same `blocks(height,id)` fields.
It trusts that index for consensus acceptance. It checks the genesis pin,
continuity, framing, block identifier, proof of work, reward fields and
payment signatures before publishing. It stops on a repeated ECDSA r for
a signer. A failure leaves earlier outputs available. This is a publishing
tool for a single append-only chain and does not implement fork choice.

## Test locally

Use an installed Luracoin package in the Python environment. For a testnet
node, set BLOCKS to the directory of blk files, INDEX to the matching
SQLite file, and PIN to a file containing the trusted 64-character lowercase
genesis block ID. Use a fresh, dedicated directory for ARCHIVE.

```sh
LURACOIN_NETWORK=testnet python -I -B deploy/explorer/confirmed_blocks.py \
  --blocks "$BLOCKS" --index "$INDEX" --genesis-id-file "$PIN" --output "$ARCHIVE"
```

Set the network explicitly. Verify the pin independently of the web feed.
Run again to resume. Each pass exports at most 1,000 records. Each immutable
file under `chain/raw/` contains one canonical block without its four-byte
file prefix. Its name is the lowercase block ID. To check a file, hash the
canonical proof input with double SHA-256, as documented in the protocol.
Hashing the file directly gives a different result.

## Linux deployment

1. Adapt the supplied service and timer paths, network, non-login account
   and read group to the host. Make the script, virtual environment and
   genesis pin root-owned. The service needs read access to the block
   directory through a read-only bind mount and to the SQLite index
   including WAL and shared memory files. Grant write access only to the
   dedicated output directory. It needs no signing keys, wallet, RPC,
   Redis credentials or network access.
2. Install the two units. Run `systemctl daemon-reload` and
   `systemctl start confirmed-blocks.service`. Check the journal, file
   hashes and current height before publishing. Enable the timer with
   `systemctl enable --now confirmed-blocks.timer`.
3. Include `confirmed-blocks.nginx` in the HTTPS server next to your
   summary routes. Match the root to the output path. Keep CORS limited
   to the explorer origin, enforce request and connection limits, test
   the configuration and reload. The web user needs read-only access to
   the hash-named files. Never expose the output root, state directory,
   block source or node process to HTTP.
4. Verify `GET /chain/raw/{id}` returns `application/octet-stream` with
   the expected byte length. Unknown identifiers and malformed names must
   fail. Allow time for the scheduled export after each new block.

Monitor disk space, the timer and the last successful height. Budget space
for the serialized chain, filesystem overhead and one uniqueness record per
signed transfer. If the checkpoint changes or files are lost, disable the
route and timer, rebuild in a fresh directory, verify and switch roots.
Removing the route and stopping the timer halts further publication. It
cannot revoke copies already downloaded.
