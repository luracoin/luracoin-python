#!/bin/bash
# Run as root on the target Pi from a trusted copy of this directory.
# Install only. Enabling or starting either unit is a separate operator action.
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID -eq 0 && $# -eq 3 && $1 =~ ^[0-9a-f]{64}$ ]] || {
    echo 'Usage: sudo bash install.sh GENESIS_ID EDGE_A EDGE_B' >&2
    exit 1
}
test "$(uname -m)" = aarch64
/usr/bin/python3 -I - "$2" "$3" <<'PY'
import ipaddress,sys
nets = [ipaddress.ip_network("104.16.0.0/13"), ipaddress.ip_network("172.64.0.0/13")]
if {i for ip in sys.argv[1:] for i,net in enumerate(nets) if ipaddress.IPv4Address(ip) in net} != {0,1}:
    sys.exit("Expected one Cloudflare IPv4 address in each approved network")
PY
etc=/etc/luracoin-explorer
app=/opt/luracoin-explorer
units=/etc/systemd/system
install -d -o root -g root -m 0700 "$etc"
install -d -o root -g root -m 0755 "$app"
if [[ -f $etc/genesis.env ]]; then
    grep -Fxq "GENESIS_ID=$1" "$etc/genesis.env" || { echo "Genesis pin mismatch" >&2; exit 1; }
fi
printf 'GENESIS_ID=%s\n' "$1" > "$etc/genesis.env"
/usr/bin/python3 -I - <<'PY'
import base64,os
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
p=Path("/etc/luracoin-explorer/signing.key")
if not p.exists():
    with os.fdopen(os.open(p,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),"wb") as file:
        file.write(Ed25519PrivateKey.generate().private_bytes_raw())
key=Ed25519PrivateKey.from_private_bytes(p.read_bytes())
print("VERIFY_KEY",base64.b64encode(key.public_key().public_bytes_raw()).decode())
PY
install -m 0644 guard.py collector.py uploader.py "$app/"
for role in collector uploader; do
    user=lura-$role
    if ! id "$user" >/dev/null 2>&1; then
        useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$user"
    fi
    [[ $(id -Gn "$user") = "$user" && $(getent passwd "$user" | cut -d: -f7) = /usr/sbin/nologin ]]
    install -d -m 0755 "$units/$user.service.d"
    install -m 0644 isolation.conf "$units/$user.service.d/10-isolation.conf"
    install -m 0644 "$user.service" "$units/"
done
# Only the collector writes the spool. Setgid gives the uploader read access.
install -d -o lura-collector -g lura-uploader -m 2750 /var/lib/lura-outbox
printf '[Service]\nEnvironment=EDGE_A=%s EDGE_B=%s\nIPAddressAllow=%s/32 %s/32\n' \
   "$2" "$3" "$2" "$3" > "$units/lura-uploader.service.d/20-edge.conf"
systemd-analyze verify "$units/lura-collector.service" "$units/lura-uploader.service"
systemctl daemon-reload
