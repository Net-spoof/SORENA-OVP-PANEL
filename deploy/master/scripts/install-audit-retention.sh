#!/usr/bin/env bash
# Install/enable audit retention (script + systemd units) on a Master.
# Idempotent; safe to re-run. The script+timer pair is self-contained, so
# preserving it across a code rollback is intentional.
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &&
    pwd
)"
SYSTEMD_DIR="$SCRIPT_DIR/../systemd"

install -o root -g root -m 0755 \
    "$SCRIPT_DIR/irangate-audit-retention.py" \
    /usr/local/bin/irangate-audit-retention.py

for UNIT in \
    irangate-audit-retention.service \
    irangate-audit-retention.timer
do
    install -o root -g root -m 0644 \
        "$SYSTEMD_DIR/$UNIT" \
        "/etc/systemd/system/$UNIT"
done

# Operator overrides; never overwrite an existing file.
mkdir -p /etc/irangate
if [[ ! -e /etc/irangate/audit-retention.env ]]; then
    cat >/etc/irangate/audit-retention.env <<'CONF'
# SURENA_AUDIT_RETENTION_DAYS=30
# SURENA_AUDIT_RETENTION_BATCH=10000
# SURENA_AUDIT_RETENTION_MAX_BATCHES=1000
# SURENA_AUDIT_RETENTION_VACUUM=1
CONF
    chmod 0600 /etc/irangate/audit-retention.env
fi

systemctl daemon-reload
systemctl enable --now irangate-audit-retention.timer

echo "IranGate audit retention installed (daily timer enabled)"
