#!/usr/bin/env python3
import copy
import importlib.util
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj
web = load("check-master-web-access")
guard = load("upgrade-data-guard")
local = 'LISTEN 0 128 127.0.0.1:8080 0.0.0.0:* users:(("irangate",pid=1,fd=1))'
web.check_listeners(local, 8080, 8090, False)
for row in ('0.0.0.0:8080', '[::]:8090', '0.0.0.0:80', '[::]:443', '0.0.0.0:8888'):
    try:
        web.check_listeners(local + '\nLISTEN 0 128 ' + row + ' 0.0.0.0:* users:(("nginx",pid=2,fd=1))', 8080, 8090, False)
    except ValueError:
        pass
    else:
        raise AssertionError("public listener accepted")
assert web.redirect_ok(["301", "https://panel.example.com/api/health"], "panel.example.com", "/api/health")
assert not web.redirect_ok(["200"], "panel.example.com", "/api/health")
assert not web.redirect_ok(["301", "https://evil.example.com/api/health"], "panel.example.com", "/api/health")
assert not web.redirect_ok(["301", "https://panel.example.com:8443/api/health"], "panel.example.com", "/api/health")
cfg = dict(WEBPANEL_PORT="8080", SUBSCRIPTION_PORT="443", PANEL_DOMAIN="panel.example.com", SUBSCRIPTION_SCHEME="https")
def runner(*args):
    if args[0] == "ss":
        return local
    url = args[-1]
    if url.startswith("http:"):
        return "301 " + url.replace("http:", "https:").replace(":80/", "/")
    return "200" if url.endswith("/api/health") else "404"
web.check(cfg, runner)
for invalid in ("http", ""):
    try:
        web.check(dict(cfg, SUBSCRIPTION_SCHEME=invalid), runner)
    except ValueError:
        pass
    else:
        raise AssertionError("insecure subscription accepted")
old = {"version":1, "clients":{"a":[100,"2027-01-01",2,True,True,"traffic_limit"],"b":[200,None,1,True,False,None]}, "totals":{"a":[10,20,30],"b":[0,1,1]}, "blocked":["a"]}
new = copy.deepcopy(old)
new["totals"]["a"] = [11,22,33]
new["clients"]["b"][4:] = [True,"expired"]
new["blocked"].append("b")
assert guard.compare(old,new)==[]
for change in (
    lambda x: x["clients"].pop("b"),
    lambda x: x["clients"]["a"].__setitem__(0,0),
    lambda x: x["clients"]["a"].__setitem__(1,None),
    lambda x: x["clients"]["a"].__setitem__(3,False),
    lambda x: x["clients"]["a"].__setitem__(4,False),
    lambda x: x["totals"]["a"].__setitem__(2,29),
    lambda x: x["totals"].pop("a"),
    lambda x: x["blocked"].remove("a"),
):
    bad = copy.deepcopy(new)
    change(bad)
    assert guard.compare(old,bad), "unsafe data change accepted"
print("MASTER_WEB_ACCESS_AND_DATA_CONTINUITY_REGRESSION=PASS")

# Legacy WG identity fixture: no private keys, no network mutation.
import tempfile
legacy = load("legacy-master-guard")
with tempfile.TemporaryDirectory() as tmp:
    cfgdir = Path(tmp)
    (cfgdir/"wg-irangate.conf").write_text("[Interface]\nListenPort=51888\n")
    def fake(*args):
        if args == ("wg","show","interfaces"): return "wg-irangate surena-wg"
        if args[-1] == "public-key": return "legacy-public-key"
        if args[-1] == "listen-port": return "51888"
        if args[-1] == "allowed-ips": return "peer 10.66.0.2/32"
        if args[0] == "ip": return '[{"flags":["UP"],"addr_info":[{"family":"inet","local":"10.66.0.1","prefixlen":24}]}]'
        raise AssertionError(args)
    first = legacy.capture(fake,cfgdir,True)
    assert set(first["interfaces"]) == {"wg-irangate"}
    assert first["interfaces"]["wg-irangate"]["port"] == 51888
    assert first == legacy.capture(fake,cfgdir,True)
    (cfgdir/"wg-irangate.conf").write_text("changed")
    assert first != legacy.capture(fake,cfgdir,True)
print("LEGACY_WIREGUARD_IDENTITY_REGRESSION=PASS")

# Legacy listener exception is specific to the old backend; strict post-upgrade
# check never accepts it. The shell requires an independent external probe.
legacy_listener = 'LISTEN 0 128 *:8080 *:* users:(("irangate-webpan",pid=1,fd=1))'
web.check_listeners(legacy_listener,8080,8090,False,legacy_backend=True)
for candidate, allow in [(legacy_listener,False),(legacy_listener.replace("irangate-webpan","nginx"),True),(legacy_listener+"\nLISTEN 0 128 *:8090 *:* users:((\"nginx\",pid=2,fd=2))",True)]:
    try:
        web.check_listeners(candidate,8080,8090,False,legacy_backend=allow)
    except ValueError:
        pass
    else:
        raise AssertionError("unsafe legacy listener accepted")
print("LEGACY_WEB_ACCESS_REGRESSION=PASS")

# Upgrade order and rollback accounting cutover guard.
s=(ROOT/"upgrade-surena-master-safe.sh").read_text()
assert s.index('bash "$SRC/scripts/legacy-master-offsite-backup.sh"') < s.index('CHANGED=1\nif')
assert s.index('ISOLATED_TEST_INJECTED_FAILURE_AFTER_CODE') < s.index('LEGACY_ACCOUNTING_STARTED=1')
assert 'elif rollback_code; then' in s
assert 'LEGACY_ACCOUNTING_RECONCILIATION_REQUIRED: candidate retained' in s
print("LEGACY_UPGRADE_ORDER_REGRESSION=PASS")
# Verify that exact official hotfix identities, and only those, enter the
# same protected legacy branch. No source marker alone grants approval.
legacy_branch=s.split("case \"$legacy_tick_hash\" in",1)[1].split("\n    esac",1)[0]
for fingerprint in ("342cc54a9482e8fc5220b2afd7400c5a8c76136c",
                    "9e4aba55efd9663aad6d950cee2cbd437b67789f",
                    "b60c9e85564f206bb7f2819c00c1a492afa95773",
                    "1e743769871810ff52ecdbb33c6699117c31ef54",
                    "75c699711a32fc2c1e4986cf50e430d72dfd356b",
                    "4a6181a3030ad4d413c4a98776bfcb7e7af71dd8",
                    "bf64ef669d8ccf6cbef767d65d50f0fd0f62abdc"):
    assert fingerprint in legacy_branch
assert '*) die "Unrecognized legacy usage-tick hash' in legacy_branch
assert "pg_usage_accounting_v6.marker" in legacy_branch
assert "DropInPaths" in legacy_branch
assert "FragmentPath" in legacy_branch
assert "4a6181a3030ad4d413c4a98776bfcb7e7af71dd8:bf64ef669d8ccf6cbef767d65d50f0fd0f62abdc" in legacy_branch
assert s.index('cp -a "/etc/systemd/system/$unit" "$BACK/units/"') < s.index('CHANGED=1\nif')
assert s.index('systemctl stop irangate-pg-usage-tick.timer',s.index('CHANGED=1\nif')) < s.index('bash "$SRC/scripts/install-wireguard-master.sh" --install-only --no-packages')
assert "5d5bd9bcbe627ca531f753173ed7dee39ad4a5b0" in legacy_branch
assert 'SURENA_LEGACY_REHEARSED_SHA' in s and 'SURENA_OFFSITE_SSH' in s
print("LEGACY_V6_SOURCE_GATE_REGRESSION=PASS")
# Exercise candidate module imports with an obsolete v6 module on sys.path.
# The namespace overlays an existing file, and PYTHONPATH handles absent
# modules on v5. Verify the actual legacy-no-journal export path.
import subprocess, sys, os
offsite=(ROOT/"legacy-master-offsite-backup.sh").read_text()
assert 'unshare --mount --propagation private' in offsite
assert 'mount --bind "$source" "$target"' in offsite
assert 'export PYTHONPATH="$src/deploy/master/scripts"' in offsite
assert offsite.index('LEGACY_BACKUP_CANDIDATE_MODULES=PASS') < offsite.index('exec "$bin" --export-encrypted-backup')
with tempfile.TemporaryDirectory() as tmp:
    fixture=Path(tmp)
    candidate=ROOT.parent/"deploy/master/scripts"
    (fixture/"irangate_local_snapshot.py").write_text("SCHEMA_VERSION=6\n")
    env=dict(os.environ,PYTHONPATH=str(candidate),PYTHONDONTWRITEBYTECODE="1")
    probe="""import sys, importlib.util
from pathlib import Path
import irangate_local_snapshot as j
assert j.SCHEMA_VERSION==6 and not hasattr(j,"FINAL_SPOOL")
# Simulate the private bind overlay without modifying host files.
sys.modules.pop("irangate_local_snapshot")
(Path.cwd()/"irangate_local_snapshot.py").write_bytes((Path(sys.argv[1])/"irangate_local_snapshot.py").read_bytes())
import irangate_local_snapshot as j
j.FINAL_SPOOL=Path.cwd()/"absent-v7-spool"
spec=importlib.util.spec_from_file_location("exporter",Path(sys.argv[1])/"irangate-backup-v2-export.py")
e=importlib.util.module_from_spec(spec);spec.loader.exec_module(e)
assert e.copy_final_accounting_spool(Path.cwd()) is False
e.copy_quarantine_evidence(Path.cwd())
import irangate_uuid_maintenance
assert not j.FINAL_SPOOL.exists()
"""
    subprocess.run([sys.executable,"-B","-c",probe,str(candidate)],cwd=fixture,env=env,check=True)
print("LEGACY_BACKUP_CANDIDATE_IMPORT_REGRESSION=PASS")
# Supplemental archive must not duplicate mutable live accounting or logs.
# The strict canonical exporter captures recoverable state under its lock.
assert "--exclude=etc/openvpn/logs --exclude=opt/irangate/traffic" in offsite
assert "--ignore-failed-read" not in offsite
assert "LEGACY_OFFSITE_RESUMED_BACKUP_VERIFIED" in offsite
assert 'node_snapshot_summary' in offsite and 'n["failed"]==0' in offsite
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    for name in ("etc/openvpn/logs/openvpn.log","opt/irangate/traffic/usage_state.json","etc/openvpn/server.conf","opt/irangate/database/clients/user.json"):
        path=root/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text("fixture")
    out=subprocess.check_output(["tar","-C",tmp,"-cf","-","--exclude=etc/openvpn/logs","--exclude=opt/irangate/traffic","etc","opt"])
    members=subprocess.check_output(["tar","-tf","-"],input=out,text=False).decode().splitlines()
    assert "etc/openvpn/server.conf" in members and "opt/irangate/database/clients/user.json" in members
    assert not any(x.startswith(("etc/openvpn/logs","opt/irangate/traffic")) for x in members)
print("LEGACY_SUPPLEMENTAL_VOLATILE_EXCLUSION_REGRESSION=PASS")



# Hourly migration must happen only after a validated encrypted database
# backup and before starting candidate accounting. Code rollback does not
# overwrite the live PostgreSQL database with the earlier dump.
assert s.index('mv -T "$BACK/.pending.dump.enc" "$BACK/postgresql.dump.enc"') < s.index('python3 -I /usr/local/bin/irangate-pg-hourly-audit.py --apply')
assert s.index('python3 -I /usr/local/bin/irangate-pg-hourly-audit.py --apply') < s.index('ISOLATED_TEST_INJECTED_FAILURE_AFTER_CODE')
gate=s.split('# Explicit fault injection on the dedicated modern lab only.',1)[1].split('run_wg_probe preflight',1)[0]
for guard_text in ('SURENA_STAGING_ROLLBACK_REHEARSAL','isolated_lab_hostname_matches','-z "$PANEL_DOMAIN"','SURENA_CONFIRM_LOCAL_ONLY','cmp -s "$marker" /etc/machine-id','0:600','STAGING_FAULT=1'):
    assert guard_text in gate
print("HOURLY_MIGRATION_UPGRADE_ORDER_AND_LAB_ROLLBACK_GATE=PASS")

# Verify strict management idle proof and idempotent activation planning.
v7=load("enable-openvpn-final-accounting")
empty="TITLE\tOpenVPN 2.5\nHEADER\tCLIENT_LIST\tCommon Name\tReal Address\nEND\n"
assert v7.verified_idle_response(empty)
for invalid in ("", "ENTER PASSWORD:", empty.replace("END\n",""),
                empty.replace("END","CLIENT_LIST\talice\t192.0.2.1:1234\nEND")):
    assert not v7.verified_idle_response(invalid)
with tempfile.TemporaryDirectory() as tmp:
    v7.ROOT=Path(tmp)
    conf=v7.ROOT/"server.conf"
    status=v7.ROOT/"openvpn-status.log"
    conf.write_text(f"status {status}\nmanagement 127.0.0.1 7505\nuser nobody\ngroup nogroup\n")
    configured,key,path=v7.plan(conf)
    assert key=="management:7505" and path==str(status)
    conf.write_text(configured)
    assert v7.plan(conf)[0]==configured
assert "OPENVPN_V7_AUTO_ACTIVATION_PENDING" in s
assert "OPENVPN_V7_MAINTENANCE_REQUIRED" not in s
assert "irangate-openvpn-final-accounting-activate.timer" in s
assert "irangate-enable-openvpn-final-accounting.py" in s
assert "OPENVPN_V7_TIMER_WAS_ACTIVE && safe_to_resume && DONE != 1" in s
assert "install -d -o root -g nogroup -m 0750 \"$OPENVPN_V7_SPOOL\"" in s
assert "install -d -o root -g root -m 0750 \"$OPENVPN_V7_SPOOL\"" not in s
assert "Could not pause the OpenVPN V7 activation timer" in s
service=(ROOT/"irangate-openvpn-final-accounting-activate.service").read_text()
timer=(ROOT/"irangate-openvpn-final-accounting-activate.timer").read_text()
assert "ConditionPathExists=/var/lib/surena-openvpn-accounting/activation-pending" in service
assert "ConditionPathExists=!/var/lib/surena-openvpn-accounting/enabled" in service
assert "ExecStart=/usr/bin/python3 -I /usr/local/sbin/irangate-enable-openvpn-final-accounting.py --apply --defer-if-busy" in service
assert "OnUnitActiveSec=60s" in timer
assert "WantedBy=timers.target" in timer

# Management failures and active sessions must defer, never be mistaken for idle.
class FakeManagement:
    def __init__(self,payload): self.payload=payload
    def __enter__(self): return self
    def __exit__(self,*args): return False
    def settimeout(self,value): pass
    def sendall(self,value): pass
    def recv(self,size):
        payload=self.payload
        self.payload=b""
        return payload
with patch.object(v7.socket,"create_connection",return_value=FakeManagement(empty.encode())):
    v7.require_idle(7505)
for response in (empty.replace("END\n","CLIENT_LIST\talice\t192.0.2.1:1234\nEND\n"), "ENTER PASSWORD:\n"):
    with patch.object(v7.socket,"create_connection",return_value=FakeManagement(response.encode())):
        try:
            v7.require_idle(7505)
        except v7.NotIdle:
            pass
        else:
            raise AssertionError("active or unverifiable listener accepted as idle")
with patch.object(v7.socket,"create_connection",side_effect=OSError("management unavailable")):
    try:
        v7.require_idle(7505)
    except v7.NotIdle:
        pass
    else:
        raise AssertionError("unavailable management socket accepted as idle")
print("OPENVPN_V7_IDLE_DEFER_AND_IDEMPOTENCE_REGRESSION=PASS")

# Capacity widening: /24 main pool -> /16 topology subnet + max-clients,
# IKEv2 pool widened, port locations/custom networks untouched, idempotent,
# net30 ipp entries preserved, apply backs up and restarts only changed
# running services, and the upgrader wires check+apply in safe order.
cap = load("normalize-master-capacity")
legacy_conf = ("port 443\nserver 10.8.0.0 255.255.255.0 10.8.0.2 10.8.0.254\n"
               "ifconfig-pool-persist /etc/openvpn/ipp.txt\n"
               "status /etc/openvpn/openvpn-status.log 10\n")
widened_conf = cap.widen_openvpn_conf(legacy_conf)
assert "topology subnet\nserver 10.8.0.0 255.255.0.0\nmax-clients 8192\n" in widened_conf
assert cap.widen_openvpn_conf(widened_conf) == widened_conf
assert cap.widen_openvpn_conf("server 10.9.0.0 255.255.255.0\n") == "server 10.9.0.0 255.255.255.0\n"
assert "max-clients 20000" in cap.widen_openvpn_conf(
    "max-clients 20000\nserver 10.8.0.0 255.255.255.0\n")
try:
    cap.widen_openvpn_conf("server 10.8.0.0 255.255.255.0\nserver 10.8.0.0 255.255.0.0\n")
except RuntimeError:
    pass
else:
    raise AssertionError("duplicate master server directive accepted")
assert cap.sanitize_ipp(
    "alice,10.8.0.6\nbob,10.8.0.1\ncarol,10.8.1.5\ndave,10.9.0.2\nerin,10.8.0.6\n"
) == "alice,10.8.0.6\ncarol,10.8.1.5\n"
assert cap.widen_swanctl_pool("        addrs = 10.10.0.10-10.10.0.250\n") == \
    "        addrs = 10.10.0.10-10.10.255.250\n"
assert cap.widen_ike_firewall('POOL_CIDR="10.10.0.0/24"\n') == 'POOL_CIDR="10.10.0.0/16"\n'
assert '"subnet": "10.8.0.0/16"' in cap.widen_routing_rules(
    '{"rules": [{"inbound": {"subnet": "10.8.0.0/24"}}]}')
# V7 activator widens the main listener in its own restart window too.
assert v7.widen_main_listener(legacy_conf) == widened_conf
assert v7.widen_main_listener(widened_conf) == widened_conf
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / "etc/openvpn").mkdir(parents=True)
    (root / "etc/openvpn/server.conf").write_text(legacy_conf)
    (root / "etc/openvpn/ipp.txt").write_text("alice,10.8.0.6\nbob,10.8.0.1\n")
    (root / "etc/swanctl/conf.d").mkdir(parents=True)
    (root / "etc/swanctl/conf.d/irangate-ikev2-mschapv2.conf").write_text(
        "pools {\n    irangate-ikev2-pool {\n"
        "        addrs = 10.10.0.10-10.10.0.250\n    }\n}\n")
    changes = cap.plan_changes(root)
    assert [c["kind"] for c in changes] == ["openvpn", "ipp", "swanctl"], changes
    calls = []
    def fake_runner(argv, **kwargs):
        calls.append(argv)
        class Result:
            returncode = 0
            stdout = ""
        return Result()
    backup = root / "backup"
    restarted = cap.apply_changes(changes, backup, runner=fake_runner, nat=False)
    assert restarted == ["openvpn@server.service", "strongswan.service"], calls
    assert "server 10.8.0.0 255.255.0.0" in (root / "etc/openvpn/server.conf").read_text()
    assert (root / "etc/openvpn/ipp.txt").read_text() == "alice,10.8.0.6\n"
    assert (backup / "manifest.json").is_file()
    assert cap.plan_changes(root) == [], "widening must be idempotent"
    # Failure after writes restores originals and restarts again.
    (root / "etc/openvpn/server.conf").write_text(legacy_conf)
    changes = cap.plan_changes(root)
    def failing_runner(argv, **kwargs):
        calls.append(argv)
        class Result:
            returncode = 0
            stdout = ""
        if argv[:2] == ["systemctl", "restart"]:
            raise RuntimeError("restart failed")
        return Result()
    try:
        cap.apply_changes(changes, root / "backup2", runner=failing_runner, nat=False)
    except RuntimeError:
        pass
    else:
        raise AssertionError("failed restart accepted")
    assert (root / "etc/openvpn/server.conf").read_text() == legacy_conf
assert 'normalize-master-capacity.py" --check' in s
assert s.index('normalize-master-capacity.py" --check') < s.index('if [[ "$MODE" == --preflight ]]')
assert s.index('IKEV2_CUTOVER_CREDENTIAL_CONTINUITY_PASS') < s.index('normalize-master-capacity.py" --apply')
assert s.index('normalize-master-capacity.py" --apply') < s.index('restore_runtime post-upgrade')
print("MASTER_CAPACITY_WIDENING_REGRESSION=PASS")


# Candidate and rollback writer allowlist must not accept modified code.
uuid_gate=load("check-node-uuid-upgrade-lab")
with tempfile.TemporaryDirectory() as tmp:
    directory=Path(tmp)
    (directory/"writer.py").write_bytes(b"reviewed writer")
    allow={"writer.py":(uuid_gate.blob(b"reviewed writer"),)}
    uuid_gate.check_code(directory,allow)
    (directory/"writer.py").write_bytes(b"legacy writer")
    try:uuid_gate.check_code(directory,allow)
    except RuntimeError:pass
    else:raise AssertionError("unreviewed rollback accepted")
    (directory/"writer.py").unlink()
    (directory/"real.py").write_bytes(b"reviewed writer")
    (directory/"writer.py").symlink_to(directory/"real.py")
    try:uuid_gate.check_code(directory,allow)
    except RuntimeError:pass
    else:raise AssertionError("symlink writer accepted")
uuid_gate.check_code(ROOT.parent/"deploy/master/scripts")
assert s.index('capture --source "$SRC/deploy/master/scripts"') < s.index('CHANGED=1\nif')
assert 'UUID continuity failed' in s
assert 'check --baseline "$BACK/uuid-baseline.json" || return 1' in s
print("UUID_UPGRADE_AND_ROLLBACK_REVIEWED_WRITERS=PASS")

# The staged full archive can precede a legitimate password rotation. The
# code-only guard must take the late baseline after stopping the writers,
# while still rejecting any actual change after the cutover baseline.
import subprocess
cutover = s.split("# BEGIN IKEV2 CUTOVER GUARD\n",1)[1].split("# END IKEV2 CUTOVER GUARD",1)[0]
assert 'credential_hash[' not in s[s.index('declare -a sensitive='):s.index('CHANGED=1\nif')]
assert s.index('systemctl stop irangate-webpanel',s.index('CHANGED=1\nif')) < s.index('acquire_credential_lock || die')
assert s.index('acquire_credential_lock || die') < s.index('record_credential_hashes || die') < s.index('save_cutover_credentials || die') < s.index('install -m 0755 "$WORK/build/webpanel"')
assert s.index('check_credential_hashes || die "IKEv2 credential data changed during code installation"') < s.index('systemctl start irangate-webpanel\nOK=0')
assert s.index('IKEV2_CUTOVER_CREDENTIAL_CONTINUITY_PASS') < s.index('restore_runtime post-upgrade || die')
assert 'release_credential_lock\n    if [[ "$CHANGED"' in s
assert 'timeout 45 ssh' in cutover
assert '[[ "$expected" == "$actual" ]] || return 1' in cutover
with tempfile.TemporaryDirectory() as tmp:
    # Shell fixture, no real /etc, no real secrets or service changes.
    fixture = r'''
set -Eeuo pipefail
CREDENTIAL_LOCK_HELD=0
credential_files=("$1/users.tsv" "$1/users.conf" "$1/connection.conf")
credential_lock_path="$1/.credentials.lock"
printf 'old\n' > "${credential_files[0]}"
printf 'new-before-cutover\n' > "${credential_files[0]}"
printf 'conf\n' > "${credential_files[1]}"
printf 'connection\n' > "${credential_files[2]}"
acquire_credential_lock
record_credential_hashes
check_credential_hashes
# A separate process cannot take the mutation lock.
if flock -n "$credential_lock_path" true; then exit 91; fi
printf 'unexpected\n' > "${credential_files[0]}"
if check_credential_hashes; then exit 92; fi
printf 'new-before-cutover\n' > "${credential_files[0]}"
check_credential_hashes
rm "${credential_files[1]}"
if check_credential_hashes; then exit 93; fi
printf 'conf\n' > "${credential_files[1]}"
check_credential_hashes
release_credential_lock
flock -n "$credential_lock_path" true
'''
    subprocess.run(["bash","-c",cutover+"\n"+fixture,"fixture",tmp],check=True)
print("IKEV2_CUTOVER_LATE_BASELINE_AND_LOCK_REGRESSION=PASS")

# Bounded retry for changing live counts; never accept rejected identities
# or persistently missing sessions. Exercise the actual embedded function.
import ast
import time
from types import SimpleNamespace
probe=s.split("<<'PY_LEGACY_STATUS'\n",1)[1].split("\nPY_LEGACY_STATUS",1)[0]
fn=next(n for n in ast.parse(probe).body if isinstance(n,ast.FunctionDef) and n.name=="verify_legacy_status")
scope={"time":time}
exec(compile(ast.Module(body=[fn],type_ignores=[]),"<legacy-status-probe>","exec"),scope)
verify=scope["verify_legacy_status"]
samples=iter([(11,0),(10,0),(12,0)])
sleeps=[]
collector=SimpleNamespace(read_status_files=lambda:[None]*12,
    choose_snapshot=lambda rows:(lambda v:({"sessions":[None]*v[0]},v[1],"management_status3"))(next(samples)))
verify(collector,attempts=3,pause=sleeps.append)
assert sleeps==[3,3]
for count,rejected in ((11,0),(12,1)):
    collector.choose_snapshot=lambda rows,c=count,r=rejected:({"sessions":[None]*c},r,"management_status3")
    try:
        verify(collector,attempts=2,pause=lambda seconds:None)
    except SystemExit:
        pass
    else:
        raise AssertionError("unsafe legacy status accepted")
print("LEGACY_OPENVPN_CHURN_RETRY_REGRESSION=PASS")


# Managed menu dispatch: use the exact release channel and safe upgrader,
# never the old checkout repair or a recursively acquired upgrade lock.
menu=(ROOT/"ovp-panel").read_text()
managed=menu.split("# BEGIN MANAGED MENU UPDATE\n",1)[1].split("# END MANAGED MENU UPDATE",1)[0]
assert 'branch=perf/pg-accounting-scale' in managed
assert 'git ls-remote --exit-code' in managed
assert 'd["status"]=="ahead"' in managed and 'd["merge_base_commit"]["sha"]==sha' in managed
assert 'flock' not in managed
assert managed.index('MANAGED_UPDATE_NO_NEW_SOURCE') < managed.index('bash "$work/upgrade.sh" --apply "$latest"')
# Managed WireGuard prefers a secured external probe, but supports the
# explicit local-recovery path when no probe is installed. The safe updater
# retains its mandatory local runtime gates in either case.
assert 'unset SURENA_WG_PROBE SURENA_ALLOW_LOCAL_WG_RECOVERY' in managed
assert 'probe=/etc/irangate/update-wg-probe' in managed
assert 'if [[ -e "$probe" || -L "$probe" ]]' in managed
assert 'export SURENA_WG_PROBE="$probe"' in managed
assert 'export SURENA_ALLOW_LOCAL_WG_RECOVERY=1' in managed
assert 'Configured WireGuard external-client probe is unsafe or not executable' in managed
assert 'managed_update_panel apply\n        return $?' in menu
assert '--check-update)' in menu


def managed_menu_fixture(root):
    # Redirect the entire ledger directory so a real MENU_CHANNEL cannot
    # change the default-channel test during a subsequent Master upgrade.
    fixture = managed.replace("/opt/surena-releases/", str(root) + "/")
    fixture = fixture.replace("/root/surena-menu-update.", str(root / "work."))
    fixture = fixture.replace("/usr/local/bin/irangate-pg-usage-tick.py", str(root / "tick"))
    fixture = fixture.replace("/usr/local/bin/ovp-panel", str(root / "menu"))
    fixture = fixture.replace("/etc/irangate/", str(root) + "/")
    return fixture.replace('== 0:600', '== "$(id -u):600"').replace('== 0 ]]', '== "$(id -u)" ]]')


with tempfile.TemporaryDirectory() as tmp:
    import subprocess
    root=Path(tmp)
    current="a"*40
    adopted="b"*40
    (root/"CURRENT").write_text(current+"\n")
    (root/"MENU_BASELINE").write_text(current+" "+adopted+"\n")
    (root/"MENU_BASELINE").chmod(0o600)
    stub="git() { printf '%s\\t%s\\n' '"+adopted+"' refs/heads/perf/pg-accounting-scale; }\n"
    result=subprocess.run(["bash","-c",stub+managed_menu_fixture(root)+"\nmanaged_update_panel apply"],capture_output=True,text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MANAGED_UPDATE_NO_NEW_SOURCE" in result.stdout
    assert (root/"CURRENT").read_text()==current+"\n"
print("MANAGED_MENU_UPDATE_NOOP_REGRESSION=PASS")

with tempfile.TemporaryDirectory() as tmp:
    import os
    root = Path(tmp)
    stable = "a" * 40
    pinned = "b" * 40
    tip = "c" * 40
    channel = "l2tp-dev"
    ledger = root / "CURRENT"
    configured = root / "MENU_CHANNEL"
    calls = root / "calls"
    ledger.write_text(stable + "\n")
    (root / "tick").write_text("WIREGUARD_TOOL")
    (root / "menu").write_text("--update-readiness) --update-production-blockers)")
    fixture = managed_menu_fixture(root)
    stubs = r'''
git() {
    [[ "${!#}" == "refs/heads/$TEST_BRANCH" ]] || return 1
    printf '%s\t%s\n' "$TEST_TIP" "${!#}"
}
curl() {
    while (( $# )); do
        case "$1" in
            */compare/*)
                local range="${1##*/}"
                printf 'compare %s\n' "$range" >> "$TEST_CALLS"
                local base="${range%%...*}"
                if [[ "$base" == "$TEST_REFUSED_BASE" ]]; then
                    printf '{"status":"diverged"}\n'
                else
                    printf '{"status":"ahead","behind_by":0,"base_commit":{"sha":"%s"},"merge_base_commit":{"sha":"%s"}}\n' "$base" "$base"
                fi
                return
                ;;
            */scripts/upgrade-surena-master-safe.sh)
                printf 'updater %s\n' "$1" >> "$TEST_CALLS"
                [[ "$2" == -o ]] || return 1
                cat > "$3" <<'UPDATER'
set -eu
[[ "$1" == --apply && "$SURENA_EXPECTED_CURRENT" == "$(cat "$TEST_LEDGER")" ]]
[[ "${SURENA_CONFIRM_LOCAL_ONLY:-0}" == "$TEST_LOCAL_ONLY" ]]
[[ "$TEST_APPLY_FAIL" == 0 ]] || exit 7
printf '%s\n' "$2" > "$TEST_LEDGER"
UPDATER
                return
                ;;
        esac
        shift
    done
    return 1
}
'''

    def run_menu(*args, answer="", refused="", fail=False, branch=channel, remote=tip, local_only=False):
        calls.write_text("")
        env = dict(os.environ, TEST_TIP=remote, TEST_BRANCH=branch, TEST_CALLS=str(calls),
                   TEST_LEDGER=str(ledger), TEST_REFUSED_BASE=refused, TEST_APPLY_FAIL=str(int(fail)),
                   TEST_LOCAL_ONLY=str(int(local_only)))
        return subprocess.run(["bash", "-c", stubs + fixture + '\nmanaged_update_panel "$@"', "menu", *args],
                              text=True, input=answer, env=env, capture_output=True, timeout=10)

    assert run_menu("enroll", "not-a-sha").returncode == 2
    assert run_menu("enroll", pinned, refused=pinned).returncode != 0
    assert run_menu("enroll", pinned, refused=stable).returncode != 0
    assert "cancelled" in run_menu("enroll", pinned, answer="n\n").stdout
    assert "updater" not in calls.read_text()
    assert run_menu("enroll", pinned, answer="y\n", fail=True).returncode == 7
    assert not configured.exists() and ledger.read_text() == stable + "\n"
    applied = run_menu("enroll", pinned, answer="y\n")
    assert applied.returncode == 0, applied.stderr
    assert "MANAGED_READINESS_CHANNEL_ENABLED" in applied.stdout
    assert f"compare {pinned}...{tip}" in calls.read_text()
    assert f"compare {stable}...{pinned}" in calls.read_text()
    assert f"/{pinned}/scripts/upgrade-surena-master-safe.sh" in calls.read_text()
    assert ledger.read_text() == pinned + "\n"
    assert configured.read_text() == channel + "\n" and configured.stat().st_mode & 0o777 == 0o600

    checked = run_menu("check")
    assert checked.returncode == 0 and f"Latest source: {tip}" in checked.stdout
    assert "updater" not in calls.read_text() and ledger.read_text() == pinned + "\n"
    (root / "webpanel.env").write_text("PANEL_DOMAIN=\nSUBSCRIPTION_PUBLIC_HOST=127.0.0.1\nSUBSCRIPTION_SCHEME=http\n")
    assert "cancelled" in run_menu("apply", answer="n\n", local_only=True).stdout
    assert "updater" not in calls.read_text()
    updated = run_menu("apply", answer="y\n", local_only=True)
    assert updated.returncode == 0 and ledger.read_text() == tip + "\n", updated.stderr
    configured.unlink()
    assert run_menu("enroll", tip, answer="y\n").returncode == 0
    assert configured.read_text() == channel + "\n" and "updater" not in calls.read_text()

    configured.chmod(0o644)
    assert run_menu("check").returncode != 0
    configured.unlink()
    assert run_menu("check", branch="perf/pg-accounting-scale").returncode == 0
    # PR #37 channel: same pinned/fast-forward contract, separate channel file.
    blockers = "fix/production-blockers-20261218"
    ledger.write_text(stable + "\n")
    if configured.exists(): configured.unlink()
    applied = run_menu("enroll-blockers", pinned, answer="y\n", branch=blockers, local_only=True)
    assert applied.returncode == 0, applied.stderr
    assert "MANAGED_PRODUCTION_BLOCKERS_CHANNEL_ENABLED" in applied.stdout
    assert ledger.read_text() == pinned + "\n"
    assert configured.read_text() == blockers + "\n"
    # Legacy blockers channel migrates to the final l2tp-dev channel.
    checked = run_menu("check", branch=channel)
    assert checked.returncode == 0 and f"Latest source: {tip}" in checked.stdout, checked.stdout + checked.stderr
    assert "MANAGED_UPDATE_CHANNEL_MIGRATION=PASS" in checked.stdout
print("MANAGED_MENU_READINESS_CHANNEL=PASS")

assert 'SURENA_EXPECTED_CURRENT="$current" bash "$work/upgrade.sh" --apply "$latest"' in managed
assert s.index('flock -n 9 || die "Concurrent upgrade detected"') < s.index('Installed release changed since menu confirmation') < s.index('CHANGED=1\nif')
print("MANAGED_UPDATE_RELEASE_LEASE=PASS")
