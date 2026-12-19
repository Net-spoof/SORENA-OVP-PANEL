#!/usr/bin/env python3
"""Validate a real encrypted master backup with a UUID journal checkpoint.
Only the isolated QA master. Never restore into the main database.
"""
import argparse,fcntl,hashlib,importlib.util,json,os,shutil,stat,subprocess,sys,tempfile
from pathlib import Path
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
def health():
    for unit in ("irangate-wireguard.service","irangate-pg-usage-tick.timer","irangate-pg-enforcer.timer","irangate-node-usage-sync.timer"):
        run("systemctl","is-active","--quiet",unit)
    assert not Path("/run/irangate-wireguard-accounting-suspended.json").exists()
    names=set(run("wg","show","interfaces",capture_output=True).stdout.split())
    assert names
    return names
def blob(path):
    data=path.read_bytes()
    return hashlib.sha1(("blob "+str(len(data))+"\0").encode()+data).hexdigest()
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path,help='Validate an existing encrypted master backup without reinstalling code or exporting again')
    args=parser.parse_args()
    before=health()
    env={}
    for line in Path("/etc/irangate-db.env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key,value=line.split("=",1);env[key.strip()]=value.strip()
    with psycopg2.connect(env["IRANGATE_DB_DSN"]) as db,db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SELECT node_id,not_before,machine_id FROM public.surena_node_uuid_mode")
        assert cur.fetchall()==[(mode["node_id"],mode["not_before"],mode["machine_id"])]
        cur.execute("SELECT 1 FROM active_sessions WHERE last_seen>now()-interval '90 seconds'")
        assert not cur.fetchone(),"lab must be idle"
    # Use the actual encrypted coordinator, not a raw tar left on disk.
    env=os.environ.copy()
    env["IRANGATE_NODE_BACKUP_ALLOW_PARTIAL"]="0"
    env["IRANGATE_BACKUP_PROFILE"]="full"
    env.pop("SURENA_BACKUP_PASSWORD_FILE",None)
    if args.archive is not None:
        archive=args.archive
        assert archive.parent==Path("/opt/irangate/backups/v2")
        assert not archive.is_symlink() and archive.is_file() and archive.stat().st_uid==0
        print("EXISTING_ENCRYPTED_BACKUP_REUSED=PASS",flush=True)
    else:
        backup=Path(tempfile.mkdtemp(prefix="/root/surena-uuid-backup-code."))
        names={"irangate-backup-v2-export.py":"25d8cd5e2b4fddc5cdfbe8ebdc567d9100ed1566",
               "irangate-backup-v2-import.py":"8bcce0767b0887104d035dd88025a6dc1632a61b"}
        for name,old in names.items():
            dest=Path("/usr/local/bin")/name
            src=SCRIPTS/name
            assert dest.is_file() and not dest.is_symlink()
            assert blob(dest) in (old,blob(src)),"unexpected installed backup writer"
            compile(src.read_bytes(),name,"exec")
            shutil.copy2(dest,backup/name)
        # Install restore refusal first, so an archive can never be silently
        # interpreted as a legacy restore on this lab.
        for name in reversed(tuple(names)):
            dest=Path("/usr/local/bin")/name
            fd,tmp=tempfile.mkstemp(prefix=".surena-backup-",dir=dest.parent)
            try:
                with os.fdopen(fd,"wb") as out:
                    out.write((SCRIPTS/name).read_bytes());os.fchmod(out.fileno(),0o755)
                    out.flush();os.fsync(out.fileno())
                os.replace(tmp,dest)
            finally:Path(tmp).unlink(missing_ok=True)
        print("UUID_BACKUP_WRITER_INSTALLED=PASS",flush=True)
        print("PREVIOUS_BACKUP_CODE",backup,flush=True)
        output=run("/usr/local/bin/irangate-backup-v2-export",env=env,capture_output=True,timeout=1600)
        archive=Path(output.stdout.strip().splitlines()[-1])
    assert archive.is_file() and not archive.is_symlink() and archive.stat().st_size>0
    assert archive.name.endswith(".enc") and archive.stat().st_mode&0o077==0
    print("ENCRYPTED_MASTER_BACKUP=PASS",archive,flush=True)
    # Import the exact repository sibling modules, not arbitrary CWD modules.
    sys.path.insert(0,str(SCRIPTS))
    import irangate_local_snapshot
    assert Path(irangate_local_snapshot.__file__).resolve()==SCRIPTS/"irangate_local_snapshot.py"
    spec=importlib.util.spec_from_file_location("backup_validation",SCRIPTS/"irangate-backup-v2-import.py")
    importer=importlib.util.module_from_spec(spec);spec.loader.exec_module(importer)
    with tempfile.TemporaryDirectory(prefix="surena-uuid-verify-") as directory:
        root=Path(directory);raw=root/"backup.tar.gz";payload=root/"payload"
        payload.mkdir(mode=0o700)
        run("/usr/local/bin/irangate-webpanel","--decrypt-backup-to",str(archive),str(raw),env=env,stdout=subprocess.DEVNULL,timeout=600)
        assert raw.is_file()
        # Validate structure, checksums, DB dump TOC and nested node archive.
        result=importer.extract_and_validate(raw,payload)
        assert result["success"] is True and result["node_snapshot_failures"]==0
        assert result["node_snapshot_count"]>=1
        raw.unlink()
        assert json.loads((payload/"config/node-uuid-lab/mode.json").read_text())==mode
        journal=json.loads((payload/"config/node-uuid-lab/journal.json").read_text())
        assert journal["complete"] is True
        receipts=[r["receipt"]["event"] for r in journal["records"]
                  if r.get("receipt",{}).get("kind")=="main-lab-ack-v1"
                  and r["receipt"]["event"]["connected_since_time_t"]>=mode["not_before"]]
        assert receipts,"no post-activation receipts in backup"
        toc=run("pg_restore","-l",str(payload/"postgres/irangate.dump"),capture_output=True).stdout
        assert "TABLE DATA public surena_node_uuid_mode" in toc
        assert "TABLE DATA public traffic_sources" in toc
        print("UUID_ARCHIVE_JOURNAL_AND_MODE=PASS",len(journal["records"]),len(receipts),flush=True)
        print("FULL_ARCHIVE_AND_NESTED_NODE_VALIDATION=PASS",flush=True)
    assert health()==before
    print("WIREGUARD_AND_ACCOUNTING_SERVICES_ACTIVE=PASS",flush=True)
    print("UUID_FULL_BACKUP_CHECKPOINT_QA=PASS",flush=True)
    print("FULL_SERVER_RESTORE_AND_REPLACEMENT_NOT_ENABLED",flush=True)
if __name__=="__main__":
    with open("/run/surena-remote-node-qa.lock","a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        main()
