#!/usr/bin/env bash
# Before any live code changes: independent encrypted full backup and readback.
set -Eeuo pipefail
umask 077
SRC="$1"
BIN="$2"
BACK="$3"
REV="$4"
DEST="$SURENA_OFFSITE_SSH"
# Only explicit standalone backup resumption may reuse an earlier archive.
# The upgrade caller always supplies four arguments and takes a fresh export.
resume=0
if [[ $# == 6 && "$5" == --resume-archive ]]; then
    resume=1
    archive="$6"
elif [[ $# != 4 ]]; then
    echo "Invalid offsite backup arguments" >&2; exit 1
fi
[[ $EUID -eq 0 && "$DEST" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,127}$ && "$REV" =~ ^[a-f0-9]{40}$ ]] || exit 1
opts=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ForwardAgent=no -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
remote_id="$(ssh "${opts[@]}" "$DEST" 'cat /etc/machine-id')"
[[ "$remote_id" =~ ^[a-f0-9]{32}$ && "$remote_id" != "$(cat /etc/machine-id)" ]] || { echo "Offsite host must be independent" >&2; exit 1; }
if (( ! resume )); then
# The new full exporter/validator run in an isolated mount namespace over the
# existing executable paths, without replacing the old live panel binaries.
for path in /usr/local/bin/irangate-backup-v2-export /usr/local/bin/irangate-backup-v2-export.py /usr/local/bin/irangate-backup-v2-import /usr/local/bin/irangate-backup-v2-import.py /usr/local/sbin/irangate-ikev2-backup-guard; do
    [[ -f "$path" && ! -L "$path" ]] || { echo "Legacy backup component missing or symlink: $path" >&2; exit 1; }
done
export IRANGATE_NODE_BACKUP_ALLOW_PARTIAL=0
archive="$(unshare --mount --propagation private bash -Eeuo pipefail -c '
    src="$1"; bin="$2"
    # The exporter and validator must import the candidate modules, not the
    # installed v5/v6 modules. Bind only inside this private namespace.
    export PYTHONPATH="$src/deploy/master/scripts"
    export PYTHONPYCACHEPREFIX="$src/.legacy-backup-pycache"
    export PYTHONDONTWRITEBYTECODE=1
    for module in irangate_local_snapshot.py irangate_uuid_maintenance.py; do
        source="$PYTHONPATH/$module"
        target="/usr/local/bin/$module"
        [[ -f "$source" && ! -L "$source" ]]
        if [[ -e "$target" || -L "$target" ]]; then
            [[ -f "$target" && ! -L "$target" ]]
            mount --bind "$source" "$target"
        fi
    done
    # Match the script-directory import order used by the real exporter.
    # Fail before export if a stale installed module shadows the candidate.
    (cd /usr/local/bin && python3 -B -c "import irangate_local_snapshot as j, irangate_uuid_maintenance as u; from pathlib import Path; import sys; root=Path(sys.argv[1]); assert hasattr(j, \"FINAL_SPOOL\") and callable(j.journal_lock) and callable(j.final_events); assert Path(j.__file__).read_bytes()==(root/\"irangate_local_snapshot.py\").read_bytes(); assert Path(u.__file__).read_bytes()==(root/\"irangate_uuid_maintenance.py\").read_bytes()" "$PYTHONPATH")
    echo LEGACY_BACKUP_CANDIDATE_MODULES=PASS >&2
    mount --bind "$src/scripts/backup-v2/irangate-backup-v2-export-wrapper" /usr/local/bin/irangate-backup-v2-export
    mount --bind "$src/deploy/master/scripts/irangate-backup-v2-export.py" /usr/local/bin/irangate-backup-v2-export.py
    mount --bind "$src/scripts/backup-v2/irangate-backup-v2-import-wrapper" /usr/local/bin/irangate-backup-v2-import
    mount --bind "$src/deploy/master/scripts/irangate-backup-v2-import.py" /usr/local/bin/irangate-backup-v2-import.py
    mount --bind "$src/scripts/backup-v2/ikev2-credential-guard.py" /usr/local/sbin/irangate-ikev2-backup-guard
    exec "$bin" --export-encrypted-backup
' _ "$SRC" "$BIN")"
fi
[[ "$archive" == /opt/irangate/backups/v2/*.tar.gz.enc && -f "$archive" && ! -L "$archive" ]] || { echo "Full encrypted backup missing" >&2; exit 1; }
"$BIN" --verify-rollback "$archive"
if (( resume )); then
    # Authenticated archive, matching host, full profile, no failed remote
    # node captures. Read only the manifest; do not extract plaintext to disk.
    manifest="$("$BIN" --open-rollback-stream "$archive" | (tar -xzOf - manifest.json && cat >/dev/null))"
    python3 -c 'import json,sys; m=json.load(sys.stdin); n=m["node_snapshot_summary"]; assert m["format"]=="irangate-backup-v2" and m["backup_profile"]=="full" and m["source_hostname"]==sys.argv[1]; assert {"postgres","traffic-state","client-json","node-snapshots"}.issubset(m["components"]); assert n["failed"]==0 and n["captured"]==n["remote_enabled"]; print("RESUMED_FULL_ARCHIVE_CREATED="+m["created_at"])' "$(hostname)" <<< "$manifest"
fi
printf '%s\n' "$archive" > "$BACK/full-archive-path.txt"
echo "LEGACY_FULL_ARCHIVE_VERIFIED"
# Supplemental host-specific HTTPS, Backhaul, legacy WG, units and executables.
# Custom deployment paths must be listed explicitly; this is not a disk image.
paths=(etc usr/local opt/irangate)
for path in opt/backhaul root/backhaul root/Backhaul var/lib/surena-openvpn-accounting; do
    [[ ! -e "/$path" ]] || paths+=("$path")
done
if [[ -n "${SURENA_LEGACY_EXTRA_PATHS_FILE:-}" ]]; then
    f="$SURENA_LEGACY_EXTRA_PATHS_FILE"
    [[ -f "$f" && ! -L "$f" && "$(stat -c '%u:%a' "$f")" == 0:600 ]] || exit 1
    while IFS= read -r path; do
        [[ -z "$path" ]] && continue
        [[ "$path" == /* && "$path" != / && "$path" != *..* && -e "$path" ]] || exit 1
        case "$path" in /proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/run|/run/*|/var/lib/postgresql|/var/lib/postgresql/*|/opt/irangate/backups|/opt/irangate/backups/*|/etc/irangate/backup-encryption.passphrase) exit 1;; esac
        paths+=("${path#/}")
    done < "$f"
fi
supp="$BACK/host-config.tar.gz.enc"
# Live OpenVPN logs are not restore inputs. The canonical full backup
# already contains the checkpointed traffic state, migration markers,
# PostgreSQL accounting/history and node data. Never recopy its mutable
# traffic tree here: that would race writers and mix accounting snapshots.
# Do not suppress tar errors for any remaining configuration/credential file.
echo "LEGACY_HOST_CONFIG_ARCHIVE_START"
if ! tar --numeric-owner --acls --xattrs -C / -czf - \
    --exclude=etc/irangate/backup-encryption.passphrase \
    --exclude=opt/irangate/backups --exclude=opt/irangate/webpanel/backups \
    --exclude=etc/openvpn/logs --exclude=opt/irangate/traffic \
    "${paths[@]}" | "$BIN" --seal-rollback-stream "$BACK/.pending-host.tar.gz.enc"; then
    rm -f "$BACK/.pending-host.tar.gz.enc"
    echo "Host configuration archive failed; no code changed" >&2; exit 1
fi
"$BIN" --verify-rollback "$BACK/.pending-host.tar.gz.enc"
mv -T "$BACK/.pending-host.tar.gz.enc" "$supp"
echo "LEGACY_HOST_CONFIG_ARCHIVE_VERIFIED"
# New private destination; never overwrite existing recovery material.
remote="$(ssh "${opts[@]}" "$DEST" 'umask 077; mkdir -p "$HOME/surena-offsite"; chmod 700 "$HOME/surena-offsite"; mktemp -d "$HOME/surena-offsite/upgrade.XXXXXXXX"')"
[[ "$remote" =~ ^/[a-zA-Z0-9_./-]+/upgrade\.[a-zA-Z0-9]+$ && "$remote" != *..* ]] || exit 1
for path in "$archive" "$supp" "$BACK/postgresql.dump.enc" "$BACK/private-files.tar.gz.enc"; do
    "$BIN" --verify-rollback "$path"
    name="$(basename "$path")"
    [[ "$name" =~ ^[a-zA-Z0-9_.-]+$ ]] || exit 1
    echo "LEGACY_OFFSITE_TRANSFER=$name"
    local_hash="$(sha256sum "$path" | cut -d' ' -f1)"
    ssh "${opts[@]}" "$DEST" "umask 077; set -C; cat > '$remote/$name'; chmod 600 '$remote/$name'; sync -f '$remote/$name'" < "$path"
    remote_hash="$(ssh "${opts[@]}" "$DEST" "cat '$remote/$name'" | sha256sum | cut -d' ' -f1)"
    [[ "$remote_hash" == "$local_hash" ]] || { echo "Offsite readback mismatch" >&2; exit 1; }
    printf '%s  %s\n' "$local_hash" "$name" >> "$BACK/offsite-sha256.txt"
done
printf '%s\n' "$DEST:$remote" > "$BACK/offsite-location.txt"
printf '%s\n' "$REV" > "$BACK/offsite-candidate.txt"
if (( resume )); then
    echo "LEGACY_OFFSITE_RESUMED_BACKUP_VERIFIED (earlier full archive; not an upgrade or restore rehearsal)"
else
    echo "LEGACY_OFFSITE_BACKUP_VERIFIED (full Backup V2, host config, database, readback; not a restore rehearsal)"
fi
