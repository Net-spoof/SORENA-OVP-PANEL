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
python3 - "$WORK/tamper.tar.gz.enc" <<'PY'
import sys
with open(sys.argv[1],"r+b") as f:
    f.seek(64)
    b=f.read(1)
    f.seek(64)
    f.write(bytes([b[0]^1]))
PY
if "$BIN" --open-rollback-stream "$WORK/tamper.tar.gz.enc" > "$WORK/rejected"; then echo "tampered archive accepted" >&2; exit 1; fi
[[ ! -s "$WORK/rejected" ]]
# Test the actual historical migration entry point on a disposable tree.
RAW="$(mktemp -d /root/surena-code-rollback.CI-XXXXXXXX)"
trap 'rm -rf -- "$WORK" "$RAW" "$RAW.tar.gz.enc"' EXIT
export SURENA_ROLLBACK_READER="$BIN"
printf '%s' 'test database bytes' > "$RAW/postgresql.dump"
mkdir "$RAW/clients"
printf '%s' 'test user' > "$RAW/clients/user.json"
bash scripts/migrate-legacy-rollbacks.sh --seal "$RAW"
[[ -f "$RAW/postgresql.dump" && -f "$RAW.tar.gz.enc" ]]
touch "$RAW/new-unarchived-file"
if bash scripts/migrate-legacy-rollbacks.sh --remove-verified-raw "$RAW"; then echo "extra file ignored" >&2; exit 1; fi
[[ -f "$RAW/new-unarchived-file" ]]
rm "$RAW/new-unarchived-file"
bash scripts/migrate-legacy-rollbacks.sh --remove-verified-raw "$RAW"
[[ ! -e "$RAW" ]]
"$BIN" --open-rollback-stream "$RAW.tar.gz.enc" | tar -C "$WORK/recovered" -xzf -
[[ "$(cat "$WORK/recovered/$(basename "$RAW")/postgresql.dump")" == "test database bytes" ]]
printf '%s\n' 'different-key-for-isolated-CI' > "$SURENA_BACKUP_PASSWORD_FILE"
if "$BIN" --verify-rollback "$WORK/rollback.tar.gz.enc"; then echo "wrong key accepted" >&2; exit 1; fi
echo "Encrypted rollback stream, verified extraction and tamper rejection PASS"
