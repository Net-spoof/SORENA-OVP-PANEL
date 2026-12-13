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
# Exercise the exact restore helper functions on an isolated archive-like tree.
python3 - "$ROOT/node/install-node.sh" "$WORK" <<'PY'
import os, sys, grp, stat
from pathlib import Path
src=Path(sys.argv[1]).read_text()
body=src.split("<<'NODE_RESTORE_HELPER_EOF'\n",1)[1].split("\nNODE_RESTORE_HELPER_EOF\n",1)[0]
scope={"__name__":"restore_fixture"}
exec(compile(body,"node_restore_fixture.py","exec"),scope)
root=Path(sys.argv[2])
(root/"server").mkdir()
for p in (root/"server/server.key",root/"server/ta.key",root/"server/crl.pem"):
    p.write_text("fixture")
for p in (root/"blocked-clients",root/"node-denied-clients",root/"server"):
    os.chown(p,0,0);p.chmod(0o710)
guard=root/"irangate-client-connect.sh"
os.chown(guard,0,0);guard.chmod(0o755)
scope["normalize_runtime_permissions"](root)
scope["verify_restored_acl"](root)
gid=grp.getgrnam("nogroup").gr_gid
for p in (root/"blocked-clients",root/"node-denied-clients",root/"server"):
    assert p.stat().st_gid==gid and stat.S_IMODE(p.stat().st_mode)==0o710
assert stat.S_IMODE((root/"server/server.key").stat().st_mode)==0o600
assert stat.S_IMODE((root/"server/ta.key").stat().st_mode)==0o600
assert stat.S_IMODE((root/"server/crl.pem").stat().st_mode)==0o644
assert not list((root/"blocked-clients").iterdir())
assert not list((root/"node-denied-clients").iterdir())
print("NODE_RESTORE_ACL_REGRESSION=PASS")
PY
echo NODE_GUARD_PERMISSIONS_REGRESSION=PASS
