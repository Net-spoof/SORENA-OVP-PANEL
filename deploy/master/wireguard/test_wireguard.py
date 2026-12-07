#!/usr/bin/env python3
"""Pure regression checks using a simulated kernel and temporary credential store."""
import importlib.machinery
import importlib.util
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

source = Path(__file__).with_name("irangate-wireguard")
loader = importlib.machinery.SourceFileLoader("wg_runtime", str(source))
spec = importlib.util.spec_from_loader(loader.name, loader)
wg = importlib.util.module_from_spec(spec)
loader.exec_module(wg)

with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    wg.STATE = root / "state.json"
    wg.STATS = root / "stats.json"
    wg.CLIENTS = root / "clients"
    wg.CLIENTS.mkdir()
    ident = "a"*32
    name = "alice"
    p = wg.CLIENTS / (name+".json")
    p.write_text(json.dumps(dict(wireguard_enabled=True, wireguard_credential_id=ident)))
    state = dict(host="wg.example.com", port=51820, private="server-secret", public="server-public", peers={})
    with patch.object(wg, "keypair", return_value=("client-secret","client-public")):
        wg.enroll(state, name)
    peer = state["peers"][name]
    assert peer["id"] == ident and peer["ip"] == "10.77.0.2"
    assert wg.STATE.stat().st_mode & 0o777 == 0o600
    assert wg.metadata_selected(name, peer)
    raw = {"transfer": {"client-public": ["100", "200"]}, "latest-handshakes": {"client-public": [str(int(time.time()))]}, "endpoints": {"client-public": ["192.0.2.10:55555"]}}
    with patch.object(wg, "iface_identity", return_value="boot:10"), patch.object(wg, "table", side_effect=lambda field: raw[field]):
        wg.capture(state)
        wg.capture(state)
        assert (peer["rx"], peer["tx"]) == (100,200), "duplicate sample must not double charge"
        raw["transfer"]["client-public"] = ["150","250"]
        wg.capture(state)
        assert (peer["rx"], peer["tx"]) == (150,250)
    with patch.object(wg, "iface_identity", return_value="boot:11"), patch.object(wg, "table", side_effect=lambda field: raw[field]):
        raw["transfer"]["client-public"] = ["20","30"]
        wg.capture(state)
        assert (peer["rx"], peer["tx"]) == (170,280), "new kernel epoch counts only new bytes"
        with patch.object(wg, "database_eligibility", return_value={name:(True,2,1)}), patch.object(wg, "run"):
            wg.snapshot(state)
            stats = json.loads(wg.STATS.read_text())
            assert stats[0]["current_total"] == 450 and stats[0]["connected"]
            assert "client-secret" not in wg.STATS.read_text()
            config = wg.config(state,name)
            assert "Endpoint = wg.example.com:51820" in config
            state["host"] = "new.example.com"
            assert "Endpoint = new.example.com:51820" in wg.config(state,name)
        with patch.object(wg, "database_eligibility", return_value={name:(True,1,1)}), patch.object(wg,"run"):
            assert not wg.eligible(name,peer,{name:(True,1,1)})
            wg.snapshot(state)
            assert not json.loads(wg.STATS.read_text())[0]["connected"]
    p.write_text(json.dumps(dict(wireguard_enabled=True, wireguard_credential_id="b"*32)))
    assert not wg.metadata_selected(name, peer), "same-name recreation must never inherit an old key"
    assert not wg.eligible(name,peer,{name:(True,2,0)})
print("WireGuard simulated peer, replay, restart, quota count and config regression PASS")
