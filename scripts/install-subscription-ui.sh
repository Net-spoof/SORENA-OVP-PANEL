#!/usr/bin/env bash
# Install the NetStyle v32 subscription-page layer and wire it into the
# generated nginx subscription locations. Idempotent: re-running replaces
# the previous sorena-sub-ui injection instead of stacking another copy.
# The real subscription HTML/data still comes from the panel backend; this
# only adds the stylesheet/script overlay and its static asset location.
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${SORENA_SUB_UI_SRC:-$REPO_DIR/webpanel/frontend/sorena-sub-ui}"
DST="${SORENA_SUB_UI_DST:-/var/www/sorena-sub-ui}"
CONF_DIR="${SORENA_NGINX_CONF_DIR:-/etc/nginx/conf.d}"
BACKUP_DIR="${SORENA_SUB_UI_BACKUP_DIR:-}"
RELOAD=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-reload)
            RELOAD=0
            shift
            ;;
        --backup-dir)
            [[ $# -ge 2 ]] || { echo "--backup-dir requires a path" >&2; exit 2; }
            BACKUP_DIR="$2"
            shift 2
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

if [[ -z "$BACKUP_DIR" ]]; then
    BACKUP_DIR="/root/sorena-sub-ui-backups/$(date +%Y%m%d-%H%M%S)-before-v32"
fi

for asset in app-v32.js style-v32.css qrcode.min.js; do
    [[ -s "$SRC/$asset" ]] || {
        echo "[subscription-ui] Missing asset: $SRC/$asset" >&2
        exit 1
    }
done

mkdir -p "$BACKUP_DIR" "$DST" "$CONF_DIR"

# Snapshot everything this script may change, including absence, so the
# rollback below (and the master upgrader) can restore the exact prior state.
if [[ -d "$DST" ]] && [[ -n "$(ls -A "$DST" 2>/dev/null)" ]]; then
    cp -a "$DST" "$BACKUP_DIR/sorena-sub-ui.before"
else
    : > "$BACKUP_DIR/sorena-sub-ui.absent"
fi
for conf in irangate-panel-domain.conf irangate-subscription.conf; do
    if [[ -f "$CONF_DIR/$conf" ]]; then
        cp -a "$CONF_DIR/$conf" "$BACKUP_DIR/$conf"
    else
        : > "$BACKUP_DIR/$conf.absent"
    fi
done
cat > "$BACKUP_DIR/ROLLBACK.txt" <<'EOF'
Restore the *.conf files in this directory over /etc/nginx/conf.d/
(delete a conf that has a matching .absent marker), restore
sorena-sub-ui.before over /var/www/sorena-sub-ui/ (or remove that
directory when sorena-sub-ui.absent exists), then run:
  nginx -t && systemctl reload nginx
EOF

rollback() {
    local conf
    for conf in irangate-panel-domain.conf irangate-subscription.conf; do
        if [[ -f "$BACKUP_DIR/$conf" ]]; then
            cp -a "$BACKUP_DIR/$conf" "$CONF_DIR/$conf" || true
        elif [[ -f "$BACKUP_DIR/$conf.absent" ]]; then
            rm -f "$CONF_DIR/$conf" || true
        fi
    done
    if [[ -d "$BACKUP_DIR/sorena-sub-ui.before" ]]; then
        rm -rf -- "$DST" || true
        cp -a "$BACKUP_DIR/sorena-sub-ui.before" "$DST" || true
    elif [[ -f "$BACKUP_DIR/sorena-sub-ui.absent" ]]; then
        rm -rf -- "$DST" || true
    fi
    if [[ "$CONF_DIR" == /etc/nginx/conf.d ]] && command -v nginx >/dev/null 2>&1; then
        nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1 || true
    fi
}
trap 'rc=$?; if [[ $rc -ne 0 ]]; then echo "[subscription-ui] Failed; restoring backup $BACKUP_DIR" >&2; rollback; fi; exit $rc' EXIT

install -m 0644 "$SRC/app-v32.js" "$DST/app-v32.js"
install -m 0644 "$SRC/style-v32.css" "$DST/style-v32.css"
install -m 0644 "$SRC/qrcode.min.js" "$DST/qrcode.min.js"

python3 - "$CONF_DIR" "$DST" <<'PY'
import re
import sys
from pathlib import Path

conf_dir = Path(sys.argv[1])
dst = sys.argv[2].rstrip("/") + "/"

HEAD = """        sub_filter_once on;
        sub_filter '</head>' '<link rel="stylesheet" href="/sorena-sub-ui/style-v32.css?v=v32-20270101"></head>';
        sub_filter '</body>' '<script src="/sorena-sub-ui/qrcode.min.js?v=netstyle-20261226h"></script><script src="/sorena-sub-ui/app-v32.js?v=v32-20270101"></script></body>';
"""
ALIAS = f"""
    location ^~ /sorena-sub-ui/ {{
        alias {dst};
        expires 1h;
        access_log off;
    }}
"""


def block_span(text, open_brace):
    depth = 0
    for i in range(open_brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return open_brace, i
    raise ValueError("unbalanced braces in nginx config")


def strip_previous(text):
    # Drop a previous asset location block, wherever it sits.
    while True:
        m = re.search(r"[ \t]*location\s+\^~\s*/sorena-sub-ui/\s*\{", text)
        if not m:
            break
        _, end = block_span(text, text.index("{", m.start()))
        text = text[: m.start()] + text[end + 1 :]
    # Drop previous injection lines inside /sub/ locations.
    lines = [
        line
        for line in text.splitlines(keepends=True)
        if not ("sorena-sub-ui" in line and "sub_filter" in line)
        and line.strip() != "sub_filter_once on;"
    ]
    return "".join(lines)


def locations(text, pattern):
    out = []
    for m in re.finditer(pattern, text):
        start, end = block_span(text, text.index("{", m.start()))
        out.append((m.start(), start, end))
    return out


def patch(path):
    if not path.is_file():
        return False
    text = strip_previous(path.read_text())

    # Shared 443 mode: the panel server proxies everything and has no
    # dedicated /sub/ location yet. Add one (same upstream) so the
    # overlay never leaks into the admin panel pages.
    if not locations(text, r"location\s+(?:\^~\s*)?/sub/\s*\{"):
        m = re.search(
            r"(?P<indent>[ \t]*)location\s+/\s*\{\s*\n"
            r"(?P<body>(?:[^\n]*\n)*?[ \t]*proxy_pass\s+"
            r"(?P<upstream>http://127\.0\.0\.1:\d+)[^\n]*\n(?:[^\n]*\n)*?)"
            r"[ \t]*\}",
            text,
        )
        if m and "listen 443" in text[: m.start()]:
            sub = (
                f"{m.group('indent')}location ^~ /sub/ {{\n"
                f"        proxy_pass {m.group('upstream')};\n"
                "        proxy_http_version 1.1;\n"
                "        proxy_set_header Host $host;\n"
                "        proxy_set_header X-Forwarded-Host $host;\n"
                "        proxy_set_header X-Forwarded-Proto https;\n"
                "        proxy_set_header X-Real-IP $remote_addr;\n"
                "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
                "    }\n\n"
            )
            text = text[: m.start()] + sub + text[m.start() :]

    # Inject into every /sub/ location, last first so offsets stay valid.
    subs = locations(text, r"location\s+(?:\^~\s*)?/sub/\s*\{")
    for _, _, end in reversed(subs):
        block_start = text.rfind("location", 0, end)
        block = text[block_start:end]
        extra = HEAD
        if "Accept-Encoding" not in block:
            extra = '        proxy_set_header Accept-Encoding "";\n' + extra
        text = text[:end] + extra + "    " + text[end:]

    # One asset location per server block that serves /sub/.
    servers = locations(text, r"(?m)^server\s*\{")
    for start, _, end in reversed(servers):
        if re.search(r"location\s+(?:\^~\s*)?/sub/\s*\{", text[start:end]):
            text = text[:end] + ALIAS + text[end:]

    path.write_text(text)
    return bool(subs)


patched = [
    name
    for name in ("irangate-panel-domain.conf", "irangate-subscription.conf")
    if patch(conf_dir / name)
]
print("[subscription-ui] Patched nginx confs: " + (", ".join(patched) or "none"))
PY

if [[ "$CONF_DIR" == /etc/nginx/conf.d ]] && command -v nginx >/dev/null 2>&1; then
    nginx -t
    if [[ "$RELOAD" -eq 1 ]]; then
        systemctl reload nginx
    fi
fi

trap - EXIT
echo "[subscription-ui] NetStyle v32 installed (backup: $BACKUP_DIR)"
