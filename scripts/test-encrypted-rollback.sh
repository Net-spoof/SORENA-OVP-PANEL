#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
BIN="$1"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
export SURENA_BACKUP_PASSWORD_FILE="$WORK/key"
printf '%s\n' 'only-for-isolated-CI-rollback-testing' > "$SURENA_BACKUP_PASSWORD_FILE"
mkdir -p "$WORK/source/config" "$WORK/recovered"
printf '%s\n' 'fictional credential' > "$WORK/source/config/private"
tar -C "$WORK/source" -czf - config | "$BIN" --seal-rollback-stream "$WORK/rollback.tar.gz.enc"
"$BIN" --verify-rollback "$WORK/rollback.tar.gz.enc"
"$BIN" --open-rollback-stream "$WORK/rollback.tar.gz.enc" | tar -C "$WORK/recovered" -xzf -
diff -r "$WORK/source" "$WORK/recovered"
"$BIN" --open-rollback-stream "$WORK/rollback.tar.gz.enc" | tar -C "$WORK/source" -dzf -
printf '%s' 'simulated binary dump' | "$BIN" --seal-rollback-stream "$WORK/postgresql.dump.enc"
printf '%s' 'simulated binary dump' > "$WORK/expected"
"$BIN" --open-rollback-stream "$WORK/postgresql.dump.enc" | cmp "$WORK/expected" -
cp "$WORK/rollback.tar.gz.enc" "$WORK/tamper.tar.gz.enc"
printf '\001' | dd of="$WORK/tamper.tar.gz.enc" bs=1 seek=64 conv=notrunc status=none
if "$BIN" --open-rollback-stream "$WORK/tamper.tar.gz.enc" > "$WORK/rejected"; then echo "tampered archive accepted" >&2; exit 1; fi
[[ ! -s "$WORK/rejected" ]]
printf '%s\n' 'different-key-for-isolated-CI' > "$SURENA_BACKUP_PASSWORD_FILE"
if "$BIN" --verify-rollback "$WORK/rollback.tar.gz.enc"; then echo "wrong key accepted" >&2; exit 1; fi
echo "Encrypted rollback stream, verified extraction and tamper rejection PASS"
