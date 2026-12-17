#!/usr/bin/env python3
"""Activate persistent UUID accounting ONLY on the machine-bound idle QA master.

No OpenVPN restart, no WireGuard restart, no timer stop. The DB marker and
trigger guard old writer rollback; no automated downgrade is provided.
"""
import fcntl,hashlib,json,os,re,shutil,stat,subprocess,sys,tempfile,time,urllib.request,urllib.error
from pathlib import Path
import psycopg2
ROOT=Path(__file__).resolve().parents[1]
MARK=Path("/etc/surena-node-uuid-persistent-lab.json")
DBENV=Path("/etc/irangate-db.env")
BIN=Path("/usr/local/bin")
UNIT="irangate-pg-usage-tick.service"
TIMER="irangate-pg-usage-tick.timer"
NAMES=("irangate-pg-usage-tick.py","irangate-node-usage-sync.py",
       "irangate-backup-v2-export.py","irangate-backup-v2-import.py","irangate-node-migrate-restore")
os.umask(0o077)
assert os.geteuid()==0 and os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
lab=Path("/etc/surena-isolated-test")
assert stat.S_ISREG(lab.lstat().st_mode) and lab.stat().st_uid==0 and stat.S_IMODE(lab.stat().st_mode)==0o600
machine=Path("/etc/machine-id").read_text().strip()
assert re.fullmatch(r"[0-9a-f]{32}",machine) and lab.read_text().strip()==machine
assert Path("/opt/surena-releases/CURRENT").read_text().strip()=="cb28a45d83355ab2695eec942a2f67b2b0120c80"
assert not os.path.lexists("/etc/surena-node-uuid-runtime-lab.json")
assert not os.path.lexists("/etc/systemd/system/"+UNIT+".d/90-surena-node-uuid-runtime-lab.conf")
env={}
for line in DBENV.read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        k,v=line.split("=",1);env[k.strip()]=v.strip()
dsn=env["IRANGATE_DB_DSN"]
def systemd(*args):
    subprocess.run(["systemctl",*args],check=True,timeout=120,stdout=subprocess.DEVNULL)
def health():
    for u in (TIMER,"irangate-pg-enforcer.timer","irangate-node-usage-sync.timer","irangate-wireguard.service"):
        systemd("is-active","--quiet",u)
    assert not Path("/run/irangate-wireguard-accounting-suspended.json").exists()
    interfaces=set(subprocess.check_output(["wg","show","interfaces"],text=True).split())
    assert interfaces
    return interfaces
def atomic_file(path,data,mode):
    fd,tmp=tempfile.mkstemp(prefix="."+path.name+".",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as out:
            out.write(data);out.flush();os.fchmod(out.fileno(),mode);os.fsync(out.fileno())
        os.replace(tmp,path)
        parent=os.open(path.parent,os.O_DIRECTORY)
        try:os.fsync(parent)
        finally:os.close(parent)
    finally:Path(tmp).unlink(missing_ok=True)
def query(sql,args=()):
    with psycopg2.connect(dsn,connect_timeout=5) as db,db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(sql,args)
        return cur.fetchall()
def mode():
    if query("SELECT to_regclass('public.surena_node_uuid_mode')")[0][0] is None:return []
    return query("SELECT node_id,not_before,machine_id FROM public.surena_node_uuid_mode")
def transport_check():
    nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
    matches=[n for n in nodes if n["id"]=="sweden-qa"]
    assert len(matches)==1
    n=matches[0]
    assert n["agent_url"]=="http://127.0.0.1:8091" and n["public_ip"]==Path("/etc/surena-lab-node-ip").read_text().strip() and n["token"] and n["enabled"] and not n["is_local"]
    req=urllib.request.Request("http://127.0.0.1:5024/accounting/main-lab-receipt?event_id="+os.urandom(16).hex(),
        headers={"Authorization":"Bearer "+n["token"]})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5):
            raise RuntimeError("unexpected receipt")
    except urllib.error.HTTPError as e:
        assert e.code==404 and json.load(e).get("message")=="Receipt pending","node receipt API not ready"
def guard_test():
    db=psycopg2.connect(dsn,connect_timeout=5)
    try:
        with db.cursor() as cur:
            cur.execute("SELECT client_name FROM public.clients WHERE block_reason='deleted' LIMIT 1")
            name=cur.fetchone()[0]
            try:
                cur.execute("""INSERT INTO public.traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes)
                    VALUES('sweden-qa',%s,1,1,2) ON CONFLICT(source_id,client_name)
                    DO UPDATE SET total_bytes=EXCLUDED.total_bytes""",(name,))
            except psycopg2.Error as exc:
                assert "legacy writer forbidden" in str(exc)
            else:raise AssertionError("legacy writer guard did not reject")
    finally:db.rollback();db.close()
    print("PERSISTENT_LEGACY_DB_GUARD=PASS",flush=True)
def main():
    before=health()
    transport_check()
    current=mode()
    if current or os.path.lexists(MARK):
        assert len(current)==1 and MARK.is_file() and not MARK.is_symlink()
        sid,epoch,mid=current[0]
        assert sid=="sweden-qa" and mid==machine
        assert json.loads(MARK.read_text())==dict(node_id=sid,not_before=epoch,machine_id=mid)
        for name in NAMES:
            assert (BIN/name).read_bytes()==(ROOT/"deploy/master/scripts"/name).read_bytes(),"persistent installed writer differs; manual review"
        print("PERSISTENT_UUID_ALREADY_ACTIVE=PASS",flush=True)
    else:
        subprocess.run([sys.executable,str(ROOT/"scripts/inspect-node-uuid-cutover-lab.py")],check=True,timeout=90)
        assert not query("SELECT 1 FROM active_sessions WHERE last_seen>now()-interval '90 seconds'")
        assert not query("""SELECT 1 FROM traffic_sources s JOIN clients c USING(client_name)
            WHERE s.source_id='sweden-qa' AND c.block_reason IS DISTINCT FROM 'deleted'""")
        original=subprocess.check_output(["systemctl","show",UNIT,"-p","ExecStart","--value"],text=True)
        assert "/usr/local/bin/irangate-pg-usage-tick.py --apply" in original
        assert not subprocess.check_output(["systemctl","show",UNIT,"-p","DropInPaths","--value"],text=True).strip()
        for name in NAMES:
            path=BIN/name
            assert path.is_file() and not path.is_symlink()
            compile((ROOT/"deploy/master/scripts"/name).read_bytes(),name,"exec")
        backup=Path(tempfile.mkdtemp(prefix="/root/surena-persistent-code."))
        for name in NAMES:shutil.copy2(BIN/name,backup/name)
        # All tick invocations (including reset-triggered ones) take this
        # lock. Existing legacy sync output cannot be billed after commit.
        with open("/run/lock/irangate-pg-usage-tick.lock","a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            # Avoid a stale admission window. The QA host is idle and not
            # serving customers; refuse all unexpected active accounts.
            subprocess.run([sys.executable,str(ROOT/"scripts/inspect-node-uuid-cutover-lab.py")],check=True,timeout=90)
            epoch=int(time.time())
            value=dict(node_id="sweden-qa",not_before=epoch,machine_id=machine)
            db=psycopg2.connect(dsn,connect_timeout=5)
            committed=False
            commit_attempted=False
            try:
                with db.cursor() as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'")
                    cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
                    cur.execute("""SELECT 1 FROM traffic_sources s JOIN clients c USING(client_name)
                        WHERE s.source_id='sweden-qa' AND c.block_reason IS DISTINCT FROM 'deleted'""")
                    assert not cur.fetchone()
                    cur.execute("SELECT client_name FROM public.clients WHERE block_reason IS DISTINCT FROM 'deleted'")
                    nonretired={r[0] for r in cur.fetchall()}
                    old=json.loads(Path("/opt/irangate/traffic/node_usage_state.json").read_text())["totals"]
                    assert not any(key.startswith("sweden-qa:") and key.split(":",1)[1] in nonretired
                                   for key in old),"unsettled legacy state"
                    cur.execute((ROOT/"scripts/node-uuid-persistent-lab.sql").read_text())
                    cur.execute("INSERT INTO public.surena_node_uuid_mode(node_id,not_before,machine_id) VALUES(%s,%s,%s)",("sweden-qa",epoch,machine))
                    for name in NAMES:atomic_file(BIN/name,(ROOT/"deploy/master/scripts"/name).read_bytes(),0o755)
                    atomic_file(MARK,json.dumps(value,separators=(",",":")).encode(),0o600)
                commit_attempted=True
                db.commit()
                committed=True
            except BaseException:
                db.rollback()
                # If COMMIT outcome is uncertain, retain the guarded new
                # writer/marker. Never silently restore a legacy writer.
                if not commit_attempted:
                    for name in NAMES:atomic_file(BIN/name,(backup/name).read_bytes(),0o755)
                    MARK.unlink(missing_ok=True)
                else:print("PERSISTENT_ACTIVATION_COMMIT_REVIEW_REQUIRED",flush=True)
                raise
            finally:db.close()
        assert committed
        print("PERSISTENT_UUID_ACTIVATED=PASS",flush=True)
        print("PREVIOUS_CODE_BACKUP",backup,flush=True)
    guard_test()
    systemd("start",UNIT)
    assert health()==before
    print("PERSISTENT_NORMAL_TICK_AND_WIREGUARD=PASS",flush=True)
    print("PRODUCTION_NODE_CUTOVER=NOT_ENABLED",flush=True)
if __name__=="__main__":
    with open("/run/surena-remote-node-qa.lock","a") as qa:
        fcntl.flock(qa,fcntl.LOCK_EX|fcntl.LOCK_NB)
        main()
