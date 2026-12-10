#!/usr/bin/env bash
# Exercise exactly the shipped gate functions with mocked systemd and probes.
# Never access or modify a live server.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
source <(sed -n '/^# BEGIN RUNTIME GATES/,/^# END RUNTIME GATES/p' "$ROOT/scripts/upgrade-surena-master-safe.sh")
WG_STATE="$WORK/wg.json"
WG_TOOL="$WORK/tool"
WG_PROBE=""
PANEL_DOMAIN=""
SURENA_CONFIRM_LOCAL_ONLY=1
touch "$WG_STATE" "$WG_TOOL"
chmod 700 "$WG_TOOL"
wg=1;timer=1;db=1;tick=1;panel=1;iface=1;startwg=1
log(){ :; }
db_health(){ (( db )); }
health(){ (( panel )); }
wg_runtime_health(){ (( wg && timer && iface )); }
systemctl(){
    case "$*" in
        "is-active --quiet irangate-wireguard.service") (( wg ));;
        "is-active --quiet irangate-pg-usage-tick.timer") (( timer ));;
        "start irangate-pg-usage-tick.timer") timer=1;;
        "start irangate-pg-usage-tick.service") (( tick ));;
        "start irangate-wireguard.service") (( startwg )) || return 1; wg=1;;
        *) echo "Unexpected systemctl: $*" >&2; return 1;;
    esac
}
reject(){ if "$@"; then echo "FAIL: unexpectedly passed $*" >&2; exit 1; fi; }
runtime_baseline
(( WG_EXPECTED && WG_WAS_ACTIVE && TICK_TIMER_WAS_ACTIVE ))
wg=0
reject runtime_baseline
wg=1;timer=0
reject runtime_baseline
timer=1;db=0
reject runtime_baseline
db=1;iface=0
reject runtime_baseline
iface=1
runtime_baseline
wg=0;timer=0
restore_runtime post-upgrade
(( wg && timer ))
tick=0;wg=0
reject restore_runtime post-upgrade
(( !wg ))
tick=1;startwg=0
reject restore_runtime post-upgrade
startwg=1;iface=0
reject restore_runtime post-upgrade
reject restore_runtime rollback
iface=1;db=0
reject restore_runtime rollback
db=1;panel=0
reject restore_runtime rollback
panel=1
restore_runtime rollback
PANEL_DOMAIN=panel.example.com
reject run_wg_probe preflight
PANEL_DOMAIN=""
run_wg_probe preflight
rm "$WG_STATE"
wg=0;timer=0
runtime_baseline
(( !WG_EXPECTED && !WG_WAS_ACTIVE && !TICK_TIMER_WAS_ACTIVE ))
restore_runtime post-upgrade
(( !wg && !timer ))
# The publication statement must follow the mandatory final health gate.
python3 - "$ROOT/scripts/upgrade-surena-master-safe.sh" <<'PY'
import sys
from pathlib import Path
s=Path(sys.argv[1]).read_text()
assert s.index('restore_runtime post-upgrade || die') < s.index('mv -T /opt/surena-releases/.CURRENT.new') < s.index('log "SUCCESS:')
assert 'restore_runtime rollback || return 1' in s
assert s.index('runtime_baseline || die "Runtime became unhealthy') < s.index('CHANGED=1\nif')
PY
echo "UPGRADE_RUNTIME_GATES=PASS"
