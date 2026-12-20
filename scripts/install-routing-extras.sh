#!/usr/bin/env bash
set -Eeuo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

NO_DOWNLOAD=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-download)
            NO_DOWNLOAD=1
            shift
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
done

[[ "${EUID:-$(id -u)}" -eq 0 ]] || {
    echo "Must run as root" >&2
    exit 1
}

log() {
    echo "[routing-install] $*"
}

install -d -m 0700 \
    /opt/irangate/routing

install -d -m 0755 \
    /etc/sing-box

install -m 0755 \
    "$REPO_DIR/scripts/irangate-routing" \
    /usr/local/bin/irangate-routing

WAS_ACTIVE=0

if systemctl is-active --quiet irangate-routing.service; then
    WAS_ACTIVE=1
fi

if ! command -v sing-box >/dev/null 2>&1; then
    if [[ -x "$REPO_DIR/offline-assets/sing-box" ]]; then
        install -m 0755 \
            "$REPO_DIR/offline-assets/sing-box" \
            /usr/local/bin/sing-box

        log "Installed bundled sing-box"
    elif [[ "$NO_DOWNLOAD" -eq 0 ]]; then
        command -v curl >/dev/null 2>&1 || {
            echo "curl is required to install sing-box" >&2
            exit 1
        }

        # Download the release tarball directly from GitHub. The
        # sing-box.app installer script mis-parses current release
        # versions and 404s on fresh installs.
        case "$(uname -m)" in
            x86_64) sing_arch="amd64" ;;
            aarch64|arm64) sing_arch="arm64" ;;
            *) echo "Unsupported architecture for sing-box: $(uname -m)" >&2; exit 1 ;;
        esac

        sing_version="${SING_BOX_VERSION:-}"
        sing_version="${sing_version#v}"
        if [[ -z "$sing_version" ]]; then
            sing_version="$(
                curl -fsSL \
                    https://api.github.com/repos/SagerNet/sing-box/releases/latest |
                    sed -n 's/.*"tag_name":[[:space:]]*"v\([^"]*\)".*/\1/p' |
                    head -1
            )"
        fi
        [[ "$sing_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
            echo "Could not resolve sing-box version: $sing_version" >&2
            exit 1
        }

        sing_tmp="$(mktemp -d)"
        trap 'rm -rf "$sing_tmp"' EXIT
        curl -fsSL \
            "https://github.com/SagerNet/sing-box/releases/download/v${sing_version}/sing-box-${sing_version}-linux-${sing_arch}.tar.gz" \
            -o "$sing_tmp/sing-box.tar.gz"
        tar -xzf "$sing_tmp/sing-box.tar.gz" -C "$sing_tmp"
        sing_bin="$(find "$sing_tmp" -type f -name sing-box -print -quit)"
        [[ -n "$sing_bin" ]] || {
            echo "sing-box binary missing in release tarball" >&2
            exit 1
        }
        install -m 0755 "$sing_bin" /usr/local/bin/sing-box
        rm -rf "$sing_tmp"
        trap - EXIT

        log "Installed sing-box v${sing_version} from GitHub release"
    else
        log "sing-box is missing and download is disabled"
        exit 0
    fi
fi

command -v sing-box >/dev/null 2>&1 || {
    echo "sing-box installation failed" >&2
    exit 1
}

sing-box version | head -5

systemctl disable --now sing-box.service \
    >/dev/null 2>&1 || true

/usr/local/bin/irangate-routing init

/usr/local/bin/irangate-routing \
    generate-engine \
    --write \
    --check

if [[ "$WAS_ACTIVE" -eq 1 ]]; then
    systemctl restart irangate-routing.service
fi

log "Routing runtime installed ✅"
