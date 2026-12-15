#!/usr/bin/env python3
"""Prepare and validate a narrow redirect-listener self-loop guard.

Does not edit the live file, firewall or service. The operator must supply
the observed local destination, inbound tag, port and a fresh output path.
"""
import argparse
import copy
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def build_candidate(config, inbound, address, port):
    ip = ipaddress.ip_address(address)
    if ip.is_unspecified or ip.is_multicast or not 1 <= port <= 65535:
        raise ValueError("A concrete unicast address and valid port are required")
    if not isinstance(config, dict):
        raise ValueError("Invalid configuration")
    inbounds = config.get("inbounds")
    outbounds = config.get("outbounds")
    route = config.get("route")
    if not isinstance(inbounds, list) or not isinstance(outbounds, list) or not isinstance(route, dict):
        raise ValueError("Missing inbound, outbound or route inventory")
    if any(not isinstance(item, dict) for item in inbounds + outbounds):
        raise ValueError("Invalid inbound or outbound inventory")
    listeners = [item for item in inbounds if item.get("tag") == inbound]
    if (len(listeners) != 1 or listeners[0].get("type") != "redirect"
            or listeners[0].get("listen_port") != port):
        raise ValueError("Expected one matching redirect listener at the specified port")
    final = route.get("final")
    direct = [item for item in outbounds if item.get("tag") == final]
    if not final or len(direct) != 1 or direct[0].get("type") != "direct":
        raise ValueError("Expected an explicit direct fallback; inspect custom routing manually")
    rules = route.get("rules")
    if not isinstance(rules, list) or any(not isinstance(item, dict) for item in rules):
        raise ValueError("Expected a route rule list")
    guard = {"inbound": [inbound], "network": "tcp",
             "ip_cidr": [f"{ip}/{ip.max_prefixlen}"], "port": [port],
             "action": "reject"}
    candidate = copy.deepcopy(config)
    candidate["route"]["rules"] = [guard] + [rule for rule in candidate["route"]["rules"] if rule != guard]
    return candidate


def prepare(config_path, output, inbound, address, port, binary):
    if os.path.lexists(output):
        raise ValueError("Output must be a new file")
    config = json.loads(config_path.read_text())
    candidate = build_candidate(config, inbound, address, port)
    executable = shutil.which(binary)
    if executable is None:
        raise ValueError("Installed sing-box binary is required for validation")
    # Same directory, mode 0600, no published file until validation succeeds.
    # Hard-link publication refuses to overwrite an existing destination.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                     prefix=".singbox-guard-", dir=output.parent) as tmp:
        json.dump(candidate, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        result = subprocess.run([executable, "check", "-c", tmp.name],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=30)
        if result.returncode:
            raise ValueError("sing-box rejected the candidate; active configuration unchanged")
        os.link(tmp.name, output)
    return output


def self_test():
    config = {"inbounds": [{"tag": "vpn-web-in", "type": "redirect", "listen_port": 15080}],
              "outbounds": [{"tag": "direct-main", "type": "direct"}],
              "route": {"final": "direct-main", "rules": [{"action": "sniff"}, {"domain": ["example.org"], "outbound": "direct-main"}]}}
    before = copy.deepcopy(config)
    result = build_candidate(config, "vpn-web-in", "192.0.2.10", 15080)
    expected = {"inbound": ["vpn-web-in"], "network": "tcp", "ip_cidr": ["192.0.2.10/32"],
                "port": [15080], "action": "reject"}
    assert config == before
    assert result["route"]["rules"] == [expected] + before["route"]["rules"]
    assert build_candidate(result, "vpn-web-in", "192.0.2.10", 15080) == result
    assert result["inbounds"] == config["inbounds"] and result["outbounds"] == config["outbounds"]
    for tag, address, port in [("other", "192.0.2.10", 15080), ("vpn-web-in", "192.0.2.10", 443),
                               ("vpn-web-in", "0.0.0.0", 15080)]:
        try:
            build_candidate(config, tag, address, port)
        except ValueError:
            pass
        else:
            raise AssertionError("Mismatched or unsafe listener accepted")
    print("SINGBOX_SELF_LOOP_GUARD_PLAN=PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--inbound")
    parser.add_argument("--address")
    parser.add_argument("--port", type=int)
    parser.add_argument("--sing-box", default="sing-box")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if not all((args.config, args.output, args.inbound, args.address, args.port)):
        parser.error("--config, --output, --inbound, --address and --port are required")
    try:
        prepare(args.config, args.output, args.inbound, args.address, args.port, args.sing_box)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        # Never print config contents or raw validation output.
        raise SystemExit("Candidate preparation failed: " + (str(exc) if type(exc) is ValueError else type(exc).__name__))
    print("SINGBOX_SELF_LOOP_CANDIDATE_VALIDATED")
    print("No live file, firewall or service changed.")


if __name__ == "__main__":
    main()
