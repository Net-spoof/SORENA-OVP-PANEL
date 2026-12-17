#!/usr/bin/env bash
# Run remaining release checks after the live three-protocol QA passed.
# Never run on production. This suite is for a dedicated isolated lab only.
set -Eeuo pipefail
umask 077
[[ -f /etc/surena-lab-hostname && ! -L /etc/surena-lab-hostname && "$(stat -c '%u:%a' /etc/surena-lab-hostname)" == 0:600 ]]
[[ "$(hostname)" == "$(cat /etc/surena-lab-hostname)" && "$(id -u)" == 0 ]]
[[ -f /etc/surena-isolated-test && ! -L /etc/surena-isolated-test ]]
[[ "$(stat -c '%u:%a' /etc/surena-isolated-test)" == 0:600 ]]
cmp -s /etc/surena-isolated-test /etc/machine-id
REV="${1:?pass the installed, already live-tested commit}"
[[ "$REV" =~ ^[0-9a-f]{40}$ ]]
[[ "$(cat /opt/surena-releases/CURRENT)" == "$REV" ]]
cd "$(dirname "$(readlink -f "$0")")/.."
[[ "$(df --output=avail -k / | tail -n 1)" -gt 2097152 ]]
echo "=== STAGE 1: ACCOUNTING SCALE ==="
(
    PGBIN="$(pg_config --bindir)"
    [[ -x "$PGBIN/initdb" && -x "$PGBIN/pg_ctl" ]]
    PGROOT="$(mktemp -d /var/tmp/surena-scale.XXXXXXXX)"
    PGPASS="$(openssl rand -hex 24)"
    chown postgres:postgres "$PGROOT"
    pg() { (cd /tmp; runuser -u postgres -- "$PGBIN/$1" "${@:2}"); }
    cleanup() {
        if pg pg_ctl -D "$PGROOT/data" status >/dev/null 2>&1; then
            pg pg_ctl -D "$PGROOT/data" -m fast -w stop || {
                echo "TEST_PG_CLEANUP_FAILED: $PGROOT" >&2
                return 1
            }
        fi
        rm -rf -- "$PGROOT"
    }
    trap cleanup EXIT
    printf '%s\n' "$PGPASS" > "$PGROOT/password"
    chown postgres:postgres "$PGROOT/password"
    chmod 600 "$PGROOT/password"
    pg initdb -D "$PGROOT/data" --auth-local=peer --auth-host=scram-sha-256 --no-locale -E UTF8 --pwfile="$PGROOT/password" >/dev/null
    rm -f "$PGROOT/password"
    pg pg_ctl -D "$PGROOT/data" -l "$PGROOT/postgres.log" -o "-h 127.0.0.1 -p 55439 -k $PGROOT -c shared_buffers=32MB -c max_connections=20" -w start
    pg createdb -h "$PGROOT" -p 55439 surena_test
    export PATH="$PGBIN:$PATH"
    export SURENA_TEST_DSN="postgresql://postgres:$PGPASS@127.0.0.1:55439/surena_test"
    export SURENA_SCALE_USERS=5000 SURENA_SOAK_CYCLES=12 SURENA_BACKUP_ROUNDTRIP=1
    python3 -u scripts/test-pg-accounting-scale.py
)
echo "=== STAGE 2: ENCRYPTED BACKUP AND RESTORE ==="
ARCHIVE="$(env -u SURENA_BACKUP_PASSWORD_FILE IRANGATE_BACKUP_PROFILE=full IRANGATE_NODE_BACKUP_ALLOW_PARTIAL=0 /usr/local/bin/irangate-backup-v2-export | tail -n 1)"
[[ -s "$ARCHIVE" && "$ARCHIVE" == /opt/irangate/backups/v2/*.enc ]]
python3 -u scripts/test-node-uuid-full-backup-lab.py --archive "$ARCHIVE"
python3 -u scripts/test-node-uuid-full-restore-lab.py --archive "$ARCHIVE" --apply-idle-node
echo "=== STAGE 3: AUTOMATIC ROLLBACK ==="
ROLLLOG="$(mktemp /root/surena-rollback-qa.XXXXXXXX)"
if SURENA_CONFIRM_LOCAL_ONLY=1 SURENA_STAGING_ROLLBACK_REHEARSAL=1 SURENA_STAGING_FAIL_AFTER_CODE=1 bash scripts/upgrade-surena-master-safe.sh --apply "$REV" 2>&1 | tee "$ROLLLOG"; then
    echo "FAIL: expected injected failure"
    exit 1
fi
grep -Fq 'ISOLATED_TEST_INJECTED_FAILURE_AFTER_CODE' "$ROLLLOG"
grep -Fq 'CODE_ROLLBACK_RUNTIME_AND_DATA_CONTINUITY_PASS' "$ROLLLOG"
[[ "$(cat /opt/surena-releases/CURRENT)" == "$REV" ]]
echo "=== FINAL HEALTH ==="
for unit in irangate-webpanel.service irangate-wireguard.service irangate-pg-usage-tick.timer irangate-pg-enforcer.timer irangate-pg-sync-clients.timer irangate-node-usage-sync.timer irangate-ikev2-stats.timer; do
    systemctl is-active "$unit"
done
echo "LOCAL_FINAL_QA=PASS"
