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
            # Even with the budget full, a new WG handshake must reach the
            # global enforcer; a non-WG session cannot have fixed priority.
            assert wg.eligible(name,peer,{name:(True,1,1)})
            wg.snapshot(state)
            assert json.loads(wg.STATS.read_text())[0]["connected"]
    # Offline settings migration must retain keys, IDs and counters.
    with patch.object(wg,"iface_identity",return_value=None), patch.object(wg,"validate_route_overlap"):
        previous = json.loads(json.dumps(state))
        try:
            wg.update_settings(state, dict(address="10.0.0.1/16"))
            raise AssertionError("missing migration confirmation")
        except wg.SettingsError:
            pass
        state = wg.update_settings(state, dict(host="wg2.example.com", dns=["8.8.8.8","1.1.1.1"], mtu=1380, address="10.0.0.1/16", confirm_readdress=True))
        peer = state["peers"][name]
        assert peer["ip"] == "10.0.0.2"
        for key in ("private", "public", "id", "rx", "tx"):
            assert peer[key] == previous["peers"][name][key]
        with patch.object(wg, "database_eligibility", return_value={name:(True,2,0)}):
            profile = wg.config(state,name)
            assert "Address = 10.0.0.2/32" in profile
            assert "DNS = 8.8.8.8, 1.1.1.1" in profile
            assert "MTU = 1380" in profile
            assert "Endpoint = wg2.example.com:51820" in profile
        assert wg.plan_peer_addresses(state["peers"], wg.validate_address("10.0.0.1/24"))[name] == "10.0.0.2"
        for bad in (dict(address="10.0.0.0/16"),dict(address="8.8.8.1/24"),dict(dns=["8.8.8.8\nMTU = 1"]),dict(mtu=1501)):
            before = wg.STATE.read_bytes()
            try:
                wg.update_settings(state,bad)
                raise AssertionError("invalid settings accepted")
            except wg.SettingsError:
                assert wg.STATE.read_bytes() == before
        try:
            wg.plan_peer_addresses({"alice":{"ip":"10.0.0.2"},"bob":{"ip":"10.0.0.3"}},wg.validate_address("10.0.0.1/30"))
            raise AssertionError("oversized peer pool accepted")
        except wg.SettingsError:
            pass
    # Simulated live migration failure: ensure the old pool and ledger are
    # restored rather than accepting a half-configured replacement interface.
    kernel = {"up": True}
    original = json.loads(json.dumps(state))
    def fake_stop(s, require_capture=False):
        assert require_capture
        s["peers"][name]["rx"] += 7
        kernel["up"] = False
    def fake_start(s):
        if s["address"] == "10.1.0.1/16":
            raise RuntimeError("simulated bind failure")
        kernel["up"] = True
    with patch.object(wg,"iface_identity",side_effect=lambda: "boot:12" if kernel["up"] else None), patch.object(wg,"validate_route_overlap"), patch.object(wg,"capture"), patch.object(wg,"stop_interface",side_effect=fake_stop), patch.object(wg,"start",side_effect=fake_start), patch.object(wg,"firewall"):
        try:
            wg.update_settings(state, dict(address="10.1.0.1/16",confirm_readdress=True))
            raise AssertionError("failed migration unexpectedly succeeded")
        except wg.SettingsError as e:
            assert "restored" in str(e)
        restored = json.loads(wg.STATE.read_text())
        assert kernel["up"] and restored["address"] == original["address"]
        assert restored["peers"][name]["id"] == original["peers"][name]["id"]
        assert restored["peers"][name]["rx"] == original["peers"][name]["rx"] + 7
    # Each additional listener has its own key and accounting epoch.
    p.write_text(json.dumps(dict(wireguard_enabled=True, wireguard_credential_id=ident, wireguard_primary=True, wireguard_locations=["turkey"])))
    state["locations"] = {"turkey": dict(name="Turkey",host="tr.example.com",port=51821,address="10.78.0.1/16",private="tr-server-secret",public="tr-server-public",peers={},enabled=True,tproxy_port=12601)}
    with wg.location_context(state,"turkey") as child:
        assert wg.IFACE == "swg-turkey"
        with patch.object(wg,"keypair",return_value=("tr-secret","tr-public")):
            wg.enroll(child,name)
        assert child["peers"][name]["id"] == ident
        assert wg.credential_epoch(child["peers"][name]) != ident
        with patch.object(wg,"database_eligibility",return_value={name:(True,2,0)}):
            assert "Endpoint = tr.example.com:51821" in wg.config(child,name)
        child["peers"][name]["rx"] = 123
        wg.save(child)
    assert wg.IFACE == "surena-wg"
    assert json.loads(wg.STATE.read_text())["locations"]["turkey"]["peers"][name]["rx"] == 123
    with patch.object(wg,"iface_identity",return_value=None), patch.object(wg,"validate_route_overlap"), patch.object(wg,"run") as command:
        command.return_value.stdout = ""
        saved = json.loads(json.dumps(state["locations"]["turkey"]["peers"][name]))
        try:
            wg.edit_location(state,"turkey",dict(port=51822))
            raise AssertionError("confirmation required")
        except wg.SettingsError:
            pass
        wg.edit_location(state,"turkey",dict(name="Finland",host="fi.example.com",port=51822,address="10.79.0.1/16",dns=["9.9.9.9"],mtu=1380,confirm_readdress=True))
        child = state["locations"]["turkey"]
        assert child["port"] == 51822 and child["peers"][name]["ip"] == "10.79.0.2"
        for field in ("id","private","public","rx","tx"):
            assert child["peers"][name][field] == saved[field]
        with wg.location_context(state,"turkey"), patch.object(wg,"database_eligibility",return_value={name:(True,2,0)}):
            profile = wg.config(child,name)
            assert "Endpoint = fi.example.com:51822" in profile
            assert "DNS = 9.9.9.9" in profile and "MTU = 1380" in profile
        try:
            wg.edit_location(state,"turkey",dict(port=state["port"],confirm_readdress=True))
            raise AssertionError("duplicate port accepted")
        except wg.SettingsError:
            pass
        assert wg.retire_location(state,"turkey") == []
        child = state["locations"]["turkey"]
        assert child["retired"] and not child["enabled"] and child["peers"][name]["rx"] == saved["rx"]
        with wg.location_context(state,"turkey"):
            try:
                wg.config(child,name)
                raise AssertionError("retired config downloadable")
            except ValueError:
                pass
            with patch.object(wg,"database_eligibility",return_value={name:(True,2,0)}):
                rows = wg.snapshot(child,publish=False)
                assert rows[0]["current_received"] == saved["rx"] and not rows[0]["connected"]
    # Keep a stable observed epoch through periodic rekeys, but permit a new
    # handshake on any selected port, including when another protocol is live.
    epoch={}
    assert wg.observe_handshake(epoch,100,101)==100
    assert wg.observe_handshake(epoch,220,221)==100
    assert wg.observe_handshake(epoch,340,341)==100
    assert wg.observe_handshake(epoch,340,521)==0
    assert wg.observe_handshake(epoch,530,531)==530
    assert wg.observe_handshake(epoch,0,532)==0
    assert wg.observe_handshake(epoch,540,541)==540
    assert wg.observe_handshake({"last_handshake":100},110,111)==100
    assert wg.observe_handshake({"last_handshake":100,"session_started_at":0},110,111)==110
    assert wg.eligible(name,peer,{name:(True,1,5)})
    assert not wg.eligible(name,peer,{name:(False,1,0)})
    with patch.object(wg,"apply_peer_action") as action:
        peer["session_started_at"]=100
        assert not wg.kick_observed_session(state,name,"wireguard@"+peer["id"],101)
        assert not action.called
        assert wg.kick_observed_session(state,name,"wireguard@"+peer["id"],100)
        action.assert_called_once_with(state,name,"kick-session")
    # Create-time DNS and MTU must be validated before starting a listener.
    with patch.object(wg,"iface_identity",return_value="boot:20"), patch.object(wg,"validate_route_overlap"), patch.object(wg,"run") as command, patch.object(wg,"keypair",return_value=("secret","public")), patch.object(wg,"start") as start:
        command.return_value.stdout = ""
        request = dict(id="finland",name="Finland",port=51823,address="10.80.0.1/16",dns=["1.1.1.1","8.8.8.8"],mtu=1280)
        for invalid in (dict(mtu=1501),dict(dns=["invalid"]),dict(dns=[])):
            try:
                wg.add_location(state,dict(request,**invalid))
                raise AssertionError("invalid create settings accepted")
            except wg.SettingsError:
                pass
        assert not start.called
        wg.add_location(state,request)
        child = state["locations"]["finland"]
        assert child["dns"] == ["1.1.1.1","8.8.8.8"] and child["mtu"] == 1280
        assert child["address"] == "10.80.0.1/16"
        assert json.loads(wg.STATE.read_text())["locations"]["finland"]["mtu"] == 1280
    p.write_text(json.dumps(dict(wireguard_enabled=True, wireguard_credential_id="b"*32)))
    assert not wg.metadata_selected(name, peer), "same-name recreation must never inherit an old key"
    assert not wg.eligible(name,peer,{name:(True,2,0)})
print("WireGuard simulated peer, replay, restart, quota count and config regression PASS")

# Existing account opt-in: synthetic pre-WireGuard metadata; no reset/reissue.
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    wg.STATE = root / "state.json"
    wg.CLIENTS = root / "clients"
    wg.CLIENTS.mkdir()
    client = wg.CLIENTS / "legacy-test.json"
    original = dict(name="legacy-test", traffic_limit_bytes=987654321,
                    expires_at="2099-01-01T00:00:00Z", connection_limit=3,
                    subscription_token="synthetic-old-token", nodes=["local","node1"],
                    custom={"integer":9007199254740993}, status="active")
    client.write_text(json.dumps(original))
    state = dict(host="wg.example.com",port=49500,private="synthetic",public="synthetic",peers={})
    with patch.object(wg,"iface_identity",return_value="boot:1"), patch.object(wg,"database_eligibility",return_value={"legacy-test":(True,3,0)}), patch.object(wg,"keypair",return_value=("synthetic-private","synthetic-public")):
        assert wg.enroll_existing(state,"legacy-test")
        added = json.loads(client.read_text())
        assert all(added[k] == v for k,v in original.items())
        peer = state["peers"]["legacy-test"]
        ident = peer["id"]
        assert added["wireguard_credential_id"] == ident and peer["rx"] == 0
        assert not wg.enroll_existing(state,"legacy-test")
        assert state["peers"]["legacy-test"]["id"] == ident
        assert json.loads(client.read_text()) == added
    # Crash between peer persistence and metadata commit: retry reuses key/ID.
    other = wg.CLIENTS / "legacy-other.json"
    other.write_text(json.dumps(dict(original,name="legacy-other")))
    with patch.object(wg,"iface_identity",return_value="boot:1"), patch.object(wg,"database_eligibility",return_value={"legacy-other":(True,3,0)}), patch.object(wg,"keypair",return_value=("private-2","public-2")):
        real_atomic=wg.atomic
        def fail_metadata(path,payload,mode):
            if path == other: raise OSError("injected metadata failure")
            return real_atomic(path,payload,mode)
        with patch.object(wg,"atomic",side_effect=fail_metadata):
            try: wg.enroll_existing(state,"legacy-other")
            except OSError: pass
            else: raise AssertionError("injected failure not detected")
        pending=state["peers"]["legacy-other"]["id"]
        assert not wg.metadata_selected("legacy-other",state["peers"]["legacy-other"])
        assert wg.enroll_existing(state,"legacy-other")
        assert state["peers"]["legacy-other"]["id"] == pending
    with patch.object(wg,"iface_identity",return_value="boot:1"), patch.object(wg,"database_eligibility",return_value={}):
        try: wg.enroll_existing(state,"legacy-other")
        except ValueError: pass
        else: raise AssertionError("ineligible client accepted")
print("EXISTING_ACCOUNT_WIREGUARD_OPT_IN=PASS")

# Initial setup can select a non-overlapping private subnet without changing
# the historical default or silently readdressing an existing installation.
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    with patch.object(wg, "STATE", root / "state.json"), patch.object(wg, "LOCK", root / "lock"), \
         patch.object(wg.os, "geteuid", return_value=0), patch.object(wg, "database_eligibility"), \
         patch.object(wg, "iface_identity", return_value=None), \
         patch.object(wg, "check_initial_setup") as check, \
         patch.object(wg, "keypair", return_value=("private-fixture","public-fixture")) as keys:
        def invoke(action, *extra):
            with patch.object(wg.sys, "argv", ["wireguard", action, "vpn.example.com", "49500", *extra]):
                wg.main()
        invoke("check-setup", "10.79.0.1/16")
        assert str(check.call_args.args[1]) == "10.79.0.1/16"
        assert not wg.STATE.exists()
        keys.assert_not_called()
        invoke("setup", "10.79.0.1/16")
        assert json.loads(wg.STATE.read_text())["address"] == "10.79.0.1/16"
        before = wg.STATE.read_bytes()
        invoke("setup", "10.79.0.1/16")
        invoke("setup")
        assert wg.STATE.read_bytes() == before
        keys.assert_called_once()
        try:
            invoke("setup", "10.80.0.1/16")
        except wg.SettingsError:
            pass
        else:
            raise AssertionError("existing address changed during setup")
        assert wg.STATE.read_bytes() == before
        wg.STATE.unlink()
        check.side_effect = wg.SettingsError("overlap")
        try:
            invoke("setup", "10.77.0.1/16")
        except wg.SettingsError:
            pass
        else:
            raise AssertionError("overlapping setup accepted")
        assert not wg.STATE.exists()
        check.side_effect = None
        invoke("setup")
        assert json.loads(wg.STATE.read_text())["address"] == wg.DEFAULT_ADDRESS
print("WIREGUARD_INITIAL_CUSTOM_ADDRESS_REGRESSION=PASS")

# Port-only edit preserves kernel interface, all peer credentials/counters,
# additional locations, and the original binding on failure.
with tempfile.TemporaryDirectory() as d:
    from types import SimpleNamespace
    root = Path(d)
    old = dict(host="vpn.example.com", port=49503, address="10.79.0.1/16",
               private="server-secret", public="server-public", peers={"alice":dict(id="a"*32,
               private="client-secret", public="client-public", ip="10.79.0.2",
               rx=123, tx=456, raw_rx=12, raw_tx=34, interface="boot:123")},
               locations={"other":dict(port=49505)})
    kernel = {"port":49503, "rules":{49503}, "fail":False}
    def fake_run(*args, **kwargs):
        if args[:2]==("wg","show"):
            return SimpleNamespace(stdout=str(kernel["port"]))
        if args[:2]==("wg","set"):
            target=int(args[-1])
            if kernel["fail"] and target==49504:
                raise RuntimeError("simulated bind race")
            kernel["port"]=target
            return SimpleNamespace(stdout="")
        if args[0]=="iptables":
            port=int(args[args.index("--dport")+1])
            if "-C" in args:
                return SimpleNamespace(returncode=0 if port in kernel["rules"] else 1)
            if "-I" in args: kernel["rules"].add(port)
            if "-D" in args: kernel["rules"].remove(port)
            return SimpleNamespace(returncode=0)
        raise AssertionError(args)
    with patch.object(wg,"STATE",root/"state.json"), patch.object(wg,"ACCOUNTING_SUSPENDED",root/"suspended"), patch.object(wg,"iface_identity",return_value="boot:123"), patch.object(wg,"accounting_service_wants_runtime",return_value=True), patch.object(wg,"database_eligibility"), patch.object(wg,"check_openvpn_reservations"), patch.object(wg,"check_legacy_port_reservation"), patch.object(wg,"check_udp_port_available") as availability, patch.object(wg,"run",side_effect=fake_run), patch.object(wg,"stop_interface") as stop, patch.object(wg,"start") as start:
        wg.save(old)
        for request in (dict(port=49504),dict(port=49505,confirm_port_change=True),dict(port=0),dict(port=True),dict(port=49504,address="10.80.0.1/16",confirm_port_change=True)):
            try: wg.update_settings(old,request)
            except wg.SettingsError: pass
            else: raise AssertionError("invalid or unconfirmed port change accepted")
        availability.side_effect=wg.SettingsError("occupied")
        try: wg.update_settings(old,dict(port=49504,confirm_port_change=True))
        except wg.SettingsError: pass
        else: raise AssertionError("occupied port accepted")
        availability.side_effect=None
        kernel["fail"]=True
        try: wg.update_settings(old,dict(port=49504,confirm_port_change=True))
        except wg.SettingsError as e: assert "restored" in str(e)
        else: raise AssertionError("bind failure accepted")
        assert kernel["port"]==49503 and kernel["rules"]=={49503}
        assert json.loads(wg.STATE.read_text())==old
        kernel["fail"]=False
        updated=wg.update_settings(old,dict(port=49504,confirm_port_change=True))
        assert kernel["port"]==49504 and kernel["rules"]=={49504}
        assert updated["peers"]==old["peers"] and updated["locations"]==old["locations"]
        assert updated["private"]==old["private"] and updated["public"]==old["public"]
        assert json.loads(wg.STATE.read_text())["port"]==49504
        stop.assert_not_called()
        start.assert_not_called()
print("WIREGUARD_PRIMARY_PORT_MIGRATION_REGRESSION=PASS")

# Presentation-only metadata must not change the live listener or peer state.
with tempfile.TemporaryDirectory() as d:
    root = Path(d)
    old = dict(host="wg.example.com", port=51820, address="172.25.0.1/16",
               dns=list(wg.DEFAULT_DNS), mtu=wg.DEFAULT_MTU,
               private="server-secret", public="server-public", peers={"alice":dict(id="a"*32,rx=123,tx=456)})
    with patch.object(wg,"STATE",root/"state.json"), patch.object(wg,"iface_identity",return_value="boot:1"), patch.object(wg,"run") as run, patch.object(wg,"start") as start, patch.object(wg,"stop_interface") as stop:
        wg.save(old)
        updated=wg.update_settings(old,dict(flag="🇩🇪"))
        assert wg.public_settings(updated)["flag"]=="🇩🇪"
        assert json.loads(wg.STATE.read_text())["flag"]=="🇩🇪"
        assert {k:v for k,v in updated.items() if k!="flag"}==old
        assert wg.update_settings(updated,dict(host="new.example.com"))["flag"]=="🇩🇪"
        for invalid in ("<script>", "DE", "🇩", None, 123):
            before=wg.STATE.read_bytes()
            try: wg.update_settings(updated,dict(flag=invalid))
            except wg.SettingsError: pass
            else: raise AssertionError("invalid flag accepted")
            assert wg.STATE.read_bytes()==before
        assert wg.public_settings(wg.update_settings(updated,dict(flag="")))["flag"]==""
        run.assert_not_called()
        start.assert_not_called()
        stop.assert_not_called()
print("WIREGUARD_SUBSCRIPTION_FLAG_REGRESSION=PASS")
