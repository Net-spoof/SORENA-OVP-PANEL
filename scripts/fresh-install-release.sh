#!/usr/bin/env bash
# Shared by the online installers and the verified offline payload.

SURENA_READINESS_BRANCH=fix/production-readiness-20261216

readiness_install_error() {
    printf '[SURENA install] %s\n' "$*" >&2
    return 1
}

verify_readiness_git_source() {
    local source revision="$2" root head changes
    source="$(cd "$1" && pwd -P)" || return 1
    local -a repo_git=(git -c "safe.directory=$source" -C "$source")
    [[ "$revision" =~ ^[a-f0-9]{40}$ ]] ||
        { readiness_install_error "Specify the full 40-character readiness commit."; return 1; }
    root="$("${repo_git[@]}" rev-parse --show-toplevel)" || return 1
    [[ "$root" == "$source" ]] ||
        { readiness_install_error "Run the installer from a complete repository checkout."; return 1; }
    head="$("${repo_git[@]}" rev-parse --verify HEAD)" || return 1
    [[ "$head" == "$revision" ]] ||
        { readiness_install_error "Checkout is $head; expected $revision."; return 1; }
    if ! "${repo_git[@]}" merge-base --is-ancestor "$revision" "refs/remotes/origin/$SURENA_READINESS_BRANCH"; then
        readiness_install_error "Commit is outside the fetched readiness channel."
        return 1
    fi
    changes="$("${repo_git[@]}" status --porcelain --untracked-files=normal)" || return 1
    [[ -z "$changes" ]] ||
        { readiness_install_error "Use a clean checkout of the pinned revision."; return 1; }
}

verify_readiness_bundle_source() {
    local source="$1" revision="$2" bundled channel
    [[ "$revision" =~ ^[a-f0-9]{40}$ ]] ||
        { readiness_install_error "Specify the full 40-character readiness commit."; return 1; }
    bundled="$(cat "$source/offline-assets/source-commit")" || return 1
    channel="$(cat "$source/offline-assets/update-channel")" || return 1
    [[ "$bundled" == "$revision" && "$channel" == "$SURENA_READINESS_BRANCH" ]] ||
        { readiness_install_error "Offline payload does not match the requested readiness commit."; return 1; }
}

check_fresh_install_paths() {
    local path
    for path in "$@"; do
        if [[ -e "$path" || -L "$path" ]]; then
            readiness_install_error "Existing deployment path: $path. Use the existing-server upgrade."
            return 1
        fi
    done
}

check_install_record() {
    local path="$1" expected="$2"
    [[ -f "$path" && ! -L "$path" && "$(stat -c '%u:%a' "$path")" == "$(id -u):600" &&
        "$(cat "$path")" == "$expected" ]]
}

write_install_record() (
    local path="$1" expected="$2" temporary
    if [[ -e "$path" || -L "$path" ]]; then
        check_install_record "$path" "$expected" ||
            { readiness_install_error "Existing install record differs: $path."; return 1; }
        return 0
    fi
    umask 077
    temporary="$(mktemp "$(dirname "$path")/.install-record.XXXXXXXX")" || return 1
    trap 'rm -f -- "$temporary"' EXIT
    printf '%s\n' "$expected" > "$temporary" || return 1
    if ! ln -T -- "$temporary" "$path"; then
        check_install_record "$path" "$expected" || return 1
    fi
)

register_readiness_master() {
    local revision="$1" ledger="${2:-/opt/surena-releases}"
    [[ ! -L "$ledger" ]] ||
        { readiness_install_error "Invalid release directory: $ledger."; return 1; }
    if [[ -e "$ledger/CURRENT" || -L "$ledger/CURRENT" ]]; then
        check_install_record "$ledger/CURRENT" "$revision" ||
            { readiness_install_error "A different Master release is already registered."; return 1; }
    fi
    mkdir -p -- "$ledger" || return 1
    # CURRENT is the completion record. The update channel must exist first.
    write_install_record "$ledger/MENU_CHANNEL" "$SURENA_READINESS_BRANCH" || return 1
    write_install_record "$ledger/CURRENT" "$revision"
}

check_readiness_master_runtime() {
    local port="$1" unit attempt
    for unit in irangate-webpanel.service openvpn@server.service postgresql.service strongswan.service \
                irangate-wireguard.service irangate-ikev2-final-accounting.service irangate-ikev2-stats.timer \
                irangate-pg-usage-tick.timer irangate-pg-enforcer.timer irangate-pg-sync-clients.timer \
                irangate-node-usage-sync.timer; do
        systemctl is-active --quiet "$unit" ||
            { readiness_install_error "Required service or timer is not active: $unit."; return 1; }
    done
    for attempt in {1..10}; do
        if curl --noproxy '*' -fsS --max-time 3 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    readiness_install_error "Local Master API health check failed."
}

check_readiness_node_runtime() {
    local unit attempt
    for unit in openvpn-server@server.service irangate-node-agent.service irangate-node-control.service; do
        systemctl is-active --quiet "$unit" ||
            { readiness_install_error "Required node service is not active: $unit."; return 1; }
    done
    for attempt in {1..10}; do
        if NODE_HEALTH_TOKEN="$NODE_TOKEN" python3 -I - <<'PY' >/dev/null 2>&1
import json
import os
import re
import urllib.request

token = os.environ["NODE_HEALTH_TOKEN"]
if not token:
    raise SystemExit(1)

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

request = urllib.request.Request("http://127.0.0.1:5024/health",
                                 headers={"Authorization": "Bearer " + token})
opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
with opener.open(request, timeout=3) as response:
    body = response.read(8193)
if len(body) > 8192:
    raise SystemExit(1)
health = json.loads(body)
if (not isinstance(health, dict) or health.get("success") is not True
        or health.get("status") != "ok" or health.get("block_client_api") != 2
        or not all(isinstance(health.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", health[key])
                   for key in ("node_instance", "client_inventory"))):
    raise SystemExit(1)
PY
        then
            return 0
        fi
        sleep 1
    done
    readiness_install_error "Authenticated node control health check failed."
}
