# Outbound block publisher for a private mainnet

This optional deployment is separate from the miner, wallet and Python
package. It targets Linux arm64 with systemd, cgroup v2 with IP filtering,
Landlock network ABI 4 or later, libseccomp, system Python 3, python3-cryptography
with raw Ed25519 key support and the system CA bundle. Tested on Ubuntu
26.04 arm64. The runtime has no Node.js or Cloudflare CLI dependency.

## Trust boundaries

- `lura-collector` can connect only to IPv4 loopback on TCP 8000. It reads
  local Explorer API v1 status and blocks, checks the pinned genesis and
  parent links, and signs a new seven-field object with a dedicated key
  passed as a systemd credential. The collector has no Internet access.
- `lura-uploader` reads signed envelopes via group permissions. It cannot
  change them or read the signing credential. It has its own next-height
  cursor. Its only destinations are two approved public Cloudflare IPv4
  addresses on TCP 443. The code fixes the TLS name, HTTP Host and path.
  It does not resolve DNS, honor proxy settings, follow redirects, parse
  response bodies or accept remote commands. Only an HTTP 204 advances
  the cursor.
- Each service uses a separate non-login user with no capabilities,
  read-only system files, no home access, no bind or listen operations,
  and a systemd IP allowlist. The guard adds per-process TCP port and
  stream socket restrictions. Its startup checks fail closed on missing
  kernel support. Never bypass these checks to get a green service.
- The two Cloudflare destinations are shared edge addresses. The OS
  restricts IPs and ports. TLS checks the hostname in the uploader.
  Cloudflare can see the public source address of HTTPS connections.
  Neither signed payloads nor the public API include that address.
  Public block times and heartbeat freshness reveal activity.

## Install

1. Confirm the node only listens on loopback and that the local read-only
   Explorer API is healthy. Do not change peer discovery or the miner unit.
   Obtain the genesis ID from the trusted original manifest. Independently
   check block zero against it.
2. Check the two current A records of `luracoin.com` on a trusted workstation
   and compare with [Cloudflare's ranges](https://www.cloudflare.com/ips-v4/).
   Only two exact public addresses are installed as /32 rules. If the
   provider changes ranges, review the installer and uploader together.
   Never add a broad subnet or remove the deny rule to restore service.
3. Review the files on the destination. Run the following from this
   directory, substituting the verified values.

```sh
python3 -B -m unittest discover -s .
sudo bash install.sh "$GENESIS_ID" "$EDGE_A" "$EDGE_B"
sudo systemctl start lura-collector
sudo journalctl -u lura-collector -n 10
sudo ls -l /var/lib/lura-outbox
```

The installer creates two dedicated users, the outbox, a root-only key,
the pinned configuration, runtime files, and systemd units with drop-ins.
It prints only the **public** verification key. Existing keys are reused.
Keep its private counterpart separate from the wallet. Never put it in
a repository or upload it to the Worker.

4. Deploy the independent Worker and D1 from the website repository's
   `chain/` directory, using the matching public key and genesis. Check
   that unverified writes fail. Inspect the signed outbox before publishing.
5. Verify the unit settings and start the uploader.

```sh
systemctl show lura-collector lura-uploader -p IPAddressAllow -p IPAddressDeny -p User
sudo systemctl start lura-uploader
sudo journalctl -u lura-uploader -n 10
curl -fsS https://luracoin.com/chain/status
curl --noproxy '*' -fsS http://127.0.0.1:8000/api/v1/status
sudo systemctl enable lura-collector lura-uploader
```

Match height and tip ID after catch-up. Check for fresh heartbeats even when
mining produces no new block. On a service upgrade, stop both roles before
reinstalling, then start the collector first. Recheck effective permissions.

## Pause, recover or migrate

Stop publication independently of mining with
`sudo systemctl disable --now lura-uploader`. Stop the collector separately
to stop archiving. The last public copy remains available.

The collector polls every 15 seconds and signs a heartbeat roughly every
minute. Keep the complete signed outbox for replay. At the target interval
this is approximately 175,200 small files per year. Monitor both disk space
and inodes. Never remove individual heights. The uploader retries the same
record on failure. A repeated block with identical fields is safe. A
repeated, late or outdated heartbeat is rejected until the next fresh one.

For a migration, stop the uploader and collector before the node snapshot.
Securely transfer the key and genesis configuration under
`/etc/luracoin-explorer/`, the signed archive under `/var/lib/lura-outbox/`
and the cursor under `/var/lib/lura-upload/`. On a clean destination,
restore the key and genesis first (root only), rerun the installer with
freshly verified edge addresses, restore the archive as
`lura-collector:lura-uploader` (directory 2750, files 0640), and restore
the cursor as `lura-uploader:lura-uploader` (directory 0700, file 0600).
Never reuse a cursor for a different database. Start only one publisher
after checking the chain. For a new empty D1, start at cursor zero.

On suspected key compromise, stop both services, block ingestion and
invalidate the public verifier. Compare the public chain with the trusted
local one. Provision a fresh key, rebuild the archive in an empty directory
from block zero, and replace the verifier. Use a fresh D1 if integrity is
uncertain. Never repair a projection by changing the actual blockchain.
