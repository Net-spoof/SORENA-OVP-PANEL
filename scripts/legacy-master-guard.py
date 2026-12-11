#!/usr/bin/env python3
"""Read-only inventory of non-SURENA WireGuard interfaces and configurations."""
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

def run(*args):
    return subprocess.check_output(args, text=True, timeout=15).strip()

def capture(runner=run, config=Path("/etc/wireguard"), has_wg=None):
    if has_wg is None:
        has_wg = bool(shutil.which("wg"))
    files = {}
    for path in sorted(config.glob("*.conf")):
        if path.name == "surena-wg.conf" or path.name.startswith("swg-"):
            continue
        if not path.is_file():
            raise ValueError("invalid legacy WireGuard config")
        files[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    if not has_wg:
        if files:
            raise ValueError("legacy WireGuard config exists but wg unavailable")
        return {"interfaces": {}, "files": files}
    interfaces = {}
    for iface in runner("wg", "show", "interfaces").split():
        if iface == "surena-wg" or iface.startswith("swg-"):
            continue
        links = json.loads(runner("ip", "-j", "addr", "show", "dev", iface))
        interfaces[iface] = {
            "public": runner("wg", "show", iface, "public-key"),
            "port": int(runner("wg", "show", iface, "listen-port")),
            "peers": sorted(runner("wg", "show", iface, "allowed-ips").splitlines()),
            "addresses": sorted([a["family"], a["local"], a["prefixlen"]]
                                for link in links for a in link.get("addr_info", [])
                                if a["family"] == "inet" or a.get("scope") != "link"),
            "up": "UP" in links[0]["flags"],
        }
    return {"interfaces": interfaces, "files": files}

def main():
    current = capture()
    if sys.argv[1:] == ["capture"]:
        json.dump(current, sys.stdout, sort_keys=True)
    elif sys.argv[1:] == ["check"]:
        if json.load(sys.stdin) != current:
            raise ValueError("legacy interface/config changed")
        print("LEGACY_WIREGUARD_PRESERVED")
    else:
        raise ValueError("capture|check required")

if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("LEGACY_WIREGUARD_GUARD_FAILED: inspect legacy interface/config; no keys printed")
