#!/bin/bash
set -euo pipefail

# Allow OpenVPN to bind privileged UDP/TCP ports such as 443.
# Without this systemd drop-in, OpenVPN may fail with:
# "Socket bind failed ... Permission denied (errno=13)" on ports below 1024.
ensure_openvpn_privileged_port_capability() {
    log_info "Normalizing OpenVPN systemd capabilities..."

    local legacy_dropin="/etc/systemd/system/openvpn@server.service.d/cap-net-bind.conf"

    # The main OpenVPN unit contains the complete tested capability set.
    # Remove old drop-ins because they break OpenVPN privilege transition.
    if [[ -f "$legacy_dropin" ]]; then
        rm -f "$legacy_dropin"
    fi

    systemctl daemon-reload
}



RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
MAGENTA='\033[0;35m'
NC='\033[0m'
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_FILE="/var/log/irangate-install.log"
SERVER_IP=""
PROTOCOL="udp"
PORT=1194
DNS="2"
CLIENT_NAME="client"
WEBPANEL_PORT=8080
SUBSCRIPTION_PORT=8090
PANEL_DOMAIN=""
SUBSCRIPTION_PUBLIC_HOST=""
SUBSCRIPTION_SCHEME="http"
ADMIN_USER="admin"
ADMIN_PASS=""
WEB_PATH=""
display_banner() {
    clear
    echo -e "${CYAN}"
    echo "╔══════════════════════════════════════════╗"
    echo "║                                          ║"
    echo "║             N E T  S P O O F             ║"
    echo "║         VPN GATEWAY MANAGEMENT           ║"
    echo "║                                          ║"
    echo "╚══════════════════════════════════════════╝"
    echo -e "${NC}"
    echo -e "${YELLOW}Version: 3.0.0${NC}"
    echo "This installer sets up OpenVPN, SURENA CLI and SURENA Web Panel."
    echo
}

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [INFO] $1" >> "$LOG_FILE"
}
log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [WARN] $1" >> "$LOG_FILE"
}
log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [ERROR] $1" >> "$LOG_FILE"
}
log_step() {
    echo -e "${BLUE}[STEP]${NC} $1"
    echo "$(date '+%Y-%m-%d %H:%M:%S') - [STEP] $1" >> "$LOG_FILE"
}
check_root() {
    if [[ $EUID -ne 0 ]]; then
        log_error "This installer needs to be run with superuser privileges."
        log_error "Please run: sudo bash install.sh"
        exit 1
    fi
}
check_system() {
    if [[ ! -f /etc/os-release ]]; then
        log_error "Could not determine OS type"
        exit 1
    fi
    source /etc/os-release
    if grep -qs "ubuntu" /etc/os-release; then
        os="ubuntu"
        os_version=$(grep 'VERSION_ID' /etc/os-release | cut -d '"' -f 2 | tr -d '.')
        group_name="nogroup"
    elif [[ -e /etc/debian_version ]]; then
        os="debian"
        os_version=$(grep -oE '[0-9]+' /etc/debian_version | head -1)
        group_name="nogroup"
    elif [[ -e /etc/almalinux-release || -e /etc/rocky-release || -e /etc/centos-release ]]; then
        os="centos"
        os_version=$(grep -shoE '[0-9]+' /etc/almalinux-release /etc/rocky-release /etc/centos-release | head -1)
        group_name="nobody"
    elif [[ -e /etc/fedora-release ]]; then
        os="fedora"
        os_version=$(grep -oE '[0-9]+' /etc/fedora-release | head -1)
        group_name="nobody"
    else
        log_error "This installer seems to be running on an unsupported distribution."
        log_error "Supported distros are Ubuntu, Debian, AlmaLinux, Rocky Linux, CentOS and Fedora."
        exit 1
    fi
    if [[ "$os" == "ubuntu" && "$os_version" -lt 2204 ]]; then
        log_error "Ubuntu 22.04 or higher is required"
        exit 1
    fi
    if [[ "$os" == "debian" && "$os_version" -lt 11 ]]; then
        log_error "Debian 11 or higher is required"
        exit 1
    fi
    if [[ "$os" == "centos" && "$os_version" -lt 9 ]]; then
        log_error "CentOS/Rocky/AlmaLinux 9 or higher is required"
        exit 1
    fi
    log_info "Detected OS: $os $os_version"
}
check_tun() {
    if [[ ! -e /dev/net/tun ]] || ! ( exec 7<>/dev/net/tun ) 2>/dev/null; then
        log_error "The system does not have the TUN device available."
        log_error "TUN needs to be enabled before running this installer."
        exit 1
    fi
}
prompt_server_ip() {
    echo ""
    log_step "Server IP/Domain Configuration"
    echo ""
    if [[ $(ip -4 addr | grep inet | grep -vEc '127(\.[0-9]{1,3}){3}') -eq 1 ]]; then
        DETECTED_IP=$(ip -4 addr | grep inet | grep -vE '127(\.[0-9]{1,3}){3}' | cut -d '/' -f 1 | grep -oE '[0-9]{1,3}(\.[0-9]{1,3}){3}')
    else
        DETECTED_IP=$(ip -4 addr | grep inet | grep -vE '127(\.[0-9]{1,3}){3}' | cut -d '/' -f 1 | grep -oE '[0-9]{1,3}(\.[0-9]{1,3}){3}' | head -1)
    fi
    echo -e "${YELLOW}Enter your server IP address or domain name:${NC}"
    echo -e "${YELLOW}This will be used in client configuration files.${NC}"
    echo -e "${YELLOW}Detected IP: ${CYAN}$DETECTED_IP${NC}"
    echo ""
    read -p "Server IP or Domain [$DETECTED_IP]: " SERVER_IP
    if [[ -z "$SERVER_IP" ]]; then
        SERVER_IP="$DETECTED_IP"
    fi
    if [[ -z "$SERVER_IP" ]]; then
        log_error "Server IP cannot be empty"
        exit 1
    fi
    log_info "Server IP/Domain set to: $SERVER_IP"
    mkdir -p /opt/irangate
    cat > /opt/irangate/server_config.json << EOF
{
  "server_ip": "$SERVER_IP",
  "server_domain": "",
  "auto_detect_ip": false,
  "last_updated": "$(date -Iseconds)",
  "detected_ips": {
    "primary": "$SERVER_IP",
    "public": "",
    "local": "$DETECTED_IP"
  },
  "settings": {
    "use_domain": false,
    "fallback_to_ip": true,
    "update_interval": 300
  }
}
EOF
    chmod 644 /opt/irangate/server_config.json
    log_info "Server configuration saved to /opt/irangate/server_config.json"
}
prompt_openvpn_config() {
    echo ""
    log_step "OpenVPN Configuration"
    echo ""
    echo -e "${YELLOW}Which protocol should OpenVPN use?${NC}"
    echo "   1) UDP (recommended)"
    echo "   2) TCP"
    read -p "Protocol [1]: " PROTOCOL
    until [[ -z "$PROTOCOL" || "$PROTOCOL" =~ ^[12]$ ]]; do
        echo "$PROTOCOL: invalid selection."
        read -p "Protocol [1]: " PROTOCOL
    done
    case "$PROTOCOL" in
        1|"") PROTOCOL="udp" ;;
        2) PROTOCOL="tcp" ;;
    esac
    echo ""
    echo -e "${YELLOW}What port should OpenVPN listen on?${NC}"
    read -p "Port [1194]: " PORT
    until [[ -z "$PORT" || "$PORT" =~ ^[0-9]+$ && "$PORT" -le 65535 ]]; do
        echo "$PORT: invalid port."
        read -p "Port [1194]: " PORT
    done
    [[ -z "$PORT" ]] && PORT="1194"
    echo ""
    echo -e "${YELLOW}Select a DNS server for the clients:${NC}"
    echo "   1) Google (8.8.8.8, 8.8.4.4)"
    echo "   2) Cloudflare (1.1.1.1, 1.0.0.1)"
    echo "   3) OpenDNS (208.67.222.222)"
    echo "   4) Quad9 (9.9.9.9)"
    echo "   5) System resolvers"
    read -p "DNS server [2]: " DNS
    until [[ -z "$DNS" || "$DNS" =~ ^[1-5]$ ]]; do
        echo "$DNS: invalid selection."
        read -p "DNS server [2]: " DNS
    done
    [[ -z "$DNS" ]] && DNS="2"
    echo ""
    echo -e "${YELLOW}Enter a name for the first client:${NC}"
    read -p "Name [client]: " CLIENT_NAME
    [[ -z "$CLIENT_NAME" ]] && CLIENT_NAME="client"
    log_info "OpenVPN configuration complete"
    log_info "  Protocol: $PROTOCOL"
    log_info "  Port: $PORT"
    log_info "  DNS: $DNS"
    log_info "  Client name: $CLIENT_NAME"
}
prompt_wireguard_config() {
    echo ""
    log_step "Master WireGuard Configuration"
    read -r -p "WireGuard IP / Domain [$SERVER_IP]: " WG_HOST
    WG_HOST="${WG_HOST:-$SERVER_IP}"
    while true; do
        read -r -p "WireGuard UDP Port [51820]: " WG_PORT
        WG_PORT="${WG_PORT:-51820}"
        if [[ "$WG_PORT" =~ ^[0-9]{1,5}$ ]] &&
            (( 10#$WG_PORT >= 1 && 10#$WG_PORT <= 65535 &&
               10#$WG_PORT != 500 && 10#$WG_PORT != 4500 )) &&
            { [[ "$PROTOCOL" != udp ]] || (( 10#$WG_PORT != 10#$PORT )); } &&
            [[ -z "$(ss -H -lun sport = ":$WG_PORT")" ]]; then
            WG_PORT="$((10#$WG_PORT))"
            break
        fi
        echo "Invalid or occupied UDP port; choose another."
    done
    python3 - "$WG_HOST" <<'PY_WG_HOST'
import re,sys
v=sys.argv[1].strip()
if not re.fullmatch(r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*",v):
    raise SystemExit("Invalid WireGuard hostname; enter a DNS name or IPv4 address")
PY_WG_HOST
}
prompt_webpanel_config() {
    echo ""
    log_step "Web Panel Configuration"
    echo ""

    while true; do
        read -r -p "Web Panel Port [8080]: " input_panel_port
        WEBPANEL_PORT="${input_panel_port:-8080}"

        if [[ "$WEBPANEL_PORT" =~ ^[0-9]+$ ]] \
            && (( 10#$WEBPANEL_PORT >= 1 )) \
            && (( 10#$WEBPANEL_PORT <= 65535 ))
        then
            if [[ "$WEBPANEL_PORT" == "80" || "$WEBPANEL_PORT" == "443" ]]; then
                log_warn "Ports 80 and 443 are reserved for domain HTTPS access."
                continue
            fi

            if [[ "$PROTOCOL" == "tcp" && "$WEBPANEL_PORT" == "$PORT" ]]; then
                log_warn "Web Panel Port conflicts with the OpenVPN TCP port ($PORT)."
                continue
            fi

            break
        fi

        log_warn "Invalid Web Panel port. Enter a number from 1 to 65535."
    done

    while true; do
        read -r -p "Subscription Port [8090]: " input_sub_port
        SUBSCRIPTION_PORT="${input_sub_port:-8090}"

        if [[ ! "$SUBSCRIPTION_PORT" =~ ^[0-9]+$ ]] \
            || (( 10#$SUBSCRIPTION_PORT < 1 )) \
            || (( 10#$SUBSCRIPTION_PORT > 65535 ))
        then
            log_warn "Invalid Subscription port. Enter a number from 1 to 65535."
            continue
        fi

        if [[ "$SUBSCRIPTION_PORT" == "$WEBPANEL_PORT" ]]; then
            log_warn "Subscription Port must be different from Web Panel Port."
            continue
        fi

        if [[ "$PROTOCOL" == "tcp" && "$SUBSCRIPTION_PORT" == "$PORT" ]]; then
            log_warn "Subscription Port conflicts with the OpenVPN TCP port ($PORT)."
            continue
        fi

        break
    done

    echo ""
    echo -e "${YELLOW}Required HTTPS domain for public panel access:${NC}"
    echo -e "${YELLOW}Point the DNS record to this server before installation.${NC}"

    while true; do
        read -r -p "Panel Domain (required for HTTPS): " PANEL_DOMAIN

        PANEL_DOMAIN="$(
            printf '%s' "$PANEL_DOMAIN" \
            | tr '[:upper:]' '[:lower:]' \
            | sed -E \
                -e 's|^https?://||' \
                -e 's|/.*$||' \
                -e 's|[[:space:]]||g'
        )"

        if [[ -z "$PANEL_DOMAIN" ]]; then
            log_warn "A public panel requires a valid TLS domain."
            continue
        fi

        if [[ "$PANEL_DOMAIN" =~ ^[a-z0-9.-]+$ ]] \
            && [[ "$PANEL_DOMAIN" == *.* ]] \
            && [[ "$PANEL_DOMAIN" != .* ]] \
            && [[ "$PANEL_DOMAIN" != *. ]]
        then
            if [[ "$SUBSCRIPTION_PORT" == "80" ]]; then
                log_warn "Subscription Port 80 cannot be used in HTTPS domain mode."
                continue
            fi

            SUBSCRIPTION_PUBLIC_HOST="$PANEL_DOMAIN"
            SUBSCRIPTION_SCHEME="https"
            break
        fi

        log_warn "Invalid domain. Example: panel.example.com"
    done

    echo ""
    echo -e "${YELLOW}Enter the web path where the panel should be installed:${NC}"
    echo -e "${YELLOW}(e.g. panel, admin, or leave empty for root)${NC}"

    read -r -p "Web Path (press Enter for root '/'): " WEB_PATH

    WEB_PATH="$(
        printf '%s' "$WEB_PATH" \
        | tr -d '[:space:]' \
        | sed \
            -e 's|^/||' \
            -e 's|/$||'
    )"

    echo ""
    while true; do
        read -r -p "Admin Username [admin]: " input_admin_user
        ADMIN_USER="${input_admin_user:-admin}"

        if [[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.@-]{1,64}$ ]]; then
            break
        fi

        log_warn "Invalid username. Use letters, numbers, dot, underscore, @ or dash."
    done

    while true; do
        read -r -s -p "Admin Password (12+ characters, Enter for random): " input_admin_pass
        echo ""

        ADMIN_PASS="${input_admin_pass:-}"
        [[ -n "$ADMIN_PASS" ]] || ADMIN_PASS="$(openssl rand -hex 18)"

        if [[ "$ADMIN_PASS" =~ [[:space:]] ]]; then
            log_warn "Password cannot contain whitespace."
            continue
        fi

        if [[ ${#ADMIN_PASS} -lt 12 || ${#ADMIN_PASS} -gt 72 || "${ADMIN_PASS,,}" == "${ADMIN_USER,,}" || "${ADMIN_PASS,,}" == "admin12345678" || "${ADMIN_PASS,,}" == "password1234" || "$ADMIN_PASS" == "123456789012" || "${ADMIN_PASS,,}" == "changeme1234" ]]; then
            log_warn "Use a unique 12–72 character password."
            continue
        fi

        break
    done

    log_info "Web Panel Port: $WEBPANEL_PORT"
    log_info "Subscription Port: $SUBSCRIPTION_PORT"

    if [[ -n "$PANEL_DOMAIN" ]]; then
        log_info "Panel Domain: $PANEL_DOMAIN"
        log_info "Subscription Host: $PANEL_DOMAIN"
    else
        log_info "Domain mode disabled; server IP will be used."
    fi

    log_info "Web Path set to: /$WEB_PATH"
    log_info "Admin Username: $ADMIN_USER"
}

create_irangate_directories() {
    log_info "Creating IranGate directory structure..."
    mkdir -p /opt/irangate/database
    mkdir -p /opt/irangate/database/clients
    mkdir -p /opt/irangate/database/backups
    mkdir -p /opt/irangate/database/history
    mkdir -p /opt/irangate/clients
    mkdir -p /opt/irangate/webpanel/frontend
    mkdir -p /opt/irangate/webpanel/devices
    mkdir -p /opt/irangate/webpanel/backups
    mkdir -p /opt/irangate/webpanel/templates
    mkdir -p /opt/irangate/traffic
    mkdir -p /var/log/irangate
    mkdir -p /var/log/openvpn
    mkdir -p /etc/irangate
    mkdir -p /etc/openvpn/server
    mkdir -p /etc/openvpn/client
    mkdir -p /etc/openvpn/client-templates
    chmod 700 /opt/irangate
    chmod 700 /etc/irangate
    chmod 755 /opt/irangate/clients
    chmod 755 /var/log/irangate
    chmod 755 /var/log/openvpn
    chmod 755 /etc/openvpn/client
    log_info "Directory structure created successfully"
}
install_dependencies() {
    log_info "Installing system dependencies..."
    if [[ "$os" = "debian" || "$os" = "ubuntu" ]]; then
        if ! apt-get update -qq; then
            log_error "Failed to update package list"
            exit 1
        fi
        if ! apt-get install -y -qq \
            wget curl openvpn easy-rsa openssl ca-certificates \
            iptables jq sqlite3 net-tools git build-essential \
            procps python3 python3-pip python3-venv python3-dev \
            nginx certbot python3-certbot-nginx htop nano vim tree supervisor rsync cron logrotate; then
            log_error "Failed to install system dependencies"
            exit 1
        fi
        # Verify critical packages
        if ! command -v openvpn &> /dev/null; then
            log_error "OpenVPN installation failed"
            exit 1
        fi
        if [[ ! -d "/usr/share/easy-rsa" ]]; then
            log_error "easy-rsa installation failed"
            exit 1
        fi
    elif [[ "$os" = "centos" ]]; then
        if ! dnf install -y epel-release; then
            log_error "Failed to install EPEL repository"
            exit 1
        fi
        if ! dnf install -y openvpn easy-rsa openssl ca-certificates tar \
            iptables jq sqlite net-tools git gcc make procps-ng \
            python3 python3-pip python3-devel nginx certbot logrotate; then
            log_error "Failed to install system dependencies"
            exit 1
        fi
        # Verify critical packages
        if ! command -v openvpn &> /dev/null; then
            log_error "OpenVPN installation failed"
            exit 1
        fi
        if [[ ! -d "/usr/share/easy-rsa/3" ]]; then
            log_error "easy-rsa installation failed"
            exit 1
        fi
    elif [[ "$os" = "fedora" ]]; then
        if ! dnf install -y openvpn easy-rsa openssl ca-certificates tar \
            iptables jq sqlite net-tools git gcc make procps-ng \
            python3 python3-pip python3-devel nginx certbot logrotate; then
            log_error "Failed to install system dependencies"
            exit 1
        fi
        # Verify critical packages
        if ! command -v openvpn &> /dev/null; then
            log_error "OpenVPN installation failed"
            exit 1
        fi
        if [[ ! -d "/usr/share/easy-rsa/3" ]]; then
            log_error "easy-rsa installation failed"
            exit 1
        fi
    fi
    log_info "System dependencies installed successfully"
    if [[ -f "$SCRIPT_DIR/pkg/ai/requirements.txt" ]]; then
        log_info "Installing additional Python dependencies..."
        pip3 install --user -r "$SCRIPT_DIR/pkg/ai/requirements.txt" 2>&1 | grep -v "WARNING" || log_warn "Additional dependencies installation had warnings (optional)"
    fi
}
install_golang() {
    local required_go_version="1.26.12"

    # Prefer the modern Go toolchain installed in /usr/local/go.
    if [[ -x /usr/local/go/bin/go ]]; then
        export PATH="/usr/local/go/bin:$PATH"
    fi

    if command -v go &> /dev/null; then
        local current_go_version

        current_go_version="$(
            go version |
            awk '{print $3}' |
            sed 's/^go//'
        )"

        if printf '%s\n%s\n' \
            "$required_go_version" \
            "$current_go_version" |
            sort -V -C
        then
            log_info "Go is already installed and compatible: go${current_go_version}"
            return
        fi

        log_warn "Installed Go go${current_go_version} is older than required go${required_go_version}; upgrading..."
    fi

    GO_VERSION="$required_go_version"
    local checksum archive
    case "$(uname -m)" in
        x86_64) GO_ARCH=amd64; checksum=625e6b3f7170876645a980a9c5813c1bba8b3182ba2d06f002b8dcbb599b9f1f ;;
        aarch64) GO_ARCH=arm64; checksum=f9d17b1a3568a74cf5ff519f43de64dd6b90460fb0fc875324b3df8aba991428 ;;
        *) log_error "Unsupported Go architecture"; exit 1 ;;
    esac
    archive="$(mktemp /tmp/surena-go.XXXXXXXX)"
    if ! wget -q -O "$archive" "https://go.dev/dl/go${GO_VERSION}.linux-${GO_ARCH}.tar.gz" ||
       ! printf '%s  %s\n' "$checksum" "$archive" | sha256sum -c --status; then
        rm -f "$archive"; log_error "Go download/checksum failed"; exit 1
    fi
    rm -rf /usr/local/go
    tar -C /usr/local -xzf "$archive"
    rm -f "$archive"
    export PATH="/usr/local/go/bin:$PATH"
    echo 'export PATH="/usr/local/go/bin:$PATH"' >> /etc/profile
    if command -v go &> /dev/null; then
        log_info "Go installed successfully: $(go version | cut -d ' ' -f 3)"
    else
        log_error "Failed to install Go"
        exit 1
    fi
}
validate_pki() {
    local pki_dir="/etc/openvpn/easy-rsa"
    local missing_files=()

    local required_files=(
        "$pki_dir/pki/ca.crt"
        "$pki_dir/pki/issued/server.crt"
        "$pki_dir/pki/private/server.key"
        "$pki_dir/pki/dh.pem"
        "$pki_dir/pki/tc.key"
    )

    for file in "${required_files[@]}"; do
        if [[ ! -f "$file" ]]; then
            missing_files+=("$file")
        fi
    done

    if [[ ${#missing_files[@]} -eq 0 ]]; then
        return 0
    else
        log_warn "PKI validation failed. Missing files:"
        for file in "${missing_files[@]}"; do
            log_warn "  - $file"
        done
        return 1
    fi
}

setup_pki() {
    local pki_dir="/etc/openvpn/easy-rsa"
    local backup_dir="/opt/irangate/database/backups/pki-$(date +%Y%m%d-%H%M%S)"

    # Check if easy-rsa is installed
    if [[ ! -d "/usr/share/easy-rsa" && ! -d "/usr/share/easy-rsa/3" ]]; then
        log_error "easy-rsa is not installed. Please install it first."
        exit 1
    fi

    # If PKI directory exists, validate it first
    if [[ -d "$pki_dir" ]]; then
        log_info "Existing PKI directory found, validating..."
        if validate_pki; then
            log_info "PKI validation successful, using existing PKI"
            # Create symlink even for existing PKI
            if [[ -f "$pki_dir/easyrsa" && ! -f "/usr/local/bin/easyrsa" ]]; then
                ln -sf "$pki_dir/easyrsa" /usr/local/bin/easyrsa
                log_info "easyrsa symlink created at /usr/local/bin/easyrsa"
            fi
            return 0
        else
            log_warn "PKI is incomplete or corrupted. Creating backup and rebuilding..."
            mkdir -p "$backup_dir"
            cp -r "$pki_dir" "$backup_dir/" 2>/dev/null || true
            log_info "Backup created at: $backup_dir"
            rm -rf "$pki_dir"
        fi
    fi

    # Setup Easy-RSA
    log_info "Setting up Easy-RSA PKI..."
    mkdir -p "$pki_dir"

    if [[ "$os" = "debian" || "$os" = "ubuntu" ]]; then
        if [[ -d "/usr/share/easy-rsa" ]]; then
            cp -r /usr/share/easy-rsa/* "$pki_dir/" 2>/dev/null || {
                log_error "Failed to copy easy-rsa files"
                exit 1
            }
        else
            log_error "easy-rsa not found at /usr/share/easy-rsa"
            exit 1
        fi
    elif [[ "$os" = "centos" || "$os" = "fedora" ]]; then
        if [[ -d "/usr/share/easy-rsa/3" ]]; then
            cp -r /usr/share/easy-rsa/3/* "$pki_dir/" 2>/dev/null || {
                log_error "Failed to copy easy-rsa files"
                exit 1
            }
        else
            log_error "easy-rsa not found at /usr/share/easy-rsa/3"
            exit 1
        fi
    fi

    cd "$pki_dir" || {
        log_error "Failed to change directory to $pki_dir"
        exit 1
    }

    # Initialize PKI
    log_info "Initializing PKI..."
    if ! ./easyrsa init-pki << EOF
EOF
    then
        log_error "Failed to initialize PKI"
        exit 1
    fi

    # Build CA
    log_info "Building Certificate Authority..."
    if ! ./easyrsa --batch build-ca nopass; then
        log_error "Failed to build CA certificate"
        exit 1
    fi

    # Generate DH parameters
    log_info "Generating DH parameters (this may take a few minutes)..."
    if ! ./easyrsa gen-dh; then
        log_error "Failed to generate DH parameters"
        exit 1
    fi

    # Build server certificate
    log_info "Building server certificate..."
    if ! ./easyrsa --batch build-server-full server nopass; then
        log_error "Failed to build server certificate"
        exit 1
    fi

    # Generate TLS crypt key
    log_info "Generating TLS crypt key..."
    if ! openvpn --genkey --secret "$pki_dir/pki/tc.key"; then
        log_error "Failed to generate TLS crypt key"
        exit 1
    fi

    # Validate PKI after setup
    if ! validate_pki; then
        log_error "PKI setup completed but validation failed"
        exit 1
    fi

    # Create symlink for easyrsa command so web panel can find it
    log_info "Creating easyrsa symlink for easy access..."
    if [[ -f "$pki_dir/easyrsa" && ! -f "/usr/local/bin/easyrsa" ]]; then
        ln -sf "$pki_dir/easyrsa" /usr/local/bin/easyrsa
        log_info "easyrsa symlink created at /usr/local/bin/easyrsa"
    elif [[ -f "/usr/local/bin/easyrsa" ]]; then
        log_info "easyrsa already exists at /usr/local/bin/easyrsa"
    fi

    log_info "PKI setup completed successfully"
}

install_openvpn_core() {
    log_step "Step 1/5: Installing OpenVPN Server Core..."

    if ! command -v openvpn &> /dev/null; then
        log_error "OpenVPN is not installed"
        exit 1
    fi

    mkdir -p /etc/openvpn/server
    mkdir -p /etc/openvpn/client
    mkdir -p /etc/openvpn/ccd
    mkdir -p /etc/openvpn/logs

    # IRANGATE_OPENVPN_LOGROTATE_V2
    cat >/etc/logrotate.d/irangate-openvpn <<'LOGROTATE'
/etc/openvpn/logs/openvpn.log {
    daily
    maxsize 20M
    rotate 7
    missingok
    notifempty
    compress
    copytruncate
    su root root
}
LOGROTATE

    chmod 0644 /etc/logrotate.d/irangate-openvpn

    setup_pki
    case "$DNS" in
        1) DNS1="8.8.8.8"; DNS2="8.8.4.4" ;;
        2) DNS1="1.1.1.1"; DNS2="1.0.0.1" ;;
        3) DNS1="208.67.222.222"; DNS2="208.67.220.220" ;;
        4) DNS1="9.9.9.9"; DNS2="149.112.112.112" ;;
        5)
            DNS_SERVERS=$(grep -E "^nameserver" /etc/resolv.conf | awk '{print $2}' | head -2)
            DNS1=$(echo "$DNS_SERVERS" | head -1)
            DNS2=$(echo "$DNS_SERVERS" | tail -1)
            [[ -z "$DNS2" ]] && DNS2="8.8.8.8"
            ;;
    esac
    log_info "Creating OpenVPN server configuration..."

    if [[ "$PROTOCOL" == "udp" ]]; then
        cat > /etc/openvpn/server.conf << EOF
port $PORT
proto $PROTOCOL
dev tun
ca /etc/openvpn/easy-rsa/pki/ca.crt
cert /etc/openvpn/easy-rsa/pki/issued/server.crt
key /etc/openvpn/easy-rsa/pki/private/server.key
dh /etc/openvpn/easy-rsa/pki/dh.pem
tls-crypt /etc/openvpn/easy-rsa/pki/tc.key
topology subnet
server 10.8.0.0 255.255.0.0
max-clients 8192
ifconfig-pool-persist /etc/openvpn/ipp.txt
push "redirect-gateway def1 bypass-dhcp"
push "dhcp-option DNS $DNS1"
push "dhcp-option DNS $DNS2"
client-config-dir /etc/openvpn/ccd
duplicate-cn
management 127.0.0.1 7505
keepalive 10 120
cipher AES-256-GCM
auth SHA256
user nobody
group $group_name
persist-key
persist-tun
status /etc/openvpn/openvpn-status.log
log-append /etc/openvpn/logs/openvpn.log
verb 3
explicit-exit-notify 1
EOF
    else
        cat > /etc/openvpn/server.conf << EOF
port $PORT
proto $PROTOCOL
dev tun
ca /etc/openvpn/easy-rsa/pki/ca.crt
cert /etc/openvpn/easy-rsa/pki/issued/server.crt
key /etc/openvpn/easy-rsa/pki/private/server.key
dh /etc/openvpn/easy-rsa/pki/dh.pem
tls-crypt /etc/openvpn/easy-rsa/pki/tc.key
topology subnet
server 10.8.0.0 255.255.0.0
max-clients 8192
ifconfig-pool-persist /etc/openvpn/ipp.txt
push "redirect-gateway def1 bypass-dhcp"
push "dhcp-option DNS $DNS1"
push "dhcp-option DNS $DNS2"
client-config-dir /etc/openvpn/ccd
duplicate-cn
management 127.0.0.1 7505
keepalive 10 120
cipher AES-256-GCM
auth SHA256
user nobody
group $group_name
persist-key
persist-tun
status /etc/openvpn/openvpn-status.log
log-append /etc/openvpn/logs/openvpn.log
verb 3
EOF
    fi
    log_info "Validating PKI certificates..."
    if ! validate_pki; then
        log_error "PKI validation failed. Cannot proceed with OpenVPN setup."
        exit 1
    fi
    log_info "All PKI certificates validated successfully"

    log_info "Testing OpenVPN configuration..."
    if openvpn --config /etc/openvpn/server.conf --test-crypto > /tmp/openvpn-test.log 2>&1; then
        log_info "OpenVPN configuration test passed"
    else
        log_error "OpenVPN configuration test failed!"
        log_error "Configuration errors:"
        cat /tmp/openvpn-test.log | tail -20 || true
        log_warn "Attempting to continue anyway..."
    fi

    log_info "Setting certificate file permissions..."
    chmod 644 /etc/openvpn/easy-rsa/pki/ca.crt 2>/dev/null || true
    chmod 644 /etc/openvpn/easy-rsa/pki/issued/server.crt 2>/dev/null || true
    chmod 600 /etc/openvpn/easy-rsa/pki/private/server.key 2>/dev/null || true
    chmod 644 /etc/openvpn/easy-rsa/pki/dh.pem 2>/dev/null || true
    chmod 600 /etc/openvpn/easy-rsa/pki/tc.key 2>/dev/null || true
    chmod o+x /etc/openvpn/easy-rsa/ 2>/dev/null || true
    log_info "Configuring IP forwarding..."
    echo 'net.ipv4.ip_forward=1' | tee /etc/sysctl.d/99-openvpn-forward.conf > /dev/null
    if sysctl -p /etc/sysctl.d/99-openvpn-forward.conf > /dev/null 2>&1 || sysctl -p > /dev/null 2>&1; then
        if ! sysctl -n net.ipv4.ip_forward | grep -q "1"; then
            log_error "Failed to enable IP forwarding"
            exit 1
        fi
        log_info "IP forwarding verified: $(sysctl -n net.ipv4.ip_forward)"
    else
        log_error "Failed to apply IP forwarding configuration"
        exit 1
    fi
    if command -v getenforce &> /dev/null && [[ "$(getenforce)" == "Enforcing" ]]; then
        log_info "Configuring SELinux for OpenVPN..."
        if command -v setsebool &> /dev/null; then
            setsebool -P domain_can_mmap_files 1 2>/dev/null || true
        fi
        if command -v semanage &> /dev/null; then
            semanage port -a -t openvpn_port_t -p $PROTOCOL $PORT 2>/dev/null || \
            semanage port -m -t openvpn_port_t -p $PROTOCOL $PORT 2>/dev/null || true
        fi
        log_info "SELinux configuration completed"
    fi
    log_info "Configuring firewall rules..."
    NAT_INTERFACE=$(ip route | grep default | awk '{print $5}' | head -1)
    if [[ -z "$NAT_INTERFACE" ]]; then
        NAT_INTERFACE=$(ip route show | grep -E "^default" | awk '{print $5}' | head -1)
    fi
    cat > /etc/systemd/system/openvpn-iptables.service << EOF
[Unit]
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/sbin/iptables -t nat -A POSTROUTING -s 10.8.0.0/16 ! -d 10.8.0.0/16 -o $NAT_INTERFACE -j MASQUERADE
ExecStart=/usr/sbin/iptables -I INPUT -p $PROTOCOL --dport $PORT -j ACCEPT
ExecStart=/usr/sbin/iptables -I FORWARD -s 10.8.0.0/16 -j ACCEPT
ExecStart=/usr/sbin/iptables -I FORWARD -m state --state RELATED,ESTABLISHED -j ACCEPT
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable openvpn-iptables.service
    if ! systemctl start openvpn-iptables.service; then
        log_error "Failed to start openvpn-iptables service"
        exit 1
    fi
    sleep 2
    if ! systemctl is-active --quiet openvpn-iptables.service; then
        log_error "openvpn-iptables service is not running"
        systemctl status openvpn-iptables.service --no-pager -l
        exit 1
    fi
    log_info "IPTables service started successfully"

    log_info "Testing OpenVPN configuration..."
    if timeout 5 openvpn --config /etc/openvpn/server.conf --test-crypto > /tmp/openvpn-test.log 2>&1; then
        log_info "OpenVPN configuration test passed"
    else
        local test_status=$?
        log_warn "OpenVPN --test-crypto completed with status: $test_status"
        if grep -q "Options error" /tmp/openvpn-test.log; then
            log_error "OpenVPN configuration has errors:"
            cat /tmp/openvpn-test.log | grep -i "error" | head -10
            exit 1
        else
            log_info "Configuration syntax appears valid"
        fi
    fi

    cat > /etc/systemd/system/openvpn@server.service << EOF
[Unit]
Description=OpenVPN connection to %i
Documentation=man:openvpn(8)
After=network-online.target
Wants=network-online.target
[Service]
Type=notify
PrivateTmp=true
WorkingDirectory=/etc/openvpn
ExecStart=/usr/sbin/openvpn --config /etc/openvpn/server.conf
CapabilityBoundingSet=CAP_IPC_LOCK CAP_NET_ADMIN CAP_NET_RAW CAP_SETGID CAP_SETUID CAP_SYS_CHROOT CAP_DAC_OVERRIDE CAP_SETPCAP CAP_NET_BIND_SERVICE
LimitNPROC=10
DeviceAllow=/dev/null rw
DeviceAllow=/dev/net/tun rw
ProtectSystem=true
ProtectHome=true
KillMode=process
RestartSec=5s
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload

    systemctl stop openvpn@server 2>/dev/null || true
    ensure_openvpn_privileged_port_capability
    # Legacy connection guard disabled; PostgreSQL enforcer is authoritative
    systemctl enable openvpn@server
    log_info "Starting OpenVPN service..."
    if ! systemctl start openvpn@server; then
        log_error "Failed to start openvpn@server service"
        log_warn "Checking service status..."
        systemctl status openvpn@server.service --no-pager -l || true

        log_warn "Checking OpenVPN logs..."
        if [[ -f "/etc/openvpn/logs/openvpn.log" ]]; then
            log_warn "OpenVPN log file contents:"
            tail -30 /etc/openvpn/logs/openvpn.log || true
        fi

        log_warn "Checking journalctl logs..."
        journalctl -u openvpn@server.service --no-pager -n 30 || true

        log_warn "Checking for common configuration issues..."
        if ! grep -q "^ca " /etc/openvpn/server.conf; then
            log_error "Missing 'ca' directive in server.conf"
        fi
        if ! grep -q "^cert " /etc/openvpn/server.conf; then
            log_error "Missing 'cert' directive in server.conf"
        fi
        if ! grep -q "^key " /etc/openvpn/server.conf; then
            log_error "Missing 'key' directive in server.conf"
        fi

        log_warn "OpenVPN service failed to start. Continuing installation, but please check the logs manually."
        log_warn "You can try starting manually with: openvpn --config /etc/openvpn/server.conf"
    else
        sleep 3
        if ! systemctl is-active --quiet openvpn@server; then
            log_warn "OpenVPN service started but is not currently active"
            systemctl status openvpn@server.service --no-pager -l || true
            if [[ -f "/etc/openvpn/logs/openvpn.log" ]]; then
                log_warn "Recent OpenVPN log entries:"
                tail -20 /etc/openvpn/logs/openvpn.log || true
            fi
        else
            log_info "OpenVPN service is running successfully"
        fi
    fi
    log_info "Creating first client: $CLIENT_NAME"
    cd /etc/openvpn/easy-rsa || {
        log_error "Failed to change directory to /etc/openvpn/easy-rsa"
        exit 1
    }
    if [[ ! -f "pki/issued/${CLIENT_NAME}.crt" ]]; then
        log_info "Generating client certificate for $CLIENT_NAME..."
        if ! ./easyrsa --batch build-client-full "$CLIENT_NAME" nopass; then
            log_error "Failed to generate client certificate"
            exit 1
        fi
        # Verify client certificate was created
        if [[ ! -f "pki/issued/${CLIENT_NAME}.crt" ]]; then
            log_error "Client certificate file was not created"
            exit 1
        fi
        if [[ ! -f "pki/private/${CLIENT_NAME}.key" ]]; then
            log_error "Client key file was not created"
            exit 1
        fi
        # Read certificate files with error checking
        local ca_crt=$(cat pki/ca.crt 2>/dev/null)
        local client_crt=$(cat pki/issued/${CLIENT_NAME}.crt 2>/dev/null)
        local client_key=$(cat pki/private/${CLIENT_NAME}.key 2>/dev/null)
        local tc_key=$(cat pki/tc.key 2>/dev/null)

        if [[ -z "$ca_crt" ]]; then
            log_error "Failed to read CA certificate"
            exit 1
        fi
        if [[ -z "$client_crt" ]]; then
            log_error "Failed to read client certificate"
            exit 1
        fi
        if [[ -z "$client_key" ]]; then
            log_error "Failed to read client key"
            exit 1
        fi
        if [[ -z "$tc_key" ]]; then
            log_error "Failed to read TLS crypt key"
            exit 1
        fi

        cat > /opt/irangate/clients/${CLIENT_NAME}.ovpn << CLIENT_EOF
client
dev tun
proto $PROTOCOL
remote $SERVER_IP $PORT
resolv-retry infinite
nobind
persist-key
persist-tun
remote-cert-tls server
cipher AES-256-GCM
auth SHA256
verb 3
<ca>
$ca_crt
</ca>
<cert>
$client_crt
</cert>
<key>
$client_key
</key>
<tls-crypt>
$tc_key
</tls-crypt>
CLIENT_EOF

        if [[ ! -f "/opt/irangate/clients/${CLIENT_NAME}.ovpn" ]]; then
            log_error "Failed to create client configuration file"
            exit 1
        fi

        chmod 644 /opt/irangate/clients/${CLIENT_NAME}.ovpn
        log_info "Client configuration saved to: /opt/irangate/clients/${CLIENT_NAME}.ovpn"
    else
        log_info "Client certificate for $CLIENT_NAME already exists, skipping..."
    fi
    cat > /opt/irangate/database/settings.json << EOF
{
  "server_ip": "$SERVER_IP",
  "server_port": $PORT,
  "protocol": "$PROTOCOL",
  "install_date": "$(date -Iseconds)",
  "version": "3.0.0",
  "backup_path": "/opt/irangate/database/backups/",
  "client_dir": "/opt/irangate/clients"
}
EOF
    chmod 600 /opt/irangate/database/settings.json
    if [[ ! -f /etc/irangate/traffic_config.json ]]; then
        cat > /etc/irangate/traffic_config.json << EOF
{
  "data_dir": "/opt/irangate/traffic",
  "collection_interval_seconds": 20,
  "retention_days": 90,
  "status_log_path": "/etc/openvpn/openvpn-status.log",
  "enable_quota_tracking": true,
  "alert_threshold_percent": 80.0,
  "rollup_interval_hours": 1,
  "batch_size": 100,
  "max_concurrent_writes": 10
}
EOF
        chmod 644 /etc/irangate/traffic_config.json
        log_info "Traffic config initialized"
    fi
    touch /etc/openvpn/openvpn-status.log
    chmod 644 /etc/openvpn/openvpn-status.log
    chown nobody:$group_name /etc/openvpn/openvpn-status.log
    log_info "OpenVPN Server Core installed and configured successfully"
}
install_irangate_cli() {
    log_step "Step 2/5: Installing SURENA CLI..."
    cd "$SCRIPT_DIR" || {
        log_error "Failed to change directory to $SCRIPT_DIR"
        exit 1
    }
    export PATH="/usr/local/go/bin:$PATH"

    # Check if go.mod exists
    if [[ ! -f "go.mod" ]]; then
        log_error "go.mod not found in $SCRIPT_DIR"
        log_error "Please ensure you're running the installer from the correct directory"
        exit 1
    fi

    # Verify Go is working
    if ! command -v go &> /dev/null; then
        log_error "Go is not in PATH. Trying to source /etc/profile..."
        source /etc/profile 2>/dev/null || true
        export PATH="/usr/local/go/bin:$PATH"
        if ! command -v go &> /dev/null; then
            log_error "Go is still not available. Please check Go installation."
            exit 1
        fi
    fi

    log_info "Using Go: $(go version)"

    # Set Go proxy if needed (for environments with restricted internet)
    export GOPROXY=${GOPROXY:-https://proxy.golang.org,direct}
    export GOSUMDB=${GOSUMDB:-sum.golang.org}

    log_info "Go environment: GOPROXY=$GOPROXY, GOSUMDB=$GOSUMDB"

    log_info "Downloading Go dependencies..."
    log_info "Go version: $(go version 2>&1 || echo 'unknown')"
    log_info "GOPROXY: $GOPROXY"

    # Try downloading with better error handling
    log_info "Running go mod download..."
    local download_output
    local download_status
    if download_output=$(go mod download 2>&1); then
        download_status=0
    else
        download_status=$?
    fi

    if [[ $download_status -eq 0 ]]; then
        log_info "Go dependencies downloaded successfully"
        # Check for warnings in output
        if echo "$download_output" | grep -qi "WARNING\|ERROR"; then
            log_warn "Some warnings during dependency download:"
            echo "$download_output" | grep -i "WARNING\|ERROR" | head -10 || true
        fi
    else
        log_warn "go mod download returned non-zero status, checking output..."
        log_info "Download output:"
        echo "$download_output" | grep -v "^go:" || echo "$download_output"

        # Check for common issues
        log_info "Checking network connectivity to Go proxy..."
        if ! curl -s --connect-timeout 5 https://proxy.golang.org > /dev/null 2>&1; then
            log_warn "Cannot reach Go proxy. Trying direct mode..."
            export GOPROXY=direct
            log_info "Retrying with GOPROXY=direct..."
            if download_output=$(go mod download 2>&1); then
                download_status=0
            else
                download_status=$?
            fi
        fi

        # Retry without rewriting the reviewed dependency manifest.
        log_info "Retrying locked Go dependency download..."
        if download_output=$(go mod download 2>&1); then
            download_status=0
        else
            download_status=$?
        fi

        if [[ $download_status -ne 0 ]]; then
            log_error "Failed to download Go dependencies after retries"
            log_error "Last output:"
            echo "$download_output" | grep -v "^go:" || echo "$download_output"
            log_error "Please check:"
            log_error "  1. Internet connectivity"
            log_error "  2. Go proxy accessibility"
            log_error "  3. go.mod file integrity"
            exit 1
        else
            log_info "Go dependencies resolved after retry"
        fi
    fi
    # Check if main.go exists
    if [[ ! -f "$SCRIPT_DIR/main.go" ]]; then
        log_error "main.go not found in $SCRIPT_DIR"
        exit 1
    fi

    go mod verify || { log_error "CLI dependency verification failed"; exit 1; }
    log_info "Building IranGate CLI..."
    if go build -mod=readonly -o /usr/local/bin/irangate ./main.go 2>&1; then
        chmod +x /usr/local/bin/irangate
        if [[ ! -f /usr/local/bin/irangate ]]; then
            log_error "irangate binary was not created at /usr/local/bin/irangate"
            exit 1
        fi
        log_info "IranGate CLI installed successfully at /usr/local/bin/irangate"
        # Verify the binary works
        if /usr/local/bin/irangate version &> /dev/null; then
            log_info "CLI verification successful"
            /usr/local/bin/irangate version
        else
            log_warn "irangate binary exists but version command failed"
        fi
        # Ensure /usr/local/bin is in PATH for current session
        if [[ ":$PATH:" != *":/usr/local/bin:"* ]]; then
            export PATH="$PATH:/usr/local/bin"
            log_info "Added /usr/local/bin to PATH for current session"
        fi
    else
        log_error "Failed to build IranGate CLI"
        log_error "Please check Go installation and source code"
        exit 1
    fi
}
install_webpanel() {
    log_step "Step 3/5: Installing IranGate Web Panel..."
    if [[ -d "$SCRIPT_DIR/webpanel/backend" ]]; then
        log_info "Building Web Panel backend..."
        cd "$SCRIPT_DIR/webpanel/backend" || {
            log_error "Failed to change directory to $SCRIPT_DIR/webpanel/backend"
            exit 1
        }
        export PATH="/usr/local/go/bin:$PATH"

        # Check if go.mod exists
        if [[ ! -f "go.mod" ]]; then
            log_error "Reviewed backend go.mod missing"; exit 1
        fi

        log_info "Downloading Go dependencies..."
        go mod download || { log_error "Backend dependency download failed"; exit 1; }
        go mod verify || { log_error "Backend dependency verification failed"; exit 1; }

        log_info "Building webpanel binary..."
        if go build -mod=readonly -o /usr/local/bin/irangate-webpanel . 2>&1; then
            chmod +x /usr/local/bin/irangate-webpanel
            log_info "Web Panel backend built successfully"
        else
            log_error "Failed to build Web Panel backend"
            exit 1
        fi
    else
        log_error "Web Panel backend directory not found"
        exit 1
    fi
    if [[ -d "$SCRIPT_DIR/webpanel/frontend" ]]; then
        log_info "Copying frontend files..."
        cp -r "$SCRIPT_DIR/webpanel/frontend"/* /opt/irangate/webpanel/frontend/ 2>/dev/null || true
    fi
    log_info "Creating Web Panel environment configuration..."

    local jwt_secret=""

    if [[ -f /etc/irangate/webpanel.env ]]; then
        jwt_secret="$(sed -n 's/^JWT_SECRET=//p' /etc/irangate/webpanel.env | head -n1)"
    fi

    if [[ ${#jwt_secret} -lt 32 || "$jwt_secret" == "your-secret-key-change-this-in-production" ]]; then
        jwt_secret="$(openssl rand -hex 32)"
    fi

    cat > /etc/irangate/webpanel.env << EOF
WEBPANEL_PORT=$WEBPANEL_PORT
SUBSCRIPTION_PORT=$SUBSCRIPTION_PORT
SUBSCRIPTION_PUBLIC_HOST=$SUBSCRIPTION_PUBLIC_HOST
SUBSCRIPTION_SCHEME=$SUBSCRIPTION_SCHEME
PANEL_DOMAIN=$PANEL_DOMAIN
WEBPANEL_BASEPATH=/$WEB_PATH
WEBPANEL_STATIC_DIR=/opt/irangate/webpanel/frontend
WEBPANEL_ADMIN_USER=$ADMIN_USER
WEBPANEL_ADMIN_EMAIL=admin@irangate.local
JWT_SECRET=$jwt_secret
EOF
    chmod 600 /etc/irangate/webpanel.env
    ensure_backup_encryption_passphrase

    log_info "Synchronizing Web Panel admin credentials with admin database..."

    WEBPANEL_ADMIN_USER="$ADMIN_USER" \
    WEBPANEL_ADMIN_PASS="$ADMIN_PASS" \
    IRANGATE_DATA_DIR="/opt/irangate" \
        /usr/local/bin/irangate-webpanel \
        --sync-admin-from-env

    log_info "Web Panel admin database synchronized successfully"

    log_info "Creating Web Panel systemd service..."
    cat > /etc/systemd/system/irangate-webpanel.service << EOF
[Unit]
Description=IranGate Web Panel
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
EnvironmentFile=/etc/irangate/webpanel.env
ExecStart=/usr/local/bin/irangate-webpanel
User=root
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable irangate-webpanel
    if ! systemctl start irangate-webpanel; then
        log_error "Failed to start irangate-webpanel service"
        log_warn "Checking service status..."
        systemctl status irangate-webpanel.service --no-pager -l || true
        log_warn "Checking logs..."
        journalctl -u irangate-webpanel.service --no-pager -n 20 || true
        log_warn "Web Panel service failed to start. Continuing installation, but please check the logs manually."
    else
        sleep 3
        if ! systemctl is-active --quiet irangate-webpanel; then
            log_warn "Web Panel service started but is not currently active"
            systemctl status irangate-webpanel.service --no-pager -l || true
        else
            log_info "Web Panel service is running successfully"
        fi
    fi
    if [[ ! -f /etc/irangate/traffic_config.json ]]; then
        cat > /etc/irangate/traffic_config.json << EOF
{
  "data_dir": "/opt/irangate/traffic",
  "collection_interval_seconds": 20,
  "retention_days": 90,
  "status_log_path": "/etc/openvpn/openvpn-status.log",
  "enable_quota_tracking": true,
  "alert_threshold_percent": 80.0,
  "rollup_interval_hours": 1,
  "batch_size": 100,
  "max_concurrent_writes": 10
}
EOF
        chmod 644 /etc/irangate/traffic_config.json
    fi
    log_info "IranGate Web Panel installed successfully"
}

ensure_backup_encryption_passphrase() {
    local path=/etc/irangate/backup-encryption.passphrase
    if [[ ! -e "$path" && ! -L "$path" ]]; then
        ( umask 077; set -o noclobber; openssl rand -hex 32 > "$path" )
    fi
    [[ -f "$path" && ! -L "$path" && "$(stat -c '%u:%a' "$path")" == "0:600" ]] || {
        log_error "Backup passphrase must be a root-owned regular file with mode 0600"
        return 1
    }
    log_info "Preserve the backup password separately: $path (root only)"
}

configure_webpanel_access() {
    log_info "Configuring Web Panel and Subscription public access..."

    mkdir -p \
        /etc/nginx/conf.d \
        /var/www/certbot \
        /etc/letsencrypt/renewal-hooks/deploy

    rm -f \
        /etc/nginx/conf.d/irangate-subscription.conf \
        /etc/nginx/conf.d/irangate-panel-domain.conf

    systemctl enable --now nginx

    if [[ -n "$PANEL_DOMAIN" ]]; then
        log_info "Checking DNS resolution for $PANEL_DOMAIN..."

        if ! getent ahosts "$PANEL_DOMAIN" >/dev/null 2>&1; then
            log_error "Domain does not resolve: $PANEL_DOMAIN"
            log_error "Point the domain DNS record to this server and run the installer again."
            return 1
        fi

        log_info "Domain DNS resolution is available."

        cat > /etc/nginx/conf.d/irangate-panel-domain.conf <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name ${PANEL_DOMAIN};

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}
EOF

        nginx -t
        systemctl reload nginx

        CERT_DIR="/etc/letsencrypt/live/${PANEL_DOMAIN}"

        if [[ ! -s "$CERT_DIR/fullchain.pem" || ! -s "$CERT_DIR/privkey.pem" ]] || ! openssl x509 -in "$CERT_DIR/fullchain.pem" -checkend 86400 -noout >/dev/null; then
            log_info "Requesting Let's Encrypt certificate for $PANEL_DOMAIN..."

            certbot certonly \
                --non-interactive \
                --agree-tos \
                --register-unsafely-without-email \
                --preferred-challenges http \
                --webroot \
                --webroot-path /var/www/certbot \
                -d "$PANEL_DOMAIN"
        else
            log_info "Existing certificate found for $PANEL_DOMAIN; reusing it."
        fi

        if [[ ! -s "$CERT_DIR/fullchain.pem" || ! -s "$CERT_DIR/privkey.pem" ]]; then
            log_error "Certificate files were not created."
            return 1
        fi

        openssl x509 -in "$CERT_DIR/fullchain.pem" -checkhost "$PANEL_DOMAIN" -checkend 0 -noout >/dev/null || return 1
        cat > /etc/nginx/conf.d/irangate-panel-domain.conf <<EOF
map \$http_upgrade \$surena_connection_upgrade {
    default upgrade;
    '' close;
}
server {
    listen 80;
    listen [::]:80;
    server_name ${PANEL_DOMAIN};

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 301 https://\$host\$request_uri;
    }
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name ${PANEL_DOMAIN};

    # Match the WebPanel Backup v2 upload limit.
    client_max_body_size 512m;

    ssl_certificate ${CERT_DIR}/fullchain.pem;
    ssl_certificate_key ${CERT_DIR}/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:${WEBPANEL_PORT};
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$surena_connection_upgrade;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;

        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Host \$host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    }
}
EOF

        if [[ "$SUBSCRIPTION_PORT" != "443" ]]; then
            cat >> /etc/nginx/conf.d/irangate-panel-domain.conf <<EOF

server {
    listen ${SUBSCRIPTION_PORT} ssl;
    listen [::]:${SUBSCRIPTION_PORT} ssl;
    server_name ${PANEL_DOMAIN};

    ssl_certificate ${CERT_DIR}/fullchain.pem;
    ssl_certificate_key ${CERT_DIR}/privkey.pem;

    location /sub/ {
        proxy_pass http://127.0.0.1:${WEBPANEL_PORT}/sub/;
        proxy_http_version 1.1;

        proxy_set_header Host \$host:\$server_port;
        proxy_set_header X-Forwarded-Host \$host:\$server_port;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    }

    location / {
        return 404;
    }
}
EOF
        fi

        cat > /etc/letsencrypt/renewal-hooks/deploy/irangate-nginx-reload.sh <<'EOF'
#!/bin/sh
nginx -t && systemctl reload nginx
EOF

        chmod 0755 \
            /etc/letsencrypt/renewal-hooks/deploy/irangate-nginx-reload.sh

    else
        # Fresh, dedicated local-only install: disable only the distribution
        # default site link, not other administrator-managed sites.
        if [[ -L /etc/nginx/sites-enabled/default && "$(readlink -f /etc/nginx/sites-enabled/default)" == /etc/nginx/sites-available/default ]]; then
            unlink /etc/nginx/sites-enabled/default
        fi
        cat > /etc/nginx/conf.d/irangate-subscription.conf <<EOF
server {
    # Offline installation without trusted certificates is local-only.
    listen 127.0.0.1:${SUBSCRIPTION_PORT};
    server_name _;

    location /sub/ {
        proxy_pass http://127.0.0.1:${WEBPANEL_PORT}/sub/;
        proxy_http_version 1.1;

        proxy_set_header Host \$host:${SUBSCRIPTION_PORT};
        proxy_set_header X-Forwarded-Host \$host:${SUBSCRIPTION_PORT};
        proxy_set_header X-Forwarded-Proto http;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    }

    location / {
        return 404;
    }
}
EOF
    fi

    # NetStyle v32 subscription-page layer (assets + nginx injection).
    bash "$SCRIPT_DIR/scripts/install-subscription-ui.sh" --no-reload || return 1

    nginx -t
    systemctl reload nginx

    if command -v ufw >/dev/null 2>&1 \
        && ufw status 2>/dev/null | grep -q '^Status: active'
    then
        if [[ -n "$PANEL_DOMAIN" ]]; then
            ufw allow 80/tcp >/dev/null
            ufw allow 443/tcp >/dev/null

            if [[ "$SUBSCRIPTION_PORT" != "443" ]]; then
                ufw allow "${SUBSCRIPTION_PORT}/tcp" >/dev/null
            fi
        else
            log_info "No public panel or subscription firewall rule in local-only mode."
        fi
    fi

    if [[ -n "$PANEL_DOMAIN" ]]; then
        curl --noproxy "*" --resolve "$PANEL_DOMAIN:443:127.0.0.1" -fsS --max-time 15 "https://$PANEL_DOMAIN/api/health" >/dev/null || { log_error "Trusted HTTPS panel health check failed"; return 1; }
    fi
    python3 -I "$SCRIPT_DIR/scripts/check-master-web-access.py" || return 1
    log_info "Web Panel and Subscription access configured successfully."
}

install_master_postgres_stack() {
    log_info "Installing IranGate PostgreSQL traffic stack..."

    local deploy_dir="$SCRIPT_DIR/deploy/master"
    local db_env_file="/etc/irangate-db.env"
    local db_name="irangate"
    local db_user="irangate"
    local db_password=""
    local fresh_schema=0

    if [[ ! -d "$deploy_dir" ]]; then
        log_error "Master deploy directory not found: $deploy_dir"
        return 1
    fi

    if [[ ! -f "$deploy_dir/postgres/schema.sql" ]]; then
        log_error "PostgreSQL schema not found"
        return 1
    fi

    log_info "Installing PostgreSQL and Python PostgreSQL driver..."

    DEBIAN_FRONTEND=noninteractive apt-get install -y \
        postgresql \
        postgresql-contrib \
        python3-psycopg2

    systemctl enable postgresql >/dev/null 2>&1 || true
    systemctl start postgresql

    mkdir -p \
        /opt/irangate/traffic \
        /opt/irangate/traffic/daily

    mkdir -p /etc/irangate

    if [[ -f "$db_env_file" ]]; then
        db_password="$(
            sed -n 's/^IRANGATE_DB_PASSWORD=//p' \
            "$db_env_file" \
            | head -n1
        )"
    fi

    if [[ -z "$db_password" ]]; then
        db_password="$(openssl rand -hex 32)"
    fi

    log_info "Creating/updating PostgreSQL role..."

    if ! runuser -u postgres -- \
        psql -tAc \
        "SELECT 1 FROM pg_roles WHERE rolname='$db_user'" \
        | grep -q 1
    then
        runuser -u postgres -- \
            psql \
            -v ON_ERROR_STOP=1 \
            -c "CREATE ROLE $db_user LOGIN PASSWORD '$db_password';"
    else
        runuser -u postgres -- \
            psql \
            -v ON_ERROR_STOP=1 \
            -c "ALTER ROLE $db_user WITH LOGIN PASSWORD '$db_password';"
    fi

    log_info "Creating PostgreSQL database if required..."

    if ! runuser -u postgres -- \
        psql -tAc \
        "SELECT 1 FROM pg_database WHERE datname='$db_name'" \
        | grep -q 1
    then
        runuser -u postgres -- \
            createdb \
            -O "$db_user" \
            "$db_name"
    fi

    log_info "Normalizing PostgreSQL public schema ownership..."

    (
        cd /tmp

        runuser -u postgres -- \
            psql \
            -d "$db_name" \
            -v ON_ERROR_STOP=1 \
            -c "ALTER SCHEMA public OWNER TO $db_user;"
    )

    cat > "$db_env_file" <<EOF
IRANGATE_DB_HOST=127.0.0.1
IRANGATE_DB_PORT=5432
IRANGATE_DB_NAME=$db_name
IRANGATE_DB_USER=$db_user
IRANGATE_DB_PASSWORD=$db_password
IRANGATE_DB_DSN=postgresql://$db_user:$db_password@127.0.0.1:5432/$db_name
EOF

    chmod 600 "$db_env_file"

    log_info "Applying PostgreSQL schema..."

    if ! PGPASSWORD="$db_password" \
        psql \
        -h 127.0.0.1 \
        -p 5432 \
        -U "$db_user" \
        -d "$db_name" \
        -tAc \
        "SELECT to_regclass('public.clients')" \
        | grep -q clients
    then
        PGPASSWORD="$db_password" \
            psql \
            -v ON_ERROR_STOP=1 \
            --single-transaction \
            -h 127.0.0.1 \
            -p 5432 \
            -U "$db_user" \
            -d "$db_name" \
            -f "$deploy_dir/postgres/schema.sql"
        fresh_schema=1
    else
        log_info "PostgreSQL schema already exists; skipping initial schema import"
    fi

    log_info "Installing master runtime scripts..."

    for script in "$deploy_dir"/scripts/*.py; do
        install -m 0755 \
            "$script" \
            "/usr/local/bin/$(basename "$script")"
    done

    # Existing populated installations must use the backup-verified upgrader.
    # A fresh schema contains no history, so migration is safe before timers.
    if (( fresh_schema )); then
        python3 -I /usr/local/bin/irangate-pg-hourly-audit.py --apply || return 1
        # Provision dormant UUID schema only. No node is activated here.
        PGPASSWORD="$db_password" psql -v ON_ERROR_STOP=1 --single-transaction \
            -h 127.0.0.1 -p 5432 -U "$db_user" -d "$db_name" \
            -f "$SCRIPT_DIR/scripts/node-uuid-persistent-lab.sql" || return 1
    else
        log_info "Existing schema retained; use safe code upgrade for hourly audit activation"
    fi

    log_info "Installing Backup v2 command runtimes..."

    install -m 0755 \
        "$deploy_dir/scripts/irangate-backup-v2-export.py" \
        /usr/local/bin/irangate-backup-v2-export

    install -m 0755 \
        "$deploy_dir/scripts/irangate-backup-v2-import.py" \
        /usr/local/bin/irangate-backup-v2-import

    for runtime in \
        /usr/local/bin/irangate-backup-v2-export \
        /usr/local/bin/irangate-backup-v2-import
    do
        if [[ ! -x "$runtime" ]]; then
            log_error "Required Backup v2 runtime is missing: $runtime"
            return 1
        fi
    done

    log_info "Initializing Backup v2 runtime state..."

    install -d -m 0700 \
        /opt/irangate/backups/v2

    install -d -m 0755 \
        /opt/irangate/traffic \
        /opt/irangate/webpanel

    if [[ ! -s /opt/irangate/webpanel/nodes.json ]]; then
        cat > /opt/irangate/webpanel/nodes.json <<'IRANGATE_NODES_JSON_EOF'
{
  "nodes": []
}
IRANGATE_NODES_JSON_EOF

        chmod 0600 \
            /opt/irangate/webpanel/nodes.json
    fi

    if [[ ! -s /opt/irangate/traffic/cumulative_totals.json ]]; then
        printf '%s\n' '[]' \
            > /opt/irangate/traffic/cumulative_totals.json

        chmod 0644 \
            /opt/irangate/traffic/cumulative_totals.json
    fi

    if ! python3 - <<'IRANGATE_RUNTIME_JSON_CHECK'
import json
from pathlib import Path

paths = [
    Path("/opt/irangate/webpanel/nodes.json"),
    Path("/opt/irangate/traffic/cumulative_totals.json"),
]

for path in paths:
    with path.open(
        "r",
        encoding="utf-8",
    ) as handle:
        json.load(handle)
IRANGATE_RUNTIME_JSON_CHECK
    then
        log_error "Backup v2 runtime JSON initialization failed"
        return 1
    fi

    log_info "Ensuring OpenVPN CRL exists..."

    crl_file="/etc/openvpn/easy-rsa/pki/crl.pem"
    easyrsa_dir="/etc/openvpn/easy-rsa"

    if [[ ! -s "$crl_file" ]]; then
        if [[ ! -x "$easyrsa_dir/easyrsa" ]]; then
            log_error "EasyRSA runtime missing; cannot generate CRL"
            return 1
        fi

        if ! (
            cd "$easyrsa_dir"
            EASYRSA_CRL_DAYS=180 ./easyrsa gen-crl
        ); then
            log_error "Failed to generate OpenVPN CRL"
            return 1
        fi
    fi

    if ! openssl crl \
        -in "$crl_file" \
        -noout \
        >/dev/null 2>&1
    then
        log_error "OpenVPN CRL validation failed"
        return 1
    fi

    log_info "Installing master systemd units..."

    for unit in "$deploy_dir"/systemd/*.service; do
        install -m 0644 \
            "$unit" \
            "/etc/systemd/system/$(basename "$unit")"
    done

    for unit in "$deploy_dir"/systemd/*.timer; do
        install -m 0644 \
            "$unit" \
            "/etc/systemd/system/$(basename "$unit")"
    done

    log_info "Removing legacy traffic enforcement hooks..."

    systemctl disable --now \
        irangate-connection-guard.service \
        >/dev/null 2>&1 || true

    systemctl disable --now \
        irangate-quota-enforcer.timer \
        >/dev/null 2>&1 || true

    systemctl stop \
        irangate-quota-enforcer.service \
        >/dev/null 2>&1 || true

    if [[ -f /etc/openvpn/server.conf ]]; then
        sed -i \
            '\|^client-connect /usr/local/bin/irangate-client-connect-guard$|d' \
            /etc/openvpn/server.conf
    fi

    rm -f \
        /usr/local/bin/irangate-connection-guard \
        /usr/local/bin/irangate-client-connect-guard

    log_info "Installing persistent OpenVPN quota and node ACL guard..."

    mkdir -p \
        /etc/openvpn/blocked-clients \
        /etc/openvpn/node-denied-clients

    cat > /etc/openvpn/irangate-client-connect.sh <<'MASTER_NODE_GUARD_EOF'
#!/bin/sh
CN="$common_name"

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
MASTER_NODE_GUARD_EOF

    chmod 0755 \
        /etc/openvpn/irangate-client-connect.sh

    if [[ -f /etc/openvpn/server.conf ]]; then
        if ! grep -qF \
            'client-connect /etc/openvpn/irangate-client-connect.sh' \
            /etc/openvpn/server.conf && ! grep -qF \
            'client-connect "/usr/local/bin/irangate-openvpn-accounting-hook.py connect ' \
            /etc/openvpn/server.conf; then

            printf '%s\n' \
                'client-connect /etc/openvpn/irangate-client-connect.sh' \
                >> /etc/openvpn/server.conf
        fi
    fi

    systemctl daemon-reload

    log_info "Restarting OpenVPN after legacy hook cleanup..."

    if systemctl is-active --quiet openvpn@server; then
        systemctl restart openvpn@server
    fi

    log_info "Running initial PostgreSQL client metadata sync..."

    if ! /usr/local/bin/irangate-pg-sync-clients.py; then
        log_error "Initial PostgreSQL client sync failed"
        return 1
    fi

    log_info "Initial PostgreSQL client metadata sync completed"

    # New databases only. Never baseline or restart a populated installation
    # automatically for V7 activation. The normal migration guards remain.
    if (( fresh_schema )); then
        log_info "Initializing empty OpenVPN accounting and enabling durable final counters..."
        /usr/local/bin/irangate-local-status-snapshot.py || return 1
        /usr/local/bin/irangate-pg-usage-tick.py --apply --initialize-empty-local-v5 || return 1
        python3 -I "$SCRIPT_DIR/scripts/enable-openvpn-final-accounting.py" --apply || return 1
        test -f /var/lib/surena-openvpn-accounting/enabled || return 1
        log_info "Fresh OpenVPN V7 accounting enabled"
    else
        log_info "Existing OpenVPN accounting retained; use backup-verified maintenance activation"
    fi

    log_info "Enabling PostgreSQL traffic timers..."

    systemctl enable --now \
        irangate-node-usage-sync.timer

    systemctl enable --now \
        irangate-pg-usage-tick.timer

    systemctl enable --now \
        irangate-pg-enforcer.timer

    systemctl enable --now \
        irangate-pg-sync-clients.timer

    # Script/unit files already installed by the deploy/master globs above.
    systemctl enable --now \
        irangate-audit-retention.timer

    log_info "PostgreSQL traffic stack installed successfully"
}



install_panel_manager() {
    log_info "Installing SURENA panel management command..."

    local manager_source="$SCRIPT_DIR/scripts/ovp-panel"

    if [[ ! -f "$manager_source" ]]; then
        log_error "ovp-panel source not found: $manager_source"
        return 1
    fi

    install \
        -m 0755 \
        "$manager_source" \
        /usr/local/bin/ovp-panel

    # New public command; keep ovp-panel for existing scripts and deployments.
    ln -sfn /usr/local/bin/ovp-panel /usr/local/bin/netspoof-panel
    ln -sfn /usr/local/bin/ovp-panel /usr/local/bin/surena-panel

    mkdir -p /etc/irangate

    printf '%s\n' \
        "$SCRIPT_DIR" \
        > /etc/irangate/source_dir

    chmod 600 /etc/irangate/source_dir

    if ! command -v ovp-panel >/dev/null 2>&1; then
        log_error "ovp-panel command installation failed"
        return 1
    fi

    log_info "ovp-panel installed successfully"
}


fix_openvpn_runtime() {
    log_info "Applying OpenVPN runtime compatibility fixes..."

    local unit_file="/etc/systemd/system/openvpn@server.service"
    local legacy_dropin="/etc/systemd/system/openvpn@server.service.d/cap-net-bind.conf"

    # Remove legacy capability drop-ins.
    # The main unit contains the complete tested capability set.
    if [[ -f "$legacy_dropin" ]]; then
        log_warn "Removing legacy OpenVPN capability drop-in..."
        rm -f "$legacy_dropin"
    fi

    # Patch the main OpenVPN systemd unit with the full tested capability set.
    if [[ -f "$unit_file" ]]; then
        python3 - <<'PY_CAPS'
from pathlib import Path
import re

path = Path("/etc/systemd/system/openvpn@server.service")
text = path.read_text()

full_caps = (
    "CAP_IPC_LOCK "
    "CAP_NET_ADMIN "
    "CAP_NET_RAW "
    "CAP_SETGID "
    "CAP_SETUID "
    "CAP_SYS_CHROOT "
    "CAP_DAC_OVERRIDE "
    "CAP_SETPCAP "
    "CAP_NET_BIND_SERVICE"
)

new_text, count = re.subn(
    r"(?m)^CapabilityBoundingSet=.*$",
    f"CapabilityBoundingSet={full_caps}",
    text,
)

if count == 0:
    raise SystemExit(
        "CapabilityBoundingSet not found in OpenVPN systemd unit"
    )

path.write_text(new_text)
PY_CAPS
    else
        log_error "OpenVPN systemd unit not found: $unit_file"
        return 1
    fi

    # client-connect scripts require script-security 2.
    if [[ -f /etc/openvpn/server.conf ]]; then
        if grep -qE '^client-connect[[:space:]]+' /etc/openvpn/server.conf; then
            if ! grep -qE '^script-security[[:space:]]+2([[:space:]]|$)' \
                /etc/openvpn/server.conf; then

                sed -i \
                    '/^client-connect[[:space:]]/i script-security 2' \
                    /etc/openvpn/server.conf
            fi
        fi
    fi

    systemctl daemon-reload
    systemctl reset-failed openvpn@server.service \
        >/dev/null 2>&1 || true

    if ! systemctl restart openvpn@server.service; then
        log_error "OpenVPN failed to restart"

        journalctl \
            -u openvpn@server.service \
            --no-pager \
            -n 100 || true

        tail -n 100 \
            /etc/openvpn/logs/openvpn.log \
            2>/dev/null || true

        return 1
    fi

    sleep 3

    if ! systemctl is-active --quiet openvpn@server.service; then
        log_error "OpenVPN is not active after compatibility fixes"

        systemctl status \
            openvpn@server.service \
            --no-pager \
            -l || true

        tail -n 100 \
            /etc/openvpn/logs/openvpn.log \
            2>/dev/null || true

        return 1
    fi

    if ! grep -q \
        "Initialization Sequence Completed" \
        /etc/openvpn/logs/openvpn.log 2>/dev/null; then

        log_warn "OpenVPN is active but initialization marker was not found in log"
    fi

    log_info "OpenVPN runtime compatibility fixes applied successfully"
}


test_services() {
    log_step "Step 4/5: Testing all services..."
    echo ""
    local all_ok=true
    echo -e "${CYAN}Testing OpenVPN service...${NC}"
    if systemctl is-active --quiet openvpn@server; then
        echo -e "${GREEN}✓${NC} OpenVPN: ${GREEN}ACTIVE${NC}"
    else
        echo -e "${RED}✗${NC} OpenVPN: ${RED}INACTIVE${NC}"
        all_ok=false
    fi
    echo -e "${CYAN}Testing SURENA CLI...${NC}"
    if /usr/local/bin/irangate version &> /dev/null; then
        echo -e "${GREEN}✓${NC} SURENA CLI: ${GREEN}WORKING${NC}"
        /usr/local/bin/irangate version | head -1
    else
        echo -e "${RED}✗${NC} SURENA CLI: ${RED}NOT WORKING${NC}"
        all_ok=false
    fi
    echo -e "${CYAN}Testing Web Panel service...${NC}"
    if systemctl is-active --quiet irangate-webpanel; then
        echo -e "${GREEN}✓${NC} Web Panel: ${GREEN}ACTIVE${NC}"
        if curl -s -f -o /dev/null http://127.0.0.1:$WEBPANEL_PORT/; then
            echo -e "${GREEN}✓${NC} Web Panel HTTP: ${GREEN}RESPONDING${NC}"
        else
            echo -e "${YELLOW}⚠${NC} Web Panel HTTP: ${YELLOW}NOT RESPONDING (may need a moment)${NC}"
        fi
    else
        echo -e "${RED}✗${NC} Web Panel: ${RED}INACTIVE${NC}"
        all_ok=false
    fi
    if command -v nginx &> /dev/null; then
        echo -e "${CYAN}Testing Nginx...${NC}"
        if systemctl is-active --quiet nginx; then
            echo -e "${GREEN}✓${NC} Nginx: ${GREEN}ACTIVE${NC}"
        else
            echo -e "${YELLOW}⚠${NC} Nginx: ${YELLOW}INACTIVE (optional)${NC}"
        fi
    fi
    echo ""
    if [[ "$all_ok" == true ]]; then
        log_info "All core services are running properly!"
        return 0
    else
        log_warn "Some services are not running. Please check the logs."
        return 1
    fi
}
show_final_summary() {
    log_step "Step 5/5: Installation Complete!"
    echo ""
    echo -e "${GREEN}╔══════════════════════════════════════════════════════════════════════════════╗${NC}"
    echo -e "${GREEN}║                    ${CYAN}🎉 Installation Successful! 🎉${GREEN}                    ║${NC}"
    echo -e "${GREEN}╚══════════════════════════════════════════════════════════════════════════════╝${NC}"
    echo ""
    local server_ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    server_ip=${server_ip:-127.0.0.1}
    echo -e "${CYAN}═══════════════════════════════════════════════════════════════════════════════${NC}"
    echo -e "${CYAN}                         📋 Installation Summary${NC}"
    echo -e "${CYAN}═══════════════════════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${YELLOW}OpenVPN Server:${NC}"
    echo -e "  ${GREEN}✓${NC} Server IP/Domain: ${CYAN}$SERVER_IP${NC}"
    echo -e "  ${GREEN}✓${NC} Protocol: ${CYAN}$PROTOCOL${NC}"
    echo -e "  ${GREEN}✓${NC} Port: ${CYAN}$PORT${NC}"
    echo -e "  ${GREEN}✓${NC} Status: $(systemctl is-active openvpn@server)"
    echo ""
    echo -e "${YELLOW}Web Panel:${NC}"

    local clean_web_path="${WEB_PATH#/}"
    clean_web_path="${clean_web_path%/}"

    local panel_url=""

    if [[ -n "$PANEL_DOMAIN" ]]; then
        if [[ -n "$clean_web_path" ]]; then
            panel_url="https://$PANEL_DOMAIN/$clean_web_path/"
        else
            panel_url="https://$PANEL_DOMAIN/"
        fi
    else
        if [[ -n "$clean_web_path" ]]; then
            panel_url="http://127.0.0.1:$WEBPANEL_PORT/$clean_web_path/"
        else
            panel_url="http://127.0.0.1:$WEBPANEL_PORT/"
        fi
    fi

    echo -e "  ${GREEN}✓${NC} URL: ${CYAN}${panel_url}${NC}"
    echo -e "  ${GREEN}✓${NC} Admin Username: ${CYAN}$ADMIN_USER${NC}"
    echo -e "  ${GREEN}✓${NC} Admin Password: ${CYAN}$ADMIN_PASS${NC}"
    echo -e "  ${GREEN}✓${NC} Status: $(systemctl is-active irangate-webpanel)"
    echo ""
    echo -e "${YELLOW}Subscription Service:${NC}"

    if [[ -n "$PANEL_DOMAIN" ]]; then
        if [[ "$SUBSCRIPTION_PORT" == "443" ]]; then
            echo -e "  ${GREEN}✓${NC} Base URL: ${CYAN}https://$PANEL_DOMAIN/sub/TOKEN${NC}"
        else
            echo -e "  ${GREEN}✓${NC} Base URL: ${CYAN}https://$PANEL_DOMAIN:$SUBSCRIPTION_PORT/sub/TOKEN${NC}"
        fi
    else
        echo -e "  ${GREEN}✓${NC} Base URL: ${CYAN}http://127.0.0.1:$SUBSCRIPTION_PORT/sub/TOKEN${NC}"
    fi

    echo ""
    echo -e "${YELLOW}First Client:${NC}"
    echo -e "  ${GREEN}✓${NC} Name: ${CYAN}$CLIENT_NAME${NC}"
    echo -e "  ${GREEN}✓${NC} Config File: ${CYAN}/opt/irangate/clients/${CLIENT_NAME}.ovpn${NC}"
    echo ""
    echo -e "${CYAN}═══════════════════════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${MAGENTA}🚀 Quick Access Commands:${NC}"
    echo ""
    echo -e "  ${YELLOW}1.${NC} Access CLI Menu:"
    echo -e "     ${GREEN}irangate${NC} ${YELLOW}or${NC} ${GREEN}/usr/local/bin/irangate${NC}"
    echo ""
    echo -e "  ${YELLOW}2.${NC} Check CLI version:"
    echo -e "     ${GREEN}irangate version${NC} ${YELLOW}or${NC} ${GREEN}/usr/local/bin/irangate version${NC}"
    echo -e "     ${YELLOW}Note:${NC} If 'command not found', use full path or run: ${GREEN}export PATH=\$PATH:/usr/local/bin${NC}"
    echo ""
    echo -e "  ${YELLOW}3.${NC} Manage clients:"
    echo -e "     ${GREEN}irangate client list${NC}"
    echo ""
    echo -e "  ${YELLOW}4.${NC} Check service status:"
    echo -e "     ${GREEN}systemctl status irangate-webpanel${NC}"
    echo -e "     ${GREEN}systemctl status openvpn@server${NC}"
    echo ""
    echo -e "  ${YELLOW}5.${NC} View logs:"
    echo -e "     ${GREEN}journalctl -u irangate-webpanel -f${NC}"
    echo ""
    echo -e "${CYAN}═══════════════════════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${GREEN}Installation log saved to: /var/log/irangate-install.log${NC}"
    echo ""
    echo -e "${GREEN}Thank you for using SURENA VPN Management System!${NC}"
    echo -e "${GREEN}Documentation: see repository README.md${NC}"
    echo ""
}

# IRANGATE_MAINTENANCE_GUARDS_INSTALL_V1
install_maintenance_guards() {
    local installer="$SCRIPT_DIR/deploy/master/scripts/irangate-install-maintenance-guards"

    log_info "Installing IranGate backup/log maintenance guards..."

    # GitHub snapshot pushes can drop the exec bit; invoke via bash.
    if [[ ! -f "$installer" ]]; then
        log_error "Maintenance guard installer not found: $installer"
        return 1
    fi

    if ! bash "$installer"; then
        log_error "Failed to install IranGate maintenance guards"
        return 1
    fi

    local timer=""

    for timer in \
        irangate-retention-cleanup.timer \
        irangate-syslog-guard.timer
    do
        if ! systemctl is-enabled --quiet "$timer"; then
            log_error "Maintenance timer is not enabled: $timer"
            return 1
        fi

        if ! systemctl is-active --quiet "$timer"; then
            log_error "Maintenance timer is not active: $timer"
            return 1
        fi
    done

    log_info "IranGate maintenance guards installed successfully"
}

apply_panel_extras_if_available() {
    if [[ -f "$SCRIPT_DIR/scripts/apply-panel-extras.sh" ]]; then
        log_info "Applying panel extras: Outbounds, Proxy, Backup wrappers..."
        bash "$SCRIPT_DIR/scripts/apply-panel-extras.sh" --restart || log_warn "Panel extras apply had warnings"
    fi
}

main() {
    local readiness_revision=""
    check_root
    if (( $# )); then
        if [[ "$#" != 2 || "$1" != --readiness ]]; then
            echo "Usage: install.sh [--readiness COMMIT_SHA]" >&2
            return 2
        fi
        readiness_revision="$2"
        source "$SCRIPT_DIR/scripts/fresh-install-release.sh"
        verify_readiness_git_source "$SCRIPT_DIR" "$readiness_revision"
        check_fresh_install_paths /etc/irangate/webpanel.env /etc/irangate-db.env /etc/irangate-node-agent.env \
            /etc/openvpn/server.conf /etc/openvpn/server/server.conf /etc/openvpn/easy-rsa/pki/ca.crt \
            /opt/surena-releases/CURRENT /opt/surena-releases/MENU_CHANNEL
    fi
    display_banner
    touch "$LOG_FILE"
    chmod 644 "$LOG_FILE"
    log_info "=== IranGate Complete Installation Started ==="
    log_info "Log file: $LOG_FILE"
    echo ""
    if [[ -e /etc/surena-node-uuid-persistent-lab.json || -L /etc/surena-node-uuid-persistent-lab.json ]]; then
        log_error "Active UUID accounting requires the safe code upgrader, not a fresh installation"
        exit 1
    fi
    check_system
    check_tun
    prompt_server_ip
    prompt_openvpn_config
    prompt_webpanel_config
    prompt_wireguard_config
    echo ""
    log_info "Starting installation process..."
    echo ""
    sleep 2
    create_irangate_directories
    install_dependencies
    install_golang
    export GOTOOLCHAIN=go1.26.12
    [[ "$(go env GOVERSION)" == go1.26.12 ]] || { log_error "Patched Go compiler unavailable"; exit 1; }
    install_openvpn_core
    install_irangate_cli
    install_webpanel
    configure_webpanel_access
    install_master_postgres_stack
    install_maintenance_guards

    # IRANGATE_UNIFIED_EXTRAS_INSTALL
    log_info "Installing IKEv2, outbound routing and unified Backup v2 extras..."

    if ! bash "$SCRIPT_DIR/scripts/apply-panel-extras.sh" --skip-build; then
        log_error "Failed to install IranGate unified extras"
        exit 1
    fi
    bash "$SCRIPT_DIR/scripts/install-wireguard-master.sh" --host "$WG_HOST" --port "$WG_PORT"
    install_panel_manager
    fix_openvpn_runtime

    if ! test_services; then
        if [[ -n "$readiness_revision" ]]; then
            log_error "Master runtime did not pass installation checks"
            return 1
        fi
        log_warn "Installation completed with service warnings"
    fi

    if [[ -n "$readiness_revision" ]]; then
        check_readiness_master_runtime "$WEBPANEL_PORT"
        register_readiness_master "$readiness_revision"
        log_info "READINESS_MASTER_INSTALLED=$readiness_revision"
    fi
    show_final_summary
    log_info "=== Installation Completed ==="
}
main "$@"
