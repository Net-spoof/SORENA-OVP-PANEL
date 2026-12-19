#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE="$REPO/deploy/master/ikev2/irangate-ikev2"
AUDIT="$REPO/scripts/audit-ikev2-credential-parity.py"

bash -n "$SOURCE"
python3 "$AUDIT" --self-test

TEMP="$(mktemp -d)"
trap 'rm -rf "$TEMP"' EXIT
mkdir -p "$TEMP/ikev2" "$TEMP/swan" "$TEMP/bin"

# Only replace paths in the disposable test copy.
python3 - "$SOURCE" "$TEMP" <<'PY'
from pathlib import Path
import sys
source, root = Path(sys.argv[1]), Path(sys.argv[2])
content = source.read_text()
a = 'BASE_DIR="/opt/irangate/ikev2"'
b = 'USERS_CONF="/etc/swanctl/conf.d/irangate-ikev2-users.conf"'
assert content.count(a) == 1 and content.count(b) == 1
content = content.replace(a, f'BASE_DIR="{root}/ikev2"')
content = content.replace(b, f'USERS_CONF="{root}/swan/users.conf"')
content = content.replace('STATS_TOOL="/usr/local/sbin/irangate-ikev2-stats-snapshot"', f'STATS_TOOL="{root}/bin/stats"')
(root / 'manager').write_text(content)
PY
chmod 700 "$TEMP/manager"
cat > "$TEMP/bin/swanctl" <<'SH'
#!/usr/bin/env bash
if [[ "${MOCK_SWANCTL_FAIL:-0}" == "1" ]]; then
  exit 2
fi
exit 0
SH
chmod 700 "$TEMP/bin/swanctl"
cat > "$TEMP/bin/stats" <<'SH'
#!/bin/bash
if [[ "${MOCK_STATS_FAIL:-0}" == "1" ]]; then exit 2; fi
if [[ "${MOCK_SA_REMAINS:-0}" == "1" ]]; then echo 42; fi
exit 0
SH
chmod 700 "$TEMP/bin/stats"
export PATH="$TEMP/bin:$PATH"
MANAGER="$TEMP/manager"
TSV="$TEMP/ikev2/users.tsv"
CONF="$TEMP/swan/users.conf"

"$MANAGER" add alpha password123 >/dev/null
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null
created_before="$(awk -F '\t' '$1=="alpha"{print $3}' "$TSV")"
"$MANAGER" rotate alpha >/dev/null
created_after="$(awk -F '\t' '$1=="alpha"{print $3}' "$TSV")"
[[ "$created_before" == "$created_after" ]] || { echo "FAILED creation-date preservation"; exit 1; }
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null

"$MANAGER" block alpha >/dev/null
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null
"$MANAGER" unblock alpha >/dev/null
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null

# A loaded credential block must survive a failed/ineffective SA kill.
if MOCK_SA_REMAINS=1 "$MANAGER" block alpha >/dev/null 2>&1; then
  echo "FAILED: remaining SA was reported as blocked"
  exit 1
fi
[[ "$(awk -F '\t' '$1=="alpha"{print $4}' "$TSV")" == blocked ]]
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null
if MOCK_STATS_FAIL=1 "$MANAGER" block alpha >/dev/null 2>&1; then
  echo "FAILED: unavailable SA verification was accepted"
  exit 1
fi
[[ "$(awk -F '\t' '$1=="alpha"{print $4}' "$TSV")" == blocked ]]
"$MANAGER" block alpha >/dev/null
"$MANAGER" unblock alpha >/dev/null
if MOCK_SA_REMAINS=1 "$MANAGER" block absent >/dev/null 2>&1; then
  echo "FAILED: residual SA of removed credential accepted"
  exit 1
fi
echo "IKEV2_BLOCK_RUNTIME_ACK=PASS"

before="$(sha256sum "$TSV" "$CONF" | awk '{print $1}' | tr '\n' ' ')"
if MOCK_SWANCTL_FAIL=1 "$MANAGER" add beta password456 >/dev/null 2>&1; then
  echo "FAILED: reload error unexpectedly accepted"
  exit 1
fi
after="$(sha256sum "$TSV" "$CONF" | awk '{print $1}' | tr '\n' ' ')"
[[ "$before" == "$after" ]] || { echo "FAILED: reload failure did not roll back"; exit 1; }
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null

"$MANAGER" add beta password456 >/dev/null &
a=$!
"$MANAGER" add gamma password789 >/dev/null &
b=$!
wait "$a"
wait "$b"
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null
[[ "$(wc -l < "$TSV")" == "3" ]] || { echo "FAILED: concurrent users lost"; exit 1; }

# Deletion must revoke authentication even if the remaining SA cannot be killed.
if MOCK_SA_REMAINS=1 "$MANAGER" del beta >/dev/null 2>&1; then
  echo "FAILED: deletion reported success while SA remains"
  exit 1
fi
if grep -q $'^beta\t' "$TSV"; then
  echo "FAILED: deleted credentials restored after termination failure"
  exit 1
fi
python3 "$AUDIT" --tsv "$TSV" --conf "$CONF" --strict >/dev/null
"$MANAGER" del beta >/dev/null
echo "IKEV2_CREDENTIAL_INTEGRITY_TEST=PASS"
