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
BIN="${SURENA_ROLLBACK_READER:-/usr/local/bin/irangate-webpanel}"
[[ "$BIN" == /* && -x "$BIN" && -f "$BIN" ]] || { echo "Recovery reader missing" >&2; exit 1; }
ENC="$RAW.tar.gz.enc"
compare_tree() {
    local archive="$1"
    "$BIN" --verify-rollback "$archive"
    "$BIN" --open-rollback-stream "$archive" | tar -C /root -dzf -
    # tar --compare does not detect files added after sealing. Compare the
    # complete tree membership as well before permitting any deletion.
    "$BIN" --open-rollback-stream "$archive" | python3 -c '
import os,sys,tarfile
from pathlib import Path
root=Path(sys.argv[1])
expected={root.name}
for directory,dirs,files in os.walk(root,followlinks=False):
    for name in dirs+files:
        expected.add(str((Path(directory)/name).relative_to(root.parent)))
actual=set()
with tarfile.open(fileobj=sys.stdin.buffer,mode="r|gz") as archive:
    for member in archive:
        name=member.name.rstrip("/")
        if name in actual:
            raise SystemExit("Duplicate archive member")
        actual.add(name)
# Drain remaining bytes to let the authenticated reader finish.
while sys.stdin.buffer.read(65536): pass
if expected!=actual:
    raise SystemExit("Rollback directory membership changed; original retained")
' "$RAW"
}
if [[ "$MODE" == --seal ]]; then
    [[ ! -e "$ENC" && ! -L "$ENC" ]] || { echo "Encrypted replacement already exists; verify it explicitly" >&2; exit 1; }
    STAGE="$(mktemp -d /root/.surena-migration-XXXXXXXX)"
    trap 'rm -rf -- "$STAGE"' EXIT
    tar -C /root -czf - "$(basename "$RAW")" | "$BIN" --seal-rollback-stream "$STAGE/archive.tar.gz.enc"
    compare_tree "$STAGE/archive.tar.gz.enc"
    ln "$STAGE/archive.tar.gz.enc" "$ENC"
    sync -f /root
    echo "Encrypted replacement verified: $ENC"
    echo "Original preserved: $RAW"
else
    [[ -f "$ENC" && ! -L "$ENC" ]] || { echo "Verified encrypted replacement required first" >&2; exit 1; }
    compare_tree "$ENC"
    # Explicit second phase after the administrator retains the key and
    # confirms the encrypted replacement can be recovered.
    rm -rf -- "$RAW"
    sync -f /root
    echo "Removed verified historical plaintext: $RAW"
fi
