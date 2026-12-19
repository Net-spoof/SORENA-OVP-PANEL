#!/usr/bin/env bash
# Replace only the installed node backup restore helper, not the listener.
set -Eeuo pipefail
umask 077
[[ "$EUID" == 0 ]]
MODE="${1:-}"
[[ "$MODE" == --preflight || "$MODE" == --apply ]]
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
TARGET=/usr/local/sbin/irangate-node-restore-v1
[[ -f "$TARGET" && ! -L "$TARGET" && -f /etc/irangate-node-agent.env ]]
[[ ! -e /etc/irangate-db.env ]]
[[ -x /usr/local/sbin/irangate-node-pki-compat && -x /usr/local/sbin/irangate-node-backup-v1 ]]
systemctl is-active --quiet openvpn-server@server.service
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
python3 - "$ROOT/node/install-node.sh" "$WORK/helper" <<'PY'
from pathlib import Path
import sys
src=Path(sys.argv[1]).read_text()
code=src.split("<<'NODE_RESTORE_HELPER_EOF'\n",1)[1].split("\nNODE_RESTORE_HELPER_EOF\n",1)[0]
assert "def verify_restored_acl(" in code and "def normalize_runtime_permissions(" in code
compile(code,"irangate-node-restore-v1","exec")
Path(sys.argv[2]).write_text(code+"\n")
PY
bash "$ROOT/scripts/test-node-guard-permissions.sh"
echo NODE_RESTORE_HELPER_PREFLIGHT=PASS
[[ "$MODE" == --apply ]] || exit 0
exec 9>/run/irangate-node-pki.lock
flock -w 15 9
BACK="$(mktemp -d /root/surena-node-restore-helper.XXXXXXXX)"
cp -a "$TARGET" "$BACK/"
STAGED="$(mktemp /usr/local/sbin/.surena-node-restore.XXXXXXXX)"
install -o root -g root -m 0755 "$WORK/helper" "$STAGED"
mv -fT "$STAGED" "$TARGET"
if ! "$TARGET" --help >/dev/null; then
    cp -a "$BACK/irangate-node-restore-v1" "$TARGET"
    echo "Restore helper update failed; original restored" >&2
    exit 1
fi
echo "NODE_RESTORE_HELPER_UPDATE=PASS backup=$BACK"
