#!/usr/bin/env python3
"""Safely upgrade an existing SURENA node without reinstalling OpenVPN/PKI.

Default mode is a read-only preflight.  ``--apply`` upgrades the PKI helpers,
Agent and Control API, enforces a strong NODE_TOKEN and a Master allowlist,
and installs the production accounting hook/spool.  Activating accounting for
new OpenVPN sessions changes server.conf and therefore requires the explicit
maintenance-window flags ``--activate-accounting --restart-openvpn``.
"""
import argparse
import fcntl
import ipaddress
import os
import pwd
import re
import secrets
import shutil
import ssl
import stat
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
AGENT = "irangate-node-agent.service"
CONTROL = "irangate-node-control.service"
OPENVPN = "openvpn-server@server.service"
ENV_FILE = Path("/etc/irangate-node-agent.env")
SERVER_CONF = Path("/etc/openvpn/server/server.conf")
NAT_SCRIPT = Path("/usr/local/bin/irangate-node-nat")
NODE_NETWORK = "10.88.0.0"
NODE_CIDR = "10.88.0.0/16"
NODE_MAX_CLIENTS = 4096
ACCOUNTING_DIR = Path("/var/lib/surena-node-accounting")
ACCOUNTING_HOOK = Path("/usr/local/sbin/irangate-node-accounting-hook.py")
TOKEN_RE = re.compile(r"[A-Za-z0-9._~:+/=-]{32,512}\Z")
FILES = {
    Path("/usr/local/sbin/irangate-node-pki-compat"): None,
    Path("/usr/local/bin/irangate-node-client"): "CLIENT_TOOL_EOF",
    Path("/usr/local/sbin/irangate-node-restore-v1"): "NODE_RESTORE_HELPER_EOF",
    Path("/opt/irangate-node-agent/agent.py"): "AGENT_PY_EOF",
    Path("/opt/irangate-node-agent/node_control_server.py"): "CONTROL_PY_EOF",
    ACCOUNTING_HOOK: "ACCOUNTING_HOOK_FILE",
}
# Helpers added by newer installers may legitimately be absent on a legacy
# node; --apply installs them and rollback removes files that were absent.
# Agent/Control, env, server.conf and the running services remain mandatory.
OPTIONAL_EXISTING = {
    ACCOUNTING_HOOK,
    Path("/usr/local/sbin/irangate-node-pki-compat"),
    Path("/usr/local/bin/irangate-node-client"),
    Path("/usr/local/sbin/irangate-node-restore-v1"),
}


def run(*args, **kw):
    subprocess.run([str(x) for x in args], check=True, timeout=180, **kw)


def payloads():
    source = (ROOT / "install-node.sh").read_text()
    result = {}
    for target, tag in FILES.items():
        if tag == "ACCOUNTING_HOOK_FILE":
            result[target] = (ROOT / "accounting-hook.py").read_text()
        elif tag:
            start = "<<'" + tag + "'\n"
            end = "\n" + tag + "\n"
            if source.count(start) != 1:
                raise RuntimeError("Ambiguous installer payload " + tag)
            result[target] = source.split(start, 1)[1].split(end, 1)[0] + "\n"
        else:
            result[target] = (ROOT / "easyrsa-compat.py").read_text()
        if target.suffix == ".py" or tag != "CLIENT_TOOL_EOF":
            compile(result[target], str(target), "exec")
    return result


def parse_env(path=ENV_FILE):
    values = {}
    if not path.is_file() or path.is_symlink():
        raise RuntimeError("Missing or unsafe node env file: " + str(path))
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = (value[1:-1].replace("\\$", "\0").replace("\\`", "\1")
                     .replace('\\"', '"').replace("\\\\", "\\")
                     .replace("\0", "$").replace("\1", "`"))
        elif len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def render_env(values):
    order = [
        "NODE_TOKEN", "NODE_PUBLIC_HOST", "NODE_OVPN_PORT", "NODE_OVPN_PROTO",
        "NODE_LOCATION", "NODE_NAME", "NODE_AGENT_PORT", "NODE_CONTROL_PORT",
        "NODE_OPENVPN_LISTEN_PORT", "NODE_MASTER_ALLOWLIST", "NODE_BIND_HOST",
        "NODE_TLS_MODE", "NODE_TLS_CERT_FILE", "NODE_TLS_KEY_FILE",
        "NODE_TLS_CLIENT_CA_FILE",
    ]
    lines = []
    seen = set()
    for key in order + sorted(values):
        if key in seen or key not in values:
            continue
        value = str(values[key])
        if "\n" in value or "\r" in value:
            raise RuntimeError("Invalid newline in env value " + key)
        if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", value):
            rendered = value
        else:
            rendered = '"' + (value.replace("\\", "\\\\").replace('"', '\\"')
                              .replace("$", "\\$").replace("`", "\\`")) + '"'
        lines.append(key + "=" + rendered)
        seen.add(key)
    return "\n".join(lines) + "\n"


def valid_token(token):
    return isinstance(token, str) and len(token.encode()) >= 32 and bool(TOKEN_RE.fullmatch(token))


def validate_allowlist(value):
    items = [item.strip() for item in str(value or "").split(",") if item.strip()]
    if not items:
        raise RuntimeError(
            "Master allowlist is required; pass --master-allowlist <IP/CIDR,...> "
            "or --allow-loopback-only for a loopback tunnel"
        )
    for item in items:
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise RuntimeError("Invalid Master allowlist entry") from exc
        if network.prefixlen == 0:
            raise RuntimeError("Master allowlist must not be 0.0.0.0/0 or ::/0")
    return ",".join(items)


def validate_security_env(values):
    if not valid_token(values.get("NODE_TOKEN", "")):
        raise RuntimeError(
            "Existing NODE_TOKEN is empty/short/invalid; coordinate a Master "
            "token rotation and pass --rotate-token or --token-file"
        )
    allowlist = values.get("NODE_MASTER_ALLOWLIST") or values.get("NODE_ALLOWED_MASTER_IPS") or ""
    values["NODE_MASTER_ALLOWLIST"] = validate_allowlist(allowlist)
    bind = values.get("NODE_BIND_HOST") or "0.0.0.0"
    try:
        ipaddress.ip_address(bind)
    except ValueError as exc:
        raise RuntimeError("NODE_BIND_HOST must be an IP literal") from exc
    values["NODE_BIND_HOST"] = bind
    allowlist_networks = [ipaddress.ip_network(item.strip(), strict=False)
                          for item in values["NODE_MASTER_ALLOWLIST"].split(",") if item.strip()]
    if ipaddress.ip_address(bind).version == 4 and any(n.version == 6 for n in allowlist_networks):
        raise RuntimeError("IPv6 Master allowlist requires an IPv6 NODE_BIND_HOST (for example ::)")
    mode = (values.get("NODE_TLS_MODE") or "off").strip().lower()
    if mode not in ("off", "required"):
        raise RuntimeError("NODE_TLS_MODE must be off or required")
    values["NODE_TLS_MODE"] = mode
    cert = values.get("NODE_TLS_CERT_FILE", "")
    key = values.get("NODE_TLS_KEY_FILE", "")
    client_ca = values.get("NODE_TLS_CLIENT_CA_FILE", "")
    if mode == "required":
        if not cert or not key or not Path(cert).is_file() or not Path(key).is_file():
            raise RuntimeError("TLS required but certificate/key is missing")
        if stat.S_IMODE(Path(key).stat().st_mode) & 0o027:
            raise RuntimeError("TLS private key permissions are too open")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        if client_ca:
            if not Path(client_ca).is_file():
                raise RuntimeError("TLS client CA is missing")
            context.load_verify_locations(cafile=client_ca)
    elif cert or key or client_ca:
        raise RuntimeError("TLS files are configured but NODE_TLS_MODE is off")
    return values


def widen_node_server_conf(text):
    """Widen the node 10.88.0.0 pool to /16 topology subnet, max-clients
    4096.  Server-side only; client configs/credentials are untouched and a
    custom network/mask is returned unchanged."""
    lines = text.splitlines()

    def fields(line):
        stripped = line.strip()
        return [] if not stripped or stripped.startswith(("#", ";")) else stripped.split()

    server = [i for i, line in enumerate(lines)
              if len(fields(line)) >= 3 and fields(line)[0] == "server"
              and fields(line)[1] == NODE_NETWORK]
    if not server:
        return text
    if len(server) > 1:
        raise RuntimeError("Duplicate server 10.88.0.0 directives; refusing to guess")
    at = server[0]
    if fields(lines[at])[2] not in ("255.255.255.0", "255.255.0.0"):
        return text
    has_topology = any(fields(line)[:1] == ["topology"] for line in lines)
    has_max = any(fields(line)[:1] == ["max-clients"] for line in lines)
    out = []
    seen_topology = seen_max = False
    for i, line in enumerate(lines):
        directive = fields(line)[:1]
        if directive == ["topology"]:
            if seen_topology:
                continue
            seen_topology = True
            out.append("topology subnet")
        elif directive == ["max-clients"]:
            if seen_max:
                continue
            seen_max = True
            try:
                current = int(fields(line)[1])
            except (IndexError, ValueError) as exc:
                raise RuntimeError(f"Invalid max-clients directive: {line!r}") from exc
            out.append(f"max-clients {max(current, NODE_MAX_CLIENTS)}")
        elif i == at:
            if not has_topology:
                out.append("topology subnet")
            # Drop any legacy pool range: it would keep capping the pool.
            out.append(f"server {NODE_NETWORK} 255.255.0.0")
            if not has_max:
                out.append(f"max-clients {NODE_MAX_CLIENTS}")
        else:
            out.append(line)
    result = "\n".join(out)
    return result + "\n" if result else result


def capacity_is_widened(text):
    return widen_node_server_conf(text) == text and any(
        line.split()[:2] == ["server", NODE_NETWORK]
        for line in text.splitlines() if line.strip()
    )


def widen_nat_script(text):
    return re.sub(r'(?m)^(VPN_NET=["\'])10\.88\.0\.0/24(["\'])$',
                  r"\g<1>" + NODE_CIDR + r"\g<2>", text)


def sanitize_ipp(text):
    """Preserve valid /16 pool-persist entries (existing clients keep their
    virtual IPs); drop outside/reserved/malformed/duplicate rows."""
    network = ipaddress.ip_network(NODE_CIDR)
    reserved = {network.network_address, network.network_address + 1,
                network.broadcast_address}
    kept, names, addresses = [], set(), set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            kept.append(line)
            continue
        name, sep, raw_ip = stripped.partition(",")
        name = name.strip()
        try:
            address = ipaddress.IPv4Address(raw_ip.strip())
        except ValueError:
            continue
        if (not sep or not name or name in names or address in addresses
                or address not in network or address in reserved):
            continue
        names.add(name)
        addresses.add(address)
        kept.append(line)
    result = "\n".join(kept)
    return result + "\n" if result else result


def ipp_path_from_conf(text):
    for line in text.splitlines():
        fields = line.strip().split()
        if len(fields) >= 2 and fields[0] == "ifconfig-pool-persist":
            path = Path(fields[1].strip('"'))
            return path if path.is_absolute() else SERVER_CONF.parent / path
    return None


def accounting_server_conf(text):
    """Return server.conf with production hooks, refusing custom hooks."""
    text = widen_node_server_conf(text)
    lines = text.splitlines()
    kept = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            kept.append(line)
            continue
        fields = stripped.split(None, 1)
        directive = fields[0]
        value = fields[1].strip().strip('"') if len(fields) > 1 else ""
        if directive in ("client-connect", "client-disconnect"):
            allowed = {
                "/etc/openvpn/irangate-client-connect.sh",
                str(ACCOUNTING_HOOK) + " connect",
                str(ACCOUNTING_HOOK) + " disconnect",
            }
            if value not in allowed:
                raise RuntimeError("Existing custom OpenVPN hook requires manual integration")
            continue
        if directive in ("status", "status-version", "script-security"):
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    kept.extend([
        "",
        "status-version 3",
        # Legacy configs omit the interval (OpenVPN default 60s), which the
        # Agent correctly rejects as stale after 30s. Match fresh installs.
        "status /etc/openvpn/openvpn-status.log 10",
        "script-security 2",
        f'client-connect "{ACCOUNTING_HOOK} connect"',
        f'client-disconnect "{ACCOUNTING_HOOK} disconnect"',
        "",
    ])
    return "\n".join(kept)


def accounting_is_active(text):
    return (
        f'client-connect "{ACCOUNTING_HOOK} connect"' in text
        and f'client-disconnect "{ACCOUNTING_HOOK} disconnect"' in text
    )


def install(path, content, mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".node-update-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            os.fchmod(out.fileno(), mode)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def ensure_accounting_spool():
    nobody = pwd.getpwnam("nobody")
    nogroup = pwd.getpwnam("nobody").pw_gid
    try:
        import grp
        nogroup = grp.getgrnam("nogroup").gr_gid
    except (ImportError, KeyError):
        pass
    ACCOUNTING_DIR.mkdir(parents=True, exist_ok=True)
    os.chown(ACCOUNTING_DIR, 0, nogroup)
    os.chmod(ACCOUNTING_DIR, 0o711)
    for name in ("starts", "finals", "done", "quarantine"):
        path = ACCOUNTING_DIR / name
        path.mkdir(exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError("Unsafe accounting spool directory")
        os.chown(path, nobody.pw_uid, nogroup)
        os.chmod(path, 0o700)
    identity = ACCOUNTING_DIR / "installation-id"
    if not identity.exists():
        install(identity, secrets.token_hex(16) + "\n", 0o600)
    value = identity.read_text().strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise RuntimeError("Invalid existing node installation identity")
    os.chown(identity, nobody.pw_uid, nogroup)
    os.chmod(identity, 0o600)
    return value


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--master-allowlist", default="")
    ap.add_argument("--allow-loopback-only", action="store_true")
    ap.add_argument("--bind-host", default="")
    ap.add_argument("--rotate-token", action="store_true",
                    help="Generate a new strong token; update Master with the printed value")
    ap.add_argument("--token-file", default="",
                    help="Root-only file containing the coordinated new token")
    ap.add_argument("--activate-accounting", action="store_true")
    ap.add_argument("--restart-openvpn", action="store_true")
    args = ap.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("Root required")
    if args.activate_accounting != args.restart_openvpn:
        raise SystemExit("--activate-accounting and --restart-openvpn must be used together")
    if args.rotate_token and args.token_file:
        raise SystemExit("Use only one of --rotate-token and --token-file")

    data = payloads()
    for path in data:
        if path.is_symlink() or (path not in OPTIONAL_EXISTING and not path.is_file()):
            raise RuntimeError("Missing or unsafe existing node runtime: " + str(path))
    if not SERVER_CONF.is_file() or SERVER_CONF.is_symlink():
        raise RuntimeError("Missing or unsafe OpenVPN server.conf")
    env = parse_env()
    generated_token = ""
    if args.rotate_token:
        generated_token = secrets.token_hex(32)
        env["NODE_TOKEN"] = generated_token
    elif args.token_file:
        token_path = Path(args.token_file)
        info = token_path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise RuntimeError("--token-file must be a root-only regular file (0600)")
        env["NODE_TOKEN"] = token_path.read_text().strip()
    if args.master_allowlist:
        env["NODE_MASTER_ALLOWLIST"] = args.master_allowlist
    elif args.allow_loopback_only:
        env["NODE_MASTER_ALLOWLIST"] = "127.0.0.1"
    if args.bind_host:
        env["NODE_BIND_HOST"] = args.bind_host
    env = validate_security_env(env)
    current_conf = SERVER_CONF.read_text()
    desired_conf = accounting_server_conf(current_conf) if args.activate_accounting else current_conf
    active = accounting_is_active(current_conf)
    # Capacity widening: NAT script widens on any --apply (no disconnect;
    # /16 rules are a superset).  server.conf widening rides the explicit
    # --activate-accounting --restart-openvpn maintenance flags.
    if NAT_SCRIPT.is_symlink():
        raise RuntimeError("Unsafe node NAT script: " + str(NAT_SCRIPT))
    current_nat = NAT_SCRIPT.read_text() if NAT_SCRIPT.is_file() else None
    desired_nat = widen_nat_script(current_nat) if current_nat is not None else None
    nat_current = current_nat == desired_nat
    widened = capacity_is_widened(current_conf) and nat_current
    ipp_path = ipp_path_from_conf(current_conf)
    ipp_desired = None
    if (args.activate_accounting and desired_conf != current_conf
            and ipp_path is not None and ipp_path.is_file()
            and not ipp_path.is_symlink()):
        sanitized = sanitize_ipp(ipp_path.read_text())
        if sanitized != ipp_path.read_text():
            ipp_desired = sanitized

    run("systemctl", "is-active", "--quiet", AGENT)
    run("systemctl", "is-active", "--quiet", CONTROL)
    run("systemctl", "is-active", "--quiet", OPENVPN)
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "client.sh"
        script.write_text(data[Path("/usr/local/bin/irangate-node-client")])
        run("bash", "-n", script)
    with Path("/run/irangate-node-pki.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run("python3", ROOT / "easyrsa-compat.py", "--validate-only", "--force")
        if not args.apply:
            print("NODE_UPGRADE_PREFLIGHT_OK; no changes made")
            print("ACCOUNTING_ACTIVE=" + ("yes" if active else "no"))
            print("CAPACITY_WIDENED=" + ("yes" if widened else "no"))
            if not active:
                print("Accounting activation still requires --apply --activate-accounting --restart-openvpn")
            if not widened:
                print("Capacity widening to 10.88.0.0/16 requires --apply --activate-accounting --restart-openvpn (NAT widens on any --apply)")
            return
        backup = Path(tempfile.mkdtemp(prefix="surena-node-upgrade-", dir="/root"))
        os.chmod(backup, 0o700)
        # Keep an explicit manifest so rollback does not guess by filename.
        manifest = {}
        extra_paths = [ENV_FILE, SERVER_CONF]
        if current_nat is not None:
            extra_paths.append(NAT_SCRIPT)
        if ipp_desired is not None:
            extra_paths.append(ipp_path)
        for path in list(data) + extra_paths:
            if path.exists():
                saved = backup / ("saved-" + str(len(manifest)))
                shutil.copy2(path, saved)
                manifest[str(path)] = str(saved)
        changed = []
        openvpn_restarted = False
        try:
            run("python3", ROOT / "easyrsa-compat.py", "--force")
            installation_id = ensure_accounting_spool()
            code_current = all(
                path.is_file() and path.read_text() == content
                for path, content in data.items()
            )
            env_current = ENV_FILE.read_text() == render_env(env)
            conf_current = current_conf == desired_conf
            if code_current and env_current and conf_current and nat_current and ipp_desired is None and not generated_token:
                print("NODE_UPGRADE_OK; already current; services not restarted")
                print("NODE_INSTALLATION_ID=" + installation_id)
                print("ACCOUNTING_ACTIVE=" + ("yes" if active else "no"))
                print("CAPACITY_WIDENED=" + ("yes" if widened else "no"))
                return
            run("systemctl", "stop", AGENT)
            run("systemctl", "stop", CONTROL)
            for path, content in data.items():
                changed.append(path)
                install(path, content)
            changed.append(ENV_FILE)
            install(ENV_FILE, render_env(env), 0o600)
            if not nat_current:
                changed.append(NAT_SCRIPT)
                install(NAT_SCRIPT, desired_nat, 0o755)
                # Add /16 NAT/FORWARD now (idempotent -C checks in the
                # script); the old /24 rules remain as a harmless subset.
                run(NAT_SCRIPT, "start")
            if args.activate_accounting and not conf_current:
                changed.append(SERVER_CONF)
                install(SERVER_CONF, desired_conf, 0o644)
                if ipp_desired is not None:
                    changed.append(ipp_path)
                    install(ipp_path, ipp_desired, 0o644)
                run("systemctl", "restart", OPENVPN)
                openvpn_restarted = True
                run("systemctl", "is-active", "--quiet", OPENVPN)
            run("systemctl", "start", AGENT)
            run("systemctl", "start", CONTROL)
            run("systemctl", "is-active", "--quiet", AGENT)
            run("systemctl", "is-active", "--quiet", CONTROL)
            if not args.activate_accounting:
                run("systemctl", "is-active", "--quiet", OPENVPN)
        except BaseException:
            for raw_path in reversed(changed):
                saved = manifest.get(str(raw_path))
                if saved and Path(saved).is_file():
                    shutil.copy2(saved, raw_path)
                else:
                    raw_path.unlink(missing_ok=True)
            if openvpn_restarted:
                subprocess.run(["systemctl", "restart", OPENVPN], check=False)
            subprocess.run(["systemctl", "start", AGENT], check=False)
            subprocess.run(["systemctl", "start", CONTROL], check=False)
            raise
        print("NODE_UPGRADE_OK; code/env backup:", backup)
        print("NODE_INSTALLATION_ID=" + installation_id)
        print("ACCOUNTING_ACTIVE=" + ("yes" if accounting_is_active(SERVER_CONF.read_text()) else "no"))
        final_nat = NAT_SCRIPT.read_text() if NAT_SCRIPT.is_file() else None
        final_widened = capacity_is_widened(SERVER_CONF.read_text()) and (
            final_nat is None or widen_nat_script(final_nat) == final_nat)
        print("CAPACITY_WIDENED=" + ("yes" if final_widened else "no"))
        if not final_widened:
            print("WARNING: capacity widening pending; schedule --apply --activate-accounting --restart-openvpn")
        if not accounting_is_active(SERVER_CONF.read_text()):
            print("WARNING: accounting hook installed but not active; schedule --activate-accounting --restart-openvpn")
        if generated_token:
            print("NEW_NODE_TOKEN=" + generated_token)
            print("Update this token in Master immediately; the old token no longer works.")


if __name__ == "__main__":
    main()
