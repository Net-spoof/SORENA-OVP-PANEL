#!/usr/bin/env python3
"""Test generated routing without modifying host networking."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import tempfile
from pathlib import Path

with tempfile.TemporaryDirectory() as tmp:
    os.environ["IRANGATE_ROUTING_ROOT"] = tmp
    loader = importlib.machinery.SourceFileLoader("routing", str(Path(__file__).with_name("irangate-routing")))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    r = importlib.util.module_from_spec(spec)
    loader.exec_module(r)
    r.init_config()
    r.init_engine_config()
    r.WG_STATE.parent.mkdir(parents=True, exist_ok=True)
    r.WG_STATE.write_text(json.dumps(dict(port=51820,address="10.77.0.1/16")))
    args = argparse.Namespace(port=51820,inbound_type="wireguard",location_id="wireguard-master",interface="ignored",subnet="ignored",tproxy_port=12346,mode="single",outbounds="direct")
    r.bind_rule(args)
    cfg,_ = r.build_sing_box_config()
    tags = {x["tag"]:x for x in cfg["inbounds"]}
    assert tags["irangate-tproxy-wireguard-master-tcp"]["listen_port"] == 12346
    assert tags["irangate-tproxy-wireguard-master-udp"]["listen_port"] == 12346
    assert tags["irangate-tproxy"]["listen_port"] == 12345
    lines,_ = r.build_nft_plan()
    wg = [line for line in lines if 'comment "irangate-wireguard-master-' in line]
    assert len(wg) == 2 and all('iifname "surena-wg"' in line and ':12346' in line and "ip saddr" not in line for line in wg)
    r.WG_STATE.write_text(json.dumps(dict(port=51820,address="10.0.0.1/16")))
    new,_ = r.build_nft_plan()
    assert [line for line in new if 'comment "irangate-wireguard-master-' in line] == wg
    bal = r.load_json(r.BALANCERS_FILE,{})
    assert any(x["tag"]=="bal-openvpn-443" for x in bal["balancers"])
    assert any(x["tag"]=="bal-wireguard-master" for x in bal["balancers"])
    state = json.loads(r.WG_STATE.read_text())
    state["locations"] = {"turkey":{"port":51821,"address":"10.78.0.1/16","tproxy_port":12601}}
    r.WG_STATE.write_text(json.dumps(state))
    args.port=51821
    args.location_id="wireguard-location-turkey"
    r.bind_rule(args)
    cfg,_ = r.build_sing_box_config()
    assert any(x["tag"]=="irangate-tproxy-wireguard-location-turkey-tcp" and x["listen_port"]==12601 for x in cfg["inbounds"])
    lines,_ = r.build_nft_plan()
    assert any('iifname "swg-turkey"' in x and ":12601" in x for x in lines)
    for port in (500,4500):
        assert any('iifname != "swg-*" udp dport ' + str(port) in x for x in lines)
    args.port=1234
    try:
        r.bind_rule(args)
        raise AssertionError("wrong WireGuard port accepted")
    except SystemExit:
        pass
    state["locations"]["turkey"]["retired"] = True
    state["locations"]["turkey"]["enabled"] = False
    r.WG_STATE.write_text(json.dumps(state))
    cfg,_ = r.build_sing_box_config()
    assert all("wireguard-location-turkey" not in x["tag"] for x in cfg["inbounds"])
    lines,_ = r.build_nft_plan()
    assert not any("swg-turkey" in x for x in lines)
    assert any("surena-wg" in x for x in lines)
print("WireGuard independent routing, port validation, pool-change and retirement regression PASS")

# Test the opt-in guard for separately managed local redirect configurations.
import subprocess
import sys
subprocess.run([sys.executable, str(Path(__file__).with_name("prepare-singbox-self-loop-guard.py")), "--self-test"], check=True)
