#!/usr/bin/env python3
"""Read-only, fail-closed gate for the already activated isolated UUID master.

No general production activation. A candidate and rollback writer must be
explicitly reviewed byte-for-byte before either can run against the UUID DB.
"""
import argparse,hashlib,json,os,re,stat,sys,urllib.request
from pathlib import Path
MARK=Path("/etc/surena-node-uuid-persistent-lab.json")
DBENV=Path("/etc/irangate-db.env")
BIN=Path("/usr/local/bin")
REVIEWED={
    # Keep exact old writers for rollback. The candidate changes IKE counter
    # watermarks, quota wakes and IKE final journals while retaining UUID identities and receipt fences.
    "irangate-pg-usage-tick.py":("956c8ef8ba08f30d4937e9d8ded2efefb69a2fab","97b313808ac70f8a1fe853c00aff23b7be687094","bad9d295e83bec3237563956c3424a398b4efd68","b003cc09fe8b5d0d5c516bb8eb1af7e1676a6ebd","90907dc967499b599aceffb498f41f2dbe5b20f6","466219f2fa1a1d73f6ea97a94fe9730e4b07066d","c0507484181ca54af35d4165657a2dffcbfb14db"),
    "irangate-node-usage-sync.py":("9d3de4ac25fb85eb18fe669871f0aa7656be6159","0864df37b541876c99fafd5461851731edc89af2"),
    # Preserve the UUID backup format. The candidate adds a separate IKE journal checkpoint.
    "irangate-backup-v2-export.py":("fe4ee1c822af0d2fc8dae6db0cfaa31e0aa77165","ce2cb28e296bdf0c1aa388b1a4bb4a012c8c51e3","e4511637eeaf406bbdd44d47d3ac3f6e21aba3d0","60b1dca636feb1df076073e299858299b9ccca8c","b1e03b72128df4dc04622e1ba074467b5df0a49a","085a9a75c2a90d903300f6ed0e948d93d32f7e77","fc7771d42f3cebaa65cdeff8c3cf5a4c165f1d17"),
    "irangate-backup-v2-import.py":("54572ccc88f80bfeb592fd76e29bbb231bc33cf0","d40253b7c18c249214c44cb84e80ae2ec1dc11dd","32a2290e4c72c4f2f6b30f90180ff0ec2e904b4f","72866e3e50e92cb85b4a216bfdc10f0475ba772b","f59c0d927f6bc5f250ed09f6f46e05ffcd64ae1a"),
    "irangate-node-migrate-restore":("edff9343e692c655cfb0b897a4bf8cd55f0e4758","2b2c02a11857906ab532ebc680b12a470947e715"),
}
def blob(data):
    return hashlib.sha1(("blob "+str(len(data))+"\0").encode()+data).hexdigest()
def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()
def check_code(directory,reviewed=REVIEWED):
    for name,accepted in reviewed.items():
        path=directory/name
        if not path.is_file() or path.is_symlink() or blob(path.read_bytes()) not in accepted:
            raise RuntimeError("unreviewed UUID writer: "+name)
    if reviewed is REVIEWED:
        new_import=blob((directory/"irangate-backup-v2-import.py").read_bytes()) in ("d40253b7c18c249214c44cb84e80ae2ec1dc11dd","72866e3e50e92cb85b4a216bfdc10f0475ba772b","f59c0d927f6bc5f250ed09f6f46e05ffcd64ae1a")
        new_migrate=blob((directory/"irangate-node-migrate-restore").read_bytes())=="2b2c02a11857906ab532ebc680b12a470947e715"
        if new_import or new_migrate:
            module=directory/"irangate_uuid_maintenance.py"
            if not module.is_file() or module.is_symlink() or blob(module.read_bytes())!="1172d07b65502f1f40942f0bef0b2b12a5fe37e1":
                raise RuntimeError("unreviewed UUID restore maintenance module")
def root_file(path):
    s=path.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or stat.S_IMODE(s.st_mode)!=0o600:
        raise RuntimeError("unsafe UUID marker")
    return path.read_text().strip()
def connect():
    import psycopg2
    for line in DBENV.read_text().splitlines():
        if line.startswith("IRANGATE_DB_DSN="):
            return psycopg2.connect(line.split("=",1)[1].strip().strip('"').strip("'"),
                connect_timeout=5,options="-c statement_timeout=15000 -c timezone=UTC")
    raise RuntimeError("DB DSN missing")
def get_node():
    nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
    matches=[n for n in nodes if n.get("id")=="sweden-qa"]
    if len(matches)!=1:raise RuntimeError("UUID node not unique")
    n=matches[0]
    if (n.get("agent_url")!="http://127.0.0.1:8091" or n.get("public_ip")!=root_file(Path("/etc/surena-lab-node-ip"))
            or not n.get("enabled") or n.get("is_local") or not n.get("token")):
        raise RuntimeError("UUID node identity changed")
    return n
def node_fetch(n,path,port=5024):
    req=urllib.request.Request("http://127.0.0.1:"+str(port)+path,
        headers={"Authorization":"Bearer "+n["token"],"Cache-Control":"no-cache"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=10) as r:
        raw=r.read(12*1024*1024+1)
    if len(raw)>12*1024*1024:raise RuntimeError("oversized UUID inventory")
    obj=json.loads(raw)
    if obj.get("success") is not True:raise RuntimeError("node did not confirm inventory")
    return obj
def capture():
    with connect() as db,db.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT to_regclass('public.surena_node_uuid_mode')")
        if cur.fetchone()[0] is None:rows=[]
        else:
            cur.execute("SELECT node_id,not_before,machine_id FROM public.surena_node_uuid_mode ORDER BY node_id")
            rows=cur.fetchall()
        if not rows and not os.path.lexists(MARK):return None
        if len(rows)!=1 or not os.path.lexists(MARK):
            raise RuntimeError("UUID DB/marker mismatch")
        if os.geteuid()!=0 or os.uname().nodename!=root_file(Path("/etc/surena-lab-hostname")):
            raise RuntimeError("active UUID upgrade is isolated-lab only")
        machine=Path("/etc/machine-id").read_text().strip()
        if root_file(Path("/etc/surena-isolated-test"))!=machine:
            raise RuntimeError("machine binding mismatch")
        node,epoch,mid=rows[0]
        mode=dict(node_id=node,not_before=epoch,machine_id=mid)
        if node!="sweden-qa" or mid!=machine or json.loads(root_file(MARK))!=mode:
            raise RuntimeError("UUID mode mismatch")
        cur.execute("SELECT 1 FROM pg_trigger WHERE tgname='surena_reject_legacy_uuid_writer' AND tgenabled='O'")
        if not cur.fetchone():raise RuntimeError("legacy writer fence missing")
        cur.execute("SELECT 1 FROM active_sessions WHERE last_seen>now()-interval '90 seconds' LIMIT 1")
        if cur.fetchone():raise RuntimeError("isolated lab must be idle")
        cur.execute("""SELECT source_id,client_name,session_fingerprint,rx_bytes,tx_bytes,total_bytes,connected
            FROM traffic_sources WHERE source_id=%s OR source_id LIKE %s ORDER BY source_id,client_name""",
            (node,node+"@v7-%"))
        sources=cur.fetchall()
        cur.execute("SELECT to_regclass('public.surena_node_uuid_legacy_seal')")
        if cur.fetchone()[0] is None:seals=[]
        else:
            cur.execute("SELECT node_id,client_name,rx_bytes,tx_bytes,total_bytes,plan_sha256 FROM public.surena_node_uuid_legacy_seal ORDER BY node_id,client_name")
            seals=cur.fetchall()
        n=get_node()
        live=node_fetch(n,"/accounting/live-batch")
        legacy=node_fetch(n,"/usage",8091)
        if live.get("capture_only") is not True or live.get("complete") is not True or live.get("events")!=[] or legacy.get("clients",legacy.get("data"))!=[]:
            raise RuntimeError("node must be idle")
        journal=node_fetch(n,"/accounting/lab-journal-checkpoint")
        if (journal.get("version")!=1 or journal.get("capture_only") is not True or
                journal.get("complete") is not True or not isinstance(journal.get("records"),list)):
            raise RuntimeError("unverified node journal")
        by_source={r[0]:r[1:] for r in sources if r[0].startswith(node+"@v7-")}
        if len(by_source)!=sum(r[0].startswith(node+"@v7-") for r in sources):
            raise RuntimeError("duplicate UUID source")
        for record in journal["records"]:
            receipt=record.get("receipt",{})
            if receipt.get("kind")!="main-lab-ack-v1":continue
            e=receipt["event"]
            if e["connected_since_time_t"]<epoch:continue
            ident=[e["client_name"],e["connected_since_time_t"],e["real_address"],e["virtual_ip"]]
            fp="node-uuid-final:"+hashlib.sha256(json.dumps(ident,separators=(",",":")).encode()).hexdigest()
            expected=(e["client_name"],fp,e["bytes_received"],e["bytes_sent"],e["total_bytes"],False)
            if by_source.get(node+"@v7-"+e["event_id"])!=expected:
                raise RuntimeError("node ACK does not match committed UUID source")
        return {"mode":mode,"sources":digest(sources),"seals":digest(seals),
                "journal":digest(journal),"node":digest(n)}
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("capture","check","inactive"))
    parser.add_argument("--source",type=Path)
    parser.add_argument("--baseline",type=Path)
    args=parser.parse_args()
    state=capture()
    if args.action=="inactive":
        if state is not None:raise RuntimeError("active UUID mode requires journal-aware maintenance")
        return
    if state is not None:
        check_code(BIN)
        if args.source:check_code(args.source)
    if args.action=="capture":
        print(json.dumps(state,sort_keys=True))
    else:
        if not args.baseline or json.loads(args.baseline.read_text())!=state:
            raise RuntimeError("UUID mode, sealed sources or journal changed during upgrade")
        print("UUID_UPGRADE_MODE_AND_JOURNAL_CONTINUITY=PASS")
if __name__=="__main__":
    try:main()
    except Exception as exc:
        # Never print tokens, DB credentials or raw journal content.
        print("UUID_UPGRADE_GUARD_FAIL: "+(str(exc) if type(exc) is RuntimeError else type(exc).__name__),file=sys.stderr)
        sys.exit(1)
