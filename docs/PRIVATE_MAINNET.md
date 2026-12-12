# Running a private educational mainnet

A private deployment uses the mainnet namespace (chain ID 0, magic
`ba77d89f`) with an operator-pinned genesis. No public mainnet, seed or
audited genesis ships with this software. Selecting `--network mainnet`
alone still prevents chain initialization. The [public release
requirements](RELEASE_CHECKLIST.md) remain open.

Use a single miner. The service below runs entirely on loopback. The
implementation follows a linear chain and cannot resolve competing tips.
Transactions commit to chain ID, so a signature could be replayed on another
private chain using ID 0. Use a fresh wallet per chain and no assets of value.

## Install from a reviewed Git revision

Use Python 3.12, Redis on loopback and the checked-in dependency lock. For
example, from the Python checkout with uv 0.12.1 available, run

```sh
uv python install 3.12
uv sync --frozen --no-dev --no-editable --python 3.12
redis-cli ping
.venv/bin/luracoin --version
```

Record the Git commit. Earlier packages also report 0.1.0 and may be
incompatible. Give this node an empty private data directory on persistent
storage and a dedicated Redis instance or database (mainnet defaults to 0).

## First miner only

Generate a fresh 24-word BIP39 wallet on a trusted device. The Python
`generate-wallet` command prints all recovery material. Keep it off the node,
shell history, service logs and version control. The default BIP39 passphrase
is `LURA`, the derivation uses the BIP32 master key, and the address uses
the compressed public key. Verify recovery before continuing.

The genesis allocates 100,000 LURA to the specified **public** address.
All later blocks follow the existing reward schedule starting at 50 LURA.
Set `REWARD_ADDRESS` to that public address and run the ceremony exactly once.

```sh
.venv/bin/python -m luracoin.private_genesis --address "$REWARD_ADDRESS" --output genesis.json
```

Record the printed block ID separately. The command searches for proof of
work at the standard starting difficulty and refuses to replace an existing
file. The manifest contains chain ID, public recipient, Unix timestamp,
nonce and lowercase block ID. Check it independently. Make the manifest
readable by the node but writable only by the operator.

## Every node

Set the path to the exact same manifest and paste the recorded ID in the
second variable. Copying an existing chain to another machine requires the
original genesis. Running the ceremony again creates a different chain.

```sh
export LURACOIN_PRIVATE_GENESIS=/etc/luracoin/genesis.json
export LURACOIN_GENESIS_ID='<64 lowercase hex characters>'
export LURACOIN_REDIS_HOST=127.0.0.1
.venv/bin/luracoin mine --network mainnet --host 127.0.0.1 --no-discovery --port 9999 \
  --address "$REWARD_ADDRESS" --data-dir /var/lib/luracoin/mainnet
```

The example disables peer discovery. The node neither requests nor shares
peer lists, and ignores unsolicited lists. With no seeds and a loopback
listener it mines alone. Explicit seeds still work with `--no-discovery`.
For a local validator in a separate data directory, use different ports,
a separate Redis database and `--seed 127.0.0.1:9999 --no-discovery`.

The VERSION message appends the 32 raw genesis ID bytes to the 18-byte v2
payload. A different or missing ID fails the handshake. See [mining and
seed behavior](MINING.md). Check that block IDs at a common height match.

## Running as a service

[deploy/luracoin.service](../deploy/luracoin.service) is an example for
Ubuntu with Redis, a dedicated unprivileged user and group named
`luracoin`, a root-owned runtime in `/opt/luracoin/venv`, and the optional
private web build in `/opt/luracoin/private-web`. Install the runtime outside
home directories. Ensure the user owns `/var/lib/luracoin/mainnet` (0700).
In `/etc/luracoin/node.env` place literal `KEY=VALUE` lines for
`LURACOIN_PRIVATE_GENESIS`, `LURACOIN_GENESIS_ID`, `LURACOIN_REWARD_ADDRESS`,
and `LURACOIN_REDIS_HOST=127.0.0.1`.
Only the public address belongs in this file. Remove the wallet options
if the private build is absent. The combined Docker launcher in the workspace
is testnet-only.

```sh
sudo install -m 0644 deploy/luracoin.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now luracoin
sudo journalctl -u luracoin -n 25
curl -fsS http://127.0.0.1:8000/api/v1/status
curl -fsS http://127.0.0.1:8000/api/v1/blocks/0
curl -fsS "http://127.0.0.1:8000/api/v1/addresses/$REWARD_ADDRESS"
```

Verify network, chain ID, genesis, increasing height and confirmed balance.
`ready` can be true with zero peers. Use HTTP while the node owns RocksDB.
The CLI queries that directly open the database are for a stopped node.
Keep RPC (8444), explorer (8000), wallet (8080) and Redis (6379) on loopback.
Use an SSH tunnel to access the web wallet.

For migration, stop mining before taking a consistent offline snapshot of
the **entire** data directory, including block files and all RocksDB stores.
Preserve the manifest, pin, settings, service unit, source revision and wallet
build. A fresh RPC token can be generated by omitting `rpc.token`. Keep the
mnemonic separate. If the mempool matters, quiesce submissions and preserve
the dedicated Redis persistence files with Redis stopped. Restore the same
software and ownership on the destination, retain the loopback bind and compare the
last block ID before resuming with only one active miner. Keep the old node
stopped. Never merge divergent block directories.

## Pairing one desktop validator with the miner

A two-device installation has **one** miner. Luracoin does not resolve
competing forks. The Mac only validates the chain and relays transactions.
Keep the systemd loopback restrictions and use an authenticated SSH
connection over the tailnet. Do not publish a peer address or add a seed
to the miner. The desktop uses an outbound SSH stream to loopback port
9999 and mutual TLS 1.3 inside that stream. Its peer, RPC and Valkey
endpoints are private Unix sockets. Closing the wallet stops all three.

Generate each identity on the device that owns it. In a new private
directory, run this with OpenSSL 3. On the miner set
`name=lura-miner.internal` and `role=serverAuth`. On the Mac set
`name=lura-mac.internal` and `role=clientAuth`.

```sh
umask 077
openssl req -new -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -nodes -days 3650 -subj "/CN=$name" -addext "subjectAltName=DNS:$name" \
  -addext 'basicConstraints=critical,CA:FALSE' \
  -addext 'keyUsage=critical,digitalSignature' \
  -addext "extendedKeyUsage=$role" -keyout identity.key -out identity.crt
case "$role" in serverAuth) purpose=sslserver ;; clientAuth) purpose=sslclient ;; *) exit 1 ;; esac
openssl verify -trusted identity.crt -check_ss_sig -x509_strict \
  -purpose "$purpose" -verify_hostname "$name" identity.crt
```

Exchange only the two public certificates via
an authenticated channel, storing the other certificate as `peer.crt`.
Check fingerprints out of band. Keep each `identity.key` local, mode 0600.
Use a root-controlled miner directory readable by the service user, e.g.
`/etc/luracoin/pairing`, and make that user the owner of the miner key.
The Mac also needs the existing public genesis manifest as `genesis.json`
in its pairing directory. Rotate the pins before certificate expiry or
immediately after losing either device.

Add these values to the miner's service environment and restart it once.

```ini
LURACOIN_PEER_TLS_DIR=/etc/luracoin/pairing
LURACOIN_MINING_CONTROL=1
```

The service requires mainnet, loopback, no seeds and `--no-discovery`.
The control socket `/var/lib/luracoin/mining.sock` is mode 0600 inside a
0700 directory owned by the miner. No HTTP control route is added.
The desktop's SSH account needs permission to invoke the following
fixed command as the service user. Restrict any new sudo rule to the
three commands with the exact deployed genesis ID.

```sh
sudo -n -u luracoin /opt/luracoin/venv/bin/python -I -m luracoin.control status "$LURACOIN_GENESIS_ID"
```

Replace `status` with `pause` or `resume` for a deliberate state change.
Pausing interrupts proof of work and keeps validation and queries online.
The pause survives restarts through `/var/lib/luracoin/mining.paused`.
Preserve that file if present when migrating. Never copy the live socket.
After a move check the SSH host key, certificate identities, genesis,
tip and pause state before resuming the sole miner.
