#!/usr/bin/env bash
# Execute only on an isolated staging runner. Probe executables must actually
# use independently connected test VPN clients, not localhost reachability.
set -Eeuo pipefail
[[ "${SURENA_STAGING_CONFIRM:-}" == 1 ]] || { echo "Refusing non-staging run" >&2; exit 1; }
dir="${SURENA_STAGING_PROBE_DIR:?configure the staging probe directory}"
[[ -d "$dir" ]] || exit 1
for name in wireguard-primary wireguard-extra openvpn backup-manual backup-scheduled backup-telegram validate-encrypted check-no-new-raw; do
    [[ -x "$dir/$name" ]] || { echo "Missing staging probe: $name" >&2; exit 1; }
done
probe() {
    local phase="$1" name
    for name in wireguard-primary wireguard-extra openvpn; do
        timeout 15s "$dir/$name" || { echo "FAIL $phase $name" >&2; return 1; }
        printf '%s PASS %s %s\n' "$(date -u +%FT%TZ)" "$phase" "$name"
    done
}
for mode in manual scheduled telegram; do
    "$dir/check-no-new-raw" before "$mode"
    probe "before-$mode"
    "$dir/backup-$mode" &
    pid=$!
    # Always collect the child; probes failing must block release.
    trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
    cycles=0
    while kill -0 "$pid" 2>/dev/null; do
        probe "during-$mode"
        if kill -0 "$pid" 2>/dev/null; then cycles=$((cycles+1)); fi
        sleep 1
    done
    wait "$pid"
    trap - EXIT
    [[ "$cycles" -ge 1 ]] || { echo "No complete probe cycle overlapped backup: $mode" >&2; exit 1; }
    probe "after-$mode"
    "$dir/validate-encrypted" "$mode"
    "$dir/check-no-new-raw" after "$mode"
done
echo "STAGING BACKUP CONTINUITY PASS"
