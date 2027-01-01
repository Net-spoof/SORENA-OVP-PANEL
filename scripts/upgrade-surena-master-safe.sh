#!/usr/bin/env bash
# Safely stage and optionally deploy repository CODE onto an existing Master.
# Never rerun the fresh-machine .run on a populated Master.
set -Eeuo pipefail
umask 077
export PATH="/usr/local/go/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"
MODE="$1"
REV="$2"
AUTH_OPTS=()
# Repository is public. Authentication is optional and only used if supplied.
if [[ -n "${SURENA_GITHUB_AUTH_CONFIG:-}" ]]; then
    AUTH="${SURENA_GITHUB_AUTH_CONFIG}"
    [[ -f "$AUTH" && ! -L "$AUTH" ]] || {
        echo "Invalid optional SURENA_GITHUB_AUTH_CONFIG" >&2
        exit 1
    }
    AUTH_OPTS=(--config "$AUTH")
fi
FRONT="/opt/irangate/webpanel/frontend"
BIN="/usr/local/bin/irangate-webpanel"
CLI="/usr/local/bin/irangate"
BACK=""
CHANGED=0
DONE=0
TICK_TIMER_WAS_ACTIVE=0
OPENVPN_V7_TIMER_WAS_ACTIVE=0
WG_WAS_ACTIVE=0
WG_EXPECTED=0
WG_STATE=/etc/irangate/wireguard-master.json
WG_TOOL=/usr/local/sbin/irangate-wireguard
WG_PROBE="${SURENA_WG_PROBE:-}"
# Use the same probe discovery as the managed menu. A configured probe is
# still mandatory; an ordinary modern update needs no separate probe VPS.
if [[ -z "$WG_PROBE" && ( -e /etc/irangate/update-wg-probe || -L /etc/irangate/update-wg-probe ) ]]; then
    WG_PROBE=/etc/irangate/update-wg-probe
fi
WG_EXTERNAL_REQUIRED="${SURENA_REQUIRE_EXTERNAL_WG_PROBE:-0}"
[[ "$WG_EXTERNAL_REQUIRED" == 0 || "$WG_EXTERNAL_REQUIRED" == 1 ]] || {
    echo "SURENA_REQUIRE_EXTERNAL_WG_PROBE must be 0 or 1" >&2
    exit 1
}
LEGACY=0
LEGACY_REV=85933a229c78eace8e98271fd4838c03cef99c8e
LEGACY_ACCOUNTING_STARTED=0
LEGACY_TIMERS=()
LEGACY_QUIESCED=0
STAGING_FAULT=0
CREDENTIAL_LOCK_HELD=0

log() { printf '[SURENA UPGRADE] %s\n' "$*"; }
die() { log "STOP: $*" >&2; exit 1; }
[[ "$EUID" -eq 0 ]] || die "Must run as root"
isolated_lab_hostname_matches() {
    local hostname_file=/etc/surena-lab-hostname
    [[ -f "$hostname_file" && ! -L "$hostname_file" && "$(stat -c '%u:%a' "$hostname_file")" == 0:600 &&
       "$(cat "$hostname_file")" == "$(hostname)" ]]
}
UUID_ACTIVE=0
if [[ -e /etc/surena-node-uuid-persistent-lab.json || -L /etc/surena-node-uuid-persistent-lab.json ]]; then
    isolated_lab_hostname_matches && [[ -f /etc/surena-isolated-test && ! -L /etc/surena-isolated-test && "$(stat -c '%u:%a' /etc/surena-isolated-test)" == 0:600 ]] &&
        cmp -s /etc/surena-isolated-test /etc/machine-id || die "Persistent UUID upgrade is isolated-lab only"
    UUID_ACTIVE=1
fi
[[ "$MODE" == --preflight || "$MODE" == --apply ]] || die "Usage: --preflight|--apply COMMIT"
[[ "$REV" =~ ^[a-f0-9]{40}$ ]] || die "Pin an exact 40-character commit"
for cmd in curl tar go python3 systemctl sha256sum pg_dump pg_restore flock timeout ss; do
    command -v "$cmd" >/dev/null || die "Missing $cmd"
done
[[ -s "$BIN" ]] || die "Master binary missing at $BIN (migrated servers may use another ExecStart; inspect systemctl cat irangate-webpanel)"
[[ -d "$FRONT" ]] || die "Master frontend missing at $FRONT (inspect WEBPANEL_STATIC_DIR in systemd config)"
[[ -f /etc/irangate-db.env ]] || die "PostgreSQL environment missing at /etc/irangate-db.env (inspect installed DB config; do not recreate blindly)"
PORT="$(sed -nE 's/^WEBPANEL_PORT=([0-9]+)$/\1/p' /etc/irangate/webpanel.env | tail -1)"
[[ "$PORT" =~ ^[0-9]+$ ]] || die "Unknown webpanel port"
health() {
    systemctl is-active --quiet irangate-webpanel &&
    curl --noproxy '*' -fsS --max-time 5 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1
}
# BEGIN RUNTIME GATES (also exercised by isolated regression fixtures).
db_health() {
    python3 -I - <<'PYDB'
from pathlib import Path
import psycopg2
try:
    for line in Path("/etc/irangate-db.env").read_text().splitlines():
        if line.startswith("IRANGATE_DB_DSN="):
            dsn=line.split("=",1)[1].strip().strip('"').strip("'")
            break
    else:
        raise ValueError("missing DSN")
    with psycopg2.connect(dsn,connect_timeout=5,options="-c statement_timeout=5000") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
            assert cur.fetchone()==(1,)
except Exception:
    raise SystemExit("PostgreSQL accounting database health check failed")
PYDB
}

wg_runtime_health() {
    systemctl is-active --quiet irangate-wireguard.service || return 1
    systemctl is-active --quiet irangate-pg-usage-tick.timer || return 1
    # Validate the actual kernel interfaces, not just the systemd oneshot.
    python3 -I - "$WG_STATE" "$WG_TOOL" <<'PYWG'
import ipaddress,json,subprocess,sys
from pathlib import Path
try:
    state=json.loads(Path(sys.argv[1]).read_text())
    status=json.loads(subprocess.check_output([sys.argv[2],"status"],timeout=20))
    assert status.get("enabled") is True and status.get("running") is True
    assert status.get("accounting_suspended", False) is False
    expected={k:v for k,v in state.get("locations",{}).items() if not v.get("retired",False)}
    rows={v["id"]:v for v in status["locations"]}
    assert len(rows)==len(status["locations"]) and set(rows)==set(expected)
    def check(iface,config,row):
        assert row.get("running") is True and int(row["port"])==int(config["port"])
        assert int(subprocess.check_output(["wg","show",iface,"listen-port"],timeout=5))==int(config["port"])
        assert subprocess.check_output(["wg","show",iface,"public-key"],timeout=5).decode().strip()==config["public"]
        link=json.loads(subprocess.check_output(["ip","-j","link","show","dev",iface],timeout=5))
        assert len(link)==1 and "UP" in link[0]["flags"]
        address=ipaddress.ip_interface(row["address"])
        assert address==ipaddress.ip_interface(config.get("address",row["address"]))
        addresses=json.loads(subprocess.check_output(["ip","-j","-4","addr","show","dev",iface],timeout=5))
        assert any(ipaddress.ip_interface(str(a["local"])+"/"+str(a["prefixlen"]))==address for d in addresses for a in d.get("addr_info",[]) if a.get("family")=="inet")
    check("surena-wg",state,status)
    for ident,config in expected.items():
        row=rows[ident]
        enabled=config.get("enabled",True)
        assert row.get("enabled") is enabled
        if enabled:
            check("swg-"+ident,config,row)
        else:
            assert row.get("running") is False
except Exception:
    raise SystemExit("WireGuard interface, configuration or runtime health check failed")
PYWG
}

openvpn_runtime_health() {
    python3 -I - <<'PYOVPN'
import json
import socket
import time
from pathlib import Path

ports = {7505}
config = Path("/opt/irangate/routing/openvpn-port-locations.json")
try:
    if config.is_file():
        for location in json.loads(config.read_text())["locations"]:
            if not location.get("enabled", True):
                continue
            port = location["management_port"]
            if type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("Invalid OpenVPN management port")
            ports.add(port)
    for port in sorted(ports):
        deadline = time.monotonic() + 5
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            sock.sendall(b"status 3\n")
            pending = b""
            size = 0
            header = False
            complete = False
            while time.monotonic() < deadline:
                sock.settimeout(max(0.001, deadline - time.monotonic()))
                block = sock.recv(65536)
                size += len(block)
                if not block or size > 8 * 1024 * 1024:
                    break
                lines = (pending + block).split(b"\n")
                pending = lines.pop()
                lines = [line.rstrip(b"\r") for line in lines]
                header |= any(line.startswith(b"HEADER\tCLIENT_LIST\t") for line in lines)
                if b"END" in lines and header:
                    complete = True
                    break
            if not complete:
                raise RuntimeError("Invalid OpenVPN management response")
except (OSError, ValueError, TypeError, KeyError, RuntimeError):
    raise SystemExit("OpenVPN management health check failed")
PYOVPN
}

ikev2_runtime_health() {
    timeout 10 swanctl --list-sas >/dev/null 2>&1 || return 1
    [[ -n "$(ss -H -lun 'sport = :500')" && -n "$(ss -H -lun 'sport = :4500')" ]]
}

retained_protocol_health() {
    local unit
    for unit in "${RUNTIME_UNITS_WERE_ACTIVE[@]}"; do
        systemctl is-active --quiet "$unit" || return 1
    done
    if (( OPENVPN_WAS_ACTIVE )); then openvpn_runtime_health || return 1; fi
    if (( IKEV2_WAS_ACTIVE )); then ikev2_runtime_health || return 1; fi
}

runtime_baseline() {
    local unit
    WG_EXPECTED=0
    WG_WAS_ACTIVE=0
    TICK_TIMER_WAS_ACTIVE=0
    OPENVPN_WAS_ACTIVE=0
    IKEV2_WAS_ACTIVE=0
    IKEV2_FINAL_WAS_ACTIVE=0
    IKEV2_STATS_WAS_ACTIVE=0
    RUNTIME_UNITS_WERE_ACTIVE=()
    if [[ -e "$WG_STATE" || -L "$WG_STATE" ]]; then
        [[ -f "$WG_STATE" && ! -L "$WG_STATE" && -x "$WG_TOOL" ]] || return 1
        WG_EXPECTED=1
    fi
    if systemctl is-active --quiet irangate-wireguard.service; then WG_WAS_ACTIVE=1; fi
    if systemctl is-active --quiet irangate-pg-usage-tick.timer; then TICK_TIMER_WAS_ACTIVE=1; fi
    for unit in openvpn@server.service openvpn-server@server.service strongswan.service strongswan-starter.service \
        irangate-openvpn-port-locations.service irangate-ikev2-stats.timer \
        irangate-pg-enforcer.timer irangate-pg-sync-clients.timer irangate-node-usage-sync.timer; do
        if systemctl is-active --quiet "$unit"; then
            RUNTIME_UNITS_WERE_ACTIVE+=("$unit")
            case "$unit" in
                openvpn@server.service|openvpn-server@server.service) OPENVPN_WAS_ACTIVE=1;;
                strongswan.service|strongswan-starter.service) IKEV2_WAS_ACTIVE=1;;
                irangate-ikev2-stats.timer) IKEV2_STATS_WAS_ACTIVE=1;;
            esac
        fi
    done
    if systemctl is-active --quiet irangate-ikev2-final-accounting.service; then
        IKEV2_FINAL_WAS_ACTIVE=1
    fi
    db_health || return 1
    if (( WG_EXPECTED )); then
        (( WG_WAS_ACTIVE && TICK_TIMER_WAS_ACTIVE )) || return 1
        wg_runtime_health || return 1
    elif (( WG_WAS_ACTIVE )); then
        return 1
    fi
    retained_protocol_health
}

run_wg_probe() {
    local phase="$1"
    (( WG_EXPECTED )) || return 0
    if [[ -z "$WG_PROBE" ]]; then
        if [[ "${WG_EXTERNAL_REQUIRED:-0}" == 1 ]]; then
            log "WG_EXTERNAL_CLIENT_PROBE_REQUIRED phase=$phase; no configured probe"
            return 1
        fi
        # The managed modern upgrade has always supported local recovery
        # without an external VPS. Make the CLI consistent with it.
        # Keep the older legacy migration gate unchanged: an operator must
        # explicitly opt in to its existing recovery/local-only modes.
        if (( ${LEGACY:-0} )) &&
            [[ "${SURENA_ALLOW_LOCAL_WG_RECOVERY:-}" != 1 ]] &&
            [[ -n "$PANEL_DOMAIN" || "${SURENA_CONFIRM_LOCAL_ONLY:-}" != 1 ]]; then
            return 1
        fi
        wg_runtime_health || return 1
        log "WG_LOCAL_RUNTIME_PASS phase=$phase; WG_EXTERNAL_CLIENT_PROBE=NOT_TESTED"
        return 0
    fi
    [[ "$WG_PROBE" == /* && -f "$WG_PROBE" && ! -L "$WG_PROBE" && -x "$WG_PROBE" ]] || return 1
    local uid mode
    read -r uid mode < <(stat -c '%u %a' "$WG_PROBE") || return 1
    [[ "$uid" == 0 && "$mode" =~ ^[0-7]{3,4}$ ]] || return 1
    (( (8#$mode & 0022) == 0 )) || return 1
    if ! timeout 120 "$WG_PROBE" "$phase" >/dev/null 2>&1; then
        log "WG_EXTERNAL_CLIENT_PROBE_FAILED phase=$phase; configured probe is mandatory"
        return 1
    fi
    log "WG_CLIENT_PROBE_PASS phase=$phase"
}

restore_runtime() {
    local phase="$1"
    db_health || return 1
    if (( TICK_TIMER_WAS_ACTIVE )); then
        systemctl start irangate-pg-usage-tick.timer || return 1
        systemctl is-active --quiet irangate-pg-usage-tick.timer || return 1
        systemctl start irangate-pg-usage-tick.service || return 1
    fi
    if (( WG_EXPECTED )); then
        (( TICK_TIMER_WAS_ACTIVE )) || return 1
        systemctl start irangate-wireguard.service || return 1
        # A successful start job does not prove the next accounting tick
        # will succeed, or that enabled additional interfaces exist.
        systemctl start irangate-pg-usage-tick.service || return 1
        wg_runtime_health || return 1
        run_wg_probe "$phase" || return 1
        wg_runtime_health || return 1
    fi
    db_health || return 1
    if (( TICK_TIMER_WAS_ACTIVE )); then
        systemctl is-active --quiet irangate-pg-usage-tick.timer || return 1
    fi
    health || return 1
    return 0
}
# END RUNTIME GATES
# The installed source checkout may not prove installed binary provenance.
# Recognize the old runtime and require explicit exact source confirmation.
if ! grep -q 'WIREGUARD_TOOL' /usr/local/bin/irangate-pg-usage-tick.py; then
    LEGACY=1
    command -v git >/dev/null || die "git required to identify installed legacy accounting"
    legacy_tick_hash="$(git hash-object /usr/local/bin/irangate-pg-usage-tick.py)"
    # The v6 hotfix was deployed independently of the webpanel release marker.
    # Recognize its exact accounting bundle; never infer provenance from CURRENT.
    case "$legacy_tick_hash" in
        342cc54a9482e8fc5220b2afd7400c5a8c76136c)
            LEGACY_REV=85933a229c78eace8e98271fd4838c03cef99c8e
            [[ ! -e /opt/irangate/traffic/pg_usage_accounting_v6.marker && ! -L /opt/irangate/traffic/pg_usage_accounting_v6.marker ]] ||
                die "Legacy v5 writer with v6 marker; audit accounting before upgrade"
            ;;
        9e4aba55efd9663aad6d950cee2cbd437b67789f)
            LEGACY_REV=5d5bd9bcbe627ca531f753173ed7dee39ad4a5b0
            [[ "$(git hash-object /usr/local/bin/irangate_local_snapshot.py)" == b60c9e85564f206bb7f2819c00c1a492afa95773 ]] ||
                die "Installed v6 snapshot identity module differs from reviewed hotfix"
            legacy_collector_hash="$(git hash-object /usr/local/bin/irangate-local-status-snapshot.py)"
            # Reviewed follow-up collector prefers management status 3 when
            # status v1 has unverifiable session identities. Keep exact hashes.
            case "$legacy_collector_hash" in
                1e743769871810ff52ecdbb33c6699117c31ef54|4a6181a3030ad4d413c4a98776bfcb7e7af71dd8) ;;
                *) die "Installed v6 status collector differs from reviewed hotfix" ;;
            esac
            [[ -f /opt/irangate/traffic/pg_usage_accounting_v6.marker && ! -L /opt/irangate/traffic/pg_usage_accounting_v6.marker ]] ||
                die "v6 accounting activation marker missing; reconcile before upgrade"
            [[ "$(systemctl show irangate-pg-usage-tick.service -p DropInPaths --value)" == "" ]] ||
                die "v6 accounting unit has overrides; audit effective writer before upgrade"
            legacy_unit_hash="$(git hash-object /etc/systemd/system/irangate-pg-usage-tick.service)"
            case "$legacy_collector_hash:$legacy_unit_hash" in
                1e743769871810ff52ecdbb33c6699117c31ef54:75c699711a32fc2c1e4986cf50e430d72dfd356b|4a6181a3030ad4d413c4a98776bfcb7e7af71dd8:bf64ef669d8ccf6cbef767d65d50f0fd0f62abdc) ;;
                *) die "Installed v6 collector/unit combination differs from reviewed hotfix" ;;
            esac
            # The deployed semicolon unit is backed up and replaced by the
            # candidate's && unit while accounting is quiesced, not beforehand.
            [[ "$(systemctl show irangate-pg-usage-tick.service -p FragmentPath --value)" == /etc/systemd/system/irangate-pg-usage-tick.service ]] ||
                die "Unexpected effective v6 accounting unit path"
            [[ ! -e /var/lib/surena-openvpn-accounting/enabled && ! -L /var/lib/surena-openvpn-accounting/enabled ]] ||
                die "Legacy v6 writer with active v7 capture; reconcile before upgrade"
            log "LEGACY_V6_ACCOUNTING_BUNDLE_VERIFIED"
            ;;
        *) die "Unrecognized legacy usage-tick hash; audit local modifications before upgrading" ;;
    esac
    log "LEGACY_MASTER_DETECTED: pre-WireGuard accounting runtime; verified source $LEGACY_REV"
    [[ "${SURENA_LEGACY_SOURCE_REV:-}" == "$LEGACY_REV" ]] || die "Confirm installed source revision with SURENA_LEGACY_SOURCE_REV=$LEGACY_REV after read-only audit"
    [[ ! -e "$WG_STATE" && ! -L "$WG_STATE" ]] || die "Unexpected managed WireGuard state on legacy accounting runtime"
fi
legacy_external_probe() {
    local phase="$1" probe="${SURENA_LEGACY_WEB_PROBE:-}" mode uid
    (( LEGACY )) || return 0
    [[ "$probe" == /* && -f "$probe" && ! -L "$probe" && -x "$probe" ]] || return 1
    read -r uid mode < <(stat -c '%u %a' "$probe") || return 1
    [[ "$uid" == 0 && "$mode" =~ ^[0-7]{3,4}$ ]] || return 1
    (( (8#$mode & 0022) == 0 )) || return 1
    timeout 120 "$probe" "$phase" "$PORT" >/dev/null 2>&1 || return 1
    log "LEGACY_EXTERNAL_WEB_PROBE_PASS phase=$phase"
}
check_web_access() {
    local script="$1" phase="$2"
    if (( LEGACY )) && [[ "$phase" != post-upgrade ]]; then
        python3 -I "$script" --legacy-backend || return 1
        legacy_external_probe "$phase" || return 1
    else
        python3 -I "$script" || return 1
    fi
}
health || die "Panel must be healthy before upgrade"
# Do not silently strand administrators when the new server binds loopback only.
PANEL_DOMAIN="$(sed -n 's/^PANEL_DOMAIN=//p' /etc/irangate/webpanel.env | tail -1)"
if [[ -n "$PANEL_DOMAIN" ]]; then
    curl --noproxy "*" --resolve "$PANEL_DOMAIN:443:127.0.0.1" -fsS --max-time 15 "https://$PANEL_DOMAIN/api/health" >/dev/null || die "Trusted TLS reverse proxy must work before upgrading"
else
    [[ "${SURENA_CONFIRM_LOCAL_ONLY:-}" == 1 ]] || die "Configure trusted TLS first, or explicitly confirm SSH-tunnel-only access with SURENA_CONFIRM_LOCAL_ONLY=1"
fi
jwt_secret="$(sed -n 's/^JWT_SECRET=//p' /etc/irangate/webpanel.env | head -n1)"
[[ "${#jwt_secret}" -ge 32 && "$jwt_secret" != "your-secret-key-change-this-in-production" ]] || die "Configure a secure JWT_SECRET before upgrading"
unset jwt_secret
# Do not start a version requiring encryption without a recoverable key.
backup_key=/etc/irangate/backup-encryption.passphrase
[[ -f "$backup_key" && ! -L "$backup_key" && "$(stat -c '%u:%a' "$backup_key")" == 0:600 ]] || die "Configure the root-owned backup passphrase file (0600) before upgrading; preserve the password offline"
[[ "$(wc -c < "$backup_key")" -ge 16 && "$(wc -c < "$backup_key")" -le 1025 ]] || die "Invalid backup passphrase length"
exec 9>/run/surena-code-upgrade.lock
flock -n 9 || die "Concurrent upgrade detected"
if [[ -n "${SURENA_EXPECTED_CURRENT:-}" ]]; then
    [[ "$SURENA_EXPECTED_CURRENT" =~ ^[0-9a-f]{40}$ && -f /opt/surena-releases/CURRENT && ! -L /opt/surena-releases/CURRENT && "$(cat /opt/surena-releases/CURRENT)" == "$SURENA_EXPECTED_CURRENT" ]] ||
        die "Installed release changed since menu confirmation; check updates again"
fi
runtime_baseline || die "Configured WireGuard/accounting/database unhealthy; repair and verify before upgrade (no code changed)"
if (( LEGACY )); then
    (( TICK_TIMER_WAS_ACTIVE )) || die "Legacy accounting timer must be active"
    [[ -f /etc/systemd/system/irangate-pg-usage-tick.service && ! -L /etc/systemd/system/irangate-pg-usage-tick.service ]] || die "Legacy accounting unit layout requires manual audit"
    for cmd in ssh unshare mount wg; do command -v "$cmd" >/dev/null || die "Missing legacy upgrade prerequisite $cmd"; done
    log "Legacy apply requires offsite SSH storage and an independently rehearsed restore"
    for unit in irangate-pg-sync-clients irangate-pg-enforcer irangate-node-usage-sync irangate-ikev2-stats; do
        if systemctl is-active --quiet "$unit.timer"; then LEGACY_TIMERS+=("$unit"); fi
    done
    if [[ "${SURENA_STAGING_FAIL_AFTER_CODE:-0}" == 1 || "${SURENA_LEGACY_REHEARSAL:-0}" == 1 ]]; then
        marker=/etc/surena-isolated-test
        [[ -f "$marker" && ! -L "$marker" && "$(stat -c "%u:%a" "$marker")" == 0:600 && "$(cat "$marker")" == "$(cat /etc/machine-id)" ]] || die "Rehearsal/fault injection requires dedicated isolated VM marker bound to machine-id"
        [[ "${SURENA_LEGACY_REHEARSAL:-0}" == 1 ]] || die "Fault injection only in explicit rehearsal"
        STAGING_FAULT="${SURENA_STAGING_FAIL_AFTER_CODE:-0}"
    fi
fi
# Explicit fault injection on the dedicated modern lab only. An accidental
# fault flag on any other modern server must stop before making changes.
if (( ! LEGACY )) && [[ "${SURENA_STAGING_FAIL_AFTER_CODE:-0}" == 1 ]]; then
    marker=/etc/surena-isolated-test
    [[ "$MODE" == --apply && "${SURENA_STAGING_ROLLBACK_REHEARSAL:-0}" == 1 && -z "$PANEL_DOMAIN" && "${SURENA_CONFIRM_LOCAL_ONLY:-}" == 1 ]] || die "Modern rollback fault injection requires explicit isolated local lab apply"
    isolated_lab_hostname_matches && [[ -f "$marker" && ! -L "$marker" && "$(stat -c '%u:%a' "$marker")" == 0:600 ]] && cmp -s "$marker" /etc/machine-id || die "Modern rollback fault injection requires machine-bound root-owned lab marker"
    STAGING_FAULT=1
fi
run_wg_probe preflight || die "WireGuard runtime or configured/required external probe failed; inspect the preceding health result"

WORK="$(mktemp -d /root/surena-stage.XXXXXXXX)"
# BEGIN IKEV2 CUTOVER GUARD
# The full backup can take minutes while the old panel is still serving.
# Establish the exact credential baseline only after quiescing its writers.
# Keep the canonical mutation lock through code installation and health check.
credential_files=(/opt/irangate/ikev2/users.tsv /etc/swanctl/conf.d/irangate-ikev2-users.conf /etc/swanctl/conf.d/irangate-ikev2-mschapv2.conf)
credential_lock_path=/opt/irangate/ikev2/.credentials.lock
declare -A credential_hash
acquire_credential_lock() {
    local f present=0
    for f in "${credential_files[@]}"; do
        if [[ -e "$f" || -L "$f" ]]; then present=1; fi
    done
    if (( ! present )) && [[ ! -e "$(dirname "$credential_lock_path")" ]]; then
        return 0
    fi
    [[ -d "$(dirname "$credential_lock_path")" && ! -L "$(dirname "$credential_lock_path")" ]] || return 1
    [[ ! -L "$credential_lock_path" ]] || return 1
    if [[ -e "$credential_lock_path" ]]; then
        [[ -f "$credential_lock_path" && "$(stat -c %u "$credential_lock_path")" == 0 ]] || return 1
    fi
    exec 7>>"$credential_lock_path"
    CREDENTIAL_LOCK_HELD=1
    flock -x -w 30 7 || return 1
    [[ "$(stat -Lc '%d:%i' "/proc/self/fd/7")" == "$(stat -Lc '%d:%i' "$credential_lock_path")" ]]
}
release_credential_lock() {
    if (( CREDENTIAL_LOCK_HELD )); then
        exec 7>&-
        CREDENTIAL_LOCK_HELD=0
    fi
}
record_credential_hashes() {
    local f
    for f in "${credential_files[@]}"; do
        if [[ -e "$f" || -L "$f" ]]; then
            [[ -f "$f" && ! -L "$f" ]] || return 1
            credential_hash["$f"]="$(sha256sum "$f" | cut -d' ' -f1)" || return 1
        else
            credential_hash["$f"]=MISSING
        fi
    done
}
check_credential_hashes() {
    local f current
    if (( CREDENTIAL_LOCK_HELD )); then
        [[ "$(stat -Lc '%d:%i' "/proc/self/fd/7")" == "$(stat -Lc '%d:%i' "$credential_lock_path")" ]] || return 1
    fi
    for f in "${credential_files[@]}"; do
        if [[ -e "$f" || -L "$f" ]]; then
            [[ -f "$f" && ! -L "$f" ]] || return 1
            current="$(sha256sum "$f" | cut -d' ' -f1)" || return 1
        else
            current=MISSING
        fi
        [[ "$current" == "${credential_hash[$f]:-UNSET}" ]] || return 1
    done
}
save_cutover_credentials() {
    local f path name dest remote expected actual
    local -a paths=()
    for f in "${credential_files[@]}"; do
        [[ "${credential_hash[$f]}" == MISSING ]] || paths+=("${f#/}")
    done
    (( ${#paths[@]} )) || return 0
    name=ikev2-cutover-credentials.tar.gz.enc
    path="$BACK/$name"
    # Retain exact late credentials in authenticated encryption, not plaintext.
    tar -C / -czf - "${paths[@]}" | "$BACK/recovery-webpanel" --seal-rollback-stream "$BACK/.pending-ikev2-cutover.tar.gz.enc" || return 1
    "$BACK/recovery-webpanel" --verify-rollback "$BACK/.pending-ikev2-cutover.tar.gz.enc" || return 1
    mv -T "$BACK/.pending-ikev2-cutover.tar.gz.enc" "$path" || return 1
    sync -f "$BACK" || return 1
    check_credential_hashes || return 1
    if (( LEGACY )); then
        dest="$SURENA_OFFSITE_SSH"
        remote="$(cat "$BACK/offsite-location.txt")" || return 1
        [[ "$remote" == "$dest:"* ]] || return 1
        remote="${remote#"$dest:"}"
        [[ "$remote" =~ ^/[a-zA-Z0-9_./-]+/upgrade\.[a-zA-Z0-9]+$ && "$remote" != *..* ]] || return 1
        local -a opts=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ForwardAgent=no -o ConnectTimeout=10 -o ServerAliveInterval=10 -o ServerAliveCountMax=2)
        expected="$(sha256sum "$path" | cut -d' ' -f1)" || return 1
        timeout 45 ssh "${opts[@]}" "$dest" "umask 077; set -C; cat > '$remote/$name'; chmod 600 '$remote/$name'; sync -f '$remote/$name'" < "$path" || return 1
        actual="$(timeout 45 ssh "${opts[@]}" "$dest" "cat '$remote/$name'" | sha256sum | cut -d' ' -f1)" || return 1
        [[ "$expected" == "$actual" ]] || return 1
        printf '%s  %s\n' "$expected" "$name" >> "$BACK/offsite-sha256.txt" || return 1
    fi
    log "IKEV2_CUTOVER_CREDENTIAL_BACKUP_VERIFIED"
}
# END IKEV2 CUTOVER GUARD

check_data_continuity() {
    "$BACK/recovery-webpanel" --open-rollback-stream "$BACK/data-continuity.json.dump.enc" |
        python3 -I "$BACK/upgrade-data-guard.py" check
}
restart_legacy_timers() {
    (( LEGACY_QUIESCED )) || return 0
    local unit
    for unit in "${LEGACY_TIMERS[@]}"; do
        systemctl start "$unit.timer" || return 1
        systemctl is-active --quiet "$unit.timer" || return 1
    done
}
rollback_code() {
    local unit file loaded
    systemctl stop irangate-webpanel || return 1
    unit=irangate-ikev2-final-accounting.service
    if [[ -f "/etc/systemd/system/$unit" && ! -L "/etc/systemd/system/$unit" ]]; then
        systemctl stop "$unit" || return 1
        if [[ ! -e "$BACK/units/$unit" && ! -L "$BACK/units/$unit" ]]; then
            systemctl disable "$unit" || return 1
            rm -f "/etc/systemd/system/$unit" || return 1
        else
            cp -a --remove-destination "$BACK/units/$unit" "/etc/systemd/system/$unit" || return 1
        fi
    fi
    for unit in irangate-wireguard.service irangate-pg-usage-tick.timer irangate-pg-usage-tick.service irangate-openvpn-final-accounting-activate.service irangate-openvpn-final-accounting-activate.timer; do
        loaded="$(systemctl show -p LoadState --value "$unit")" || return 1
        if [[ "$loaded" != not-found ]]; then
            systemctl stop "$unit" || return 1
        fi
    done
    for unit in irangate-wireguard.service irangate-pg-usage-tick.service irangate-openvpn-final-accounting-activate.service irangate-openvpn-final-accounting-activate.timer; do
        if [[ -f "$BACK/units/$unit" ]]; then
            cp -a "$BACK/units/$unit" "/etc/systemd/system/$unit" || return 1
        elif [[ "$unit" == irangate-wireguard.service || "$unit" == irangate-openvpn-final-accounting-activate.service || "$unit" == irangate-openvpn-final-accounting-activate.timer ]]; then
            rm -f "/etc/systemd/system/$unit" || return 1
        fi
    done
    systemctl daemon-reload || return 1
    if [[ -d "$BACK/frontend" ]]; then
        rm -rf -- "$FRONT" || return 1
        cp -a "$BACK/frontend" "$FRONT" || return 1
    fi
    if [[ -d "$BACK/subscription-ui" ]]; then
        local sub_conf
        for sub_conf in irangate-panel-domain.conf irangate-subscription.conf; do
            if [[ -f "$BACK/subscription-ui/$sub_conf" ]]; then
                cp -a "$BACK/subscription-ui/$sub_conf" "/etc/nginx/conf.d/$sub_conf" || return 1
            elif [[ -f "$BACK/subscription-ui/$sub_conf.absent" ]]; then
                rm -f "/etc/nginx/conf.d/$sub_conf" || return 1
            fi
        done
        if [[ -d "$BACK/subscription-ui/sorena-sub-ui.before" ]]; then
            rm -rf -- /var/www/sorena-sub-ui || return 1
            cp -a "$BACK/subscription-ui/sorena-sub-ui.before" /var/www/sorena-sub-ui || return 1
        elif [[ -f "$BACK/subscription-ui/sorena-sub-ui.absent" ]]; then
            rm -rf -- /var/www/sorena-sub-ui || return 1
        fi
        nginx -t >/dev/null 2>&1 && systemctl reload nginx || return 1
    fi
    for file in "$BACK"/bin/*; do
        if [[ -e "$file" || -L "$file" ]]; then cp -a --remove-destination "$file" "/usr/local/bin/$(basename "$file")" || return 1; fi
    done
    for file in "$BACK"/sbin/*; do
        if [[ -e "$file" || -L "$file" ]]; then cp -a --remove-destination "$file" "/usr/local/sbin/$(basename "$file")" || return 1; fi
    done
    # Remove only newly introduced files that did not exist before the upgrade.
    if [[ -f "$BACK/absent-code.txt" ]]; then
        while IFS= read -r file; do
            [[ -n "$file" ]] || continue
            rm -f -- "$file" || return 1
        done < "$BACK/absent-code.txt"
    fi
    systemctl daemon-reload || return 1
    systemctl start irangate-webpanel || return 1
    local n
    for n in $(seq 1 45); do
        if health; then break; fi
        sleep 1
    done
    restore_runtime rollback || return 1
    if (( IKEV2_FINAL_WAS_ACTIVE )); then
        systemctl start irangate-ikev2-final-accounting.service || return 1
    fi
    restart_legacy_timers || return 1
    retained_protocol_health || return 1
    # Failure before capture has not installed new code. Restore service
    # availability but do not claim a verified continuity check.
    [[ -f "$BACK/data-continuity.json.dump.enc" ]] || return 1
    check_data_continuity || return 1
    python3 -I "$BACK/check-node-uuid-upgrade-lab.py" check --baseline "$BACK/uuid-baseline.json" || return 1
    check_web_access "$BACK/check-master-web-access.py" rollback || return 1
    if (( LEGACY )); then
        "$BACK/recovery-webpanel" --open-rollback-stream "$BACK/legacy-wg.dump.enc" |
            python3 -I "$BACK/legacy-master-guard.py" check || return 1
    fi
    if [[ -n "$PANEL_DOMAIN" ]]; then
        curl --noproxy "*" --resolve "$PANEL_DOMAIN:443:127.0.0.1" -fsS --max-time 15 "https://$PANEL_DOMAIN/api/health" >/dev/null || return 1
    fi
}

on_exit() {
    local rc=$?
    local safe_to_resume=0
    trap - EXIT
    release_credential_lock
    if [[ "$CHANGED" -eq 1 && "$DONE" -ne 1 ]]; then
        log "Recovery requested using $BACK"
        if (( LEGACY && LEGACY_ACCOUNTING_STARTED )); then
            # The new consumer may already have committed different epoch
            # identities. Preserve it and the live DB; do not revert to v5
            # or stop a functioning accounting pipeline after that boundary.
            log "LEGACY_ACCOUNTING_RECONCILIATION_REQUIRED: candidate retained; do not restore old dump or restart v5" >&2
            restart_legacy_timers || log "MANUAL SERVICE RECOVERY REQUIRED" >&2
            rc=1
        elif rollback_code; then
            safe_to_resume=1
            log "CODE_ROLLBACK_RUNTIME_AND_DATA_CONTINUITY_PASS (not a full data restore)"
        else
            log "MANUAL RECOVERY REQUIRED: $BACK" >&2
            rc=1
        fi
    else
        safe_to_resume=1
    fi
    if (( OPENVPN_V7_TIMER_WAS_ACTIVE && safe_to_resume && DONE != 1 )); then
        systemctl start irangate-openvpn-final-accounting-activate.timer ||
            log "Could not resume the previously active OpenVPN V7 activation timer" >&2
    fi
    rm -rf -- "$WORK"
    exit "$rc"
}
trap on_exit EXIT

# Keep the deferred V7 activator out of the way while the release and its
# accounting writers are being replaced. Resume it on rollback; the successful
# cutover schedules it again after CURRENT is committed.
if [[ "$MODE" == --apply ]] && systemctl is-active --quiet irangate-openvpn-final-accounting-activate.timer; then
    OPENVPN_V7_TIMER_WAS_ACTIVE=1
    systemctl stop irangate-openvpn-final-accounting-activate.timer ||
        die "Could not pause the OpenVPN V7 activation timer"
fi
# Do not replace the helper while a timer-triggered activation is mid-cutover.
for n in $(seq 1 600); do
    if ! systemctl is-active --quiet irangate-openvpn-final-accounting-activate.service; then
        break
    fi
    sleep 1
done
if systemctl is-active --quiet irangate-openvpn-final-accounting-activate.service; then
    die "OpenVPN V7 activation is still running; retry the panel update after it finishes"
fi

mkdir "$WORK/source" "$WORK/build"
log "Downloading pinned public source $REV"
curl -fLsS --retry 2 --connect-timeout 15 --max-time 240 \
    "${AUTH_OPTS[@]}" \
    "https://api.github.com/repos/Net-spoof/SORENA-OVP-PANEL/tarball/$REV" \
    -o "$WORK/source.tar.gz"
tar -tzf "$WORK/source.tar.gz" >/dev/null || die "Invalid source archive"
tar -xzf "$WORK/source.tar.gz" --strip-components=1 -C "$WORK/source"
SRC="$WORK/source"
# Validate the actual candidate and rollback writers before build or mutation.
python3 -I "$SRC/scripts/check-node-uuid-upgrade-lab.py" capture --source "$SRC/deploy/master/scripts" > "$WORK/uuid-baseline.json" || die "UUID upgrade preflight refused"
if (( UUID_ACTIVE )); then
    [[ "$(cat "$WORK/uuid-baseline.json")" != null ]] || die "UUID activation missing"
    log "UUID_UPGRADE_PREFLIGHT=PASS"
else
    [[ "$(cat "$WORK/uuid-baseline.json")" == null ]] || die "UUID mode without expected marker"
fi
[[ -s "$SRC/webpanel/backend/go.mod" ]] || die "Incomplete backend"
check_web_access "$SRC/scripts/check-master-web-access.py" preflight || die "Unsafe web access; fix HTTP/TLS or supply verified legacy backend external probe before upgrade"
if (( LEGACY )); then
    python3 -I "$SRC/scripts/legacy-master-guard.py" capture > "$WORK/legacy-wg.json"
    bash -n "$SRC/scripts/legacy-master-offsite-backup.sh"
    # Exercise the new read-only OpenVPN parser against the old live status
    # without publishing or altering accounting files.
    python3 -I - "$SRC/deploy/master/scripts" <<'PY_LEGACY_STATUS'
import importlib.util,sys
from pathlib import Path
directory=Path(sys.argv[1]);sys.path.insert(0,str(directory))
spec=importlib.util.spec_from_file_location("legacy_snapshot_probe",directory/"irangate-local-status-snapshot.py")
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
import time
def verify_legacy_status(collector, attempts=20, pause=time.sleep):
    # A status file and Management are sampled at different times.
    # Retry a changing live population without relaxing the identity gate.
    for attempt in range(1, attempts+1):
        rows=collector.read_status_files()
        payload,rejected,origin=collector.choose_snapshot(rows)
        count=len(payload["sessions"])
        if not rejected and count>=len(rows):
            print("LEGACY_OPENVPN_STATUS_PROBE", "PASS" if count else "NO_ACTIVE_SESSION_NOT_PROOF")
            return
        print("LEGACY_OPENVPN_STATUS_RETRY",attempt,"file_rows=",len(rows),"valid=",count,"rejected=",rejected,flush=True)
        if attempt<attempts:
            pause(3)
    raise SystemExit("Legacy local OpenVPN sessions cannot be identified safely by the new collector")
verify_legacy_status(module)
PY_LEGACY_STATUS
    log "LEGACY_WIREGUARD_BASELINE_CAPTURED (no configuration changed)"
fi
python3 "$SRC/scripts/test-master-upgrade-safety.py"
python3 -m py_compile "$SRC/scripts/normalize-master-capacity.py"
python3 -I "$SRC/scripts/normalize-master-capacity.py" --check || die "Capacity widening preflight refused; inspect OpenVPN/IKEv2 pool configuration before upgrading"
python3 -m py_compile "$SRC/deploy/master/scripts/irangate_local_snapshot.py" "$SRC/deploy/master/scripts/irangate-pg-sync-sessions.py"
if [[ -f "$SRC/deploy/master/wireguard/irangate-wireguard" ]]; then
    python3 "$SRC/deploy/master/wireguard/irangate-wireguard" self-test
    python3 "$SRC/deploy/master/wireguard/test_wireguard.py"
    python3 "$SRC/scripts/test-wireguard-routing.py"
    python3 -m py_compile "$SRC/scripts/irangate-openvpn-port-locations" "$SRC/deploy/master/scripts/irangate-pg-enforcer.py"
    python3 "$SRC/deploy/master/scripts/irangate-pg-enforcer.py" --self-test
    python3 "$SRC/deploy/master/scripts/irangate-pg-sync-clients.py" --self-test
    python3 "$SRC/scripts/test-openvpn-final-accounting.py"
    python3 "$SRC/scripts/test-wireguard-backup-roundtrip.py"
    python3 -m py_compile "$SRC/scripts/enable-openvpn-final-accounting.py"
    python3 -m py_compile "$SRC/deploy/master/scripts/irangate-pg-reset-client.py" "$SRC/deploy/master/scripts/irangate-pg-import-usage-state.py"
    bash -n "$SRC/scripts/install-wireguard-master.sh"
fi
for tool in irangate-pg-usage-tick.py irangate-local-status-snapshot.py irangate-node-usage-sync.py; do
    python3 -m py_compile "$SRC/deploy/master/scripts/$tool"
    python3 "$SRC/deploy/master/scripts/$tool" --self-test
done
# Both modules require the security-patched Go version. Let the Go command
# obtain the exact signed toolchain without modifying /usr/local/go.
export GOTOOLCHAIN=go1.26.12
[[ "$(go env GOVERSION)" == go1.26.12 ]] || die "Required patched Go toolchain unavailable"
log "Compiling SURENA Master and CLI without installing them (Go $(go env GOVERSION))"
(cd "$SRC/webpanel/backend" && go mod verify && go test -mod=readonly -count=1 ./... && CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$WORK/build/webpanel" .)
(cd "$SRC" && go mod verify && CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$WORK/build/cli" ./main.go)
bash -n "$SRC/scripts/ovp-panel"
python3 "$SRC/scripts/test-logrotate-access.py"
bash "$SRC/scripts/test-ikev2-credential-integrity.sh"
bash -n "$SRC/scripts/backup-v2/irangate-backup-v2-import-wrapper"
bash -n "$SRC/scripts/backup-v2/irangate-backup-v2-export-wrapper"
python3 -m py_compile "$SRC/deploy/master/scripts/irangate-backup-v2-export.py" "$SRC/deploy/master/scripts/irangate-backup-v2-import.py" "$SRC/deploy/master/scripts/irangate-pg-hourly-audit.py" "$SRC/deploy/master/scripts/irangate-audit-retention.py" "$SRC/scripts/backup-v2/ikev2-credential-guard.py"
python3 "$SRC/deploy/master/scripts/irangate-audit-retention.py" --self-test
bash -n "$SRC/deploy/master/scripts/install-audit-retention.sh"
python3 "$SRC/scripts/backup-v2/ikev2-credential-guard.py" --self-test
python3 "$SRC/scripts/backup-v2/ikev2-credential-guard.py" --live
python3 "$SRC/deploy/master/ikev2/irangate-ikev2-stats-snapshot.py" --self-test
log "IKEV2_CREDENTIAL_AND_BACKUP_TESTS=PASS"
log "Current then proposed webpanel SHA256:"
sha256sum "$BIN" "$WORK/build/webpanel"
[[ "$(df -Pk /root | awk 'END{print $4}')" -gt 2097152 ]] ||
    die "Require >2 GiB free on root volume for safe rollback"
if [[ "$MODE" == --preflight ]]; then
    log "PREFLIGHT PASSED: no live Master file modified"
    exit 0
fi

[[ -d /opt/irangate/database/clients && -s /opt/irangate/webpanel/nodes.json ]] ||
    die "Clients or nodes store missing"
BACK="$(mktemp -d /root/surena-code-rollback.XXXXXXXX)"
mkdir -p "$BACK/bin" "$BACK/sbin" "$BACK/units"
# Keep the compatible recovery binary even if the installed version rolls back.
install -m 0700 "$WORK/build/webpanel" "$BACK/recovery-webpanel"
install -m 0700 "$SRC/scripts/upgrade-data-guard.py" "$BACK/upgrade-data-guard.py"
install -m 0700 "$SRC/scripts/check-master-web-access.py" "$BACK/check-master-web-access.py"
install -m 0700 "$SRC/scripts/check-node-uuid-upgrade-lab.py" "$BACK/check-node-uuid-upgrade-lab.py"
cp "$WORK/uuid-baseline.json" "$BACK/uuid-baseline.json"
if (( LEGACY )); then
    install -m 0700 "$SRC/scripts/legacy-master-guard.py" "$BACK/legacy-master-guard.py"
    "$BACK/recovery-webpanel" --seal-rollback-stream "$BACK/legacy-wg.dump.enc" < "$WORK/legacy-wg.json"
    "$BACK/recovery-webpanel" --verify-rollback "$BACK/legacy-wg.dump.enc"
fi
for unit in irangate-wireguard.service irangate-pg-usage-tick.service irangate-openvpn-final-accounting-activate.service irangate-openvpn-final-accounting-activate.timer; do
    [[ ! -f "/etc/systemd/system/$unit" ]] || cp -a "/etc/systemd/system/$unit" "$BACK/units/"
done
IKEV2_FINAL_UNIT=irangate-ikev2-final-accounting.service
if [[ -e "/etc/systemd/system/$IKEV2_FINAL_UNIT" || -L "/etc/systemd/system/$IKEV2_FINAL_UNIT" ]]; then
    cp -a "/etc/systemd/system/$IKEV2_FINAL_UNIT" "$BACK/units/"
fi
log "Backup and database export: $BACK"
for f in irangate-webpanel irangate ovp-panel surena-panel irangate-routing \
         irangate-backup-v2-export irangate-backup-v2-import \
         irangate-backup-v2-export.py irangate-backup-v2-import.py irangate-node-migrate-restore irangate_uuid_maintenance.py \
         irangate-local-status-snapshot.py irangate_local_snapshot.py irangate-pg-sync-sessions.py irangate-node-usage-sync.py irangate-openvpn-accounting-hook.py \
         irangate-pg-usage-tick.py irangate-pg-enforcer.py irangate-pg-sync-clients.py irangate-pg-reset-client.py irangate-pg-hourly-audit.py irangate-pg-import-usage-state.py; do
    if [[ -e "/usr/local/bin/$f" || -L "/usr/local/bin/$f" ]]; then
        cp -a "/usr/local/bin/$f" "$BACK/bin/"
    else
        printf "%s\n" "/usr/local/bin/$f" >> "$BACK/absent-code.txt"
    fi
done
for f in irangate-ikev2 irangate-ikev2-credential-audit irangate-ikev2-backup-guard irangate-ikev2-stats-snapshot irangate-wireguard irangate-openvpn-port-locations irangate-enable-openvpn-final-accounting.py; do
    if [[ -e "/usr/local/sbin/$f" || -L "/usr/local/sbin/$f" ]]; then
        cp -a "/usr/local/sbin/$f" "$BACK/sbin/"
    else
        printf "%s\n" "/usr/local/sbin/$f" >> "$BACK/absent-code.txt"
    fi
done
cp -a "$FRONT" "$BACK/frontend"
# Code rollback files above are not user data. Sensitive data is streamed
# directly into authenticated encryption; no raw dump or tar is created.
declare -a sensitive=(opt/irangate/webpanel/nodes.json opt/irangate/database/clients)
if (( UUID_ACTIVE )); then sensitive+=(etc/surena-node-uuid-persistent-lab.json); fi
for f in /opt/irangate/ikev2/users.tsv /etc/swanctl/conf.d/irangate-ikev2-users.conf /etc/irangate/wireguard-master.json; do
    if [[ -f "$f" ]]; then
        sensitive+=("${f#/}")
    fi
done
# The staging names are not published until the producer also exits cleanly.
if ! tar -C / -czf - "${sensitive[@]}" | "$BACK/recovery-webpanel" --seal-rollback-stream "$BACK/.pending.tar.gz.enc"; then
    rm -f "$BACK/.pending.tar.gz.enc"
    die "Sensitive rollback archive failed"
fi
"$BACK/recovery-webpanel" --verify-rollback "$BACK/.pending.tar.gz.enc"
mv -T "$BACK/.pending.tar.gz.enc" "$BACK/private-files.tar.gz.enc"
if ! python3 - <<'PY' | "$BACK/recovery-webpanel" --seal-rollback-stream "$BACK/.pending.dump.enc"
import os,subprocess
from pathlib import Path
from psycopg2.extensions import parse_dsn,make_dsn
for line in Path('/etc/irangate-db.env').read_text().splitlines():
    if line.startswith('IRANGATE_DB_DSN='):
        dsn=parse_dsn(line.split('=',1)[1].strip().strip('"').strip("'"))
        break
else:
    raise SystemExit("DB DSN missing")
env=os.environ.copy()
password=dsn.pop('password',None)
if password: env['PGPASSWORD']=password
subprocess.run(['pg_dump','-Fc','--dbname',make_dsn(**dsn)],env=env,check=True,timeout=360)
PY
then
    rm -f "$BACK/.pending.dump.enc"
    die "Encrypted PostgreSQL dump failed"
fi
"$BACK/recovery-webpanel" --verify-rollback "$BACK/.pending.dump.enc"
# pg_restore --list may stop after the TOC; drain the remainder so the
# authenticated reader must finish without SIGPIPE.
"$BACK/recovery-webpanel" --open-rollback-stream "$BACK/.pending.dump.enc" | (pg_restore --list >/dev/null && cat >/dev/null)
mv -T "$BACK/.pending.dump.enc" "$BACK/postgresql.dump.enc"
sync -f "$BACK"
if (( LEGACY )); then
    [[ -n "${SURENA_OFFSITE_SSH:-}" ]] || die "Set SURENA_OFFSITE_SSH to independent SSH backup storage"
    # Mandatory operator confirmation: not automatic proof of a real rehearsal.
    [[ "${SURENA_LEGACY_REHEARSAL:-0}" == 1 || "${SURENA_LEGACY_REHEARSED_SHA:-}" == "$REV" ]] || die "Rehearse exact candidate on an isolated legacy VM and confirm SURENA_LEGACY_REHEARSED_SHA"
    bash "$SRC/scripts/legacy-master-offsite-backup.sh" "$SRC" "$BACK/recovery-webpanel" "$BACK" "$REV" || die "Full offsite encrypted backup failed; live code unchanged"
fi
# Recheck after the potentially lengthy backup, just before touching code.
# An accounting failure during staging is a blocker, not a reason to
# silently classify a configured tunnel as disabled.
previous_wg="$WG_EXPECTED"
previous_timer="$TICK_TIMER_WAS_ACTIVE"
runtime_baseline || die "Runtime became unhealthy during staging; no code changed"
[[ "$WG_EXPECTED" == "$previous_wg" && "$TICK_TIMER_WAS_ACTIVE" == "$previous_timer" ]] || die "Runtime configuration changed during staging"
run_wg_probe before-apply || die "WireGuard client probe failed before code changes"
check_web_access "$BACK/check-master-web-access.py" before-apply || die "Web access became unsafe during staging"
if (( TICK_TIMER_WAS_ACTIVE )); then
    systemctl start irangate-pg-usage-tick.service || die "Accounting tick failed before code changes"
fi
if (( WG_EXPECTED )); then wg_runtime_health || die "WireGuard stopped before code changes"; fi
python3 -I "$BACK/check-node-uuid-upgrade-lab.py" check --baseline "$BACK/uuid-baseline.json" --source "$SRC/deploy/master/scripts" || die "UUID state changed before upgrade"
log "Backups verified. Applying code files only; no user/usage writes."
CHANGED=1
if [[ "$WG_WAS_ACTIVE" -eq 1 ]]; then systemctl stop irangate-wireguard.service; fi
if (( LEGACY )); then
    LEGACY_QUIESCED=1
    for unit in "${LEGACY_TIMERS[@]}"; do
        systemctl stop "$unit.timer"
        systemctl stop "$unit.service"
    done
fi
# A 20-second accounting timer must not execute during a mixed-version install.
# Restore only an already-active timer; never silently enable a disabled timer.
if (( TICK_TIMER_WAS_ACTIVE )); then
    systemctl stop irangate-pg-usage-tick.timer
    systemctl stop irangate-pg-usage-tick.service
fi
systemctl stop irangate-webpanel
# Capture after stopping panel and usage tick, before changing any code.
if ! python3 -I "$BACK/upgrade-data-guard.py" capture |
    "$BACK/recovery-webpanel" --seal-rollback-stream "$BACK/.pending-data-continuity.dump.enc"; then
    rm -f "$BACK/.pending-data-continuity.dump.enc"
    die "Could not establish encrypted data continuity baseline"
fi
"$BACK/recovery-webpanel" --verify-rollback "$BACK/.pending-data-continuity.dump.enc"
mv -T "$BACK/.pending-data-continuity.dump.enc" "$BACK/data-continuity.json.dump.enc"
sync -f "$BACK"
acquire_credential_lock || die "Could not acquire IKEv2 credential mutation lock; no code installed"
python3 -I "$SRC/scripts/backup-v2/ikev2-credential-guard.py" --live || die "IKEv2 credentials inconsistent at cutover; no code installed"
record_credential_hashes || die "Could not establish IKEv2 credential baseline"
save_cutover_credentials || die "Could not verify latest encrypted IKEv2 credential backup; no code installed"
ORIG_CLIENTS="$(find /opt/irangate/database/clients -maxdepth 1 -name '*.json' -type f | wc -l)"
ORIG_NODES="$(sha256sum /opt/irangate/webpanel/nodes.json | cut -d' ' -f1)"
log "IKEV2_CUTOVER_BASELINE_CAPTURED (writers quiesced; no passwords printed)"
install -m 0755 "$WORK/build/webpanel" "$BIN"
install -m 0755 "$WORK/build/cli" "$CLI"
install -m 0755 "$SRC/deploy/master/scripts/irangate_local_snapshot.py" /usr/local/bin/irangate_local_snapshot.py
install -m 0755 "$SRC/deploy/master/scripts/irangate_uuid_maintenance.py" /usr/local/bin/irangate_uuid_maintenance.py
install -m 0755 "$SRC/deploy/master/scripts/irangate-openvpn-accounting-hook.py" /usr/local/bin/irangate-openvpn-accounting-hook.py
# Allow the unprivileged daemon to stat its own known acknowledgement token;
# filenames cannot be listed and marker contents remain root-only.
if [[ -d /var/lib/surena-openvpn-accounting/done ]]; then
    chmod 0711 /var/lib/surena-openvpn-accounting/done
fi
for f in irangate-local-status-snapshot.py irangate-pg-sync-sessions.py irangate-node-usage-sync.py \
         irangate-pg-usage-tick.py irangate-pg-enforcer.py irangate-pg-sync-clients.py irangate-pg-reset-client.py irangate-pg-hourly-audit.py irangate-pg-import-usage-state.py; do
    install -m 0755 "$SRC/deploy/master/scripts/$f" "/usr/local/bin/$f"
done
if [[ -f "$SRC/scripts/install-wireguard-master.sh" ]]; then
    bash "$SRC/scripts/install-wireguard-master.sh" --install-only --no-packages
fi
install -m 0755 "$SRC/scripts/ovp-panel" /usr/local/bin/ovp-panel
install -m 0755 "$SRC/scripts/enable-openvpn-final-accounting.py" /usr/local/sbin/irangate-enable-openvpn-final-accounting.py
install -m 0644 "$SRC/scripts/irangate-openvpn-final-accounting-activate.service" /etc/systemd/system/irangate-openvpn-final-accounting-activate.service
install -m 0644 "$SRC/scripts/irangate-openvpn-final-accounting-activate.timer" /etc/systemd/system/irangate-openvpn-final-accounting-activate.timer
systemctl daemon-reload
install -m 0755 "$SRC/deploy/master/scripts/irangate-node-migrate-restore" /usr/local/bin/irangate-node-migrate-restore
install -m 0755 "$SRC/scripts/irangate-openvpn-port-locations" /usr/local/sbin/irangate-openvpn-port-locations
[[ ! -f "$SRC/scripts/irangate-routing" ]] ||
    install -m 0755 "$SRC/scripts/irangate-routing" /usr/local/bin/irangate-routing
[[ ! -f "$SRC/deploy/master/ikev2/irangate-ikev2-stats-snapshot.py" ]] ||
    install -m 0755 "$SRC/deploy/master/ikev2/irangate-ikev2-stats-snapshot.py" \
        /usr/local/sbin/irangate-ikev2-stats-snapshot
if [[ ! -L "/etc/systemd/system/$IKEV2_FINAL_UNIT" ]]; then
    install -m 0644 "$SRC/deploy/master/systemd/$IKEV2_FINAL_UNIT" "/etc/systemd/system/$IKEV2_FINAL_UNIT"
    systemctl daemon-reload
fi
install -m 0755 "$SRC/deploy/master/ikev2/irangate-ikev2" \
    /usr/local/sbin/irangate-ikev2
install -m 0755 "$SRC/scripts/audit-ikev2-credential-parity.py" \
    /usr/local/sbin/irangate-ikev2-credential-audit
install -m 0755 "$SRC/scripts/backup-v2/ikev2-credential-guard.py" \
    /usr/local/sbin/irangate-ikev2-backup-guard
install -m 0755 "$SRC/deploy/master/scripts/irangate-backup-v2-export.py" \
    /usr/local/bin/irangate-backup-v2-export.py
install -m 0755 "$SRC/deploy/master/scripts/irangate-backup-v2-import.py" \
    /usr/local/bin/irangate-backup-v2-import.py
install -m 0755 "$SRC/scripts/backup-v2/irangate-backup-v2-export-wrapper" \
    /usr/local/bin/irangate-backup-v2-export
install -m 0755 "$SRC/scripts/backup-v2/irangate-backup-v2-import-wrapper" \
    /usr/local/bin/irangate-backup-v2-import
rm -rf -- "$FRONT"
cp -a "$SRC/webpanel/frontend" "$FRONT"
ln -sfn /usr/local/bin/ovp-panel /usr/local/bin/surena-panel
# A verified encrypted PostgreSQL backup already exists. The additive
# migration is compatible with older writers, which still log raw records.
# Code rollback deliberately retains the additive schema and live history.
python3 -I /usr/local/bin/irangate-pg-hourly-audit.py --apply || die "Hourly audit migration failed; no destructive database recovery attempted"
check_credential_hashes || die "IKEv2 credential data changed during code installation"
if (( STAGING_FAULT )); then die "ISOLATED_TEST_INJECTED_FAILURE_AFTER_CODE"; fi
systemctl start irangate-webpanel
OK=0
for n in $(seq 1 45); do
    if health; then OK=1; break; fi
    sleep 1
done
[[ "$OK" -eq 1 ]] || die "New panel failed health; rollback required"
if [[ -n "$PANEL_DOMAIN" ]]; then
    curl --noproxy "*" --resolve "$PANEL_DOMAIN:443:127.0.0.1" -fsS --max-time 15 "https://$PANEL_DOMAIN/api/health" >/dev/null || die "HTTPS health check failed after upgrade"
fi
# NetStyle v32 subscription-page layer; backup lands in the upgrade
# rollback directory so a failed update restores the previous nginx confs.
bash "$SRC/scripts/install-subscription-ui.sh" --backup-dir "$BACK/subscription-ui" ||
    die "Subscription UI installation failed; rollback required"
NOW_CLIENTS="$(find /opt/irangate/database/clients -maxdepth 1 -name '*.json' -type f | wc -l)"
NOW_NODES="$(sha256sum /opt/irangate/webpanel/nodes.json | cut -d' ' -f1)"
[[ "$NOW_CLIENTS" == "$ORIG_CLIENTS" && "$NOW_NODES" == "$ORIG_NODES" ]] ||
    die "Client count or nodes metadata unexpectedly changed"
check_credential_hashes || die "IKEv2 credential data changed during candidate startup"
/usr/local/sbin/irangate-ikev2-credential-audit --strict
/usr/local/sbin/irangate-ikev2-backup-guard --live
check_credential_hashes || die "IKEv2 credential data changed during final parity check"
log "IKEV2_CUTOVER_CREDENTIAL_CONTINUITY_PASS"
release_credential_lock
# Widen existing /24 VPN pools to /16 (server-side only; client configs and
# credentials unchanged). Runs after the credential cutover guard because it
# rewrites the IKEv2 pool line in the connection file, and before runtime
# restoration so the health checks below cover any restarted listener. The
# helper backs up every changed file under $BACK/capacity, ensures /16
# NAT/FORWARD, restarts only changed+running services, and self-rolls-back
# on failure. This disconnects Master OpenVPN/IKEv2 clients briefly when a
# pool actually widens; it is a no-op once widened.
python3 -I "$SRC/scripts/normalize-master-capacity.py" --apply --backup-dir "$BACK/capacity" || die "Capacity widening failed; backed-up pool configuration was restored by the helper"
# Install the narrow logrotate exception independently of VPN runtime.
# Preserve a verified maintenance fix even if a later code rollback occurs.
python3 "$SRC/deploy/master/scripts/irangate-install-logrotate-access" || die "OpenVPN logrotate access repair failed"
# Audit retention is a self-contained maintenance pair (script + daily timer);
# like the logrotate fix above, preserve it even if a later rollback occurs.
bash "$SRC/deploy/master/scripts/install-audit-retention.sh" || die "Audit retention install failed"
mkdir -p "/opt/surena-releases/$REV"
cp -a "$SRC/deploy" "$SRC/scripts" "$SRC/node" "$SRC/webpanel/backend" "/opt/surena-releases/$REV/"
if (( LEGACY )); then
    "$BACK/recovery-webpanel" --open-rollback-stream "$BACK/legacy-wg.dump.enc" |
        python3 -I "$BACK/legacy-master-guard.py" check || die "Legacy WireGuard changed before accounting restart"
    LEGACY_ACCOUNTING_STARTED=1
fi
restore_runtime post-upgrade || die "Database, accounting, WireGuard, client probe or panel health failed; recovery required"
if (( IKEV2_FINAL_WAS_ACTIVE )); then
    systemctl restart "$IKEV2_FINAL_UNIT" || die "IKEv2 final accounting could not resubscribe to strongSwan"
elif (( IKEV2_WAS_ACTIVE && IKEV2_STATS_WAS_ACTIVE )) &&
    [[ ! -e "$BACK/units/$IKEV2_FINAL_UNIT" && ! -L "$BACK/units/$IKEV2_FINAL_UNIT" ]]; then
    systemctl enable --now "$IKEV2_FINAL_UNIT" || die "IKEv2 final accounting could not subscribe to strongSwan"
fi
restart_legacy_timers || die "Legacy synchronization timers failed to resume"
retained_protocol_health || die "Previously active VPN or accounting services failed health checks"
check_data_continuity || die "Data continuity failed; do not overwrite live database automatically"
python3 -I "$BACK/check-node-uuid-upgrade-lab.py" check --baseline "$BACK/uuid-baseline.json" --source "$SRC/deploy/master/scripts" || die "UUID continuity failed"
check_web_access "$BACK/check-master-web-access.py" post-upgrade || die "Final web access check failed"
if (( LEGACY )); then
    "$BACK/recovery-webpanel" --open-rollback-stream "$BACK/legacy-wg.dump.enc" |
        python3 -I "$BACK/legacy-master-guard.py" check || die "Legacy WireGuard changed after upgrade"
fi
if [[ -n "$PANEL_DOMAIN" ]]; then
    curl --noproxy "*" --resolve "$PANEL_DOMAIN:443:127.0.0.1" -fsS --max-time 15 "https://$PANEL_DOMAIN/api/health" >/dev/null || die "Final HTTPS health check failed"
fi
log "RUNTIME_HEALTH_PASS previously active VPN protocols and accounting workers verified locally"
if (( WG_EXPECTED )) && [[ -z "$WG_PROBE" ]]; then
    log "WG_EXTERNAL_CLIENT_PROBE=NOT_TESTED; local runtime verified, external client path still requires validation"
fi
printf '%s\n' "$REV" > /opt/surena-releases/.CURRENT.new
mv -T /opt/surena-releases/.CURRENT.new /opt/surena-releases/CURRENT
DONE=1
log "SUCCESS: SURENA Master code updated to $REV"
log "Rollback data retained: $BACK"
log "Existing quotas and usage were NOT reset."
log "Previously inactive PostgreSQL usage timers remain disabled; V7 activation uses its own idle-safe timer."
OPENVPN_V7_SPOOL=/var/lib/surena-openvpn-accounting
OPENVPN_V7_PENDING="$OPENVPN_V7_SPOOL/activation-pending"
OPENVPN_V7_TIMER=irangate-openvpn-final-accounting-activate.timer
OPENVPN_V7_SERVICE=irangate-openvpn-final-accounting-activate.service
if [[ -f "$OPENVPN_V7_SPOOL/enabled" && ! -L "$OPENVPN_V7_SPOOL/enabled" ]]; then
    [[ ! -L "$OPENVPN_V7_PENDING" ]] && rm -f "$OPENVPN_V7_PENDING"
    systemctl disable --now "$OPENVPN_V7_TIMER" >/dev/null 2>&1 || true
    log "OPENVPN_V7_MARKER_PRESENT: existing final accounting configuration preserved"
else
    v7_ready=1
    for version in 2 3 4 5 6; do
        marker="/opt/irangate/traffic/pg_usage_accounting_v${version}.marker"
        [[ -f "$marker" && ! -L "$marker" ]] || { v7_ready=0; break; }
    done
    [[ -f /usr/local/bin/irangate-openvpn-accounting-hook.py && ! -L /usr/local/bin/irangate-openvpn-accounting-hook.py ]] || v7_ready=0
    if (( v7_ready )); then
        if [[ -L "$OPENVPN_V7_SPOOL" || ( -e "$OPENVPN_V7_SPOOL" && ! -d "$OPENVPN_V7_SPOOL" ) ]]; then
            log "OPENVPN_V7_AUTO_ACTIVATION_BLOCKED: unsafe accounting state directory" >&2
        elif [[ ! -d "$OPENVPN_V7_SPOOL" ]] && ! install -d -o root -g nogroup -m 0750 "$OPENVPN_V7_SPOOL"; then
            log "OPENVPN_V7_AUTO_ACTIVATION_BLOCKED: cannot prepare accounting state directory" >&2
        elif [[ -L "$OPENVPN_V7_PENDING" || -d "$OPENVPN_V7_PENDING" ]]; then
            log "OPENVPN_V7_AUTO_ACTIVATION_BLOCKED: unsafe pending marker path; inspect manually" >&2
        else
            marker_ready=1
            if [[ ! -e "$OPENVPN_V7_PENDING" ]]; then
                install -m 0600 /dev/null "$OPENVPN_V7_PENDING" || marker_ready=0
            else
                chmod 0600 "$OPENVPN_V7_PENDING" || marker_ready=0
            fi
            if (( marker_ready )) && systemctl daemon-reload && systemctl enable --now "$OPENVPN_V7_TIMER"; then
                systemctl start "$OPENVPN_V7_SERVICE" ||
                    log "OPENVPN_V7_AUTO_ACTIVATION_ATTEMPT_FAILED: timer will retry; inspect journal"
                if [[ -f "$OPENVPN_V7_SPOOL/enabled" && ! -L "$OPENVPN_V7_SPOOL/enabled" ]]; then
                    rm -f "$OPENVPN_V7_PENDING"
                    systemctl disable --now "$OPENVPN_V7_TIMER" >/dev/null 2>&1 || true
                    log "OPENVPN_V7_AUTO_ACTIVATION_PASS"
                else
                    log "OPENVPN_V7_AUTO_ACTIVATION_PENDING: activation will retry every minute when all OpenVPN listeners are idle"
                fi
            else
                log "OPENVPN_V7_AUTO_ACTIVATION_SCHEDULING_FAILED: pending marker retained; systemd timer could not be enabled" >&2
                if (( OPENVPN_V7_TIMER_WAS_ACTIVE )); then
                    systemctl start "$OPENVPN_V7_TIMER" >/dev/null 2>&1 || true
                fi
            fi
        fi
    else
        log "OPENVPN_V7_AUTO_ACTIVATION_BLOCKED: accounting migrations v2-v6 or the V7 hook are missing; no listener was restarted" >&2
    fi
fi
