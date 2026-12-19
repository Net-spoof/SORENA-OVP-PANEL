#!/usr/bin/env bash
# Update only the existing node control API; do not reinstall OpenVPN.
set -Eeuo pipefail
umask 077
[[ $EUID == 0 ]] || { echo "Root required"; exit 1; }
MODE="${1:-}"
REV="${2:-}"
[[ "$MODE" == --preflight || "$MODE" == --apply ]] || exit 2
[[ "$REV" =~ ^[0-9a-f]{40}$ ]] || { echo "Pin a 40-character commit"; exit 2; }
TARGET=/opt/irangate-node-agent/node_control_server.py
UNIT=irangate-node-control.service
[[ -f "$TARGET" && ! -L "$TARGET" && -f /etc/irangate-node-agent.env ]] || { echo "Existing supported node installation required"; exit 1; }
systemctl is-active --quiet "$UNIT" || { echo "Node control service is not active"; exit 1; }
systemctl cat "$UNIT" | grep -Fq "ExecStart=/usr/bin/python3 $TARGET" || { echo "Unexpected node control service layout"; exit 1; }
exec 9>/run/lock/irangate-node-control-upgrade.lock
flock -n 9 || { echo "Another node control upgrade is running"; exit 1; }
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT
curl -fLsS --retry 2 "https://raw.githubusercontent.com/Net-spoof/SORENA-OVP-PANEL/$REV/node/install-node.sh" -o "$WORK/install.sh"
python3 - "$WORK" <<'PY'
from pathlib import Path
import sys
root=Path(sys.argv[1])
source=(root/"install.sh").read_text()
code=source.split("<<'CONTROL_PY_EOF'\n",1)[1].split("\nCONTROL_PY_EOF\n",1)[0]
if ('def kill_exact_session(' not in code or '"/kick-session"' not in code
        or '"/block-client-if-present"' not in code):
    raise SystemExit("Target revision lacks verified node session control")
compile(code,"node_control_server.py","exec")
(root/"node_control_server.py").write_text(code+"\n")
PY
echo "Node control preflight passed; OpenVPN and user data untouched"
[[ "$MODE" == --apply ]] || exit 0
BACK="$(mktemp /root/surena-node-control-XXXXXXXX.bak)"
cp -a "$TARGET" "$BACK"
rollback() {
    if cp -a "$BACK" "$TARGET" && systemctl restart "$UNIT" && systemctl is-active --quiet "$UNIT"; then
        echo "Node control update failed; previous file restored: $BACK" >&2
    else
        echo "CRITICAL: node control rollback not verified; backup: $BACK" >&2
    fi
}
install -m 755 "$WORK/node_control_server.py" "$TARGET" || { rollback; exit 1; }
if ! systemctl restart "$UNIT"; then rollback; exit 1; fi
sleep 2
if ! systemctl is-active --quiet "$UNIT"; then rollback; exit 1; fi
if ! python3 - <<'PY'
from pathlib import Path
import json
import re
import shlex
import urllib.request
env={}
for line in Path("/etc/irangate-node-agent.env").read_text().splitlines():
    line=line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key,value=line.split("=",1)
    parts=shlex.split(value,comments=False,posix=True)
    env[key.strip()]=parts[0] if parts else ""
token=env.get("NODE_TOKEN","")
if not token:
    raise SystemExit("NODE_TOKEN missing")
request=urllib.request.Request(
    "http://127.0.0.1:5024/health",
    headers={"Authorization":"Bearer "+token},
)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
opener=urllib.request.build_opener(NoRedirect(),urllib.request.ProxyHandler({}))
with opener.open(request,timeout=5) as response:
    raw=response.read(8193)
if len(raw)>8192:
    raise SystemExit("Oversized node control health response")
payload=json.loads(raw)
if (not isinstance(payload,dict) or payload.get("success") is not True
        or payload.get("status")!="ok" or payload.get("kick_session_api")!=2
        or payload.get("block_client_api")!=2
        or not all(isinstance(payload.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", payload[key])
                   for key in ("node_instance", "client_inventory"))):
    raise SystemExit("Node control health acknowledgement invalid")
print("NODE_CONTROL_HEALTH=PASS")
PY
then
    rollback
    exit 1
fi
echo "Node control updated to $REV; backup: $BACK"
