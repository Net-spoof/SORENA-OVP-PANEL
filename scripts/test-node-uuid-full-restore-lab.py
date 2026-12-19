#!/usr/bin/env python3
"""Restore the verified full archive to isolated PostgreSQL and a fresh journal.
Optionally restore the same idle QA node's actual PKI/config through its API.
Never overwrite the main PostgreSQL database or active node journal.
"""
import argparse,fcntl,hashlib,importlib.util,json,os,re,shutil,stat,subprocess,sys,tempfile,time,urllib.request
from pathlib import Path
from unittest.mock import patch
import psycopg2
ROOT=Path(__file__).resolve().parents[1]
SCRIPTS=ROOT/"deploy/master/scripts"
MARK=Path("/etc/surena-node-uuid-persistent-lab.json")
os.umask(0o077)
assert os.geteuid()==0 and os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
assert Path("/etc/surena-isolated-test").read_bytes()==Path("/etc/machine-id").read_bytes()
assert stat.S_ISREG(MARK.lstat().st_mode) and MARK.stat().st_uid==0 and MARK.stat().st_mode&0o077==0
mode=json.loads(MARK.read_text())
assert mode["node_id"]=="sweden-qa" and mode["machine_id"]==Path("/etc/machine-id").read_text().strip()
def run(*args,**kwargs):
    return subprocess.run(args,check=True,timeout=kwargs.pop("timeout",180),text=True,**kwargs)
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module
def health():
    for unit in ("irangate-wireguard.service","irangate-pg-usage-tick.timer","irangate-pg-enforcer.timer","irangate-node-usage-sync.timer"):
        run("systemctl","is-active","--quiet",unit)
    assert not Path("/run/irangate-wireguard-accounting-suspended.json").exists()
    names=set(run("wg","show","interfaces",capture_output=True).stdout.split())
    assert names
    return names
def read_dsn():
    for line in Path("/etc/irangate-db.env").read_text().splitlines():
        if line.startswith("IRANGATE_DB_DSN="):return line.split("=",1)[1].strip()
    raise RuntimeError("DB settings missing")
def inventory(dsn):
    with psycopg2.connect(dsn,connect_timeout=5) as db,db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT node_id,not_before,machine_id FROM public.surena_node_uuid_mode")
        assert cur.fetchall()==[(mode["node_id"],mode["not_before"],mode["machine_id"])]
        cur.execute("SELECT 1 FROM active_sessions WHERE last_seen>now()-interval '90 seconds'")
        assert not cur.fetchone(),"lab must be idle"
        # Exclude mutable timestamps; compare all durable traffic and client policy.
        cur.execute("SELECT client_name,rx_bytes,tx_bytes,total_bytes FROM traffic_totals ORDER BY client_name")
        totals=cur.fetchall()
        cur.execute("""SELECT source_id,client_name,session_fingerprint,rx_bytes,tx_bytes,total_bytes,connected
                       FROM traffic_sources ORDER BY source_id,client_name""")
        sources=cur.fetchall()
        cur.execute("""SELECT client_name,to_jsonb(c)-'updated_at'-'last_seen'
                       FROM clients c ORDER BY client_name""")
        clients=cur.fetchall()
        return totals,sources,clients
def node_config(path):
    nodes=json.loads(path.read_text())["nodes"]
    matches=[n for n in nodes if n["id"]=="sweden-qa"]
    assert len(matches)==1
    n=matches[0]
    assert n["agent_url"]=="http://127.0.0.1:8091" and n["public_ip"]==Path("/etc/surena-lab-node-ip").read_text().strip() and n["token"] and n["enabled"] and not n["is_local"]
    return n
def node_get(node,path,port=5024):
    req=urllib.request.Request("http://127.0.0.1:"+str(port)+path,
            headers={"Authorization":"Bearer "+node["token"],"Cache-Control":"no-cache"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=10) as response:
        raw=response.read(12*1024*1024+1)
    assert len(raw)<=12*1024*1024
    obj=json.loads(raw)
    assert obj["success"] is True
    return obj
def idle(node):
    live=node_get(node,"/accounting/live-batch")
    assert live["capture_only"] is True and live["complete"] is True and live["events"]==[]
    legacy=node_get(node,"/usage",8091)
    assert legacy.get("clients",legacy.get("data"))==[]
def receipt_proof(dsn,checkpoint):
    receipts=[]
    for rec in checkpoint["records"]:
        r=rec.get("receipt",{})
        if r.get("kind")!="main-lab-ack-v1":continue
        e=r["event"]
        if e["connected_since_time_t"]<mode["not_before"]:continue
        ident=[e["client_name"],e["connected_since_time_t"],e["real_address"],e["virtual_ip"]]
        fp="node-uuid-final:"+hashlib.sha256(json.dumps(ident,separators=(",",":")).encode()).hexdigest()
        receipts.append(("sweden-qa@v7-"+e["event_id"],e["client_name"],fp,e["bytes_received"],e["bytes_sent"],e["total_bytes"],False))
    assert receipts
    with psycopg2.connect(dsn,connect_timeout=5) as db,db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("""SELECT source_id,client_name,session_fingerprint,rx_bytes,tx_bytes,total_bytes,connected
                       FROM traffic_sources WHERE source_id=ANY(%s) ORDER BY source_id""",([r[0] for r in receipts],))
        assert cur.fetchall()==sorted(receipts)
    return len(receipts)
def restore_database(importer,payload,checkpoint,main_dsn):
    pgbin=Path(run("pg_config","--bindir",capture_output=True).stdout.strip())
    pgroot=Path(tempfile.mkdtemp(prefix="surena-final-pg.",dir="/var/tmp"))
    import pwd
    user=pwd.getpwnam("postgres")
    os.chown(pgroot,user.pw_uid,user.pw_gid)
    port="55439"
    settings={"IRANGATE_DB_HOST":str(pgroot),"IRANGATE_DB_PORT":port,
              "IRANGATE_DB_NAME":"surena_node_final_test","IRANGATE_DB_USER":"postgres",
              "IRANGATE_DB_PASSWORD":"isolated-unix-socket-fixture"}
    dsn="dbname=surena_node_final_test user=postgres host="+str(pgroot)+" port="+port
    assert psycopg2.extensions.parse_dsn(dsn)!=psycopg2.extensions.parse_dsn(main_dsn)
    started=False
    def pg(command,*args,**kwargs):
        return run("runuser","-u","postgres","--",str(pgbin/command),*args,cwd="/tmp",**kwargs)
    try:
        pg("initdb","-D",str(pgroot/"data"),"-A","trust","--no-locale","-E","UTF8",stdout=subprocess.DEVNULL)
        pg("pg_ctl","-D",str(pgroot/"data"),"-l",str(pgroot/"postgres.log"),"-o",
           "-c listen_addresses='' -c unix_socket_directories="+str(pgroot)+" -p "+port+" -c shared_buffers=32MB -c max_connections=12","-w","start")
        started=True
        pg("createdb","-h",str(pgroot),"-p",port,"surena_node_final_test")
        with patch.object(importer,"db_settings",return_value=settings):
            importer.restore_postgres(payload)
            assert importer.migrate_restored_hourly_audit()=="ALREADY_ENABLED"
        count=receipt_proof(dsn,checkpoint)
        restored=inventory(dsn)
        # Confirm actual restored trigger remains active (not just its TOC).
        with psycopg2.connect(dsn,connect_timeout=5) as db,db.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_trigger WHERE tgname='surena_reject_legacy_uuid_writer' AND tgenabled='O'")
            assert cur.fetchone()
            cur.execute("SELECT client_name FROM clients WHERE block_reason='deleted' LIMIT 1")
            name=cur.fetchone()[0]
            try:
                cur.execute("""INSERT INTO traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes)
                    VALUES('sweden-qa',%s,1,1,2) ON CONFLICT(source_id,client_name)
                    DO UPDATE SET total_bytes=EXCLUDED.total_bytes""",(name,))
            except psycopg2.Error as exc:
                assert "legacy writer forbidden" in str(exc)
            else:raise AssertionError("restored legacy writer fence inactive")
            db.rollback()
        print("FULL_ARCHIVE_POSTGRES_RESTORED=PASS",len(restored[2]),len(restored[1]),flush=True)
        print("RESTORED_UUID_MODE_FENCE_AND_RECEIPTS=PASS",count,flush=True)
        return restored
    finally:
        if started:
            pg("pg_ctl","-D",str(pgroot/"data"),"-m","fast","-w","stop")
        shutil.rmtree(pgroot)
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive",required=True,type=Path)
    parser.add_argument("--apply-idle-node",action="store_true")
    args=parser.parse_args()
    archive=args.archive
    assert archive.parent==Path("/opt/irangate/backups/v2") and archive.name.endswith(".enc")
    assert archive.is_file() and not archive.is_symlink() and archive.stat().st_uid==0 and not archive.stat().st_mode&0o077
    before=health();dsn=read_dsn()
    baseline=inventory(dsn)
    node=node_config(Path("/opt/irangate/webpanel/nodes.json"))
    idle(node)
    sys.path.insert(0,str(SCRIPTS))
    importer=load("surena_import",SCRIPTS/"irangate-backup-v2-import.py")
    recovery=load("surena_recovery",ROOT/"scripts/node-uuid-journal-recovery-lab.py")
    with tempfile.TemporaryDirectory(prefix="surena-full-restore-qa-") as directory:
        root=Path(directory);payload=root/"payload";payload.mkdir(mode=0o700)
        raw=root/"backup.tar.gz"
        env=os.environ.copy();env.pop("SURENA_BACKUP_PASSWORD_FILE",None)
        run("/usr/local/bin/irangate-webpanel","--decrypt-backup-to",str(archive),str(raw),env=env,stdout=subprocess.DEVNULL,timeout=600)
        result=importer.extract_and_validate(raw,payload)
        raw.unlink()
        assert result["success"] and result["node_snapshot_failures"]==0 and result["node_snapshot_count"]>=1
        assert json.loads((payload/"config/node-uuid-lab/mode.json").read_text())==mode
        checkpoint=recovery.canonical(json.loads((payload/"config/node-uuid-lab/journal.json").read_text()))
        assert recovery.canonical(node_get(node,"/accounting/lab-journal-checkpoint"))==checkpoint,"node history changed since archive; refuse stale restore"
        count=recovery.rebuild(checkpoint,root/"fresh-node-journal")
        assert count==len(checkpoint["records"]) and count>0
        print("FRESH_NODE_UUID_JOURNAL_RECONSTRUCTED=PASS",count,flush=True)
        restored=restore_database(importer,payload,checkpoint,dsn)
        # The dump is from the actual lab. Refuse a stale node reapply if any
        # durable billing or account policy changed after taking the archive.
        assert restored==baseline,"database policy or accounting changed since archive; no node restore"
        print("FULL_ARCHIVE_DURABLE_DB_CONTINUITY=PASS",flush=True)
        if args.apply_idle_node:
            archived_node=node_config(payload/"runtime/webpanel/nodes.json")
            assert archived_node["token"]==node["token"]
            assert inventory(dsn)==baseline
            idle(node)
            assert recovery.canonical(node_get(node,"/accounting/lab-journal-checkpoint"))==checkpoint
            snapshot=payload/"nodes/sweden-qa/snapshot.tar.gz.enc"
            # Same isolated node, using its real existing authenticated PKI
            # restore/rollback helper. Never replace or truncate its live journal.
            response=importer.send_node_restore(snapshot,archived_node["token"],node)
            assert response.get("success") is True
            assert response.get("restored") is True and response.get("openvpn_active") is True
            assert response.get("pki_compatibility") is True
            idle(node)
            assert recovery.canonical(node_get(node,"/accounting/lab-journal-checkpoint"))==checkpoint
            receipt_proof(dsn,checkpoint)
            print("REAL_IDLE_NODE_PKI_RESTORE_AND_JOURNAL_PRESERVED=PASS",flush=True)
        run("systemctl","start","irangate-pg-usage-tick.service")
        assert inventory(dsn)==baseline
        assert health()==before
        print("ORIGINAL_MASTER_DATABASE_AND_WIREGUARD_PRESERVED=PASS",flush=True)
    print("FULL_ARCHIVE_RECOVERY_REHEARSAL=PASS",flush=True)
    print("NEW_HOST_AND_IN_PLACE_MASTER_RESTORE_NOT_ENABLED",flush=True)
if __name__=="__main__":
    with open("/run/surena-remote-node-qa.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        main()
