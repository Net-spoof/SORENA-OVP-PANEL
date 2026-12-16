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
ovpn=0;ike=0;ike_stats=0;ike_finals=0;worker=0;vpn_management=1;ike_management=1
log(){ :; }
db_health(){ (( db )); }
health(){ (( panel )); }
wg_runtime_health(){ (( wg && timer && iface )); }
openvpn_runtime_health(){ (( vpn_management )); }
ikev2_runtime_health(){ (( ike_management )); }
systemctl(){
    case "$*" in
        "is-active --quiet irangate-wireguard.service") (( wg ));;
        "is-active --quiet irangate-pg-usage-tick.timer") (( timer ));;
        "is-active --quiet openvpn@server.service") (( ovpn ));;
        "is-active --quiet strongswan.service") (( ike ));;
        "is-active --quiet irangate-ikev2-stats.timer") (( ike_stats ));;
        "is-active --quiet irangate-ikev2-final-accounting.service") (( ike_finals ));;
        "is-active --quiet irangate-pg-enforcer.timer") (( worker ));;
        "is-active --quiet openvpn-server@server.service"|"is-active --quiet strongswan-starter.service"|"is-active --quiet irangate-openvpn-port-locations.service"|"is-active --quiet irangate-pg-sync-clients.timer"|"is-active --quiet irangate-node-usage-sync.timer") return 1;;
        "start irangate-pg-usage-tick.timer") timer=1;;
        "start irangate-pg-usage-tick.service") (( tick ));;
        "start irangate-wireguard.service") (( startwg )) || return 1; wg=1;;
        *) echo "Unexpected systemctl: $*" >&2; return 1;;
    esac
}
reject(){ if "$@"; then echo "FAIL: unexpectedly passed $*" >&2; exit 1; fi; }
runtime_baseline
(( WG_EXPECTED && WG_WAS_ACTIVE && TICK_TIMER_WAS_ACTIVE ))
ovpn=1;ike=1;ike_stats=1;ike_finals=1;worker=1
runtime_baseline
(( OPENVPN_WAS_ACTIVE && IKEV2_WAS_ACTIVE && IKEV2_STATS_WAS_ACTIVE && IKEV2_FINAL_WAS_ACTIVE ))
worker=0
reject retained_protocol_health
worker=1;vpn_management=0
reject retained_protocol_health
vpn_management=1;ike_management=0
reject retained_protocol_health
ike_management=1
retained_protocol_health
ovpn=0;ike=0;ike_stats=0;ike_finals=0;worker=0
runtime_baseline
(( !OPENVPN_WAS_ACTIVE && !IKEV2_WAS_ACTIVE && !IKEV2_STATS_WAS_ACTIVE && !IKEV2_FINAL_WAS_ACTIVE ))
retained_protocol_health
echo "UPGRADE_PREVIOUS_VPN_AND_WORKER_INTENT=PASS"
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
LEGACY=0
WG_EXTERNAL_REQUIRED=0
# A normal modern CLI upgrade uses the same local gate as the menu.
run_wg_probe preflight
run_wg_probe before-apply
run_wg_probe post-upgrade
run_wg_probe rollback
# Strict deployments must not fall back when a required probe is absent.
WG_EXTERNAL_REQUIRED=1
reject run_wg_probe preflight
WG_EXTERNAL_REQUIRED=0
# Preserve the legacy opt-in boundary.
LEGACY=1
reject run_wg_probe preflight
SURENA_ALLOW_LOCAL_WG_RECOVERY=1
run_wg_probe preflight
unset SURENA_ALLOW_LOCAL_WG_RECOVERY
LEGACY=0
PANEL_DOMAIN=""
run_wg_probe preflight
# A configured probe failure is never converted into a local-only pass.
WG_PROBE="$WORK/failing-probe"
printf '#!/bin/sh\nexit 1\n' > "$WG_PROBE"
chmod 700 "$WG_PROBE"
reject run_wg_probe preflight
reject run_wg_probe post-upgrade
# Tests normally execute as an unprivileged user; mock only the file owner
# response to exercise the exact real root ownership/mode gate and runner.
stat(){ printf '0 700\n'; }
reject run_wg_probe preflight
printf '#!/bin/sh\ncase "$1" in preflight|before-apply|post-upgrade|rollback) exit 0;; *) exit 1;; esac\n' > "$WG_PROBE"
run_wg_probe preflight
run_wg_probe before-apply
run_wg_probe post-upgrade
run_wg_probe rollback
unset -f stat
WG_PROBE=""
echo "UPGRADE_OPTIONAL_EXTERNAL_PROBE_POLICY=PASS"
# No external probe must not bypass mandatory local runtime checks.
SURENA_ALLOW_LOCAL_WG_RECOVERY=1
# A restarted service alone is insufficient: a failed interface health check
# must still block publication when the external probe is intentionally absent.
wg=1;timer=1;iface=0
reject restore_runtime post-upgrade
iface=1
unset SURENA_ALLOW_LOCAL_WG_RECOVERY
rm "$WG_STATE"
wg=0;timer=0
runtime_baseline
(( !WG_EXPECTED && !WG_WAS_ACTIVE && !TICK_TIMER_WAS_ACTIVE ))
restore_runtime post-upgrade
(( !wg && !timer ))
# Exercise the real embedded kernel validation, using fake command outputs
# and synthetic configuration. No VPN devices are created or changed.
source <(sed -n '/^# BEGIN RUNTIME GATES/,/^# END RUNTIME GATES/p' "$ROOT/scripts/upgrade-surena-master-safe.sh")
mkdir "$WORK/fake-bin"
export FIXTURE="$WORK"
cat > "$WG_STATE" <<'JSON'
{"port":49500,"public":"fixture-main","address":"10.0.0.1/16","locations":{"tr":{"port":49501,"public":"fixture-tr","address":"10.1.0.1/16","enabled":true},"off":{"port":49502,"public":"fixture-off","address":"10.2.0.1/16","enabled":false}}}
JSON
cat > "$WORK/status.json" <<'JSON'
{"enabled":true,"running":true,"port":49500,"address":"10.0.0.1/16","locations":[{"id":"tr","enabled":true,"running":true,"port":49501,"address":"10.1.0.1/16"},{"id":"off","enabled":false,"running":false,"port":49502,"address":"10.2.0.1/16"}]}
JSON
cat > "$WG_TOOL" <<'SH'
#!/bin/bash
cat "$FIXTURE/status.json"
SH
cat > "$WORK/fake-bin/wg" <<'SH'
#!/bin/bash
case "$2:$3" in
  surena-wg:listen-port) echo 49500;;
  swg-tr:listen-port) echo "${FAKE_EXTRA_PORT:-49501}";;
  surena-wg:public-key) echo fixture-main;;
  swg-tr:public-key) echo fixture-tr;;
  *) exit 1;;
esac
SH
cat > "$WORK/fake-bin/ip" <<'SH'
#!/bin/bash
iface="${!#}"
if [[ "$*" == *"link show"* ]]; then
  if [[ "$iface" == swg-tr && "${FAKE_LINK_DOWN:-0}" == 1 ]]; then
    echo '[{"flags":[]}]'
  else
    echo '[{"flags":["UP"]}]'
  fi
else
  case "$iface" in
    surena-wg) echo '[{"addr_info":[{"family":"inet","local":"10.0.0.1","prefixlen":16}]}]';;
    swg-tr) echo '[{"addr_info":[{"family":"inet","local":"10.1.0.1","prefixlen":16}]}]';;
    *) exit 1;;
  esac
fi
SH
chmod 700 "$WG_TOOL" "$WORK/fake-bin/wg" "$WORK/fake-bin/ip"
export PATH="$WORK/fake-bin:$PATH"
wg=1;timer=1
wg_runtime_health
sed -i 's/"enabled":true,"running":true,"port":49500/"accounting_suspended":true,"enabled":true,"running":true,"port":49500/' "$WORK/status.json"
reject wg_runtime_health
sed -i 's/"accounting_suspended":true/"accounting_suspended":false/' "$WORK/status.json"
wg_runtime_health
export FAKE_EXTRA_PORT=12345
reject wg_runtime_health
unset FAKE_EXTRA_PORT
export FAKE_LINK_DOWN=1
reject wg_runtime_health
unset FAKE_LINK_DOWN
sed -i 's/"id":"tr","enabled":true,"running":true/"id":"tr","enabled":true,"running":false/' "$WORK/status.json"
reject wg_runtime_health
echo "UPGRADE_KERNEL_INTERFACE_VALIDATION=PASS"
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
