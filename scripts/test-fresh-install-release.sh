#!/usr/bin/env bash
# Test pinned installation entry points without modifying system files.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
repo="$work/source"
mkdir -p "$repo/scripts" "$repo/node" "$work/system"
source "$ROOT/scripts/fresh-install-release.sh"
sed "s|/opt/surena-releases|$work/system/releases|g" \
    "$ROOT/scripts/fresh-install-release.sh" > "$repo/scripts/fresh-install-release.sh"
touch "$repo/node/easyrsa-compat.py" "$repo/node/accounting-hook.py"
for extra in apply-panel-extras install-wireguard-master; do
    printf '#!/usr/bin/env bash\nexit 0\n' > "$repo/scripts/$extra.sh"
done
git -C "$repo" init -q
git -C "$repo" add .
git -C "$repo" -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm fixture
revision="$(git -C "$repo" rev-parse HEAD)"
tracking="refs/remotes/origin/$SURENA_READINESS_BRANCH"
git -C "$repo" update-ref "$tracking" "$revision"

reject() {
    if "$@" > "$work/expected-failure.log" 2>&1; then
        printf 'Unexpected success: %s\n' "$*" >&2
        return 1
    fi
}

verify_readiness_git_source "$repo" "$revision"
reject verify_readiness_git_source "$repo" 0000000000000000000000000000000000000000
touch "$repo/untracked"
reject verify_readiness_git_source "$repo" "$revision"
rm "$repo/untracked"
git -C "$repo" update-ref -d "$tracking"
reject verify_readiness_git_source "$repo" "$revision"
git -C "$repo" update-ref "$tracking" "$revision"

mkdir -p "$work/bundle/offline-assets"
printf '%s\n' "$SURENA_READINESS_BRANCH" > "$work/bundle/offline-assets/update-channel"
printf '%s\n' "$revision" > "$work/bundle/offline-assets/source-commit"
verify_readiness_bundle_source "$work/bundle" "$revision"
reject verify_readiness_bundle_source "$work/bundle" 0000000000000000000000000000000000000000
printf 'not-the-release-channel\n' > "$work/bundle/offline-assets/update-channel"
reject verify_readiness_bundle_source "$work/bundle" "$revision"

# Extract only the real role dispatch, and redirect its fresh-path checks
# and lock to our fixture. The remaining service setup calls are stubs.
sed -n '/^main() {$/,$p' "$ROOT/install.sh" | sed '$d' \
    | sed -e "s|/etc/|$work/system/etc/|g" -e "s|/opt/surena-releases|$work/system/releases|g" \
    > "$work/master-main"
sed -n '/^main() {$/,$p' "$ROOT/node/install-node.sh" | sed '$d' \
    | sed -e "s|/etc/|$work/system/etc/|g" -e "s|/run/irangate-node-pki.lock|$work/node-pki.lock|g" \
    > "$work/node-main"

cat > "$work/runner" <<'SH'
set -euo pipefail
role="$1"
work="$2"
revision="$3"
healthy="$4"
SCRIPT_DIR="$work/source"
IRANGATE_NODE_SCRIPT_DIR="$SCRIPT_DIR/node"
LOG_FILE="$work/master.log"
WEBPANEL_PORT=8080
WG_HOST=192.0.2.1
WG_PORT=51820
ENV_FILE="$work/system/node.env"
SERVER_DIR="$work/system/node-openvpn"
EASYRSA_DIR="$work/system/node-pki"
AGENT_DIR="$work/system/node"
for function in check_root display_banner log_info log_error log_warn check_system check_tun prompt_server_ip \
                prompt_openvpn_config prompt_webpanel_config prompt_wireguard_config create_irangate_directories \
                install_dependencies install_golang install_openvpn_core install_irangate_cli install_webpanel \
                configure_webpanel_access install_master_postgres_stack install_maintenance_guards install_panel_manager \
                fix_openvpn_runtime test_services show_final_summary need_root install_packages write_pki_compat write_env \
                setup_network install_vpn_direct_bypass write_client_tool write_client_connect_guard write_backup_helper \
                write_restore_helper write_agent write_control_server write_systemd write_menu start_services \
                validate_port validate_master_allowlist validate_bind_host validate_tls_mode \
                validate_node_token setup_accounting setup_tls_certificate; do
    eval "$function() { :; }"
done
log_info() { printf '%s\n' "$*"; }
setup_openvpn() { mkdir -p "$AGENT_DIR"; }
go() { printf 'go1.26.12\n'; }
sleep() { :; }
detect_ip() { printf '192.0.2.2\n'; }
ask() { printf '%s\n' "$2"; }
systemctl() { [[ "$healthy" == yes ]]; }
if [[ "$role" == node ]]; then
    python3() { cat >/dev/null; [[ -n "$NODE_HEALTH_TOKEN" ]]; }
fi
curl() { [[ "$healthy" == yes ]]; }
source "$work/$role-main"
main --readiness "$revision"
SH

reject bash "$work/runner" master "$work" "$revision" no
[[ ! -e "$work/system/releases/CURRENT" ]]
bash "$work/runner" master "$work" "$revision" yes > "$work/master-success.log"
check_install_record "$work/system/releases/CURRENT" "$revision"
check_install_record "$work/system/releases/MENU_CHANNEL" "$SURENA_READINESS_BRANCH"
grep -Fx "READINESS_MASTER_INSTALLED=$revision" "$work/master-success.log" >/dev/null
(
    # The normal menu must discover the files written by the installer.
    source <(sed -n '/^# BEGIN MANAGED MENU UPDATE/,/^# END MANAGED MENU UPDATE/p' "$ROOT/scripts/ovp-panel" |
        sed -e "s|/opt/surena-releases/|$work/system/releases/|g" \
            -e 's/== 0:600/== "$(id -u):600"/g' -e 's/== 0 ]]/== "$(id -u)" ]]/g')
    git() {
        [[ "${!#}" == "refs/heads/$SURENA_READINESS_BRANCH" ]] || return 1
        printf '%s\t%s\n' "$revision" "${!#}"
    }
    managed_update_panel check
) > "$work/installed-menu.log"
grep -Fx 'MANAGED_UPDATE_NO_NEW_SOURCE' "$work/installed-menu.log" >/dev/null
reject bash "$work/runner" master "$work" "$revision" yes
reject register_readiness_master 0000000000000000000000000000000000000000 "$work/system/releases"

reject bash "$work/runner" node "$work" "$revision" no
[[ ! -e "$work/system/node/INSTALL_REVISION" ]]
bash "$work/runner" node "$work" "$revision" yes > "$work/node-success.log"
check_install_record "$work/system/node/INSTALL_REVISION" "$revision"
grep -Fx "READINESS_NODE_INSTALLED=$revision" "$work/node-success.log" >/dev/null
reject bash "$work/runner" node "$work" "$revision" yes

printf '%s\n' 'FRESH_READINESS_SOURCE_AND_ROLE_INSTALLS=PASS'
