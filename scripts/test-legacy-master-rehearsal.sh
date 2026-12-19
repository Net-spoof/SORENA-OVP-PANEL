#!/usr/bin/env bash
# Real destructive rehearsal ONLY on pre-provisioned disposable legacy Master.
# No production data. The separate client probe must perform actual network IO.
set -Eeuo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REV="$(git -c safe.directory="$ROOT" -C "$ROOT" rev-parse HEAD)"
[[ $EUID -eq 0 && "$REV" =~ ^[a-f0-9]{40}$ ]] || exit 1
marker=/etc/surena-isolated-test
[[ -f "$marker" && ! -L "$marker" && "$(stat -c '%u:%a' "$marker")" == 0:600 && "$(cat "$marker")" == "$(cat /etc/machine-id)" ]] || { echo "Refusing non-disposable host"; exit 1; }
conf=/etc/surena-legacy-rehearsal.env
[[ -f "$conf" && ! -L "$conf" && "$(stat -c '%u:%a' "$conf")" == 0:600 ]] || { echo "Missing private rehearsal configuration"; exit 1; }
# Root-owned operator configuration; never put it or any credentials in Git.
set -a
source "$conf"
set +a
export SURENA_LEGACY_REHEARSAL=1
export SURENA_LEGACY_SOURCE_REV=85933a229c78eace8e98271fd4838c03cef99c8e
[[ "$(git hash-object /usr/local/bin/irangate-pg-usage-tick.py)" == 342cc54a9482e8fc5220b2afd7400c5a8c76136c ]] || { echo "Need pristine installed 85933a2 legacy VM"; exit 1; }
[[ ! -e /etc/irangate/wireguard-master.json ]] || { echo "Need pre-managed-WireGuard snapshot"; exit 1; }
: "${SURENA_FIXTURE_BACKUP:?synthetic old-format full backup}"
: "${SURENA_FIXTURE_OVPN:?existing synthetic OpenVPN profile}"
: "${SURENA_FIXTURE_CREDENTIALS:?private synthetic credentials JSON}"
: "${SURENA_LEGACY_CLIENT_PROBE:?independent client executable}"
: "${SURENA_LEGACY_WG_HOST:?test endpoint}"
for f in "$SURENA_FIXTURE_BACKUP" "$SURENA_FIXTURE_OVPN" "$SURENA_FIXTURE_CREDENTIALS"; do
    [[ -f "$f" && ! -L "$f" && "$(stat -c '%u:%a' "$f")" == 0:600 ]] || exit 1
done
[[ "$SURENA_FIXTURE_BACKUP" == *.tar.gz ]] || { echo "Legacy fixture must be old-format synthetic archive"; exit 1; }
probe="$SURENA_LEGACY_CLIENT_PROBE"
[[ "$probe" == /* && -x "$probe" && -f "$probe" && ! -L "$probe" && "$(stat -c '%u:%a' "$probe")" == 0:700 ]] || exit 1
EVIDENCE="$(mktemp -d /root/surena-legacy-rehearsal.XXXXXXXX)"
# Log private output on the disposable VM, not in Actions artifacts.
exec 3>&1
exec >"$EVIDENCE/run.log" 2>&1
ok(){ printf '%s\n' "$*" >&3; }
check_fixture(){
    python3 -I - "$ROOT/scripts" <<'PY'
import importlib.util,sys
from pathlib import Path
root=Path(sys.argv[1])
spec=importlib.util.spec_from_file_location("guard",root/"upgrade-data-guard.py")
g=importlib.util.module_from_spec(spec);spec.loader.exec_module(g)
conn=g.connect()
try:
    with conn.cursor() as c:
        c.execute("SELECT client_name FROM public.clients")
        names=[x[0] for x in c]
        assert "legacy-fixture" in names and all(n.startswith(("legacy-fixture","fixture-")) for n in names)
finally: conn.close()
assert all(p.stem.startswith(("legacy-fixture","fixture-")) for p in Path("/opt/irangate/database/clients").glob("*.json"))
PY
}
check_fixture
# Restore the known old-version synthetic backup on old code, not just pg_dump.
# The VM must have been provisioned and snapshotted from exact legacy code.
 /usr/local/bin/irangate-backup-v2-import --validate-only "$SURENA_FIXTURE_BACKUP"
 /usr/local/bin/irangate-backup-v2-import --restore "$SURENA_FIXTURE_BACKUP"
check_fixture
ok LEGACY_FIXTURE_RESTORE_PASS
python3 -I "$ROOT/scripts/upgrade-data-guard.py" capture > "$EVIDENCE/baseline.json"
python3 -I "$ROOT/scripts/legacy-master-guard.py" capture > "$EVIDENCE/legacy-wg.json"
old_binary="$(sha256sum /usr/local/bin/irangate-webpanel | cut -d' ' -f1)"
old_profile="$(sha256sum "$SURENA_FIXTURE_OVPN" | cut -d' ' -f1)"
bash "$ROOT/scripts/upgrade-surena-master-safe.sh" --preflight "$REV"
if SURENA_STAGING_FAIL_AFTER_CODE=1 bash "$ROOT/scripts/upgrade-surena-master-safe.sh" --apply "$REV" > "$EVIDENCE/fault.log" 2>&1; then
    echo "Injected failure unexpectedly passed"; exit 1
fi
grep -q 'ISOLATED_TEST_INJECTED_FAILURE_AFTER_CODE' "$EVIDENCE/fault.log"
grep -q 'CODE_ROLLBACK_RUNTIME_AND_DATA_CONTINUITY_PASS' "$EVIDENCE/fault.log"
[[ "$(sha256sum /usr/local/bin/irangate-webpanel | cut -d' ' -f1)" == "$old_binary" ]]
[[ "$(git hash-object /usr/local/bin/irangate-pg-usage-tick.py)" == 342cc54a9482e8fc5220b2afd7400c5a8c76136c ]]
python3 -I "$ROOT/scripts/upgrade-data-guard.py" check < "$EVIDENCE/baseline.json"
python3 -I "$ROOT/scripts/legacy-master-guard.py" check < "$EVIDENCE/legacy-wg.json"
ok LEGACY_REAL_CODE_ROLLBACK_PASS
bash "$ROOT/scripts/upgrade-surena-master-safe.sh" --apply "$REV"
[[ "$(cat /opt/surena-releases/CURRENT)" == "$REV" ]]
[[ ! -e /etc/irangate/wireguard-master.json ]]
[[ "$(sha256sum "$SURENA_FIXTURE_OVPN" | cut -d' ' -f1)" == "$old_profile" ]]
python3 -I "$ROOT/scripts/upgrade-data-guard.py" check < "$EVIDENCE/baseline.json"
ok LEGACY_REAL_CODE_UPGRADE_PASS
# The probe connects independently and leaves the tunnel up for the sample.
# traffic action transfers at least 1 MiB via that interface; disconnect
# action tears down only its disposable client. No secrets printed.
measure(){
    python3 -I - "$ROOT/scripts" "$1" <<'PY'
import importlib.util,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location("g",Path(sys.argv[1])/"upgrade-data-guard.py")
g=importlib.util.module_from_spec(spec);spec.loader.exec_module(g)
conn=g.connect()
try:
    with conn.cursor() as cur:
        cur.execute("SELECT COALESCE(t.total_bytes,0) FROM public.clients c LEFT JOIN public.traffic_totals t USING(client_name) WHERE c.client_name=%s",("legacy-fixture",))
        print(cur.fetchone()[0])
        source=sys.argv[2]
        cur.execute("SELECT COUNT(*) FROM public.active_sessions WHERE client_name=%s AND source_id=%s",("legacy-fixture",source))
        assert cur.fetchone()[0]>0,"No active protocol session in authoritative DB"
finally: conn.close()
PY
}
exercise(){
    local proto="$1" source="$2" profile="$3" before after
    timeout 180 "$probe" "$proto-connect" "$profile"
    systemctl start irangate-pg-usage-tick.service
    sleep 12
    systemctl start irangate-pg-usage-tick.service
    before="$(measure "$source")"
    timeout 180 "$probe" "$proto-traffic" "$profile"
    sleep 12
    systemctl start irangate-pg-usage-tick.service
    after="$(measure "$source")"
    (( after-before >= 1048576 ))
    timeout 90 "$probe" "$proto-disconnect" "$profile"
    ok "LEGACY_REAL_${proto}_TRAFFIC_AND_SHARED_ACCOUNTING_PASS"
}
exercise openvpn local "$SURENA_FIXTURE_OVPN"
bash "$ROOT/scripts/install-wireguard-master.sh" --check-only --host "$SURENA_LEGACY_WG_HOST" --port 49500
bash "$ROOT/scripts/install-wireguard-master.sh" --host "$SURENA_LEGACY_WG_HOST" --port 49500
# Use actual root login + API on the isolated private backend, then download
# the configuration from the SAME existing subscription token.
python3 -I - "$SURENA_FIXTURE_CREDENTIALS" "$EVIDENCE/wireguard.conf" <<'PY'
import json,sys,urllib.request,urllib.parse,os
from pathlib import Path
env=dict(x.split("=",1) for x in Path("/etc/irangate/webpanel.env").read_text().splitlines() if "=" in x and not x.startswith("#"))
base="http://127.0.0.1:"+str(int(env["WEBPANEL_PORT"]))
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
client=Path("/opt/irangate/database/clients/legacy-fixture.json")
before=json.loads(client.read_text())
creds=json.loads(Path(sys.argv[1]).read_text())
def post(path,body,token=None):
    headers={"Content-Type":"application/json"}
    if token: headers["Authorization"]="Bearer "+token
    req=urllib.request.Request(base+path,data=json.dumps(body).encode(),headers=headers,method="POST")
    with opener.open(req,timeout=90) as r: result=json.load(r)
    assert result["success"] is True
    return result["data"]
token=post("/api/login",{"username":creds["username"],"password":creds["password"]})["token"]
for _ in range(2): post("/api/clients/legacy-fixture/wireguard/enable",{},token)
after=json.loads(client.read_text())
assert all(after.get(k)==v for k,v in before.items() if not k.startswith("wireguard_"))
assert after["wireguard_enabled"] is True
sub=before["subscription_token"]
with opener.open(base+"/sub/"+urllib.parse.quote(sub,safe="")+"/wireguard.conf",timeout=30) as r:
    profile=r.read(65536)
assert b"[Interface]" in profile and b"[Peer]" in profile and b":49500" in profile
fd=os.open(sys.argv[2],os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
with os.fdopen(fd,"wb") as out:out.write(profile)
PY
exercise wireguard wireguard "$EVIDENCE/wireguard.conf"
python3 -I "$ROOT/scripts/upgrade-data-guard.py" check < "$EVIDENCE/baseline.json"
python3 -I "$ROOT/scripts/legacy-master-guard.py" check < "$EVIDENCE/legacy-wg.json"
check_fixture
ok "LEGACY_MASTER_REHEARSAL_PASS commit=$REV"
