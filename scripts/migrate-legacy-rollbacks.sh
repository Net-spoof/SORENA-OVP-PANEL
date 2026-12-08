#!/usr/bin/env bash
# Select ONE historical rollback directory. Never bulk-delete or overwrite.
set -Eeuo pipefail
umask 077
[[ $EUID -eq 0 && $# -eq 2 ]] || { echo "Usage: sudo $0 --seal|--remove-verified-raw /root/surena-code-rollback.DIR" >&2; exit 2; }
MODE="$1"
[[ "$MODE" == --seal || "$MODE" == --remove-verified-raw ]] || exit 2
RAW="$2"
[[ "$RAW" =~ ^/root/surena-(code-rollback|pre-github-sync)\.[A-Za-z0-9.-]+$ && -d "$RAW" && ! -L "$RAW" ]] || { echo "Select an exact historical rollback directory" >&2; exit 1; }
[[ "$(realpath -e "$RAW")" == "$RAW" && "$(stat -c '%u:%a' "$RAW")" == 0:700 ]] || { echo "Unsafe rollback directory" >&2; exit 1; }
[[ -f "$RAW/postgresql.dump" && ! -L "$RAW/postgresql.dump" ]] || { echo "No legacy raw PostgreSQL dump found; refusing" >&2; exit 1; }
exec 9>/run/surena-code-upgrade.lock
flock -n 9 || { echo "Another upgrade or migration is active" >&2; exit 1; }
BIN=/usr/local/bin/irangate-webpanel
ENC="$RAW.tar.gz.enc"
if [[ "$MODE" == --seal ]]; then
    [[ ! -e "$ENC" && ! -L "$ENC" ]] || { echo "Encrypted replacement already exists; verify it explicitly" >&2; exit 1; }
    STAGE="$(mktemp -d /root/.surena-migration-XXXXXXXX)"
    trap 'rm -rf -- "$STAGE"' EXIT
    tar -C /root -czf - "$(basename "$RAW")" | "$BIN" --seal-rollback-stream "$STAGE/archive.tar.gz.enc"
    "$BIN" --verify-rollback "$STAGE/archive.tar.gz.enc"
    "$BIN" --open-rollback-stream "$STAGE/archive.tar.gz.enc" | tar -C /root -dzf -
    ln "$STAGE/archive.tar.gz.enc" "$ENC"
    sync -f /root
    echo "Encrypted replacement verified: $ENC"
    echo "Original preserved: $RAW"
else
    [[ -f "$ENC" && ! -L "$ENC" ]] || { echo "Verified encrypted replacement required first" >&2; exit 1; }
    "$BIN" --verify-rollback "$ENC"
    "$BIN" --open-rollback-stream "$ENC" | tar -C /root -dzf -
    # Explicit second phase after the administrator retains the key and
    # confirms the encrypted replacement can be recovered.
    rm -rf -- "$RAW"
    sync -f /root
    echo "Removed verified historical plaintext: $RAW"
fi
