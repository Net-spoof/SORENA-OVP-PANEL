#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TOOL=/usr/local/sbin/irangate-wireguard
INSTALL_ONLY=0
CHECK_ONLY=0
NO_PACKAGES=0
HOST=""
PORT=""
ADDRESS=""
while (($#)); do
    case "$1" in
        --install-only) INSTALL_ONLY=1; shift ;;
        --check-only) CHECK_ONLY=1; shift ;;
        --no-packages) NO_PACKAGES=1; shift ;;
        --host) HOST="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        --address) ADDRESS="$2"; shift 2 ;;
        *) echo "Usage: $0 [--install-only|--check-only] [--no-packages] [--host DNS_OR_IPV4 --port UDP_PORT --address PRIVATE_IPV4_CIDR]" >&2; exit 2 ;;
    esac
done
[[ "$EUID" -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
exec 9>/run/surena-wireguard-install.lock
flock -n 9 || { echo "Concurrent WireGuard activation" >&2; exit 1; }
(( !(INSTALL_ONLY && CHECK_ONLY) )) || exit 2
SETUP_ARGS=("$HOST" "$PORT")
if [[ -n "$ADDRESS" ]]; then SETUP_ARGS+=("$ADDRESS"); fi
if (( CHECK_ONLY )); then
    [[ -n "$HOST" && -n "$PORT" ]] || exit 2
    systemctl is-active --quiet irangate-pg-usage-tick.timer || { echo "Accounting timer inactive" >&2; exit 1; }
    grep -q WIREGUARD_TOOL /usr/local/bin/irangate-pg-usage-tick.py || { echo "Upgrade accounting first" >&2; exit 1; }
    python3 "$ROOT/deploy/master/wireguard/irangate-wireguard" check-setup "${SETUP_ARGS[@]}"
    echo "WIREGUARD_ACTIVATION_PREFLIGHT_PASS"
    exit 0
fi
install -d -m 0755 /usr/local/sbin /etc/irangate
install -m 0755 "$ROOT/deploy/master/wireguard/irangate-wireguard" "$TOOL"
install -m 0644 "$ROOT/deploy/master/wireguard/irangate-wireguard.service" /etc/systemd/system/irangate-wireguard.service
# Include the fail-closed accounting service guard in upgrade deployments.
install -m 0644 "$ROOT/deploy/master/systemd/irangate-pg-usage-tick.service" /etc/systemd/system/irangate-pg-usage-tick.service
python3 "$TOOL" self-test
systemctl daemon-reload
if ((INSTALL_ONLY)); then exit 0; fi
[[ -n "$HOST" && -n "$PORT" ]] || { echo "WireGuard host and UDP port required" >&2; exit 2; }
if ((!NO_PACKAGES)); then
    DEBIAN_FRONTEND=noninteractive apt-get install -y wireguard-tools
fi
for cmd in wg ip iptables ss sysctl; do
    command -v "$cmd" >/dev/null || { echo "Missing $cmd" >&2; exit 1; }
done
[[ -s /etc/irangate-db.env ]] || { echo "Master DB not configured" >&2; exit 1; }
grep -q 'WIREGUARD_TOOL' /usr/local/bin/irangate-pg-usage-tick.py || { echo "WireGuard-aware usage tick required; upgrade panel first" >&2; exit 1; }
systemctl is-active --quiet irangate-pg-usage-tick.timer || { echo "Accounting timer inactive; refusing unmetered tunnel" >&2; exit 1; }
legacy_snapshot="$(mktemp /run/surena-legacy-wg.XXXXXXXX)"
trap 'rm -f -- "$legacy_snapshot"' EXIT
python3 -I "$ROOT/scripts/legacy-master-guard.py" capture > "$legacy_snapshot"
"$TOOL" check-setup "${SETUP_ARGS[@]}"
# Ensure accounting can commit before creating state or touching the network.
systemctl start irangate-pg-usage-tick.service
"$TOOL" setup "${SETUP_ARGS[@]}"
if ! systemctl start irangate-wireguard.service; then
    echo "WireGuard start failed; state retained for diagnosis, no auto-enable" >&2; exit 1
fi
systemctl is-active --quiet irangate-pg-usage-tick.timer
if ! systemctl start irangate-pg-usage-tick.service; then
    systemctl stop irangate-wireguard.service || true
    echo "Accounting failed after activation; managed WireGuard stopped" >&2; exit 1
fi
"$TOOL" status | python3 -c 'import json,sys; s=json.load(sys.stdin); assert s.get("running") is True; print("WIREGUARD_RUNTIME_PASS")'
if ! python3 -I "$ROOT/scripts/legacy-master-guard.py" check < "$legacy_snapshot"; then
    echo "Legacy WireGuard changed unexpectedly; managed listener requires operator review" >&2; exit 1
fi
systemctl enable irangate-wireguard.service
"$TOOL" status
