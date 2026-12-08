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
WG_WAS_ACTIVE=0

log() { printf '[SURENA UPGRADE] %s\n' "$*"; }
die() { log "STOP: $*" >&2; exit 1; }
[[ "$EUID" -eq 0 ]] || die "Must run as root"
[[ "$MODE" == --preflight || "$MODE" == --apply ]] || die "Usage: --preflight|--apply COMMIT"
[[ "$REV" =~ ^[a-f0-9]{40}$ ]] || die "Pin an exact 40-character commit"
for cmd in curl tar go python3 systemctl sha256sum pg_dump pg_restore flock; do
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

WORK="$(mktemp -d /root/surena-stage.XXXXXXXX)"
on_exit() {
    local rc=$?
    trap - EXIT
    if [[ "$CHANGED" -eq 1 && "$DONE" -ne 1 ]]; then
        log "Restoring prior code from $BACK"
        systemctl stop irangate-webpanel || true
        systemctl stop irangate-wireguard.service || true
        for unit in irangate-wireguard.service irangate-pg-usage-tick.service; do
            if [[ -f "$BACK/units/$unit" ]]; then
                cp -a "$BACK/units/$unit" "/etc/systemd/system/$unit"
            elif [[ "$unit" == irangate-wireguard.service ]]; then
                systemctl disable "$unit" || true
                rm -f "/etc/systemd/system/$unit"
            fi
        done
        systemctl daemon-reload
        if [[ -d "$BACK/frontend" ]]; then
            rm -rf -- "$FRONT"
            cp -a "$BACK/frontend" "$FRONT"
        fi
        for file in "$BACK"/bin/*; do
            [[ -e "$file" ]] && cp -a "$file" "/usr/local/bin/$(basename "$file")"
        done
        for file in "$BACK"/sbin/*; do
            [[ -e "$file" ]] && cp -a "$file" "/usr/local/sbin/$(basename "$file")"
        done
        systemctl start irangate-webpanel || true
        if [[ "$TICK_TIMER_WAS_ACTIVE" -eq 1 ]]; then
            systemctl start irangate-pg-usage-tick.timer || true
        fi
        if [[ "$WG_WAS_ACTIVE" -eq 1 ]]; then systemctl start irangate-wireguard.service || true; fi
        health && log "Rollback healthy" || log "MANUAL RECOVERY REQUIRED: $BACK"
    fi
    rm -rf -- "$WORK"
    exit "$rc"
}
trap on_exit EXIT

mkdir "$WORK/source" "$WORK/build"
log "Downloading pinned public source $REV"
curl -fLsS --retry 2 --connect-timeout 15 --max-time 240 \
    "${AUTH_OPTS[@]}" \
    "https://api.github.com/repos/Net-spoof/SORENA-OVP-PANEL/tarball/$REV" \
    -o "$WORK/source.tar.gz"
tar -tzf "$WORK/source.tar.gz" >/dev/null || die "Invalid source archive"
tar -xzf "$WORK/source.tar.gz" --strip-components=1 -C "$WORK/source"
SRC="$WORK/source"
[[ -s "$SRC/webpanel/backend/go.mod" ]] || die "Incomplete backend"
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
    python3 -m py_compile "$SRC/deploy/master/scripts/irangate-pg-reset-client.py"
    bash -n "$SRC/scripts/install-wireguard-master.sh"
fi
for tool in irangate-pg-usage-tick.py irangate-local-status-snapshot.py irangate-node-usage-sync.py; do
    python3 -m py_compile "$SRC/deploy/master/scripts/$tool"
    python3 "$SRC/deploy/master/scripts/$tool" --self-test
done
# Both modules require the security-patched Go version. Let the Go command
# obtain the exact signed toolchain without modifying /usr/local/go.
export GOTOOLCHAIN=go1.26.11
[[ "$(go env GOVERSION)" == go1.26.11 ]] || die "Required patched Go toolchain unavailable"
log "Compiling SURENA Master and CLI without installing them (Go $(go env GOVERSION))"
(cd "$SRC/webpanel/backend" && go mod verify && go test -mod=readonly -count=1 ./... && CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$WORK/build/webpanel" .)
(cd "$SRC" && go mod verify && CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$WORK/build/cli" ./main.go)
bash -n "$SRC/scripts/ovp-panel"
bash "$SRC/scripts/test-ikev2-credential-integrity.sh"
bash -n "$SRC/scripts/backup-v2/irangate-backup-v2-import-wrapper"
bash -n "$SRC/scripts/backup-v2/irangate-backup-v2-export-wrapper"
python3 -m py_compile "$SRC/deploy/master/scripts/irangate-backup-v2-export.py" "$SRC/deploy/master/scripts/irangate-backup-v2-import.py" "$SRC/scripts/backup-v2/ikev2-credential-guard.py"
python3 "$SRC/scripts/backup-v2/ikev2-credential-guard.py" --self-test
python3 "$SRC/scripts/backup-v2/ikev2-credential-guard.py" --live
log "IKEV2_CREDENTIAL_AND_BACKUP_TESTS=PASS"
log "Current then proposed webpanel SHA256:"
sha256sum "$BIN" "$WORK/build/webpanel"
if [[ "$MODE" == --preflight ]]; then
    log "PREFLIGHT PASSED: no live Master file modified"
    exit 0
fi

[[ "$(df -Pk /root | awk 'END{print $4}')" -gt 2097152 ]] ||
    die "Require >2 GiB free on root volume for safe rollback"
[[ -d /opt/irangate/database/clients && -s /opt/irangate/webpanel/nodes.json ]] ||
    die "Clients or nodes store missing"
BACK="$(mktemp -d /root/surena-code-rollback.XXXXXXXX)"
mkdir -p "$BACK/bin" "$BACK/sbin" "$BACK/units"
# Keep the compatible recovery binary even if the installed version rolls back.
install -m 0700 "$WORK/build/webpanel" "$BACK/recovery-webpanel"
for unit in irangate-wireguard.service irangate-pg-usage-tick.service; do
    [[ ! -f "/etc/systemd/system/$unit" ]] || cp -a "/etc/systemd/system/$unit" "$BACK/units/"
done
if systemctl is-active --quiet irangate-wireguard.service; then WG_WAS_ACTIVE=1; fi
log "Backup and database export: $BACK"
for f in irangate-webpanel irangate ovp-panel irangate-routing \
         irangate-backup-v2-export irangate-backup-v2-import \
         irangate-backup-v2-export.py irangate-backup-v2-import.py irangate-node-migrate-restore \
         irangate-local-status-snapshot.py irangate_local_snapshot.py irangate-pg-sync-sessions.py irangate-node-usage-sync.py irangate-openvpn-accounting-hook.py \
         irangate-pg-usage-tick.py irangate-pg-enforcer.py irangate-pg-sync-clients.py irangate-pg-reset-client.py; do
    [[ ! -f "/usr/local/bin/$f" ]] || cp -a "/usr/local/bin/$f" "$BACK/bin/"
done
for f in irangate-ikev2 irangate-ikev2-credential-audit irangate-ikev2-backup-guard irangate-ikev2-stats-snapshot irangate-wireguard irangate-openvpn-port-locations; do
    [[ ! -f "/usr/local/sbin/$f" ]] || cp -a "/usr/local/sbin/$f" "$BACK/sbin/"
done
cp -a "$FRONT" "$BACK/frontend"
# Code rollback files above are not user data. Sensitive data is streamed
# directly into authenticated encryption; no raw dump or tar is created.
declare -a sensitive=(opt/irangate/webpanel/nodes.json opt/irangate/database/clients)
declare -A credential_hash
for f in /opt/irangate/ikev2/users.tsv /etc/swanctl/conf.d/irangate-ikev2-users.conf /etc/irangate/wireguard-master.json; do
    if [[ -f "$f" ]]; then
        sensitive+=("${f#/}")
        credential_hash["$f"]="$(sha256sum "$f" | cut -d' ' -f1)"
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
ORIG_CLIENTS="$(find /opt/irangate/database/clients -maxdepth 1 -name '*.json' -type f | wc -l)"
ORIG_NODES="$(sha256sum /opt/irangate/webpanel/nodes.json | cut -d' ' -f1)"
log "Backups verified. Applying code files only; no user/usage writes."
CHANGED=1
if [[ "$WG_WAS_ACTIVE" -eq 1 ]]; then systemctl stop irangate-wireguard.service; fi
# A 20-second accounting timer must not execute during a mixed-version install.
# Restore only an already-active timer; never silently enable a disabled timer.
if systemctl is-active --quiet irangate-pg-usage-tick.timer; then
    TICK_TIMER_WAS_ACTIVE=1
    systemctl stop irangate-pg-usage-tick.timer
    systemctl stop irangate-pg-usage-tick.service || true
fi
systemctl stop irangate-webpanel
install -m 0755 "$WORK/build/webpanel" "$BIN"
install -m 0755 "$WORK/build/cli" "$CLI"
install -m 0755 "$SRC/deploy/master/scripts/irangate_local_snapshot.py" /usr/local/bin/irangate_local_snapshot.py
install -m 0755 "$SRC/deploy/master/scripts/irangate-openvpn-accounting-hook.py" /usr/local/bin/irangate-openvpn-accounting-hook.py
# Allow the unprivileged daemon to stat its own known acknowledgement token;
# filenames cannot be listed and marker contents remain root-only.
if [[ -d /var/lib/surena-openvpn-accounting/done ]]; then
    chmod 0711 /var/lib/surena-openvpn-accounting/done
fi
for f in irangate-local-status-snapshot.py irangate-pg-sync-sessions.py irangate-node-usage-sync.py \
         irangate-pg-usage-tick.py irangate-pg-enforcer.py irangate-pg-sync-clients.py irangate-pg-reset-client.py; do
    install -m 0755 "$SRC/deploy/master/scripts/$f" "/usr/local/bin/$f"
done
if [[ -f "$SRC/scripts/install-wireguard-master.sh" ]]; then
    bash "$SRC/scripts/install-wireguard-master.sh" --install-only --no-packages
fi
install -m 0755 "$SRC/scripts/ovp-panel" /usr/local/bin/ovp-panel
install -m 0755 "$SRC/deploy/master/scripts/irangate-node-migrate-restore" /usr/local/bin/irangate-node-migrate-restore
install -m 0755 "$SRC/scripts/irangate-openvpn-port-locations" /usr/local/sbin/irangate-openvpn-port-locations
[[ ! -f "$SRC/scripts/irangate-routing" ]] ||
    install -m 0755 "$SRC/scripts/irangate-routing" /usr/local/bin/irangate-routing
[[ ! -f "$SRC/deploy/master/ikev2/irangate-ikev2-stats-snapshot.py" ]] ||
    install -m 0755 "$SRC/deploy/master/ikev2/irangate-ikev2-stats-snapshot.py" \
        /usr/local/sbin/irangate-ikev2-stats-snapshot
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
NOW_CLIENTS="$(find /opt/irangate/database/clients -maxdepth 1 -name '*.json' -type f | wc -l)"
NOW_NODES="$(sha256sum /opt/irangate/webpanel/nodes.json | cut -d' ' -f1)"
[[ "$NOW_CLIENTS" == "$ORIG_CLIENTS" && "$NOW_NODES" == "$ORIG_NODES" ]] ||
    die "Client count or nodes metadata unexpectedly changed"
for f in /opt/irangate/ikev2/users.tsv /etc/swanctl/conf.d/irangate-ikev2-users.conf; do
    if [[ -n "${credential_hash[$f]:-}" ]]; then
        [[ -f "$f" && "$(sha256sum "$f" | cut -d' ' -f1)" == "${credential_hash[$f]}" ]] ||
            die "Credential data changed unexpectedly during code-only upgrade: $f"
    fi
done
/usr/local/sbin/irangate-ikev2-credential-audit --strict
/usr/local/sbin/irangate-ikev2-backup-guard --live
mkdir -p "/opt/surena-releases/$REV"
cp -a "$SRC/deploy" "$SRC/scripts" "$SRC/node" "$SRC/webpanel/backend" "/opt/surena-releases/$REV/"
if [[ "$TICK_TIMER_WAS_ACTIVE" -eq 1 ]]; then
    systemctl start irangate-pg-usage-tick.timer
fi
if [[ "$WG_WAS_ACTIVE" -eq 1 ]]; then
    systemctl start irangate-wireguard.service
fi
health || die "Panel health failed after runtime restart"
printf '%s\n' "$REV" > /opt/surena-releases/.CURRENT.new
mv -T /opt/surena-releases/.CURRENT.new /opt/surena-releases/CURRENT
DONE=1
log "SUCCESS: SURENA Master code updated to $REV"
log "Rollback data retained: $BACK"
log "Existing quotas and usage were NOT reset."
log "Inactive traffic timers were intentionally NOT auto-enabled; reconcile accounting first."
