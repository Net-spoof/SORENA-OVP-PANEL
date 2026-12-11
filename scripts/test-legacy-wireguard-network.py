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
