#!/usr/bin/env python3
"""Widen existing Master VPN address pools from /24 to /16, in place.

Server-side only: client configs, certificates and credentials are never
touched.  The main OpenVPN listener (10.8.0.0) moves from net30 /24 to
``topology subnet`` /16 with ``max-clients 8192`` and the IKEv2 pool widens
to 10.10.0.10-10.10.255.250.  Extra OpenVPN port locations keep their /24
subnets.  Changed files are backed up first, /16 NAT/FORWARD rules are
ensured idempotently (the old /24 rules are a harmless subset and are left
in place), and a service is restarted only when its config actually changed
and it was running.  Any failure restores the backed-up files and restarts
the affected services again.

``--check`` is read-only and reports what ``--apply`` would change; the
Master upgrader runs it during staging so a malformed config refuses the
upgrade before any live file is touched.
"""
import argparse
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MASTER_NETWORK = "10.8.0.0"
MASTER_CIDR = "10.8.0.0/16"
IKE_CIDR = "10.10.0.0/16"
MAX_CLIENTS = 8192
OLD_IKE_POOL = "10.10.0.10-10.10.0.250"
NEW_IKE_POOL = "10.10.0.10-10.10.255.250"

# (path relative to root, kind, systemd unit restarted when changed+active)
TARGETS = (
    ("etc/openvpn/server.conf", "openvpn", "openvpn@server.service"),
    ("etc/openvpn/server/server.conf", "openvpn", "openvpn-server@server.service"),
    ("etc/swanctl/conf.d/irangate-ikev2-mschapv2.conf", "swanctl", "strongswan.service"),
    ("usr/local/sbin/irangate-ikev2-firewall.sh", "ike-firewall", None),
    ("etc/systemd/system/openvpn-iptables.service", "iptables-unit", None),
    ("opt/irangate/routing/rules.json", "routing-rules", None),
)


def _directive(line):
    stripped = line.strip()
    if not stripped or stripped.startswith(("#", ";")):
        return []
    return stripped.split()


def widen_openvpn_conf(text, network=MASTER_NETWORK, max_clients=MAX_CLIENTS):
    """Return conf widened to /16 topology subnet, or unchanged.

    Only an exact ``server <network> 255.255.255.0|255.255.0.0`` listener is
    widened; port-location and custom networks are returned untouched.  A
    legacy pool range on the server line is dropped because it would keep
    capping the pool at the old /24 range.  ``max-clients`` is raised to at
    least ``max_clients`` (a larger operator value is kept).
    """
    lines = text.splitlines()
    server_at = []
    for i, line in enumerate(lines):
        fields = _directive(line)
        if len(fields) >= 3 and fields[0] == "server" and fields[1] == network:
            server_at.append(i)
    if not server_at:
        return text
    if len(server_at) > 1:
        raise RuntimeError(f"Duplicate server {network} directives; refusing to guess")
    at = server_at[0]
    mask = _directive(lines[at])[2]
    if mask not in ("255.255.255.0", "255.255.0.0"):
        # Custom subnetting is an operator decision; leave it alone.
        return text
    out = []
    topology_seen = False
    max_seen = False
    for i, line in enumerate(lines):
        fields = _directive(line)
        if fields and fields[0] == "topology":
            if topology_seen:
                continue
            topology_seen = True
            out.append("topology subnet")
        elif fields and fields[0] == "max-clients":
            if max_seen:
                continue
            max_seen = True
            try:
                current = int(fields[1])
            except (IndexError, ValueError) as exc:
                raise RuntimeError(f"Invalid max-clients directive: {line!r}") from exc
            out.append(f"max-clients {max(current, max_clients)}")
        elif i == at:
            if not topology_seen and not any(
                _directive(other)[:1] == ["topology"] for other in lines
            ):
                out.append("topology subnet")
                topology_seen = True
            out.append(f"server {network} 255.255.0.0")
            if not max_seen and not any(
                _directive(other)[:1] == ["max-clients"] for other in lines
            ):
                out.append(f"max-clients {max_clients}")
                max_seen = True
        else:
            out.append(line)
    result = "\n".join(out)
    if text.endswith("\n") or result:
        result += "\n"
    return result


def sanitize_ipp(text, cidr=MASTER_CIDR):
    """Drop pool-persist entries unusable under topology subnet /16.

    Net30-era entries (e.g. 10.8.0.6) are valid host addresses in the /16
    and are preserved, so existing clients keep their virtual IPs.  Only
    entries outside the pool, the network/server/broadcast addresses,
    malformed rows and duplicate name/IP rows are removed.
    """
    network = ipaddress.ip_network(cidr)
    reserved = {network.network_address, network.network_address + 1,
                network.broadcast_address}
    kept = []
    names = set()
    addresses = set()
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
    if result:
        result += "\n"
    return result


def ipp_path_from_conf(text, conf_dir):
    for line in text.splitlines():
        fields = _directive(line)
        if len(fields) >= 2 and fields[0] == "ifconfig-pool-persist":
            path = Path(fields[1].strip('"'))
            return path if path.is_absolute() else conf_dir / path
    return None


def widen_swanctl_pool(text):
    return re.sub(
        r"(?m)^(\s*addrs\s*=\s*)" + re.escape(OLD_IKE_POOL) + r"(\s*)$",
        r"\g<1>" + NEW_IKE_POOL + r"\g<2>",
        text,
    )


def widen_ike_firewall(text):
    return re.sub(
        r"""(?m)^(POOL_CIDR=["'])10\.10\.0\.0/24(["'])$""",
        r"\g<1>" + IKE_CIDR + r"\g<2>",
        text,
    )


def widen_iptables_unit(text):
    return text.replace("10.8.0.0/24", MASTER_CIDR)


def widen_routing_rules(text):
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RuntimeError(f"Invalid routing rules JSON: {exc}") from exc
    changed = False
    rules = data.get("rules") if isinstance(data, dict) else None
    if isinstance(rules, list):
        for rule in rules:
            inbound = rule.get("inbound") if isinstance(rule, dict) else None
            if isinstance(inbound, dict) and inbound.get("subnet") == "10.8.0.0/24":
                inbound["subnet"] = MASTER_CIDR
                changed = True
    if not changed:
        return text
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


TRANSFORMS = {
    "openvpn": widen_openvpn_conf,
    "swanctl": widen_swanctl_pool,
    "ike-firewall": widen_ike_firewall,
    "iptables-unit": widen_iptables_unit,
    "routing-rules": widen_routing_rules,
}


def plan_changes(root=Path("/")):
    """Return [{path, old, new, kind, unit}] for every file that changes."""
    changes = []
    for relative, kind, unit in TARGETS:
        path = root / relative
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"Unsafe capacity target: {path}")
        old = path.read_text()
        new = TRANSFORMS[kind](old)
        if new == old:
            continue
        changes.append({"path": path, "old": old, "new": new,
                        "kind": kind, "unit": unit})
        if kind == "openvpn":
            # Sanitize the pool-persist file in the same restart window;
            # a running server would otherwise rewrite stale entries.
            ipp = ipp_path_from_conf(old, path.parent)
            if ipp is not None:
                if str(root) != "/":
                    ipp = root / str(ipp).lstrip("/")
                if ipp.is_file() and not ipp.is_symlink():
                    ipp_old = ipp.read_text()
                    ipp_new = sanitize_ipp(ipp_old)
                    if ipp_new != ipp_old:
                        changes.append({"path": ipp, "old": ipp_old,
                                        "new": ipp_new, "kind": "ipp",
                                        "unit": None})
    return changes


def _run(runner, *args):
    return runner([str(a) for a in args], check=True, text=True,
                  capture_output=True, timeout=120)


def _unit_active(runner, unit):
    try:
        result = runner(["systemctl", "is-active", "--quiet", unit],
                        check=False, text=True, capture_output=True, timeout=30)
    except OSError:
        return False
    return result.returncode == 0


def _wan_interface(runner):
    out = _run(runner, "ip", "route", "get", "1.1.1.1").stdout.split()
    if "dev" in out:
        return out[out.index("dev") + 1]
    raise RuntimeError("Cannot detect WAN interface for /16 NAT rules")


def ensure_nat(runner=subprocess.run):
    """Idempotently add /16 NAT/FORWARD; old /24 rules stay as a subset."""
    wan = _wan_interface(runner)
    for cidr in (MASTER_CIDR, IKE_CIDR):
        rules = (
            ("-t", "nat", "POSTROUTING", "-s", cidr, "!", "-d", cidr,
             "-o", wan, "-j", "MASQUERADE"),
            ("FORWARD", "-s", cidr, "-j", "ACCEPT"),
            ("FORWARD", "-d", cidr, "-m", "conntrack",
             "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"),
        )
        for rule in rules:
            table = rule[:2] if rule[0] == "-t" else ()
            chain = rule[2] if table else rule[0]
            rest = rule[3:] if table else rule[1:]
            check = runner(["iptables", *table, "-C", chain, *rest],
                           check=False, text=True, capture_output=True,
                           timeout=30)
            if check.returncode != 0:
                _run(runner, "iptables", *table, "-I", chain, *rest)


def _write_preserving(path, content):
    info = path.stat()
    fd, tmp = tempfile.mkstemp(prefix=".capacity-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            os.fchmod(out.fileno(), info.st_mode & 0o7777)
            try:
                os.fchown(out.fileno(), info.st_uid, info.st_gid)
            except PermissionError:
                pass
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


def apply_changes(changes, backup_dir, runner=subprocess.run, nat=True):
    if not changes:
        print("CAPACITY_NORMALIZATION=PASS changed=0 restarted=none")
        return []
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    manifest = {}
    for index, change in enumerate(changes):
        saved = backup_dir / f"{index}-{change['path'].name}"
        shutil.copy2(change["path"], saved)
        os.chmod(saved, 0o600)
        manifest[str(change["path"])] = str(saved)
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n")
    os.chmod(backup_dir / "manifest.json", 0o600)

    units = []
    for change in changes:
        unit = change.get("unit")
        if unit and unit not in units and _unit_active(runner, unit):
            units.append(unit)
    written = []
    restarted = []
    try:
        if nat:
            ensure_nat(runner)
        for change in changes:
            _write_preserving(change["path"], change["new"])
            written.append(change)
        if any(c["kind"] == "iptables-unit" for c in changes):
            _run(runner, "systemctl", "daemon-reload")
        for unit in units:
            _run(runner, "systemctl", "restart", unit)
            restarted.append(unit)
            _run(runner, "systemctl", "is-active", "--quiet", unit)
    except BaseException:
        for change in reversed(written):
            try:
                _write_preserving(change["path"], change["old"])
            except OSError:
                pass
        for unit in restarted:
            runner(["systemctl", "restart", unit], check=False, text=True,
                   capture_output=True, timeout=120)
        raise
    print("CAPACITY_NORMALIZATION=PASS changed=%d restarted=%s backup=%s" % (
        len(changes), ",".join(restarted) or "none", backup_dir))
    return restarted


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true",
                      help="read-only: report pending widening")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--root", default="/", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = Path(args.root)
    try:
        changes = plan_changes(root)
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f"CAPACITY_NORMALIZATION_REFUSED: {exc}")
    if args.check:
        for change in changes:
            print(f"CAPACITY_WIDEN_PENDING {change['path']} ({change['kind']})")
        print(f"CAPACITY_CHECK=PASS pending={len(changes)}")
        return
    if os.geteuid() != 0 and str(root) == "/":
        raise SystemExit("Root required")
    if not args.backup_dir:
        raise SystemExit("--apply requires --backup-dir")
    try:
        apply_changes(changes, args.backup_dir, nat=str(root) == "/")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"CAPACITY_NORMALIZATION_FAILED: {exc}")


if __name__ == "__main__":
    main()
