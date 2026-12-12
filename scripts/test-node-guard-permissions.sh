#!/usr/bin/env bash
# Exercise the real installer guard as nobody under restrictive umask.
set -Eeuo pipefail
umask 077
[[ "$EUID" == 0 ]]
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
chmod 0755 "$WORK"
python3 - "$ROOT/node/install-node.sh" "$WORK" <<'PY'
from pathlib import Path
import sys
src=Path(sys.argv[1]).read_text()
body=src.split("write_client_connect_guard() {\n",1)[1].split("\n}\n",1)[0]
dst=Path(sys.argv[2])
(dst/"guard-install.sh").write_text("set -Eeuo pipefail\numask 077\n"+body.replace("/etc/openvpn",str(dst))+"\n")
PY
bash "$WORK/guard-install.sh"
GUARD="$WORK/irangate-client-connect.sh"
[[ "$(stat -c '%a:%U:%G' "$GUARD")" == 750:root:nogroup ]]
for d in blocked-clients node-denied-clients; do
    [[ "$(stat -c '%a:%U:%G' "$WORK/$d")" == 710:root:nogroup ]]
done
runuser -u nobody -- env common_name=fixture "$GUARD"
for d in blocked-clients node-denied-clients; do
    touch "$WORK/$d/fixture"
    if runuser -u nobody -- env common_name=fixture "$GUARD"; then
        echo "Guard incorrectly allowed blocked fixture" >&2; exit 1
    fi
    rm "$WORK/$d/fixture"
done
chmod 0700 "$WORK/blocked-clients"
if runuser -u nobody -- env common_name=fixture "$GUARD"; then
    echo "Guard failed open with unreadable ACL directory" >&2; exit 1
fi
echo NODE_GUARD_PERMISSIONS_REGRESSION=PASS
