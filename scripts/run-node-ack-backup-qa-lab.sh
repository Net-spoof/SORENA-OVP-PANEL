#!/usr/bin/env bash
# Combined actual lab ACK and isolated backup roundtrip. No production restore.
set -Eeuo pipefail
umask 077
[[ -f /etc/surena-lab-hostname && ! -L /etc/surena-lab-hostname && "$(stat -c '%u:%a' /etc/surena-lab-hostname)" == 0:600 ]]
[[ "$(hostname)" == "$(cat /etc/surena-lab-hostname)" ]]
[[ "$(id -u)" == 0 ]]
[[ -f /etc/surena-isolated-test && ! -L /etc/surena-isolated-test ]]
cmp -s /etc/surena-isolated-test /etc/machine-id
ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
[[ "$ROOT" == /root/surena-node-runtime.* ]]
exec 9>/run/surena-remote-node-qa.lock
flock -n 9
[[ ! -e /etc/surena-node-uuid-runtime-lab.json ]]
[[ ! -e /etc/systemd/system/irangate-pg-usage-tick.service.d/90-surena-node-uuid-runtime-lab.conf ]]
for UNIT in irangate-wireguard.service irangate-pg-usage-tick.timer irangate-pg-enforcer.timer irangate-node-usage-sync.timer; do
    systemctl is-active --quiet "$UNIT"
done
[[ "$(df --output=avail -k /var/tmp | tail -1)" -gt 524288 ]]
python3 -m py_compile "$ROOT/scripts/test-node-runtime-ack-lab.py" "$ROOT/scripts/test-node-uuid-tick-lab.py" "$ROOT/deploy/master/scripts/irangate-pg-usage-tick.py"
# Fast unit checks, not another 10k database benchmark.
python3 "$ROOT/scripts/test-node-capture-export.py"
python3 "$ROOT/scripts/inspect-node-uuid-cutover-lab.py" --self-test
python3 -u "$ROOT/scripts/test-node-runtime-ack-lab.py"
[[ -s "$ROOT/main-lab-ack-event.json" ]]
PGROOT="$(mktemp -d /var/tmp/surena-final-pg.XXXXXXXX)"
PGBIN="$(pg_config --bindir)"
cleanup() {
    runuser -u postgres -- "$PGBIN/pg_ctl" -D "$PGROOT/data" -m fast stop >/dev/null 2>&1 || true
}
trap cleanup EXIT
chown postgres:postgres "$PGROOT"
cd /tmp
runuser -u postgres -- "$PGBIN/initdb" -D "$PGROOT/data" -A trust --no-locale -E UTF8 >/dev/null
runuser -u postgres -- "$PGBIN/pg_ctl" -D "$PGROOT/data" -l "$PGROOT/postgres.log" \
    -o "-c listen_addresses='' -c unix_socket_directories=$PGROOT -p 55439 -c shared_buffers=32MB -c max_connections=12" -w start
runuser -u postgres -- "$PGBIN/createdb" -h "$PGROOT" -p 55439 surena_node_final_test
export SURENA_FINAL_TEST_DSN="dbname=surena_node_final_test user=postgres host=$PGROOT port=55439"
export SURENA_FINAL_ACK_EVENT="$ROOT/main-lab-ack-event.json"
export PATH="$PGBIN:$PATH"
python3 -u "$ROOT/scripts/test-node-uuid-tick-lab.py"
cleanup
trap - EXIT
for UNIT in irangate-wireguard.service irangate-pg-usage-tick.timer irangate-pg-enforcer.timer irangate-node-usage-sync.timer; do
    systemctl is-active --quiet "$UNIT"
    echo "$UNIT=PASS"
done
[[ ! -e /etc/surena-node-uuid-runtime-lab.json ]]
[[ ! -e /etc/systemd/system/irangate-pg-usage-tick.service.d/90-surena-node-uuid-runtime-lab.conf ]]
[[ ! -e /run/irangate-wireguard-accounting-suspended.json ]]
[[ -n "$(wg show interfaces)" ]]
echo "COMBINED_MAIN_ACK_AND_DB_BACKUP_QA=PASS"
echo "PERMANENT_PRODUCTION_CUTOVER=NOT_ENABLED"
