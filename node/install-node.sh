#!/usr/bin/env bash
readonly IRANGATE_NODE_SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
set -euo pipefail

ENV_FILE="/etc/irangate-node-agent.env"
AGENT_DIR="/opt/irangate-node-agent"
CLIENT_DIR="$AGENT_DIR/clients"
EASYRSA_DIR="/etc/openvpn/easy-rsa"
SERVER_DIR="/etc/openvpn/server"

need_root() {
  if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root"
    exit 1
  fi
}

detect_ip() {
  curl -4 -sS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}'
}

ask() {
  local prompt="$1"
  local def="$2"
  local ans
  read -rp "$prompt [$def]: " ans
  echo "${ans:-$def}"
}

install_packages() {
  if [ "$NODE_OFFLINE" = 1 ]; then
    local cmd
    for cmd in openvpn make-cadir curl jq python3 iptables nc openssl flock; do
      command -v "$cmd" >/dev/null || { echo "Offline install: required local dependency missing: $cmd" >&2; return 1; }
    done
    return
  fi
  export DEBIAN_FRONTEND=noninteractive
  apt update
  apt install -y openvpn easy-rsa curl jq python3 python3-pip iptables netcat-openbsd openssl util-linux
}

write_env() {
  cat > "$ENV_FILE" <<EOF
NODE_TOKEN=$NODE_TOKEN
NODE_PUBLIC_HOST=$NODE_PUBLIC_HOST
NODE_OVPN_PORT=$NODE_OVPN_PORT
NODE_OVPN_PROTO=$NODE_OVPN_PROTO
NODE_LOCATION=$NODE_LOCATION
NODE_NAME=$NODE_NAME
NODE_AGENT_PORT=$NODE_AGENT_PORT
NODE_OPENVPN_LISTEN_PORT=$NODE_OPENVPN_LISTEN_PORT
EOF
  chmod 0600 "$ENV_FILE"
}

write_pki_compat() {
  install -m 0755 "$IRANGATE_NODE_SCRIPT_DIR/easyrsa-compat.py" /usr/local/sbin/irangate-node-pki-compat
}

setup_openvpn() {
  mkdir -p "$CLIENT_DIR" "$AGENT_DIR/logs"
  # The unprivileged daemon must traverse the runtime directory to read CRLs.
  install -d -o root -g nogroup -m 0710 "$SERVER_DIR"

  if [ ! -d "$EASYRSA_DIR" ]; then
    [ ! -e "$EASYRSA_DIR" ] && [ ! -L "$EASYRSA_DIR" ] || { echo "Unsafe EasyRSA path" >&2; return 1; }
    make-cadir "$EASYRSA_DIR"
  fi

  cd "$EASYRSA_DIR"

  if [ ! -d pki ]; then
    [ ! -e pki ] && [ ! -L pki ] || { echo "Unsafe PKI path" >&2; return 1; }
    ./easyrsa --batch init-pki
  fi

  /usr/local/sbin/irangate-node-pki-compat --force

  if [ ! -f pki/ca.crt ]; then
    [ ! -e pki/private/ca.key ] && [ ! -e pki/index.txt ] || { echo "Incomplete existing CA; refusing regeneration" >&2; return 1; }
    EASYRSA_REQ_CN="IranGate-Node-CA" ./easyrsa --batch build-ca nopass
  fi

  if [ ! -f pki/issued/server.crt ]; then
    [ ! -e pki/private/server.key ] && [ ! -e pki/reqs/server.req ] || { echo "Existing server key/request; refusing regeneration" >&2; return 1; }
    ./easyrsa --batch gen-req server nopass
    ./easyrsa --batch sign-req server server
  fi

  if [ ! -f pki/dh.pem ]; then
    ./easyrsa --batch gen-dh
  fi

  if [ ! -f "$SERVER_DIR/ta.key" ]; then
    openvpn --genkey secret "$SERVER_DIR/ta.key"
  fi

  cp pki/ca.crt "$SERVER_DIR/ca.crt"
  cp pki/issued/server.crt "$SERVER_DIR/server.crt"
  cp pki/private/server.key "$SERVER_DIR/server.key"
  chmod 0600 "$SERVER_DIR/server.key" "$SERVER_DIR/ta.key"
  cp pki/dh.pem "$SERVER_DIR/dh.pem"

  cat > "$SERVER_DIR/server.conf" <<EOF
port $NODE_OPENVPN_LISTEN_PORT
proto udp
dev tun

ca $SERVER_DIR/ca.crt
cert $SERVER_DIR/server.crt
key $SERVER_DIR/server.key
dh $SERVER_DIR/dh.pem
tls-crypt $SERVER_DIR/ta.key

topology subnet
server 10.88.0.0 255.255.255.0
ifconfig-pool-persist $SERVER_DIR/ipp.txt

push "redirect-gateway def1 bypass-dhcp"
push "dhcp-option DNS 1.1.1.1"
push "dhcp-option DNS 8.8.8.8"

keepalive 10 120
cipher AES-256-GCM
data-ciphers AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305
auth SHA256

user nobody
group nogroup
persist-key
persist-tun

status-version 2
status /etc/openvpn/openvpn-status.log 10
log-append /var/log/openvpn.log
verb 3
explicit-exit-notify 1

script-security 2
client-connect /etc/openvpn/irangate-client-connect.sh
management 127.0.0.1 7505
EOF
}

setup_network() {
  cat > /etc/sysctl.d/99-irangate-openvpn.conf <<'EOF'
net.ipv4.ip_forward=1
EOF

  sysctl --system >/dev/null

  cat > /usr/local/bin/irangate-node-nat <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

ACTION="${1:-start}"

VPN_NET="10.88.0.0/24"

WAN_IF="$(
  ip route get 1.1.1.1 |
  awk '{
    for (i=1; i<=NF; i++) {
      if ($i == "dev") {
        print $(i+1)
        exit
      }
    }
  }'
)"

if [ -z "$WAN_IF" ]; then
  echo "Unable to detect default network interface" >&2
  exit 1
fi

case "$ACTION" in
  start)

    sysctl -w net.ipv4.ip_forward=1 >/dev/null

    # NAT: VPN clients -> Internet
    iptables -t nat       -C POSTROUTING       -s "$VPN_NET"       -o "$WAN_IF"       -j MASQUERADE       2>/dev/null     || iptables -t nat       -A POSTROUTING       -s "$VPN_NET"       -o "$WAN_IF"       -j MASQUERADE

    # Forward VPN traffic toward Internet
    iptables       -C FORWARD       -s "$VPN_NET"       -o "$WAN_IF"       -j ACCEPT       2>/dev/null     || iptables       -I FORWARD 1       -s "$VPN_NET"       -o "$WAN_IF"       -j ACCEPT

    # Allow return traffic to VPN clients
    iptables       -C FORWARD       -i "$WAN_IF"       -d "$VPN_NET"       -m conntrack       --ctstate ESTABLISHED,RELATED       -j ACCEPT       2>/dev/null     || iptables       -I FORWARD 2       -i "$WAN_IF"       -d "$VPN_NET"       -m conntrack       --ctstate ESTABLISHED,RELATED       -j ACCEPT
    ;;

  stop)

    iptables       -D FORWARD       -s "$VPN_NET"       -o "$WAN_IF"       -j ACCEPT       2>/dev/null     || true

    iptables       -D FORWARD       -i "$WAN_IF"       -d "$VPN_NET"       -m conntrack       --ctstate ESTABLISHED,RELATED       -j ACCEPT       2>/dev/null     || true

    iptables -t nat       -D POSTROUTING       -s "$VPN_NET"       -o "$WAN_IF"       -j MASQUERADE       2>/dev/null     || true
    ;;

  *)
    echo "Usage: $0 start|stop" >&2
    exit 1
    ;;
esac
EOF

  chmod +x /usr/local/bin/irangate-node-nat

  cat > /etc/systemd/system/irangate-node-nat.service <<'EOF'
[Unit]
Description=IranGate OpenVPN NAT
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/irangate-node-nat start
ExecStop=/usr/local/bin/irangate-node-nat stop

[Install]
WantedBy=multi-user.target
EOF
}

write_client_tool() {
  cat > /usr/local/bin/irangate-node-client <<'CLIENT_TOOL_EOF'
#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ACTION="${1:-}"
NAME="${2:-}"

case "$ACTION" in
  create|rotate) ;;
  *) echo "Usage: irangate-node-client create|rotate CLIENT_NAME" >&2; exit 1 ;;
esac

[ -n "$NAME" ] || { echo "Client name is required" >&2; exit 1; }
SAFE_NAME="$(printf '%s' "$NAME" | tr -cd 'A-Za-z0-9_.@+-')"
[ "$SAFE_NAME" = "$NAME" ] && [ "$NAME" != "." ] && [ "$NAME" != ".." ] && [ "$NAME" != "ca" ] && [ "$NAME" != "server" ] && [ "${#NAME}" -le 128 ] || { echo "Invalid or reserved client name" >&2; exit 1; }

mkdir -p /run
exec 9>/run/irangate-node-pki.lock
flock -w 150 9 || { echo "Timed out waiting for PKI lock" >&2; exit 1; }

set -a
. /etc/irangate-node-agent.env
set +a

EASYRSA_DIR="/etc/openvpn/easy-rsa"
PKI_DIR="$EASYRSA_DIR/pki"
OUT_DIR="/opt/irangate-node-agent/clients"
OVPN_FILE="$OUT_DIR/$SAFE_NAME.ovpn"
SERVER_CONF="/etc/openvpn/server/server.conf"
CRL_RUNTIME="/etc/openvpn/server/crl.pem"
SERVICE="openvpn-server@server.service"
SAFETY_ROOT="/opt/irangate-node-agent/rework-safety"
SAFETY_DIR=""
ROLLBACK_NEEDED=0
CRL_WAS_PRESENT=0

mkdir -p "$OUT_DIR" "$SAFETY_ROOT"
cd "$EASYRSA_DIR"

/usr/local/sbin/irangate-node-pki-compat
# stdout remains the profile path, diagnostics are deliberately redacted.
run_easyrsa() {
  local stage="$1" rc=0 log
  shift
  log="$(mktemp)"
  if ./easyrsa --batch "$@" >"$log" 2>&1; then
    rc=0
  else
    rc=$?
  fi
  if [ "$rc" -ne 0 ] || grep -qi 'safessl-easyrsa.cnf' "$log"; then
    /usr/local/sbin/irangate-node-pki-compat --diagnose "$stage" "$rc" <"$log"
  fi
  rm -f "$log"
  return "$rc"
}

reload_openvpn() {
  systemctl is-active --quiet "$SERVICE" || {
    echo "OpenVPN node service is not active" >&2
    return 1
  }
}

restore_rotate() {
  [ "$ROLLBACK_NEEDED" -eq 1 ] || return 0
  [ -n "$SAFETY_DIR" ] || return 0
  rm -rf "$PKI_DIR"
  cp -a "$SAFETY_DIR/pki" "$PKI_DIR"
  cp -a "$SAFETY_DIR/client.ovpn" "$OVPN_FILE"
  cp -a "$SAFETY_DIR/server.conf" "$SERVER_CONF"
  if [ "$CRL_WAS_PRESENT" -eq 1 ] && [ -f "$SAFETY_DIR/runtime-crl.pem" ]; then
    cp -a "$SAFETY_DIR/runtime-crl.pem" "$CRL_RUNTIME"
  else
    rm -f "$CRL_RUNTIME"
  fi
  reload_openvpn >/dev/null 2>&1 || true
}

finish() {
  rc=$?
  trap - EXIT
  if [ "$ROLLBACK_NEEDED" -eq 1 ]; then
    restore_rotate
  fi
  exit "$rc"
}
trap finish EXIT

write_profile() {
  local template="${1:-}"
  if [ -n "$template" ] && [ -f "$template" ]; then
    python3 - "$template" "$OVPN_FILE" \
      "$PKI_DIR/issued/$SAFE_NAME.crt" \
      "$PKI_DIR/private/$SAFE_NAME.key" <<'PY_PROFILE'
import re
import sys
from pathlib import Path

source = Path(sys.argv[1])
destination = Path(sys.argv[2])
cert_path = Path(sys.argv[3])
key_path = Path(sys.argv[4])
profile = source.read_text(encoding="utf-8")
cert_raw = cert_path.read_text(encoding="utf-8")
key = key_path.read_text(encoding="utf-8").strip()
marker = "-----BEGIN CERTIFICATE-----"
index = cert_raw.find(marker)
if index < 0:
    raise SystemExit("certificate PEM marker missing")
cert = cert_raw[index:].strip()
for tag, value in (("cert", cert), ("key", key)):
    pattern = re.compile(rf"<{tag}>.*?</{tag}>", re.DOTALL)
    if not pattern.search(profile):
        raise SystemExit(f"<{tag}> block missing")
    profile = pattern.sub(f"<{tag}>\n{value}\n</{tag}>", profile, count=1)
temporary = destination.with_suffix(destination.suffix + ".tmp")
temporary.write_text(profile, encoding="utf-8")
temporary.chmod(0o600)
temporary.replace(destination)
PY_PROFILE
    return
  fi

  local pending ca cert key tls_crypt
  ca=$(cat /etc/openvpn/server/ca.crt)
  cert=$(awk '/BEGIN CERTIFICATE/{flag=1} flag {print}' "$PKI_DIR/issued/$SAFE_NAME.crt")
  key=$(cat "$PKI_DIR/private/$SAFE_NAME.key")
  tls_crypt=$(cat /etc/openvpn/server/ta.key)
  [[ "$ca" == *'-----BEGIN CERTIFICATE-----'* && "$cert" == *'-----BEGIN CERTIFICATE-----'* &&
     "$key" == *'PRIVATE KEY-----'* && "$tls_crypt" == *'-----BEGIN OpenVPN Static key V1-----'* ]] || {
    echo "Incomplete node profile material" >&2
    return 1
  }
  pending="$(mktemp "$OUT_DIR/.profile-XXXXXX")"
  cat >"$pending" <<OVPN
client
dev tun
proto ${NODE_OVPN_PROTO}
remote ${NODE_PUBLIC_HOST} ${NODE_OVPN_PORT}
resolv-retry infinite
nobind
persist-key
persist-tun
remote-cert-tls server
cipher AES-256-GCM
data-ciphers AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305
auth SHA256
verb 3
<ca>
$ca
</ca>
<cert>
$cert
</cert>
<key>
$key
</key>
<tls-crypt>
$tls_crypt
</tls-crypt>
OVPN
  chmod 0600 "$pending"
  mv -f -- "$pending" "$OVPN_FILE"
}

create_client() {
  if [ ! -f "$PKI_DIR/issued/$SAFE_NAME.crt" ]; then
    [ ! -e "$OVPN_FILE" ] || { echo "Existing profile has no matching certificate; restore original PKI first" >&2; return 1; }
    if [ -e "$PKI_DIR/private/$SAFE_NAME.key" ] || [ -e "$PKI_DIR/reqs/$SAFE_NAME.req" ]; then
      [ -s "$PKI_DIR/private/$SAFE_NAME.key" ] && [ -s "$PKI_DIR/reqs/$SAFE_NAME.req" ] || { echo "PKI incomplete existing request; refusing key replacement" >&2; return 1; }
      req_pub="$(openssl req -in "$PKI_DIR/reqs/$SAFE_NAME.req" -noout -pubkey | openssl pkey -pubin -outform DER | sha256sum)"
      key_pub="$(openssl pkey -in "$PKI_DIR/private/$SAFE_NAME.key" -pubout -outform DER | sha256sum)"
      [ "$req_pub" = "$key_pub" ] || { echo "PKI request/key mismatch" >&2; return 1; }
      openssl req -in "$PKI_DIR/reqs/$SAFE_NAME.req" -noout -verify >/dev/null 2>&1 || { echo "PKI invalid existing CSR" >&2; return 1; }
      run_easyrsa sign-req sign-req client "$SAFE_NAME"
    else
    EASYRSA_REQ_CN="$SAFE_NAME" run_easyrsa gen-req gen-req "$SAFE_NAME" nopass
    run_easyrsa sign-req sign-req client "$SAFE_NAME"
    fi
  fi
  [ -s "$PKI_DIR/private/$SAFE_NAME.key" ] || { echo "PKI existing certificate has no private key" >&2; return 1; }
  cert_pub="$(openssl x509 -in "$PKI_DIR/issued/$SAFE_NAME.crt" -noout -pubkey | openssl pkey -pubin -outform DER | sha256sum)"
  key_pub="$(openssl pkey -in "$PKI_DIR/private/$SAFE_NAME.key" -pubout -outform DER | sha256sum)"
  [ "$cert_pub" = "$key_pub" ] || { echo "PKI existing certificate/key mismatch" >&2; return 1; }
  openssl verify -no_check_time -purpose sslclient -CAfile "$PKI_DIR/ca.crt" "$PKI_DIR/issued/$SAFE_NAME.crt" >/dev/null 2>&1 || { echo "PKI client certificate verification failed" >&2; return 1; }
  write_profile ""
  printf '%s\n' "$OVPN_FILE"
}

rotate_client() {
  [ -f "$PKI_DIR/issued/$SAFE_NAME.crt" ] || { echo "Existing certificate missing" >&2; return 1; }
  [ -f "$OVPN_FILE" ] || { echo "Existing profile missing" >&2; return 1; }

  SAFETY_DIR="$SAFETY_ROOT/$SAFE_NAME-$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$SAFETY_DIR"
  cp -a "$PKI_DIR" "$SAFETY_DIR/pki"
  cp -a "$OVPN_FILE" "$SAFETY_DIR/client.ovpn"
  cp -a "$SERVER_CONF" "$SAFETY_DIR/server.conf"
  if [ -f "$CRL_RUNTIME" ]; then
    CRL_WAS_PRESENT=1
    cp -a "$CRL_RUNTIME" "$SAFETY_DIR/runtime-crl.pem"
  fi
  ROLLBACK_NEEDED=1

  old_serial="$(openssl x509 -in "$PKI_DIR/issued/$SAFE_NAME.crt" -noout -serial | sed 's/^serial=//')"

  revoke_output=""
  if ! revoke_output="$(EASYRSA_BATCH=1 ./easyrsa --batch revoke "$SAFE_NAME" 2>&1)"; then
    case "${revoke_output,,}" in
      *"already revoked"*|*"not found"*) ;;
      *) printf "%s" "$revoke_output" | /usr/local/sbin/irangate-node-pki-compat --diagnose revoke 1; return 1 ;;
    esac
  fi

  EASYRSA_BATCH=1 run_easyrsa gen-crl gen-crl
  cp -a "$PKI_DIR/crl.pem" "$CRL_RUNTIME"
  chmod 0644 "$CRL_RUNTIME"

  if ! grep -qE '^[[:space:]]*crl-verify[[:space:]]+' "$SERVER_CONF"; then
    printf '\ncrl-verify %s\n' "$CRL_RUNTIME" >>"$SERVER_CONF"
  elif ! grep -qE "^[[:space:]]*crl-verify[[:space:]]+$CRL_RUNTIME([[:space:]]|$)" "$SERVER_CONF"; then
    echo "Unexpected crl-verify directive" >&2
    return 1
  fi

  rm -f \
    "$PKI_DIR/issued/$SAFE_NAME.crt" \
    "$PKI_DIR/private/$SAFE_NAME.key" \
    "$PKI_DIR/reqs/$SAFE_NAME.req"

  EASYRSA_REQ_CN="$SAFE_NAME" run_easyrsa gen-req gen-req "$SAFE_NAME" nopass
  run_easyrsa sign-req sign-req client "$SAFE_NAME"
  write_profile "$SAFETY_DIR/client.ovpn"

  new_serial="$(openssl x509 -in "$PKI_DIR/issued/$SAFE_NAME.crt" -noout -serial | sed 's/^serial=//')"
  [ -n "$new_serial" ] && [ "$new_serial" != "$old_serial" ] || { echo "Certificate serial did not rotate" >&2; return 1; }

  printf 'kill %s\nquit\n' "$SAFE_NAME" | nc -w 2 127.0.0.1 7505 >/dev/null 2>&1 || true
  reload_openvpn

  ROLLBACK_NEEDED=0
  printf '%s\n' "$OVPN_FILE"
  printf 'OLD_SERIAL=%s\nNEW_SERIAL=%s\nSAFETY_DIR=%s\n' "$old_serial" "$new_serial" "$SAFETY_DIR" >&2
}

case "$ACTION" in
  create) create_client ;;
  rotate) rotate_client ;;
esac
CLIENT_TOOL_EOF

  chmod +x /usr/local/bin/irangate-node-client
}

write_client_connect_guard() {
  # Never inherit the caller umask for files needed by nobody:nogroup.
  # The group may look up a named marker but cannot list or modify the ACL.
  install -d -o root -g nogroup -m 0710 \
    /etc/openvpn/blocked-clients \
    /etc/openvpn/node-denied-clients

  cat > /etc/openvpn/irangate-client-connect.sh <<'CONNECT_GUARD_EOF'
#!/bin/sh
CN="$common_name"

if [ ! -x /etc/openvpn/node-denied-clients ] || [ ! -x /etc/openvpn/blocked-clients ]; then
  echo "IranGate ACL directory inaccessible; denying connection" >&2
  exit 1
fi

if [ -z "$CN" ]; then
  exit 0
fi

if [ -f "/etc/openvpn/node-denied-clients/$CN" ]; then
  echo "IranGate node access denied: $CN" >&2
  exit 1
fi

if [ -f "/etc/openvpn/blocked-clients/$CN" ]; then
  echo "IranGate quota block: $CN" >&2
  exit 1
fi

exit 0
CONNECT_GUARD_EOF

  chown root:nogroup /etc/openvpn/irangate-client-connect.sh
  chmod 0750 /etc/openvpn/irangate-client-connect.sh
}


write_backup_helper() {
  cat > /usr/local/sbin/irangate-node-backup-v1 <<'NODE_BACKUP_HELPER_EOF'
#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

FORMAT = "irangate-node-snapshot-v1"
LOCK_PATH = Path("/run/irangate-node-pki.lock")
OUTPUT_DIR = Path("/run/irangate-node-backup")

SOURCES = (
    (Path("/etc/openvpn/easy-rsa/pki"), Path("payload/etc/openvpn/easy-rsa/pki")),
    (Path("/etc/openvpn/server"), Path("payload/etc/openvpn/server")),
    (Path("/etc/openvpn/blocked-clients"), Path("payload/etc/openvpn/blocked-clients")),
    (Path("/etc/openvpn/node-denied-clients"), Path("payload/etc/openvpn/node-denied-clients")),
    (Path("/etc/openvpn/ccd"), Path("payload/etc/openvpn/ccd")),
    (Path("/etc/openvpn/irangate-client-connect.sh"), Path("payload/etc/openvpn/irangate-client-connect.sh")),
    (Path("/opt/irangate-node-agent/clients"), Path("payload/opt/irangate-node-agent/clients")),
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_item(source: Path, destination: Path) -> bool:
    if not source.exists() and not source.is_symlink():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, destination, symlinks=True)
    elif source.is_symlink():
        os.symlink(os.readlink(source), destination)
    else:
        shutil.copy2(source, destination)
    return True


def count_files(path: Path, pattern: str = "*") -> int:
    if not path.is_dir():
        return 0
    return sum(1 for item in path.glob(pattern) if item.is_file())


def write_checksums(stage: Path) -> None:
    checksum_path = stage / "SHA256SUMS"
    files = sorted(
        (
            item
            for item in stage.rglob("*")
            if item.is_file() and not item.is_symlink() and item != checksum_path
        ),
        key=lambda item: item.relative_to(stage).as_posix(),
    )
    with checksum_path.open("w", encoding="utf-8") as handle:
        for item in files:
            relative = item.relative_to(stage).as_posix()
            handle.write(f"{sha256_file(item)}  {relative}\n")
    checksum_path.chmod(0o600)


def create_archive(stage: Path, output: Path) -> None:
    with tarfile.open(output, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        for child in sorted(stage.iterdir(), key=lambda item: item.name):
            archive.add(child, arcname=child.name, recursive=True)
    output.chmod(0o600)


def main() -> int:
    passphrase = os.environ.get("IRANGATE_BACKUP_PASSPHRASE", "")
    if len(passphrase) < 16:
        raise RuntimeError("backup passphrase is missing or too short")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(OUTPUT_DIR, 0o700)
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)

    with LOCK_PATH.open("a+") as lock_handle:
        import fcntl

        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)

        with tempfile.TemporaryDirectory(prefix="irangate-node-snapshot-") as temp_dir:
            temp_root = Path(temp_dir)
            stage = temp_root / "snapshot"
            stage.mkdir(parents=True)

            included = []
            for source, relative in SOURCES:
                if copy_item(source, stage / relative):
                    included.append(str(source))

            manifest = {
                "format": FORMAT,
                "snapshot_version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "source_hostname": socket.gethostname(),
                "node_name": os.environ.get("NODE_NAME", ""),
                "node_location": os.environ.get("NODE_LOCATION", ""),
                "node_public_host": os.environ.get("NODE_PUBLIC_HOST", ""),
                "node_ovpn_port": os.environ.get("NODE_OVPN_PORT", ""),
                "node_ovpn_proto": os.environ.get("NODE_OVPN_PROTO", ""),
                "included_paths": included,
                "counts": {
                    "generated_clients": count_files(Path("/opt/irangate-node-agent/clients"), "*.ovpn"),
                    "issued_certificates": count_files(Path("/etc/openvpn/easy-rsa/pki/issued"), "*.crt"),
                    "private_keys": count_files(Path("/etc/openvpn/easy-rsa/pki/private"), "*.key"),
                    "blocked_clients": count_files(Path("/etc/openvpn/blocked-clients")),
                    "node_denied_clients": count_files(Path("/etc/openvpn/node-denied-clients")),
                },
                "secrets": {
                    "node_environment_included": False,
                    "pki_private_material_included": True,
                    "transport_encrypted": True,
                },
            }
            (stage / "manifest.json").write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            (stage / "manifest.json").chmod(0o600)
            write_checksums(stage)

            raw_archive = temp_root / "snapshot.tar.gz"
            create_archive(stage, raw_archive)

            output = OUTPUT_DIR / (
                "node-snapshot-"
                + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                + "-"
                + os.urandom(4).hex()
                + ".tar.gz.enc"
            )

            env = os.environ.copy()
            env["IRANGATE_BACKUP_PASSPHRASE"] = passphrase
            result = subprocess.run(
                [
                    "openssl",
                    "enc",
                    "-aes-256-cbc",
                    "-salt",
                    "-pbkdf2",
                    "-iter",
                    "200000",
                    "-md",
                    "sha256",
                    "-pass",
                    "env:IRANGATE_BACKUP_PASSPHRASE",
                    "-in",
                    str(raw_archive),
                    "-out",
                    str(output),
                ],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError("snapshot encryption failed: " + result.stderr.strip())
            output.chmod(0o600)
            print(output)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"irangate-node-backup-v1: {exc}", file=sys.stderr)
        raise SystemExit(1)
NODE_BACKUP_HELPER_EOF

  chmod 0755 /usr/local/sbin/irangate-node-backup-v1
}

write_restore_helper() {
  cat > /usr/local/sbin/irangate-node-restore-v1 <<'NODE_RESTORE_HELPER_EOF'
#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

LOCK_PATH = Path("/run/irangate-node-pki.lock")
SAFETY_ROOT = Path("/opt/irangate-node-agent/restore-safety")
BACKUP_HELPER = Path("/usr/local/sbin/irangate-node-backup-v1")
SNAPSHOT_FORMAT = "irangate-node-snapshot-v1"
OPENVPN_SERVICE = "openvpn-server@server.service"
MAX_MEMBERS = 50000
MAX_EXTRACTED = 4 * 1024 * 1024 * 1024
MAX_SINGLE_FILE = 2 * 1024 * 1024 * 1024

DIRECTORY_MAPPINGS = (
    (
        Path("payload/etc/openvpn/easy-rsa/pki"),
        Path("/etc/openvpn/easy-rsa/pki"),
    ),
    (
        Path("payload/etc/openvpn/server"),
        Path("/etc/openvpn/server"),
    ),
    (
        Path("payload/etc/openvpn/blocked-clients"),
        Path("/etc/openvpn/blocked-clients"),
    ),
    (
        Path("payload/etc/openvpn/node-denied-clients"),
        Path("/etc/openvpn/node-denied-clients"),
    ),
    (
        Path("payload/etc/openvpn/ccd"),
        Path("/etc/openvpn/ccd"),
    ),
    (
        Path("payload/opt/irangate-node-agent/clients"),
        Path("/opt/irangate-node-agent/clients"),
    ),
)

FILE_MAPPINGS = (
    (
        Path("payload/etc/openvpn/irangate-client-connect.sh"),
        Path("/etc/openvpn/irangate-client-connect.sh"),
    ),
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_inside(root: Path, target: Path) -> None:
    try:
        target.resolve(strict=False).relative_to(root.resolve())
    except ValueError as exc:
        raise RuntimeError(f"unsafe archive target: {target}") from exc


def safe_extract(archive_path: Path, destination: Path) -> None:
    total = 0

    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()

        if len(members) > MAX_MEMBERS:
            raise RuntimeError("snapshot contains too many members")

        for member in members:
            name = PurePosixPath(member.name)

            if name.is_absolute() or ".." in name.parts:
                raise RuntimeError(
                    "unsafe snapshot path: " + member.name
                )

            target = destination / member.name
            ensure_inside(destination, target)

            if member.ischr() or member.isblk() or member.isfifo():
                raise RuntimeError(
                    "special snapshot member rejected: " + member.name
                )

            if member.issym():
                ensure_inside(target.parent, target.parent / member.linkname)

            if member.islnk():
                ensure_inside(destination, destination / member.linkname)

            if member.isfile():
                if member.size > MAX_SINGLE_FILE:
                    raise RuntimeError(
                        "snapshot member too large: " + member.name
                    )

                total += member.size

                if total > MAX_EXTRACTED:
                    raise RuntimeError(
                        "snapshot extracted size limit exceeded"
                    )

        archive.extractall(destination, members=members)


def verify_checksums(root: Path) -> int:
    checksum_path = root / "SHA256SUMS"

    if not checksum_path.is_file():
        raise RuntimeError("snapshot checksum list is missing")

    checked = 0

    for raw in checksum_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()

        if not line:
            continue

        digest, separator, relative = line.partition("  ")

        if not separator or len(digest) != 64:
            raise RuntimeError("invalid snapshot checksum entry")

        relative_path = PurePosixPath(relative)

        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise RuntimeError("unsafe snapshot checksum path")

        target = root / relative
        ensure_inside(root, target)

        if not target.is_file():
            raise RuntimeError(
                "snapshot checksum target missing: " + relative
            )

        if sha256_file(target) != digest.lower():
            raise RuntimeError(
                "snapshot checksum mismatch: " + relative
            )

        checked += 1

    if checked == 0:
        raise RuntimeError("snapshot checksum list is empty")

    return checked


def decrypt_snapshot(encrypted: Path, passphrase: str, output: Path) -> None:
    env = os.environ.copy()
    env["IRANGATE_BACKUP_PASSPHRASE"] = passphrase

    result = subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "200000",
            "-md",
            "sha256",
            "-pass",
            "env:IRANGATE_BACKUP_PASSPHRASE",
            "-in",
            str(encrypted),
            "-out",
            str(output),
        ],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "snapshot decryption failed: " + result.stderr.strip()
        )

    output.chmod(0o600)


def validate_snapshot(encrypted: Path, passphrase: str, work: Path) -> tuple[Path, dict, int]:
    raw = work / "snapshot.tar.gz"
    extracted = work / "extracted"
    extracted.mkdir(parents=True)

    decrypt_snapshot(encrypted, passphrase, raw)
    safe_extract(raw, extracted)

    manifest_path = extracted / "manifest.json"

    if not manifest_path.is_file():
        raise RuntimeError("snapshot manifest is missing")

    manifest = json.loads(
        manifest_path.read_text(encoding="utf-8")
    )

    if manifest.get("format") != SNAPSHOT_FORMAT:
        raise RuntimeError("unsupported snapshot format")

    if manifest.get("snapshot_version") != 1:
        raise RuntimeError("unsupported snapshot version")

    required = (
        "payload/etc/openvpn/easy-rsa/pki/ca.crt",
        "payload/etc/openvpn/easy-rsa/pki/private/ca.key",
        "payload/etc/openvpn/easy-rsa/pki/index.txt",
        "payload/etc/openvpn/easy-rsa/pki/serial",
        "payload/etc/openvpn/server/server.conf",
    )

    for relative in required:
        target = extracted / relative

        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(
                "required snapshot file missing: " + relative
            )

    server_conf = (
        extracted
        / "payload/etc/openvpn/server/server.conf"
    )

    referenced_directives = {
        "ca",
        "cert",
        "key",
        "dh",
        "tls-auth",
        "tls-crypt",
        "tls-crypt-v2",
        "crl-verify",
    }

    for raw_line in server_conf.read_text(
        encoding="utf-8",
        errors="replace",
    ).splitlines():
        line = raw_line.strip()

        if not line or line.startswith(("#", ";")):
            continue

        parts = line.split()

        if len(parts) < 2:
            continue

        directive = parts[0].lower()

        if directive not in referenced_directives:
            continue

        raw_path = parts[1].strip("\"'")

        if not raw_path or raw_path.lower() in {"none", "[inline]"}:
            continue

        if raw_path.startswith("/etc/openvpn/"):
            relative = "payload" + raw_path
        elif raw_path.startswith("/"):
            raise RuntimeError(
                "unsupported external OpenVPN file reference: "
                + raw_path
            )
        else:
            relative = (
                "payload/etc/openvpn/server/"
                + raw_path
            )

        target = extracted / relative

        if not target.is_file() or target.stat().st_size == 0:
            raise RuntimeError(
                "OpenVPN referenced file missing: "
                + relative
            )

    checksum_count = verify_checksums(extracted)

    return extracted, manifest, checksum_count


def copy_current_to_safety(safety: Path) -> None:
    for relative, destination in DIRECTORY_MAPPINGS:
        target = safety / relative

        if destination.is_dir():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(destination, target, symlinks=True)

    for relative, destination in FILE_MAPPINGS:
        target = safety / relative

        if destination.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(destination, target)


def replace_path(source: Path, destination: Path, is_directory: bool) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = destination.parent / (
        "." + destination.name + ".restore-" + os.urandom(5).hex()
    )

    if staged.exists() or staged.is_symlink():
        if staged.is_dir() and not staged.is_symlink():
            shutil.rmtree(staged)
        else:
            staged.unlink()

    if source.exists():
        if is_directory:
            shutil.copytree(source, staged, symlinks=True)
        else:
            shutil.copy2(source, staged)
    elif is_directory:
        staged.mkdir(parents=True)
        staged.chmod(0o755)
    else:
        if destination.exists() or destination.is_symlink():
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        return

    if destination.exists() or destination.is_symlink():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()

    os.replace(staged, destination)


def align_destination_listener(extracted: Path) -> None:
    port=os.environ.get("NODE_OPENVPN_LISTEN_PORT","").strip()
    if not port:
        return
    if not port.isdecimal() or not 1<=int(port)<=65535:
        raise RuntimeError("Invalid destination OpenVPN listener port")
    path=extracted/"payload/etc/openvpn/server/server.conf"
    lines=path.read_text().splitlines(keepends=True)
    positions=[i for i,line in enumerate(lines) if line.strip().split()[:1]==["port"]]
    if len(positions)!=1:
        raise RuntimeError("Expected exactly one OpenVPN port directive in restored server config")
    i=positions[0]
    if lines[i].split()[1]!=port:
        lines[i]="port "+port+"\n"
        path.write_text("".join(lines))


def apply_payload(extracted: Path) -> None:
    for relative, destination in DIRECTORY_MAPPINGS:
        replace_path(
            extracted / relative,
            destination,
            True,
        )

    for relative, destination in FILE_MAPPINGS:
        replace_path(
            extracted / relative,
            destination,
            False,
        )

    Path("/etc/openvpn/blocked-clients").mkdir(
        parents=True,
        exist_ok=True,
    )
    Path("/etc/openvpn/node-denied-clients").mkdir(
        parents=True,
        exist_ok=True,
    )
    Path("/etc/openvpn/ccd").mkdir(
        parents=True,
        exist_ok=True,
    )
    Path("/opt/irangate-node-agent/clients").mkdir(
        parents=True,
        exist_ok=True,
    )

    normalize_runtime_permissions()
    verify_restored_acl()


def normalize_runtime_permissions(root=Path("/etc/openvpn")) -> None:
    # Archive extraction/copytree and restrictive umask can replace ownership.
    # Restore the daemon's traversal permissions without exposing private keys.
    import grp
    gid = grp.getgrnam("nogroup").gr_gid
    for directory in (root/"blocked-clients", root/"node-denied-clients", root/"server"):
        if not directory.is_dir() or directory.is_symlink():
            raise RuntimeError("Invalid restored OpenVPN runtime directory")
        os.chown(directory, 0, gid)
        directory.chmod(0o710)
    guard = root/"irangate-client-connect.sh"
    if not guard.is_file() or guard.is_symlink():
        raise RuntimeError("Missing or invalid restored admission guard")
    os.chown(guard, 0, gid)
    guard.chmod(0o750)
    for key in ("server.key", "ta.key"):
        path = root/"server"/key
        if path.is_file():
            path.chmod(0o600)
    crl = root/"server/crl.pem"
    if crl.is_file():
        crl.chmod(0o644)


def verify_restored_acl(root=Path("/etc/openvpn")) -> None:
    # Prove admission from the daemon UID, before restarting the listener.
    # Use an unallocated random name and exclusive marker creation; never
    # mutate a real user's block/deny state. This runs on restore and rollback.
    name="surenaacl"+os.urandom(12).hex()
    guard=root/"irangate-client-connect.sh"
    directories=(root/"blocked-clients", root/"node-denied-clients")
    if any((d/name).exists() or (d/name).is_symlink() for d in directories):
        raise RuntimeError("ACL test name collision")
    def admitted():
        return subprocess.run(
            ["runuser","-u","nobody","--","env","common_name="+name,str(guard)],
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10,
            check=False).returncode == 0
    if not admitted():
        raise RuntimeError("Restored ACL denies unblocked fixture")
    for directory in directories:
        marker=directory/name
        fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        try:
            os.close(fd)
            if admitted():
                raise RuntimeError("Restored ACL allows blocked fixture")
        finally:
            marker.unlink()
    print("NODE_RESTORED_ACL_RUNTIME=PASS",file=sys.stderr,flush=True)


def service_active() -> bool:
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", OPENVPN_SERVICE],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode == 0


def restart_openvpn() -> None:
    result = subprocess.run(
        ["systemctl", "restart", OPENVPN_SERVICE],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    if result.returncode != 0 or not service_active():
        raise RuntimeError(
            "OpenVPN restart failed: " + result.stderr.strip()
        )


def create_persistent_safety(passphrase: str) -> Path:
    env = os.environ.copy()
    env["IRANGATE_BACKUP_PASSPHRASE"] = passphrase

    result = subprocess.run(
        [str(BACKUP_HELPER)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "pre-restore node safety backup failed: "
            + result.stderr.strip()
        )

    source = Path(result.stdout.strip().splitlines()[-1])

    if not source.is_file():
        raise RuntimeError("node safety snapshot is missing")

    SAFETY_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = SAFETY_ROOT / (
        "pre-restore-"
        + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        + "-"
        + os.urandom(4).hex()
        + ".tar.gz.enc"
    )
    shutil.copy2(source, destination)
    destination.chmod(0o600)
    source.unlink(missing_ok=True)

    return destination


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()

    passphrase = os.environ.get("IRANGATE_BACKUP_PASSPHRASE", "")

    if len(passphrase) < 16:
        raise RuntimeError("restore passphrase is missing or too short")

    if not args.archive.is_file() or args.archive.stat().st_size == 0:
        raise RuntimeError("restore archive is missing or empty")

    with tempfile.TemporaryDirectory(
        prefix="irangate-node-restore-v1-"
    ) as temp_dir:
        work = Path(temp_dir)
        extracted, manifest, checksum_count = validate_snapshot(
            args.archive,
            passphrase,
            work / "incoming",
        )

        compat = "/usr/local/sbin/irangate-node-pki-compat"
        align_destination_listener(extracted)
        incoming_pki = extracted / "payload/etc/openvpn/easy-rsa/pki"
        subprocess.run([compat, "--pki", str(incoming_pki), "--validate-only", "--force"], check=True, stdout=subprocess.DEVNULL)

        if args.validate_only:
            print(
                json.dumps(
                    {
                        "success": True,
                        "validated_only": True,
                        "pki_compatibility": True,
                        "format": manifest.get("format"),
                        "created_at": manifest.get("created_at"),
                        "checksum_files": checksum_count,
                        "counts": manifest.get("counts", {}),
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        safety_archive = create_persistent_safety(passphrase)

        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)

        with LOCK_PATH.open("a+") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            was_active = service_active()

            if was_active:
                subprocess.run(
                    ["systemctl", "stop", OPENVPN_SERVICE],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                )

            try:
                apply_payload(extracted)
                subprocess.run([compat, "--force"], check=True, stdout=subprocess.DEVNULL)
                restart_openvpn()

            except Exception as restore_error:
                rollback_root = work / "rollback"
                rollback_extracted, _, _ = validate_snapshot(
                    safety_archive,
                    passphrase,
                    rollback_root,
                )
                apply_payload(rollback_extracted)
                subprocess.run([compat, "--force"], check=True, stdout=subprocess.DEVNULL)

                if was_active:
                    restart_openvpn()

                raise RuntimeError(
                    "node restore failed and rollback was applied: "
                    + str(restore_error)
                ) from restore_error

        print(
            json.dumps(
                {
                    "success": True,
                    "restored": True,
                    "created_at": manifest.get("created_at"),
                    "counts": manifest.get("counts", {}),
                    "checksum_files": checksum_count,
                    "safety_backup": str(safety_archive),
                    "openvpn_active": service_active(),
                    "pki_compatibility": True,
                },
                ensure_ascii=False,
            )
        )

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(
            json.dumps(
                {
                    "success": False,
                    "error": str(exc),
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1)
NODE_RESTORE_HELPER_EOF

  chmod 0755 /usr/local/sbin/irangate-node-restore-v1
}

write_agent() {
  cat > "$AGENT_DIR/agent.py" <<'AGENT_PY_EOF'
#!/usr/bin/env python3
import hashlib, hmac, json, os, re, subprocess, time, sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

TOKEN = os.environ.get("NODE_TOKEN", "")
NODE_PUBLIC_HOST = os.environ.get("NODE_PUBLIC_HOST", "")
NODE_OVPN_PORT = os.environ.get("NODE_OVPN_PORT", "1194")
NODE_OVPN_PROTO = os.environ.get("NODE_OVPN_PROTO", "udp")
NODE_LOCATION = os.environ.get("NODE_LOCATION", "NODE")
NODE_NAME = os.environ.get("NODE_NAME", "SURENA Node")
NODE_AGENT_PORT = int(os.environ.get("NODE_AGENT_PORT", "8091"))
CLIENT_DIR = Path("/opt/irangate-node-agent/clients")

def safe_name(name):
    value=str(name or "")
    return value if re.fullmatch(r"[A-Za-z0-9_.@+\-]{1,128}",value) and value not in (".","..","ca","server") else ""

def profile_for_node_endpoint(profile, host, port):
    if not host:
        return profile
    if (not re.fullmatch(r"[A-Za-z0-9._:\[\]-]+", host)
            or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535):
        raise ValueError("Invalid node endpoint")
    remote = re.compile(r"^([ \t]*remote[ \t]+)(\S+)(?:[ \t]+[0-9]+)?([ \t]+[^\r\n]*)?$", re.MULTILINE)
    matches = list(remote.finditer(profile))
    if len(matches) != 1:
        return profile
    match = matches[0]
    return profile[:match.start()] + match[1] + f"{host} {port}" + (match[3] or "") + profile[match.end():]

def send_json(h, code, payload):
    body = json.dumps(payload, ensure_ascii=False).encode()
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)

def send_file(h, code, content, filename):
    body = content.encode()
    h.send_response(code)
    h.send_header("Content-Type", "application/x-openvpn-profile")
    h.send_header("Content-Disposition", f'attachment; filename="{filename}"')
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


# ===== IRANGATE_NODE_BACKUP_EXPORT_V1 =====
BACKUP_EXPORT_PATH = "/backup/export"
BACKUP_HELPER = "/usr/local/sbin/irangate-node-backup-v1"
BACKUP_MAX_CLOCK_SKEW = 300


def irangate_backup_hmac(message):
    return hmac.new(
        TOKEN.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def irangate_backup_request_ok(handler, method, path):
    if not TOKEN or len(TOKEN) < 16:
        return False

    raw_timestamp = handler.headers.get("X-IranGate-Timestamp", "").strip()
    signature = handler.headers.get("X-IranGate-Signature", "").strip().lower()

    try:
        timestamp = int(raw_timestamp)
    except Exception:
        return False

    if abs(int(time.time()) - timestamp) > BACKUP_MAX_CLOCK_SKEW:
        return False

    expected = irangate_backup_hmac(f"{method}\n{path}\n{timestamp}\n")
    return hmac.compare_digest(signature, expected)


def irangate_file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def irangate_send_binary_file(handler, path, filename):
    size = os.path.getsize(path)
    digest = irangate_file_sha256(path)
    response_timestamp = int(time.time())
    response_signature = irangate_backup_hmac(
        f"RESPONSE\n{BACKUP_EXPORT_PATH}\n{response_timestamp}\n{digest}"
    )

    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
    handler.send_header("Content-Length", str(size))
    handler.send_header("X-IranGate-Content-SHA256", digest)
    handler.send_header("X-IranGate-Response-Timestamp", str(response_timestamp))
    handler.send_header("X-IranGate-Response-Signature", response_signature)
    handler.end_headers()

    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            handler.wfile.write(chunk)


def irangate_handle_backup_export(handler):
    if not irangate_backup_request_ok(handler, "GET", BACKUP_EXPORT_PATH):
        return send_json(
            handler,
            401,
            {"success": False, "message": "Unauthorized backup request"},
        )

    env = os.environ.copy()
    env["IRANGATE_BACKUP_PASSPHRASE"] = TOKEN

    result = subprocess.run(
        [BACKUP_HELPER],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
        check=False,
    )

    if result.returncode != 0:
        return send_json(
            handler,
            500,
            {
                "success": False,
                "message": "Node snapshot export failed",
                "error": result.stderr[-2000:],
            },
        )

    output = result.stdout.strip().splitlines()
    if not output:
        return send_json(
            handler,
            500,
            {"success": False, "message": "Node snapshot path missing"},
        )

    snapshot_path = output[-1].strip()
    allowed_root = os.path.realpath("/run/irangate-node-backup")
    resolved = os.path.realpath(snapshot_path)

    if not resolved.startswith(allowed_root + os.sep) or not os.path.isfile(resolved):
        return send_json(
            handler,
            500,
            {"success": False, "message": "Invalid node snapshot path"},
        )

    try:
        return irangate_send_binary_file(
            handler,
            resolved,
            os.path.basename(resolved),
        )
    finally:
        try:
            os.unlink(resolved)
        except FileNotFoundError:
            pass
# ===== IRANGATE_NODE_BACKUP_RESTORE_V1 =====
BACKUP_RESTORE_PATH = "/backup/restore"
BACKUP_RESTORE_HELPER = "/usr/local/sbin/irangate-node-restore-v1"
BACKUP_RESTORE_MAX_BYTES = 2 * 1024 * 1024 * 1024


def irangate_backup_restore_request_ok(handler, digest):
    if not TOKEN or len(TOKEN) < 16:
        return False

    raw_timestamp = handler.headers.get("X-IranGate-Timestamp", "").strip()
    signature = handler.headers.get("X-IranGate-Signature", "").strip().lower()

    try:
        timestamp = int(raw_timestamp)
    except Exception:
        return False

    if abs(int(time.time()) - timestamp) > BACKUP_MAX_CLOCK_SKEW:
        return False

    expected = irangate_backup_hmac(
        f"POST\n{BACKUP_RESTORE_PATH}\n{timestamp}\n{digest}"
    )
    return hmac.compare_digest(signature, expected)


def irangate_handle_backup_restore(handler):
    expected_digest = handler.headers.get(
        "X-IranGate-Content-SHA256",
        "",
    ).strip().lower()

    if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        return send_json(
            handler,
            400,
            {"success": False, "message": "Invalid restore checksum"},
        )

    if not irangate_backup_restore_request_ok(handler, expected_digest):
        return send_json(
            handler,
            401,
            {"success": False, "message": "Unauthorized restore request"},
        )

    try:
        content_length = int(
            handler.headers.get("Content-Length", "0") or "0"
        )
    except Exception:
        content_length = 0

    if content_length <= 0 or content_length > BACKUP_RESTORE_MAX_BYTES:
        return send_json(
            handler,
            413,
            {"success": False, "message": "Restore payload size is invalid"},
        )

    restore_root = Path("/run/irangate-node-restore")
    restore_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    upload_path = restore_root / (
        "restore-" + str(int(time.time())) + "-" + os.urandom(5).hex() + ".enc"
    )
    digest = hashlib.sha256()
    remaining = content_length

    try:
        with upload_path.open("wb") as handle:
            while remaining > 0:
                chunk = handler.rfile.read(min(1024 * 1024, remaining))

                if not chunk:
                    raise RuntimeError("Restore upload ended early")

                handle.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)

        upload_path.chmod(0o600)
        actual_digest = digest.hexdigest()

        if not hmac.compare_digest(actual_digest, expected_digest):
            return send_json(
                handler,
                400,
                {"success": False, "message": "Restore payload checksum mismatch"},
            )

        env = os.environ.copy()
        env["IRANGATE_BACKUP_PASSPHRASE"] = TOKEN
        command = [BACKUP_RESTORE_HELPER, str(upload_path)]

        if handler.headers.get("X-IranGate-Restore-Mode", "").strip() == "validate":
            command.append("--validate-only")

        result = subprocess.run(
            command,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=600,
            check=False,
        )

        output_text = result.stdout.strip()
        error_text = result.stderr.strip()

        try:
            payload = json.loads(output_text or error_text)
        except Exception:
            payload = {
                "success": result.returncode == 0,
                "message": output_text or error_text,
            }

        if result.returncode != 0:
            return send_json(handler, 500, payload)

        return send_json(handler, 200, payload)

    except Exception as exc:
        return send_json(
            handler,
            500,
            {"success": False, "message": str(exc)},
        )

    finally:
        upload_path.unlink(missing_ok=True)
# ===== /IRANGATE_NODE_BACKUP_RESTORE_V1 =====
# ===== /IRANGATE_NODE_BACKUP_EXPORT_V1 =====


# ===== IranGate node usage endpoint patch =====
def irangate_send_json(handler, code, payload):
    import json
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)

def irangate_auth_ok(handler):
    import os
    token = os.environ.get("NODE_TOKEN", "").strip()
    if not token:
        return True
    auth = handler.headers.get("Authorization", "").strip()
    return auth == ("Bearer " + token)

def irangate_parse_status_file():
    import os, time
    path = os.environ.get("OPENVPN_STATUS_LOG_PATH", "/etc/openvpn/openvpn-status.log")
    clients = []

    if not os.path.exists(path):
        return clients

    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("CLIENT_LIST,"):
                continue

            parts = line.split(",")
            if len(parts) < 8:
                continue

            def to_int(x):
                try:
                    return int(x)
                except Exception:
                    return 0

            common_name = parts[1]
            real_address = parts[2]
            virtual_address = parts[3]
            # OpenVPN status v3 columns:
            # 0 CLIENT_LIST
            # 1 Common Name
            # 2 Real Address
            # 3 Virtual Address
            # 4 Virtual IPv6 Address
            # 5 Bytes Received
            # 6 Bytes Sent
            # 7 Connected Since
            # 8 Connected Since time_t
            # 9 Username
            # 10 Client ID
            # 11 Peer ID
            bytes_received = to_int(parts[5]) if len(parts) > 5 else 0
            bytes_sent = to_int(parts[6]) if len(parts) > 6 else 0

            clients.append({
                "common_name": common_name,
                "client_name": common_name,
                "real_address": real_address,
                "virtual_address": virtual_address,
                "virtual_ip": virtual_address,
                "bytes_received": bytes_received,
                "bytes_sent": bytes_sent,
                "total_bytes": bytes_received + bytes_sent,
                "connected_since": parts[7] if len(parts) > 7 else "",
                "connected_since_time_t": to_int(parts[8]) if len(parts) > 8 else 0,
                "username": parts[9] if len(parts) > 9 else "",
                "last_updated": int(time.time()),
                "status": "connected",
            })

    return clients

def irangate_handle_usage(handler):
    import os, time

    if not irangate_auth_ok(handler):
        return irangate_send_json(handler, 401, {
            "success": False,
            "message": "Unauthorized",
        })

    clients = irangate_parse_status_file()

    return irangate_send_json(handler, 200, {
        "success": True,
        "message": "OpenVPN usage retrieved",
        "node": os.environ.get("NODE_NAME", ""),
        "location": os.environ.get("NODE_LOCATION", ""),
        "timestamp": int(time.time()),
        "clients": clients,
        "data": clients,
    })
# ===== /IranGate node usage endpoint patch =====

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def auth_ok(self):
        return (not TOKEN) or self.headers.get("Authorization", "") == f"Bearer {TOKEN}"

    def read_json(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n <= 0:
            return {}
        if n > 8192:
            raise ValueError("request body too large")
        return json.loads(self.rfile.read(n).decode() or "{}")

    def do_GET(self):
        request_path = urlparse(self.path).path

        if request_path == BACKUP_EXPORT_PATH:
            return irangate_handle_backup_export(self)

        if self.path.split("?")[0] in ("/usage", "/clients", "/openvpn/status"):
            return irangate_handle_usage(self)

        if not self.auth_ok():
            return send_json(self, 401, {"success": False, "message": "Unauthorized"})

        path = urlparse(self.path).path

        if path == "/status":
            return send_json(self, 200, {
                "success": True,
                "node": NODE_NAME,
                "location": NODE_LOCATION,
                "public_host": NODE_PUBLIC_HOST,
                "ovpn_port": NODE_OVPN_PORT,
                "ovpn_proto": NODE_OVPN_PROTO,
                "agent_port": NODE_AGENT_PORT,
                "status": "ok"
            })

        if path == "/capabilities":
            return send_json(self, 200, {
                "success": True,
                "client_rework": True,
                "client_rework_version": 3,
                "pki_compatibility_version": 1,
            })

        m = re.match(r"^/clients/([^/]+)/download$", path)
        if m:
            name = safe_name(m.group(1))
            f = CLIENT_DIR / f"{name}.ovpn"
            if not name or not f.exists():
                return send_json(self, 404, {"success": False, "message": "Client config not found"})
            try:
                profile = profile_for_node_endpoint(f.read_text(), NODE_PUBLIC_HOST, NODE_OVPN_PORT)
            except (OSError, ValueError):
                return send_json(self, 503, {"success": False, "message": "Client profile unavailable"})
            return send_file(self, 200, profile, f"{name}-{NODE_LOCATION}.ovpn")

        return send_json(self, 404, {"success": False, "message": "Not found"})

    def do_POST(self):
        path = urlparse(self.path).path

        if path == BACKUP_RESTORE_PATH:
            return irangate_handle_backup_restore(self)

        if not self.auth_ok():
            return send_json(self, 401, {"success": False, "message": "Unauthorized"})

        if path in ("/clients", "/clients/rework"):
            try:
                data = self.read_json()
            except ValueError:
                return send_json(self, 400, {"success": False, "message": "Invalid JSON request"})
            if not isinstance(data, dict):
                return send_json(self, 400, {"success": False, "message": "Invalid client request"})
            name = safe_name(data.get("name"))
            if not name:
                return send_json(self, 400, {"success": False, "message": "Invalid client name"})

            r = subprocess.run(
                [
                    "/usr/local/bin/irangate-node-client",
                    ("rotate" if path == "/clients/rework" else "create"),
                    name,
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )

            if r.returncode != 0:
                safe_diagnostics = [line for line in r.stderr.splitlines() if re.fullmatch(r"PKI stage=[A-Za-z0-9_-]+ exit=[0-9]+ diagnostics=[A-Z0-9_,]+", line)]
                detail = "; ".join(safe_diagnostics)[-1000:] or "PKI operation failed; inspect node compatibility and certificate state"
                print(f"NODE_PKI_FAILURE action={path} exit={r.returncode} {detail}", file=sys.stderr, flush=True)
                return send_json(self, 500, {
                    "success": False,
                    "message": (
                        "Client rework failed"
                        if path == "/clients/rework"
                        else "Client create failed"
                    ),
                    "stderr": detail
                })

            return send_json(self, 200, {
                "success": True,
                "message": (
                    "Client credentials rotated"
                    if path == "/clients/rework"
                    else "Client created"
                ),
                "name": name,
                "location": NODE_LOCATION,
                "config_path": (r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""),
                "download_path": f"/clients/{name}/download"
            })

        return send_json(self, 404, {"success": False, "message": "Not found"})

if __name__ == "__main__":
    CLIENT_DIR.mkdir(parents=True, exist_ok=True)
    ThreadingHTTPServer(("0.0.0.0", NODE_AGENT_PORT), Handler).serve_forever()
AGENT_PY_EOF

  chmod +x "$AGENT_DIR/agent.py"
}

write_control_server() {
  cat > "$AGENT_DIR/node_control_server.py" <<'CONTROL_PY_EOF'
#!/usr/bin/env python3
import os, json, re, subprocess, ipaddress, csv, socket, time, threading
import hashlib, heapq, stat, fcntl, tempfile, hmac
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("NODE_TOKEN", "").strip()
PORT = int(os.environ.get("NODE_CONTROL_PORT", "5024"))
BLOCK_DIR = Path("/etc/openvpn/blocked-clients")
BLOCK_DIR.mkdir(parents=True, exist_ok=True)
QUOTA_CERT_DIR = Path("/etc/openvpn/easy-rsa/pki/issued")
QUOTA_PROFILE_DIR = Path("/opt/irangate-node-agent/clients")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")

DENY_DIR = Path("/etc/openvpn/node-denied-clients")
DENY_DIR.mkdir(parents=True, exist_ok=True)

def send_json(h, code, obj):
    b = json.dumps(obj, ensure_ascii=False).encode()
    h.send_response(code)
    h.send_header("Content-Type", "application/json; charset=utf-8")
    h.send_header("Content-Length", str(len(b)))
    h.end_headers()
    h.wfile.write(b)

def auth_ok(h):
    if not TOKEN:
        return True
    return h.headers.get("Authorization", "").strip() == "Bearer " + TOKEN

def clean_name(name):
    name = (name or "").strip()
    if name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name):
        return ""
    return name

# OpenVPN's management channel is asynchronous. Do not send quit or
# close stdin before receiving the complete response. Serialize our own
# callers since OpenVPN accepts only one management connection at a time.
MANAGEMENT_LOCK = threading.Lock()

def management_command(sock, command, deadline):
    if "\n" in command or "\r" in command:
        return False, ""
    status = command == "status 3"
    if not status and not command.startswith("kill "):
        return False, ""
    received = bytearray()
    pending = bytearray()
    try:
        sock.settimeout(max(.001, deadline-time.monotonic()))
        sock.sendall((command+"\n").encode())
        while time.monotonic()<deadline:
            sock.settimeout(max(.001, deadline-time.monotonic()))
            chunk=sock.recv(65536)
            if not chunk:
                break
            received.extend(chunk)
            if len(received)>8*1024*1024:
                break
            pending.extend(chunk)
            while b"\n" in pending:
                line,_,rest=pending.partition(b"\n")
                pending=bytearray(rest)
                line=line.rstrip(b"\r")
                if status and line==b"END":
                    return True,received.decode("utf-8","replace")
                if line.startswith(b"ERROR:"):
                    return False,line.decode("utf-8","replace")
                if not status and line.startswith(b"SUCCESS:"):
                    return True,line.decode("utf-8","replace")
    except OSError:
        pass
    return False,""

def client_is_connected(sock, name, deadline):
    ok, output = management_command(sock, "status 3", deadline)
    if not ok:
        raise RuntimeError("OpenVPN status response incomplete")
    rows = list(csv.reader(output.splitlines(), delimiter="\t"))
    if not any(row[:3] == ["HEADER", "CLIENT_LIST", "Common Name"] for row in rows):
        raise RuntimeError("OpenVPN client header missing")
    clients = [row for row in rows if row[:1] == ["CLIENT_LIST"]]
    if any(len(row) < 3 or not row[1] for row in clients):
        raise RuntimeError("OpenVPN client status invalid")
    return any(row[1] == name for row in clients)


def disconnect_client(sock, name, deadline):
    management_command(sock, "kill " + name, deadline)
    if client_is_connected(sock, name, deadline):
        raise RuntimeError("OpenVPN still reports the client connected")


def kill_client(name):
    if not clean_name(name) or not MANAGEMENT_LOCK.acquire(timeout=1):
        return False
    try:
        deadline = time.monotonic() + 3.5
        with socket.create_connection(("127.0.0.1", 7505), timeout=2) as sock:
            if client_is_connected(sock, name, deadline):
                disconnect_client(sock, name, deadline)
        return True
    except (OSError, RuntimeError):
        return False
    finally:
        MANAGEMENT_LOCK.release()


def node_block_runtime():
    # An IP or logical node ID can survive a replacement. A fresh kernel
    # boot or atomically restored ACL directory invalidates old receipts.
    boot = BOOT_ID.read_text().strip()
    if not re.fullmatch(r"[a-f0-9-]{36}", boot):
        raise RuntimeError("Node boot identity unavailable")
    acl, issued, profiles = (path.lstat() for path in (BLOCK_DIR, QUOTA_CERT_DIR, QUOTA_PROFILE_DIR))
    if not all(stat.S_ISDIR(info.st_mode) for info in (acl, issued, profiles)):
        raise RuntimeError("Node inventory is not a directory")
    instance = hashlib.sha256(f"{boot}:{acl.st_dev}:{acl.st_ino}".encode()).hexdigest()
    inventory = hashlib.sha256(":".join(
        f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}"
        for info in (issued, profiles)).encode()).hexdigest()
    return {"node_instance": instance, "client_inventory": inventory}


def node_has_client_files(name):
    known = False
    for path in (QUOTA_CERT_DIR / (name + ".crt"), QUOTA_PROFILE_DIR / (name + ".ovpn")):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("Unexpected client inventory entry")
        known = True
    return known


def store_client_block(name):
    marker = BLOCK_DIR / name
    try:
        with marker.open("x") as handle:
            handle.write("blocked\n")
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        if not stat.S_ISREG(marker.lstat().st_mode):
            raise RuntimeError("Invalid block marker")
    directory = os.open(BLOCK_DIR, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def block_client_and_verify(name, expected_instance=None):
    if not MANAGEMENT_LOCK.acquire(timeout=1):
        raise TimeoutError("OpenVPN management busy")
    try:
        runtime = node_block_runtime() if expected_instance is not None else {}
        if runtime and runtime["node_instance"] != expected_instance:
            raise RuntimeError("Node instance changed")
        # An existing certificate or profile lets us deny new connections
        # immediately, even when management is temporarily unavailable.
        known = expected_instance is None or node_has_client_files(name)
        if known:
            store_client_block(name)
        deadline = time.monotonic() + 3.5
        with socket.create_connection(("127.0.0.1", 7505), timeout=2) as sock:
            connected = client_is_connected(sock, name, deadline)
            if connected:
                if not known:
                    store_client_block(name)
                disconnect_client(sock, name, deadline)
        state = "blocked" if known or connected else "absent"
        if state == "absent" and runtime != node_block_runtime():
            raise RuntimeError("Node inventory changed during absence check")
        return {"success": True, "name": name, "block_state": state, **runtime}
    finally:
        MANAGEMENT_LOCK.release()

def kill_exact_session(name,remote,vip):
    if not clean_name(name) or not remote or any(c.isspace() for c in remote):
        return False
    host,sep,port=remote.rpartition(":")
    try:
        if not sep or not port.isdecimal() or not 1<=int(port)<=65535:
            return False
        ipaddress.ip_address(host.strip("[]"))
        ipaddress.ip_address(vip)
    except ValueError:
        return False
    if not MANAGEMENT_LOCK.acquire(timeout=1):
        return False
    try:
        deadline=time.monotonic()+7.5
        with socket.create_connection(("127.0.0.1",7505),timeout=2) as sock:
            ok,status=management_command(sock,"status 3",deadline)
            if not ok:
                print("NODE_KICK_STATUS_INCOMPLETE",flush=True)
                return False
            rows=list(csv.reader(status.splitlines(),delimiter="\t"))
            if not any(row[:2]==["HEADER","CLIENT_LIST"] for row in rows):
                print("NODE_KICK_STATUS_HEADER_MISSING",flush=True)
                return False
            # The management kill command targets the remote endpoint, not
            # the user name. Refuse an ambiguous endpoint even when one row
            # matches the requested user and virtual address.
            matches=[row for row in rows if len(row)>2 and row[0]=="CLIENT_LIST" and row[2]==remote]
            if len(matches)!=1 or matches[0][:4]!=["CLIENT_LIST",name,remote,vip]:
                print("NODE_KICK_SESSION_NOT_UNIQUE",flush=True)
                return False
            ok,_=management_command(sock,"kill "+remote,deadline)
            if not ok:
                print("NODE_KICK_NO_ACK",flush=True)
            return ok
    except OSError:
        print("NODE_KICK_MANAGEMENT_UNAVAILABLE",flush=True)
        return False
    finally:
        MANAGEMENT_LOCK.release()


# Capture-only export. This endpoint never acknowledges, deletes or bills
# events. Keep it disabled unless the explicit lab capture marker exists.
FINAL_CAPTURE_ROOT = Path("/var/lib/surena-openvpn-accounting")
FINAL_CAPTURE_LIMIT = 128

def capture_json(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"r") as handle:
        info=os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size>16384:
            raise ValueError("invalid event file")
        data=json.load(handle)
    if not isinstance(data,dict):
        raise ValueError("invalid event")
    return data

def verified_capture_final(root,token):
    if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
        raise ValueError("invalid event token")
    row=capture_json(root/"finals"/(token+".json"))
    start=capture_json(root/"starts"/("token-"+token+".json"))
    listener="/etc/openvpn/openvpn-status.log"
    name=row["client_name"]
    if not isinstance(name,str) or not clean_name(name) or clean_name(name)!=name:
        raise ValueError("invalid client identity")
    date=datetime.fromisoformat(row["connected_since"].replace("Z","+00:00"))
    if date.tzinfo is None or date.microsecond:
        raise ValueError("invalid event epoch")
    epoch=int(date.timestamp())
    if not 946684800<=epoch<=time.time()+60:
        raise ValueError("invalid event time")
    vip=str(ipaddress.IPv4Address(row["virtual_ip"]))
    remote=row["real_address"]
    host,sep,port=remote.rpartition(":")
    if not sep or not port.isdecimal() or not 1<=int(port)<=65535:
        raise ValueError("invalid endpoint")
    addr=str(ipaddress.ip_address(host.strip("[]")))
    endpoint=("["+addr+"]" if ":" in addr else addr)+":"+str(int(port))
    identity=[listener,name,epoch,vip]
    alias=hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest()
    if (row.get("final_accounting_id")!=token or row.get("status_file")!=listener
            or row.get("connected") is not False or row.get("counter_kind")!="openvpn_session"
            or row.get("schema_version")!=6 or remote!=endpoint
            or start.get("token")!=token or start.get("alias")!=alias
            or start.get("identity")!=identity or start.get("endpoint")!=endpoint
            or start.get("closed") is not True):
        raise ValueError("unverified final event")
    rx,tx=row["current_received"],row["current_sent"]
    if (type(rx) is not int or type(tx) is not int or min(rx,tx)<0
            or rx+tx>2**63-1 or type(row["current_total"]) is not int
            or row["current_total"]!=rx+tx):
        raise ValueError("invalid final counters")
    return {"event_id":token,"client_name":name,"connected_since_time_t":epoch,
            "real_address":endpoint,"virtual_ip":vip,"bytes_received":rx,
            "bytes_sent":tx,"total_bytes":rx+tx}

def capture_final_page(root,after="",limit=FINAL_CAPTURE_LIMIT):
    if not (root/"capture-only").is_file():
        raise FileNotFoundError("capture-only mode not enabled")
    if after and not re.fullmatch(r"[0-9a-f]{32}",after):
        raise ValueError("invalid cursor")
    if type(limit) is not int or not 1<=limit<=FINAL_CAPTURE_LIMIT:
        raise ValueError("invalid limit")
    # Bounded page allocation; no unbounded response. No ack here.
    with os.scandir(root/"finals") as entries:
        tokens=heapq.nsmallest(limit+1,(e.name[:-5] for e in entries
            if re.fullmatch(r"[0-9a-f]{32}\.json",e.name) and e.name[:-5]>after))
    rows=[verified_capture_final(root,t) for t in tokens[:limit]]
    return {"success":True,"version":1,"capture_only":True,"events":rows,
            "next_after":tokens[limit-1] if len(tokens)>limit else None}

def verified_capture_live(root,status,sampled_ns,name):
    """Match one management sample to the immutable connect token.

    Lab read-only endpoint. Never fall back to an old epoch or guessed UUID.
    """
    lines=[line.split("\t") for line in status.splitlines()]
    headers=[r[2:] for r in lines if r[:2]==["HEADER","CLIENT_LIST"]]
    if len(headers)!=1 or not any(r==["END"] for r in lines):
        raise ValueError("incomplete management snapshot")
    header=headers[0]
    required=("Common Name","Real Address","Virtual Address","Bytes Received",
              "Bytes Sent","Connected Since (time_t)")
    if len(set(header))!=len(header) or not set(required).issubset(header):
        raise ValueError("unrecognized management fields")
    output=[]
    for fields in lines:
        if not fields or fields[0]!="CLIENT_LIST":
            continue
        if len(fields)<2:
            raise ValueError("invalid management row")
        if name is not None and fields[1]!=name:
            continue
        client=fields[1]
        if not re.fullmatch(r"surenaext[0-9a-f]{12}",client):
            raise ValueError("non-lab session in capture snapshot")
        if len(fields[1:])!=len(header):
            raise ValueError("invalid management row")
        row=dict(zip(header,fields[1:]))
        epoch=int(row["Connected Since (time_t)"])
        vip=str(ipaddress.IPv4Address(row["Virtual Address"]))
        remote=row["Real Address"]
        host,sep,port=remote.rpartition(":")
        if not sep or not port.isdecimal() or not 1<=int(port)<=65535:
            raise ValueError("invalid live endpoint")
        addr=str(ipaddress.ip_address(host.strip("[]")))
        endpoint=("["+addr+"]" if ":" in addr else addr)+":"+str(int(port))
        if endpoint!=remote or not 946684800<=epoch<=time.time()+60:
            raise ValueError("invalid live identity")
        identity=["/etc/openvpn/openvpn-status.log",client,epoch,vip]
        alias=hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest()
        index=capture_json(root/"starts"/(alias+".json"))
        token=index["token"]
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
            raise ValueError("invalid live token")
        immutable=capture_json(root/"starts"/("token-"+token+".json"))
        for record in (index,immutable):
            if (record.get("identity")!=identity or record.get("alias")!=alias
                    or record.get("endpoint")!=endpoint or record.get("token")!=token
                    or type(record.get("opened_ns")) is not int
                    or record["opened_ns"]>sampled_ns or record.get("closed")
                    or record.get("routes",{}).get(endpoint)!=token):
                raise ValueError("unverified live sample")
        if (root/"finals"/(token+".json")).exists() or (root/"done"/token).exists():
            raise ValueError("sample raced with disconnect")
        rx,tx=int(row["Bytes Received"]),int(row["Bytes Sent"])
        if min(rx,tx)<0 or rx+tx>2**63-1:
            raise ValueError("invalid live counters")
        output.append({"event_id":token,"client_name":client,"connected_since_time_t":epoch,
                       "real_address":endpoint,"virtual_ip":vip,"bytes_received":rx,
                       "bytes_sent":tx,"total_bytes":rx+tx})
    if len({r["event_id"] for r in output})!=len(output):
        raise ValueError("duplicate live token")
    return output

def capture_live(root,name):
    if not (root/"capture-only").is_file() or (name is not None and not re.fullmatch(r"surenaext[0-9a-f]{12}",name)):
        raise ValueError("lab capture client required")
    if not MANAGEMENT_LOCK.acquire(timeout=1):
        raise RuntimeError("management busy")
    try:
        deadline=time.monotonic()+6
        with socket.create_connection(("127.0.0.1",7505),timeout=2) as sock:
            sampled_ns=time.time_ns()
            ok,status=management_command(sock,"status 3",deadline)
        if not ok:
            raise RuntimeError("incomplete management response")
        rows=verified_capture_live(root,status,sampled_ns,name)
        if len(rows)>20000:
            raise ValueError("capture live snapshot too large")
        return {"success":True,"version":1,"capture_only":True,
                "complete":name is None,"events":rows}
    finally:
        MANAGEMENT_LOCK.release()

def fsync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)

def capture_ack(root,event,kind="shadow-lab-ack-v1"):
    """Lab-only acknowledgement; retain complete evidence in done marker.

    The caller must prove its shadow DB commit. The node independently
    verifies exact identity and counters, and never accepts a guessed UUID.
    This is not a production acknowledgement or permission to prune history.
    """
    if not (root/"capture-only").is_file() or not (root/"lab-ack-enabled").is_file():
        raise ValueError("lab acknowledgement disabled")
    if not isinstance(event,dict) or not re.fullmatch(r"surenaext[0-9a-f]{12}",str(event.get("client_name",""))):
        raise ValueError("lab test account required")
    if kind not in ("shadow-lab-ack-v1","main-lab-ack-v1"):
        raise ValueError("invalid acknowledgement kind")
    token=event.get("event_id")
    if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
        raise ValueError("invalid event id")
    fd=os.open(root/"starts",os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        # Same inode lock as connect/disconnect hooks.
        fcntl.flock(fd,fcntl.LOCK_EX)
        marker=root/"done"/token
        final=root/"finals"/(token+".json")
        already=marker.exists()
        if already:
            receipt=capture_json(marker)
            if receipt.get("kind")!=kind or receipt.get("event")!=event:
                raise ValueError("acknowledgement conflict")
        else:
            verified=verified_capture_final(root,token)
            if verified!=event:
                raise ValueError("acknowledgement does not match final")
            receipt={"kind":kind,"event":verified,
                     "raw_final":capture_json(final),
                     "start":capture_json(root/"starts"/("token-"+token+".json"))}
            if len(json.dumps(receipt).encode())>16384:
                raise ValueError("receipt exceeds evidence limit")
            tmpfd,tmp=tempfile.mkstemp(prefix=".lab-ack-",dir=marker.parent)
            try:
                with os.fdopen(tmpfd,"w") as out:
                    json.dump(receipt,out,separators=(",",":"))
                    out.flush();os.fsync(out.fileno())
                os.link(tmp,marker)
                fsync_dir(marker.parent)
            finally:
                Path(tmp).unlink(missing_ok=True)
        # A retry after a crash between link and directory fsync must also
        # make the receipt durable before unlinking the pending event.
        fsync_dir(marker.parent)
        # If interrupted after marker publication, replay finishes cleanup.
        # If a replacement final appeared, preserve it and refuse the ACK.
        if final.exists():
            if verified_capture_final(root,token)!=event:
                raise ValueError("final changed before cleanup")
            final.unlink()
            fsync_dir(final.parent)
        return {"success":True,"event_id":token,"already_acknowledged":already,
                "capture_only":True,"evidence_retained":True}
    finally:
        os.close(fd)

def main_lab_receipt(root,token):
    if not (root/"capture-only").is_file() or not (root/"lab-ack-enabled").is_file():
        raise ValueError("lab receipt export disabled")
    if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
        raise ValueError("invalid receipt token")
    receipt=capture_json(root/"done"/token)
    if receipt.get("kind")!="main-lab-ack-v1":
        raise ValueError("not a main database receipt")
    event=receipt["event"]
    raw=receipt["raw_final"]
    start=receipt["start"]
    if (event["event_id"]!=token or raw["final_accounting_id"]!=token or start["token"]!=token
            or not re.fullmatch(r"surenaext[0-9a-f]{12}",event["client_name"])
            or raw["client_name"]!=event["client_name"] or raw["connected"] is not False
            or raw["current_received"]!=event["bytes_received"]
            or raw["current_sent"]!=event["bytes_sent"]
            or raw["current_total"]!=event["total_bytes"]
            or event["total_bytes"]!=event["bytes_received"]+event["bytes_sent"]
            or raw["real_address"]!=event["real_address"] or raw["virtual_ip"]!=event["virtual_ip"]
            or start["closed"] is not True
            or start["identity"]!=["/etc/openvpn/openvpn-status.log",event["client_name"],
                event["connected_since_time_t"],event["virtual_ip"]]
            or start["endpoint"]!=event["real_address"]):
        raise ValueError("receipt evidence mismatch")
    return event

def capture_lab_archive(root):
    """Bounded immutable recovery checkpoint; does not change the journal."""
    if not (root/"capture-only").is_file() or not (root/"lab-ack-enabled").is_file():
        raise ValueError("lab archive disabled")
    fd=os.open(root/"starts",os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        deadline=time.monotonic()+2
        pending={}
        receipts={}
        for directory,pattern,target in (("finals",r"([0-9a-f]{32})\.json",pending),
                                         ("done",r"([0-9a-f]{32})",receipts)):
            with os.scandir(root/directory) as entries:
                for entry in entries:
                    if time.monotonic()>deadline or len(pending)+len(receipts)>=4096:
                        raise ValueError("journal checkpoint budget exceeded")
                    match=re.fullmatch(pattern,entry.name)
                    if match:
                        target[match[1]]=Path(entry.path)
        records=[]
        size=0
        for token in sorted(set(pending)|set(receipts)):
            if time.monotonic()>deadline:
                raise ValueError("journal checkpoint deadline exceeded")
            record={"event_id":token}
            if token in pending:
                event=verified_capture_final(root,token)
                record["pending"]={"event":event,"raw_final":capture_json(pending[token]),
                    "start":capture_json(root/"starts"/("token-"+token+".json"))}
            if token in receipts:
                receipt=capture_json(receipts[token])
                if receipt.get("kind") not in ("main-lab-ack-v1","shadow-lab-ack-v1"):
                    raise ValueError("unknown receipt kind")
                if receipt.get("event",{}).get("event_id")!=token:
                    raise ValueError("receipt token mismatch")
                if receipt["kind"]=="main-lab-ack-v1":
                    main_lab_receipt(root,token)
                if "pending" in record and any(record["pending"][k]!=receipt[k] for k in ("event","raw_final","start")):
                    raise ValueError("pending and receipt disagree")
                record["receipt"]=receipt
            size+=len(json.dumps(record,separators=(",",":")).encode())
            if size>8*1024*1024:
                raise ValueError("journal checkpoint size exceeded")
            records.append(record)
        return {"success":True,"version":1,"capture_only":True,"complete":True,"records":records}
    finally:os.close(fd)


def main_lab_ack_batch(root,events):
    if not isinstance(events,list) or not 1<=len(events)<=128:
        raise ValueError("invalid ack batch size")
    if not all(isinstance(e,dict) and isinstance(e.get("event_id"),str) for e in events):
        raise ValueError("invalid ack batch")
    if len({e["event_id"] for e in events})!=len(events):
        raise ValueError("duplicate ack token")
    accepted=[]
    refused=[]
    for event in events:
        try:
            accepted.append(capture_ack(root,event,"main-lab-ack-v1"))
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            refused.append(event["event_id"])
    return {"success":True,"version":1,"accepted":accepted,"refused":refused}

class H(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def do_POST(self):
        if not TOKEN or not hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN):
            return send_json(self,401,{"success":False,"message":"Unauthorized"})
        path=urlparse(self.path).path
        if path not in ("/accounting/lab-ack","/accounting/main-lab-ack-batch"):
            return send_json(self,404,{"success":False,"message":"Not found"})
        try:
            self.connection.settimeout(5)
            n=int(self.headers.get("Content-Length","0"))
            if not 1<=n<=(65536 if path=="/accounting/main-lab-ack-batch" else 4096):
                raise ValueError("invalid body length")
            event=json.loads(self.rfile.read(n))
            result=(main_lab_ack_batch(FINAL_CAPTURE_ROOT,event) if path=="/accounting/main-lab-ack-batch"
                    else capture_ack(FINAL_CAPTURE_ROOT,event))
            return send_json(self,200,result)
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            return send_json(self,409,{"success":False,"message":"Lab acknowledgement refused"})

    def do_GET(self):
        if not auth_ok(self):
            return send_json(self, 401, {"success": False, "message": "Unauthorized"})

        u = urlparse(self.path)
        q = parse_qs(u.query)
        name = clean_name((q.get("name") or [""])[0])

        if u.path == "/health":
            health = {"success": True, "status": "ok", "kick_session_api": 2}
            if TOKEN:
                health["block_client_api"] = 2
                try:
                    health.update(node_block_runtime())
                except (OSError, RuntimeError):
                    pass
            return send_json(self, 200, health)

        if u.path == "/accounting/lab-journal-checkpoint":
            if not TOKEN or not hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN):
                return send_json(self,401,{"success":False,"message":"Unauthorized"})
            try:
                return send_json(self,200,capture_lab_archive(FINAL_CAPTURE_ROOT))
            except (OSError,ValueError,TypeError,KeyError,AttributeError):
                return send_json(self,503,{"success":False,"message":"Complete journal checkpoint unavailable"})

        if u.path == "/accounting/main-lab-receipt":
            if not TOKEN or not hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN):
                return send_json(self,401,{"success":False,"message":"Unauthorized"})
            token=(q.get("event_id") or [""])[0]
            try:
                event=main_lab_receipt(FINAL_CAPTURE_ROOT,token)
                return send_json(self,200,{"success":True,"version":1,"event":event})
            except FileNotFoundError:
                return send_json(self,404,{"success":False,"message":"Receipt pending"})
            except (OSError,ValueError,TypeError,KeyError,AttributeError):
                return send_json(self,409,{"success":False,"message":"Receipt unverified"})

        if u.path == "/accounting/live-batch":
            if not TOKEN:
                return send_json(self,403,{"success":False,"message":"Token required"})
            if not (FINAL_CAPTURE_ROOT/"capture-only").is_file():
                return send_json(self,404,{"success":False,"message":"Lab capture disabled"})
            try:
                return send_json(self,200,capture_live(FINAL_CAPTURE_ROOT,None))
            except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError):
                return send_json(self,503,{"success":False,"message":"Complete live evidence unavailable"})

        if u.path == "/accounting/live":
            if not TOKEN:
                return send_json(self,403,{"success":False,"message":"Token required"})
            if not (FINAL_CAPTURE_ROOT/"capture-only").is_file() or not re.fullmatch(r"surenaext[0-9a-f]{12}",name):
                return send_json(self,404,{"success":False,"message":"Lab capture client required"})
            try:
                return send_json(self,200,capture_live(FINAL_CAPTURE_ROOT,name))
            except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError):
                return send_json(self,503,{"success":False,"message":"Live evidence unavailable or unverified"})

        if u.path == "/accounting/finals":
            if not TOKEN:
                return send_json(self,403,{"success":False,"message":"Token required"})
            if not (FINAL_CAPTURE_ROOT/"capture-only").is_file():
                return send_json(self,404,{"success":False,"message":"Capture-only export disabled"})
            try:
                after=(q.get("after") or [""])[0]
                limit=int((q.get("limit") or [str(FINAL_CAPTURE_LIMIT)])[0])
                if (after and not re.fullmatch(r"[0-9a-f]{32}",after)) or not 1<=limit<=FINAL_CAPTURE_LIMIT:
                    raise ValueError("invalid page")
            except ValueError:
                return send_json(self,400,{"success":False,"message":"Invalid page"})
            try:
                page=capture_final_page(FINAL_CAPTURE_ROOT,after,limit)
                return send_json(self,200,page)
            except (OSError,ValueError,TypeError,KeyError,AttributeError):
                return send_json(self,503,{"success":False,"message":"Final evidence unavailable or unverified"})

        if not name:
            return send_json(self, 400, {"success": False, "message": "Invalid name"})

        if u.path == "/kick-session":
            if not TOKEN:
                return send_json(self, 403, {"success":False,"message":"Token required"})
            remote=(q.get("real_address") or [""])[0]
            vip=(q.get("virtual_ip") or [""])[0]
            ok=kill_exact_session(name,remote,vip)
            return send_json(self,200 if ok else 409,{"success":ok,
                "message":"Session terminated" if ok else "Session not verified",
                "kick_session_api":2,"name":name,"real_address":remote,"virtual_ip":vip})

        if u.path == "/deny-node-client":
            (DENY_DIR / name).write_text("denied\n")
            if not kill_client(name):
                return send_json(self, 503, {"success": False, "message": "Access denied; management acknowledgement pending"})

            return send_json(
                self,
                200,
                {
                    "success": True,
                    "message": "node access denied",
                    "name": name,
                    "denied": True,
                },
            )

        if u.path == "/allow-node-client":
            try:
                (DENY_DIR / name).unlink()
            except FileNotFoundError:
                pass

            return send_json(
                self,
                200,
                {
                    "success": True,
                    "message": "node access allowed",
                    "name": name,
                    "denied": False,
                },
            )

        if u.path == "/node-client-access":
            denied = (DENY_DIR / name).exists()

            return send_json(
                self,
                200,
                {
                    "success": True,
                    "name": name,
                    "denied": denied,
                },
            )

        if u.path in ("/block-client", "/block-client-if-present"):
            expected_instance = None
            if u.path == "/block-client-if-present":
                if not TOKEN:
                    return send_json(self, 403, {"success": False, "message": "Token required"})
                expected_instance = (q.get("node_instance") or [""])[0]
                if not re.fullmatch(r"[a-f0-9]{64}", expected_instance):
                    return send_json(self, 400, {"success": False, "message": "Invalid node instance"})
            try:
                result = block_client_and_verify(name, expected_instance)
            except (OSError, RuntimeError):
                return send_json(self, 503, {"success": False, "message": "Client block confirmation pending"})
            if expected_instance is None:
                result["message"] = "blocked"
            else:
                result["block_client_api"] = 2
            return send_json(self, 200, result)

        if u.path == "/unblock-client":
            if not MANAGEMENT_LOCK.acquire(timeout=1):
                return send_json(self, 503, {"success": False, "message": "Client unblock pending"})
            try:
                (BLOCK_DIR / name).unlink(missing_ok=True)
            except OSError:
                return send_json(self, 503, {"success": False, "message": "Client unblock pending"})
            finally:
                MANAGEMENT_LOCK.release()
            return send_json(self, 200, {"success": True, "message": "unblocked", "name": name})

        return send_json(self, 404, {"success": False, "message": "Not found"})

ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
CONTROL_PY_EOF

  chmod +x "$AGENT_DIR/node_control_server.py"
}

write_systemd() {
  cat > /etc/systemd/system/irangate-node-agent.service <<'EOF'
[Unit]
Description=IranGate Node Agent
After=network.target openvpn-server@server.service
Wants=openvpn-server@server.service

[Service]
Type=simple
EnvironmentFile=/etc/irangate-node-agent.env
WorkingDirectory=/opt/irangate-node-agent
ExecStart=/usr/bin/python3 /opt/irangate-node-agent/agent.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

  cat > /etc/systemd/system/irangate-node-control.service <<'EOF'
[Unit]
Description=IranGate Node Control API
After=network.target openvpn-server@server.service
Wants=openvpn-server@server.service

[Service]
Type=simple
EnvironmentFile=/etc/irangate-node-agent.env
Environment=NODE_CONTROL_PORT=5024
WorkingDirectory=/opt/irangate-node-agent
ExecStart=/usr/bin/python3 /opt/irangate-node-agent/node_control_server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
}

write_menu() {
  cat > /usr/local/bin/ovp-node <<'OVP_NODE_EOF'
#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="/etc/irangate-node-agent.env"

load_env() {
  if [ -f "$ENV_FILE" ]; then
    set -a
    . "$ENV_FILE"
    set +a
  fi
}

set_var() {
  local key="$1"
  local val="$2"
  if grep -q "^${key}=" "$ENV_FILE" 2>/dev/null; then
    sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
  else
    echo "${key}=${val}" >> "$ENV_FILE"
  fi
}

restart_agent() {
  systemctl restart irangate-node-agent.service
}

restart_node_apis() {
  systemctl restart irangate-node-agent.service
  systemctl restart irangate-node-control.service
}

show_status() {
  load_env
  echo "Node Name: ${NODE_NAME:-}"
  echo "Location: ${NODE_LOCATION:-}"
  echo "Agent URL: http://$(hostname -I | awk '{print $1}'):${NODE_AGENT_PORT:-8091}"
  local token="${NODE_TOKEN:-}"
  local masked_token="<not set>"

  if [ -n "$token" ]; then
    if [ "${#token}" -le 8 ]; then
      masked_token="****"
    else
      masked_token="${token:0:4}****${token: -4}"
    fi
  fi

  echo "Token: $masked_token"
  echo "OVPN remote in configs: ${NODE_PUBLIC_HOST:-}:${NODE_OVPN_PORT:-1194}/${NODE_OVPN_PROTO:-udp}"
  echo "OpenVPN listen port: ${NODE_OPENVPN_LISTEN_PORT:-1194}"
  echo
  systemctl --no-pager -l status irangate-node-agent.service | head -12 || true
  systemctl --no-pager -l status openvpn-server@server.service | head -12 || true
  ss -lntup | grep ":${NODE_AGENT_PORT:-8091}" || true
  ss -lunp | grep ":${NODE_OPENVPN_LISTEN_PORT:-1194}" || true
}

change_agent_port() {
  load_env
  read -rp "New Agent port [${NODE_AGENT_PORT:-8091}]: " p
  p="${p:-${NODE_AGENT_PORT:-8091}}"
  set_var NODE_AGENT_PORT "$p"
  restart_agent
  echo "Agent port changed to $p"
}

change_token() {
  load_env
  read -rp "New shared token: " t
  [ -z "$t" ] && echo "Empty token rejected" && return
  set_var NODE_TOKEN "$t"
  restart_node_apis
  echo "Token changed and both Node APIs restarted"
}

change_remote_host() {
  load_env
  read -rp "New IP/Domain inside ovpn configs [${NODE_PUBLIC_HOST:-}]: " h
  h="${h:-${NODE_PUBLIC_HOST:-}}"
  [ -z "$h" ] && echo "Empty host rejected" && return
  set_var NODE_PUBLIC_HOST "$h"
  restart_agent
  echo "Remote host changed to $h"
}

change_remote_port() {
  load_env
  read -rp "New port inside ovpn configs [${NODE_OVPN_PORT:-1194}]: " p
  p="${p:-${NODE_OVPN_PORT:-1194}}"
  set_var NODE_OVPN_PORT "$p"
  restart_agent
  echo "Remote port changed to $p"
}

change_openvpn_listen_port() {
  load_env
  read -rp "New OpenVPN listen port on this node [${NODE_OPENVPN_LISTEN_PORT:-1194}]: " p
  p="${p:-${NODE_OPENVPN_LISTEN_PORT:-1194}}"
  sed -i "s/^port .*/port $p/" /etc/openvpn/server/server.conf
  set_var NODE_OPENVPN_LISTEN_PORT "$p"
  systemctl restart openvpn-server@server.service
  echo "OpenVPN listen port changed to $p"
}

make_test_config() {
  local name="test-$(date +%s)"
  local f
  f="$(irangate-node-client create "$name")"
  echo "$f"
  grep '^remote ' "$f"
}

uninstall_node() {
  echo "This removes SURENA node-agent and OpenVPN node files."
  read -rp "Type REMOVE to continue: " x
  [ "$x" != "REMOVE" ] && echo "Canceled" && return

  systemctl disable --now irangate-node-agent.service 2>/dev/null || true
  systemctl disable --now irangate-node-control.service 2>/dev/null || true
  systemctl disable --now openvpn-server@server.service 2>/dev/null || true
  systemctl disable --now irangate-node-nat.service 2>/dev/null || true

  rm -f /etc/systemd/system/irangate-node-agent.service
  rm -f /etc/systemd/system/irangate-node-control.service
  rm -f /etc/systemd/system/irangate-node-nat.service
  rm -f /usr/local/bin/irangate-node-client
  rm -f /usr/local/sbin/irangate-node-pki-compat
  rm -f /usr/local/sbin/irangate-node-backup-v1
  rm -f /usr/local/sbin/irangate-node-restore-v1
  rm -rf /run/irangate-node-restore
  rm -rf /opt/irangate-node-agent/restore-safety
  rm -f /run/irangate-node-pki.lock
  rm -rf /run/irangate-node-backup
  systemctl disable --now irangate-vpn-direct-bypass.service >/dev/null 2>&1 || true
  rm -f /etc/systemd/system/irangate-vpn-direct-bypass.service
  rm -f /etc/default/irangate-vpn-direct-bypass
  rm -f /usr/local/sbin/irangate-vpn-direct-bypass
  rm -f /etc/systemd/system/irangate-warp-gemini-rules.service.d/90-vpn-direct-bypass.conf
  rm -f /usr/local/bin/irangate-node-nat
  rm -f /usr/local/bin/ovp-node
  # Remove branding aliases only when they still target this Node manager.
  local alias_name alias_path
  for alias_name in surena-node serena-node Serena-node; do
    alias_path="/usr/local/bin/$alias_name"
    if [[ -L "$alias_path" ]] &&
       [[ "$(readlink -- "$alias_path")" == "/usr/local/bin/ovp-node" ]]; then
      rm -f -- "$alias_path"
    fi
  done
  rm -f /etc/openvpn/irangate-client-connect.sh
  rm -rf /etc/openvpn/blocked-clients
  rm -f /etc/irangate-node-agent.env
  rm -rf /opt/irangate-node-agent

  read -rp "Also delete /etc/openvpn/easy-rsa and /etc/openvpn/server? type DELETE-OVPN: " y
  if [ "$y" = "DELETE-OVPN" ]; then
    rm -rf /etc/openvpn/easy-rsa /etc/openvpn/server
  fi

  systemctl daemon-reload
  echo "Node removed"
}

while true; do
  echo
  echo "SURENA Node Manager"
  echo "1) Status"
  echo "2) Change Agent port"
  echo "3) Change shared Token"
  echo "4) Change IP/Domain inside ovpn config"
  echo "5) Change Port inside ovpn config"
  echo "6) Change OpenVPN listen port on node"
  echo "7) Create test ovpn config"
  echo "8) Remove node completely"
  echo "0) Exit"
  read -rp "Choice: " c

  case "$c" in
    1) show_status ;;
    2) change_agent_port ;;
    3) change_token ;;
    4) change_remote_host ;;
    5) change_remote_port ;;
    6) change_openvpn_listen_port ;;
    7) make_test_config ;;
    8) uninstall_node; exit 0 ;;
    0) exit 0 ;;
    *) echo "Invalid choice" ;;
  esac
done
OVP_NODE_EOF

  chmod +x /usr/local/bin/ovp-node

  # Human-facing SURENA commands; keep ovp-node as the stable internal
  # executable name for existing installations and integrations.
  local alias_name alias_path
  for alias_name in surena-node serena-node Serena-node; do
    alias_path="/usr/local/bin/$alias_name"
    if [[ -e "$alias_path" && ! -L "$alias_path" ]]; then
      echo "Refusing to overwrite existing non-symlink: $alias_path" >&2
      return 1
    fi
    ln -sfn /usr/local/bin/ovp-node "$alias_path"
  done
}

start_services() {
  systemctl daemon-reload

  systemctl enable irangate-node-nat.service
  systemctl restart irangate-node-nat.service

  systemctl enable openvpn-server@server.service
  systemctl restart openvpn-server@server.service

  systemctl enable irangate-node-agent.service
  systemctl enable irangate-node-control.service

  systemctl restart irangate-node-agent.service
  systemctl restart irangate-node-control.service
}


install_vpn_direct_bypass() {
  # IRANGATE_VPN_DIRECT_BYPASS_NODE_LOCAL_FIRST_V2
  local script_dir
  local repo_root
  local local_installer
  local raw_base
  local installer_url
  local temp_installer

  script_dir="$IRANGATE_NODE_SCRIPT_DIR"

  repo_root="$(
    cd -- "$script_dir/.." &&
    pwd
  )"

  local_installer="$repo_root/scripts/install-vpn-direct-bypass.sh"
  if [ "$NODE_OFFLINE" = 1 ]; then
    [ -f "$repo_root/deploy/common/usr/local/sbin/irangate-vpn-direct-bypass" ] && [ -f "$repo_root/deploy/common/etc/systemd/system/irangate-vpn-direct-bypass.service" ] || { echo "Offline runtime files missing" >&2; return 1; }
  fi

  if [ -f "$local_installer" ]; then
    bash -n "$local_installer"
    bash "$local_installer" node
    return 0
  fi

  echo "Missing scripts/install-vpn-direct-bypass.sh." >&2
  echo "Install SURENA Node from a complete authenticated repository clone, not a standalone script." >&2
  return 1
}

main() {
  local readiness_revision="" source_root
  need_root
  NODE_OFFLINE=0
  if [[ "${1:-}" == --offline ]]; then
    NODE_OFFLINE=1
    shift
  fi
  if (( $# )); then
    if [[ "$#" != 2 || "$1" != --readiness ]]; then
      echo "Usage: install-node.sh [--offline] [--readiness COMMIT_SHA]" >&2
      return 2
    fi
    readiness_revision="$2"
    source_root="$(cd "$IRANGATE_NODE_SCRIPT_DIR/.." && pwd -P)"
    source "$source_root/scripts/fresh-install-release.sh"
    if [[ "$NODE_OFFLINE" == 1 ]]; then
      verify_readiness_bundle_source "$source_root" "$readiness_revision"
    else
      verify_readiness_git_source "$source_root" "$readiness_revision"
    fi
    check_fresh_install_paths /etc/irangate/webpanel.env /etc/irangate-db.env /etc/openvpn/server.conf \
      "$AGENT_DIR/INSTALL_REVISION"
  fi
  [ -f "$IRANGATE_NODE_SCRIPT_DIR/easyrsa-compat.py" ] || { echo "Complete node repository required" >&2; return 1; }
  if [ -e "$ENV_FILE" ] || [ -e "$SERVER_DIR/server.conf" ] || [ -e "$EASYRSA_DIR/pki/ca.crt" ]; then
    echo "Existing node detected; use node/upgrade-pki-safe.py, not a fresh install" >&2; return 1
  fi
  if [ "$NODE_OFFLINE" = 1 ]; then
    PUBLIC_IP="$(hostname -I | awk '{print $1}')"
  else
    PUBLIC_IP="$(detect_ip)"
  fi
  echo "SURENA OpenVPN Node Installer"
  echo

  NODE_NAME="$(ask 'Node display name' 'Turkey')"
  NODE_LOCATION="$(ask 'Location code' 'TR')"
  NODE_AGENT_PORT="$(ask 'Agent API port' '8091')"

  DEFAULT_TOKEN="$(openssl rand -hex 16 2>/dev/null || date +%s%N)"
  NODE_TOKEN="$(ask 'Shared token between Master and Node' "$DEFAULT_TOKEN")"

  NODE_OPENVPN_LISTEN_PORT="$(ask 'OpenVPN listen port on this node' '1194')"
  NODE_PUBLIC_HOST="$(ask 'IP/Domain written inside ovpn config, use Iran tunnel IP if you have tunnel' "$PUBLIC_IP")"
  NODE_OVPN_PORT="$(ask 'Port written inside ovpn config, use Iran tunnel port if you have tunnel' "$NODE_OPENVPN_LISTEN_PORT")"
  NODE_OVPN_PROTO="$(ask 'OpenVPN protocol' 'udp')"

  install_packages
  write_pki_compat
  write_env
  ( flock -w 150 9 && setup_openvpn ) 9>/run/irangate-node-pki.lock
  setup_network
  install_vpn_direct_bypass
  write_client_tool
  write_client_connect_guard
  write_backup_helper
  write_restore_helper
  write_agent
  write_control_server
  write_systemd
  write_menu
  start_services

  if [[ -n "$readiness_revision" ]]; then
    check_readiness_node_runtime
    write_install_record "$AGENT_DIR/INSTALL_REVISION" "$readiness_revision"
    echo "READINESS_NODE_INSTALLED=$readiness_revision"
  fi
  echo
  echo "DONE"
  echo "Agent URL for panel: http://$PUBLIC_IP:$NODE_AGENT_PORT"
  echo "Control URL for Master: http://$PUBLIC_IP:5024"
  echo "Token: $NODE_TOKEN"
  echo "Public IP: $PUBLIC_IP"
  echo "Config remote: $NODE_PUBLIC_HOST:$NODE_OVPN_PORT/$NODE_OVPN_PROTO"
  echo
  echo "Manage node with: surena-node (aliases: Serena-node, serena-node, ovp-node)"
}

main "$@"
