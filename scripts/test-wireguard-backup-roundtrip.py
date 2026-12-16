#!/usr/bin/env python3
"""Isolated restore regression; never invokes systemd or touches live files."""
import base64
import hashlib
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
SCRIPTS=Path(__file__).resolve().parents[1]/"deploy/master/scripts"
sys.path.insert(0,str(SCRIPTS))
def load(name,file):
    spec=importlib.util.spec_from_file_location(name,SCRIPTS/file)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
imp=load("backup_import_test","irangate-backup-v2-import.py")
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp);archive=root/"archive"
    env=root/"webpanel.env"
    env.write_text("JWT_SECRET=your-secret-key-change-this-in-production\n")
    try:
        imp.validate_destination_panel_env(env)
        raise AssertionError("Insecure destination secret accepted")
    except RuntimeError:
        pass
    env.write_text("JWT_SECRET=93c63dfaf4ed4af3a50958c590a3cb80b61b6d62b872ba3b07b8d404f70c2fd7\nPANEL_DOMAIN=staging.example.com\n")
    assert imp.validate_destination_panel_env(env)["PANEL_DOMAIN"]=="staging.example.com"
    (archive/"config").mkdir(parents=True)
    clients=archive/"runtime/database/clients";clients.mkdir(parents=True)
    key=lambda n:base64.b64encode(bytes([n])*32).decode()
    ident="a"*32
    def peer(ip,n):
        return dict(id=ident,ip=ip,private=key(n),public=key(n+1),rx=123,tx=456,raw_rx=5,raw_tx=6,interface="old",last_handshake=123,session_started_at=100)
    primary=dict(host="example.com",port=51820,address="10.77.0.1/16",private=key(1),public=key(2),dns=["1.1.1.1"],mtu=1420,peers={"alice":peer("10.77.0.2",3)})
    primary["locations"]={"extra":dict(host="example.com",port=51821,address="10.78.0.1/16",private=key(5),public=key(6),name="Extra",enabled=True,tproxy_port=12601,dns=["9.9.9.9","1.1.1.1"],mtu=1280,peers={"alice":peer("10.78.0.2",7)})}
    (clients/"alice.json").write_text(json.dumps(dict(wireguard_enabled=True,wireguard_primary=True,wireguard_locations=["extra"],wireguard_credential_id=ident)))
    source=archive/"config/wireguard-master.json";source.write_text(json.dumps(primary))
    (archive/"manifest.json").write_text(json.dumps({"components":["master-wireguard"]}))
    imp.validate_wireguard_archive(archive)
    destination=root/"restored.json";stats=root/"stats.json";stats.touch()
    imp.restore_wireguard_store(archive,destination,root/"lock",stats)
    restored=json.loads(destination.read_text())
    assert destination.stat().st_mode & 0o777==0o600 and not stats.exists()
    for old,new in [(primary,restored),(primary["locations"]["extra"],restored["locations"]["extra"])]:
        for field in ("private","public","address","port","dns","mtu"): assert old[field]==new[field]
        for field in ("private","public","id","rx","tx"): assert old["peers"]["alice"][field]==new["peers"]["alice"][field]
        assert new["peers"]["alice"]["raw_rx"]==new["peers"]["alice"]["session_started_at"]==0
    with patch.object(imp.subprocess,"run") as run:
        run.return_value.stdout=json.dumps({"running":True,"locations":[{"id":"extra","running":True}]})
        assert imp.activate_restored_wireguard(archive,state_path=destination,rules_file=root/"no-rules.json")["wireguard_running"]
        assert any(call.args[0]==["systemctl","start","irangate-wireguard.service"] for call in run.call_args_list)
        run.return_value.stdout=json.dumps({"running":True,"locations":[{"id":"extra","running":False}]})
        try:
            imp.activate_restored_wireguard(archive,state_path=destination,rules_file=root/"no-rules.json")
            raise AssertionError("Partial restore was reported successful")
        except RuntimeError:
            pass
    source.unlink()
    try:
        imp.validate_wireguard_archive(archive)
        raise AssertionError("Missing credential store accepted")
    except RuntimeError:
        pass
print("WireGuard backup key/counter/location restore and activation regression PASS")

# Verify new nonbillable evidence is included in the backup and rejected if corrupt.
exporter=load("backup_export_test","irangate-backup-v2-export.py")
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp);spool=root/"source";stage=root/"archive"
    (spool/"starts").mkdir(parents=True)
    journal=stage/"config/openvpn-final-accounting"
    (journal/"starts").mkdir(parents=True)
    (journal/"finals").mkdir()
    (journal/"enabled").touch()
    (journal/"listener-map.json").write_text("{}")
    old=spool/"starts/unmatched-overflow.state";old.write_text('{"count":3}')
    evidence={}
    for n in range(8):
        path=spool/"starts"/("unmatched-"+format(n,"032x")+".event")
        path.write_text(json.dumps({"received_ns":123+n,"reason":"test ambiguity","bytes_received":str(4096+n),"bytes_sent":"9"}))
        evidence[path.name]=path.read_bytes()
    evidence[old.name]=old.read_bytes()
    exporter.copy_quarantine_evidence(stage,spool)
    imp.validate_final_accounting_archive(stage)
    assert {p.name:p.read_bytes() for p in (journal/"starts").iterdir()}==evidence
    assert {p.name:p.read_bytes() for p in (spool/"starts").iterdir()}==evidence
    assert all(p.stat().st_mode & 0o777==0o600 for p in (journal/"starts").iterdir())
    first=journal/"starts"/("unmatched-"+format(0,"032x")+".event")
    first.write_text("corrupted")
    try:
        imp.validate_final_accounting_archive(stage)
        raise AssertionError("Corrupted evidence accepted")
    except RuntimeError:
        pass
print("OpenVPN quarantine evidence backup and archive validation PASS")

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    runtime = root / "source"
    archive = root / "archive"
    spool = runtime / "finals"
    spool.mkdir(parents=True)
    raw = json.dumps(dict(client_name="fixture", ike_id="12", ike_epoch="a"*24,
                          session_id="ike:12:"+"a"*24, connected=False, connected_since="2026-01-01T00:00:00Z",
                          current_received=8224, current_sent=8224, current_total=16448)).encode()
    filename = hashlib.sha256(raw).hexdigest()+".json"
    (spool / filename).write_bytes(raw)
    (spool / ".event-in-progress").touch()
    exporter.copy_ikev2_final_spool(archive, runtime)
    manifest = {"components": ["ikev2-final-accounting"]}
    imp.validate_ikev2_final_accounting_archive(archive, manifest)
    destination = root / "restored"
    (destination / "finals").mkdir(parents=True)
    (destination / "finals/stale").touch()
    (destination / "stats_state.json").touch()
    imp.restore_ikev2_final_accounting_spool(archive, destination)
    assert list((destination / "finals").iterdir()) == [destination / "finals" / filename]
    assert (destination / "finals" / filename).read_bytes() == raw
    assert (destination / "finals" / filename).stat().st_mode & 0o777 == 0o600
    assert not (destination / "stats_state.json").exists()
    (archive / "config/ikev2-final-accounting" / filename).write_text("{}")
    try:
        imp.validate_ikev2_final_accounting_archive(archive, manifest)
        raise AssertionError("Corrupt IKEv2 accounting event accepted")
    except RuntimeError:
        pass
print("IKEv2 final journal checkpoint, restore and corruption rejection PASS")
