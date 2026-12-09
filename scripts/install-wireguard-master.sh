#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TOOL=/usr/local/sbin/irangate-wireguard
INSTALL_ONLY=0
NO_PACKAGES=0
HOST=""
PORT=""
while (($#)); do
    case "$1" in
        --install-only) INSTALL_ONLY=1; shift ;;
        --no-packages) NO_PACKAGES=1; shift ;;
        --host) HOST="$2"; shift 2 ;;
        --port) PORT="$2"; shift 2 ;;
        *) echo "Usage: $0 [--install-only] [--no-packages] [--host DNS_OR_IPV4 --port UDP_PORT]" >&2; exit 2 ;;
    esac
done
[[ "$EUID" -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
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
"$TOOL" setup "$HOST" "$PORT"
# Ensure accounting can commit before enabling the tunnel.
systemctl start irangate-pg-usage-tick.service
systemctl start irangate-wireguard.service
systemctl enable irangate-wireguard.service
"$TOOL" status
