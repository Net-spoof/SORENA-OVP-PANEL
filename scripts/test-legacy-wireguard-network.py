#!/usr/bin/env python3
"""Real kernel collision tests. Run ONLY inside a disposable network namespace."""
import importlib.machinery
import importlib.util
import ipaddress
import json
import os
import subprocess
import tempfile
from pathlib import Path

assert os.geteuid()==0
# Refuse host namespace even if called as root by mistake.
assert os.stat("/proc/self/ns/net").st_ino != os.stat("/proc/1/ns/net").st_ino
root=Path(__file__).resolve().parents[1]
loader=importlib.machinery.SourceFileLoader("wg_runtime",str(root/"deploy/master/wireguard/irangate-wireguard"))
spec=importlib.util.spec_from_loader(loader.name,loader)
wg=importlib.util.module_from_spec(spec);loader.exec_module(wg)
def cmd(*args,**kw):
    return subprocess.check_output(args,text=True,timeout=15,**kw).strip()
def rejects(port,address):
    try:
        wg.check_initial_setup(port,ipaddress.IPv4Interface(address))
    except wg.SettingsError:
        return
    raise AssertionError("unsafe setup accepted")
with tempfile.TemporaryDirectory() as tmp:
    cfg=Path(tmp);wg.LEGACY_WG_CONFIG_DIR=cfg
    wg.OVPN_CONFIG=cfg/"server.conf";wg.OVPN_LOCATIONS=cfg/"locations.json"
    key=cfg/"private";key.write_text(cmd("wg","genkey")+"\n");key.chmod(0o600)
    cmd("ip","link","add","wg-irangate","type","wireguard")
    cmd("wg","set","wg-irangate","listen-port","51888","private-key",str(key))
    cmd("ip","addr","add","10.66.0.1/24","dev","wg-irangate")
    cmd("ip","link","set","wg-irangate","up")
    before=cmd("wg","show","wg-irangate","public-key")
    rejects(51888,"10.77.0.1/16")
    rejects(49500,"10.66.0.1/24")
    (cfg/"stopped.conf").write_text("[Interface]\nListenPort=49500\nAddress=10.88.0.1/16\n")
    rejects(49500,"10.77.0.1/16")
    rejects(49501,"10.88.0.1/16")
    (cfg/"stopped.conf").unlink()
    wg.check_initial_setup(49500,ipaddress.IPv4Interface("10.77.0.1/16"))
    assert cmd("wg","show","wg-irangate","listen-port")=="51888"
    assert cmd("wg","show","wg-irangate","public-key")==before
    assert cmd("wg","show","interfaces")=="wg-irangate"
print("LEGACY_WIREGUARD_REAL_KERNEL_COLLISIONS=PASS")

# Real kernel port migration, including an occupied *connected* UDP socket
# and a failed state commit after the socket has moved. The namespace gate
# above prevents touching the host network, and all state is disposable.
import socket
from unittest.mock import patch
with tempfile.TemporaryDirectory() as tmp:
    cfg=Path(tmp)
    wg.STATE=cfg/"state.json"
    wg.ACCOUNTING_SUSPENDED=cfg/"suspended"
    wg.LEGACY_WG_CONFIG_DIR=cfg
    wg.OVPN_CONFIG=cfg/"server.conf"
    wg.OVPN_LOCATIONS=cfg/"locations.json"
    key=cfg/"private"; key.write_text(cmd("wg","genkey")+"\n"); key.chmod(0o600)
    cmd("ip","link","set","lo","up")
    cmd("ip","link","add",wg.IFACE,"type","wireguard")
    cmd("ip","link","set","dev",wg.IFACE,"alias",wg.ALIAS)
    cmd("wg","set",wg.IFACE,"listen-port","49500","private-key",str(key))
    cmd("ip","addr","add","10.79.0.1/16","dev",wg.IFACE)
    cmd("ip","link","set",wg.IFACE,"up")
    public=cmd("wg","pubkey",input=cmd("wg","genkey")+"\n")
    cmd("wg","set",wg.IFACE,"peer",public,"allowed-ips","10.79.0.2/32")
    state=dict(host="vpn.example.com",port=49500,address="10.79.0.1/16",
               private=key.read_text().strip(),public=cmd("wg","show",wg.IFACE,"public-key"),
               peers={"alice":dict(id="a"*32,public=public,ip="10.79.0.2",rx=100,tx=200)})
    wg.save(state)
    wg.listener_accept_rule(49500,True)
    # unshare --net alone keeps the original sysfs mount. Read the actual
    # namespace-local interface identity using netlink instead of host sysfs.
    def netns_identity():
        rows=json.loads(cmd("ip","-j","link","show","dev",wg.IFACE))
        assert len(rows)==1 and rows[0]["ifalias"]==wg.ALIAS
        return str(rows[0]["ifindex"])
    identity=netns_identity()
    counters=cmd("wg","show",wg.IFACE,"transfer")
    with patch.object(wg,"iface_identity",side_effect=netns_identity), patch.object(wg,"accounting_service_wants_runtime",return_value=True), patch.object(wg,"database_eligibility"):
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as busy:
            busy.bind(("127.0.0.1",49501))
            busy.connect(("127.0.0.1",9))
            try: wg.update_settings(state,dict(port=49501,confirm_port_change=True))
            except wg.SettingsError: pass
            else: raise AssertionError("connected UDP socket collision accepted")
        updated=wg.update_settings(state,dict(port=49501,confirm_port_change=True))
        assert cmd("wg","show",wg.IFACE,"listen-port")=="49501"
        assert wg.iface_identity()==identity and cmd("wg","show",wg.IFACE,"peers")==public
        assert cmd("wg","show",wg.IFACE,"transfer")==counters
        assert updated["peers"]==state["peers"]
        assert cmd("wg","show","wg-irangate","listen-port")=="51888"
        real_save=wg.save
        def fail_new_save(value):
            if value["port"]==49502: raise OSError("injected state write failure")
            real_save(value)
        with patch.object(wg,"save",side_effect=fail_new_save):
            try: wg.update_settings(updated,dict(port=49502,confirm_port_change=True))
            except wg.SettingsError as e: assert "restored" in str(e)
            else: raise AssertionError("failed save accepted")
        assert cmd("wg","show",wg.IFACE,"listen-port")=="49501"
        assert json.loads(wg.STATE.read_text())["port"]==49501
        assert wg.iface_identity()==identity and cmd("wg","show",wg.IFACE,"peers")==public
        assert cmd("wg","show",wg.IFACE,"transfer")==counters
        assert subprocess.run(["iptables","-C","INPUT","-p","udp","--dport","49501","-j","ACCEPT"],capture_output=True).returncode==0
        assert subprocess.run(["iptables","-C","INPUT","-p","udp","--dport","49502","-j","ACCEPT"],capture_output=True).returncode!=0
print("WIREGUARD_REAL_KERNEL_PORT_MIGRATION=PASS")
