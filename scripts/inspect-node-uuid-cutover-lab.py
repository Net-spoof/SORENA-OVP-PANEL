#!/usr/bin/env python3
"""Read-only lab cutover inventory. No usage writes, acknowledgements or timer changes.

An idle window alone is insufficient: legacy cumulative JSON may be ahead
of the durable database even when every client is disconnected.
"""
import hashlib,json,os,re,sys,time,urllib.request
from pathlib import Path

NODE="sweden-qa"
MAX=(1<<63)-1

def counters(rx,tx):
    if any(type(x) is not int or x<0 for x in (rx,tx)) or rx+tx>MAX:
        raise ValueError("invalid legacy counters")
    return rx,tx

def plan(state,db_rows,finals):
    totals=state["totals"]
    if not isinstance(totals,dict):
        raise ValueError("legacy totals missing")
    old={}
    for key,value in totals.items():
        if not isinstance(key,str) or not key.startswith(NODE+":"):
            continue
        name=key[len(NODE)+1:]
        if not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name) or name in (".",".."):
            raise ValueError("invalid legacy account")
        old[name]=counters(value["rx"],value["tx"])
    current={}
    for name,reason,rx,tx,total in db_rows:
        if name in current:
            raise ValueError("duplicate database account")
        if rx is None and tx is None and total is None:
            current[name]=(reason,None)
        else:
            pair=counters(rx,tx)
            if type(total) is not int or total!=sum(pair):
                raise ValueError("invalid database total")
            current[name]=(reason,pair)
    result=dict(legacy_accounts=len(old),matched=0,pending_accounts=0,
        pending_rx=0,pending_tx=0,db_ahead_or_missing_state=0,
        unknown_legacy_accounts=0,retired_legacy_accounts=0,
        retired_unbilled_bytes=0,pending_nonretired_finals=0,
        retired_finals=0,unknown_finals=0)
    pending=[]
    for name in sorted(set(old)|{n for n,(_,p) in current.items() if p is not None}):
        if name not in current:
            result["unknown_legacy_accounts"]+=1
            continue
        reason,pair=current[name]
        pair=pair or (0,0)
        if reason=="deleted":
            result["retired_legacy_accounts"]+=1
            if name in old:
                result["retired_unbilled_bytes"]+=sum(max(0,a-b) for a,b in zip(old[name],pair))
            continue
        if name not in old or any(a<b for a,b in zip(old[name],pair)):
            result["db_ahead_or_missing_state"]+=1
            continue
        drx,dtx=(a-b for a,b in zip(old[name],pair))
        if drx or dtx:
            result["pending_accounts"]+=1
            result["pending_rx"]+=drx
            result["pending_tx"]+=dtx
            pending.append((name,*pair,*old[name]))
        else:
            result["matched"]+=1
    tokens=set()
    for e in finals:
        token=e["event_id"];name=e["client_name"]
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token) or token in tokens:
            raise ValueError("invalid/duplicate final UUID")
        tokens.add(token)
        pair=counters(e["bytes_received"],e["bytes_sent"])
        if type(e["total_bytes"]) is not int or e["total_bytes"]!=sum(pair):
            raise ValueError("invalid final total")
        if name not in current:
            result["unknown_finals"]+=1
        elif current[name][0]=="deleted":
            result["retired_finals"]+=1
        else:
            # No inference from account-wide totals to individual old sessions.
            result["pending_nonretired_finals"]+=1
    result["pending_bytes"]=result["pending_rx"]+result["pending_tx"]
    result["blocking_accounts"]=sum(result[k] for k in ("db_ahead_or_missing_state","unknown_legacy_accounts","pending_nonretired_finals","unknown_finals"))
    result["settlement_plan_sha256"]=hashlib.sha256(json.dumps(pending,separators=(",",":")).encode()).hexdigest()
    return result

def validate_retired_uuid_history(rows,canonical_dir):
    """Allow only disconnected, retired QA evidence, never an active migration.

    A failed rehearsal may have retired an account before its final was
    billed. Keep that live watermark and any remaining node evidence intact.
    Never accept such a row as a committed final or acknowledge it.
    """
    for source,name,reason,connected,fp,rx,tx,total in rows:
        if (not re.fullmatch(r"sweden-qa@v7-[0-9a-f]{32}",source)
                or not re.fullmatch(r"surenaext[0-9a-f]{12}",name)
                or reason!="deleted" or connected is not False
                or not isinstance(fp,str)
                or not re.fullmatch(r"node-uuid-(?:final|live):[0-9a-f]{64}",fp)
                or total!=sum(counters(rx,tx))
                or os.path.lexists(canonical_dir/(name+".json"))):
            raise RuntimeError("Unexpected UUID history: cutover refused")
    return len(rows)

def self_test():
    state={"totals":{"sweden-qa:exact":{"rx":4,"tx":5},
                     "sweden-qa:lag":{"rx":10,"tx":20},
                     "sweden-qa:retired":{"rx":10,"tx":20},
                     "sweden-qa:ahead":{"rx":1,"tx":1},
                     "other:ignored":{"rx":1,"tx":2}}}
    rows=[("exact",None,4,5,9),("lag",None,5,10,15),
          ("retired","deleted",0,0,0),("ahead",None,2,2,4),
          ("absent",None,1,1,2),("fresh",None,None,None,None)]
    finals=[dict(event_id="a"*32,client_name="retired",bytes_received=8,bytes_sent=8,total_bytes=16),
            dict(event_id="b"*32,client_name="fresh",bytes_received=1,bytes_sent=2,total_bytes=3)]
    p=plan(state,rows,finals)
    assert p["matched"]==1 and p["pending_accounts"]==1 and p["pending_bytes"]==15
    assert p["db_ahead_or_missing_state"]==2 and p["retired_unbilled_bytes"]==30
    assert p["retired_finals"]==1 and p["pending_nonretired_finals"]==1 and p["blocking_accounts"]==3
    assert plan(state,rows,finals)==p
    try:plan(state,rows,finals+finals)
    except ValueError:pass
    else:raise AssertionError("duplicate final accepted")
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory)
        row=("sweden-qa@v7-"+"a"*32,"surenaext9cd11fefa820","deleted",False,
             "node-uuid-final:"+"b"*64,257590,250513,508103)
        assert validate_retired_uuid_history([row],root)==1
        interrupted=row[:4]+("node-uuid-live:"+"b"*64,)+row[5:]
        assert validate_retired_uuid_history([interrupted],root)==1
        for bad in (row[:2]+(None,)+row[3:],row[:3]+(True,)+row[4:],
                    row[:4]+("invalid:"+"b"*64,)+row[5:]):
            try:validate_retired_uuid_history([bad],root)
            except RuntimeError:pass
            else:raise AssertionError("unsafe UUID history accepted")
        (root/(row[1]+".json")).touch()
        try:validate_retired_uuid_history([row],root)
        except RuntimeError:pass
        else:raise AssertionError("existing canonical client accepted")
    print("NODE_CUTOVER_PLAN_SELF_TEST=PASS")

def main():
    import psycopg2
    assert os.geteuid()==0 and os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
    marker=Path("/etc/surena-isolated-test")
    assert not marker.is_symlink() and marker.stat().st_uid==0
    assert marker.read_bytes()==Path("/etc/machine-id").read_bytes()
    assert Path("/opt/surena-releases/CURRENT").read_text().strip()=="cb28a45d83355ab2695eec942a2f67b2b0120c80"
    nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
    matches=[n for n in nodes if n["id"]==NODE]
    assert len(matches)==1
    n=matches[0]
    assert n["agent_url"]=="http://127.0.0.1:8091" and n["public_ip"]==Path("/etc/surena-lab-node-ip").read_text().strip() and n["token"] and n["enabled"] and not n["is_local"]
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def fetch(port,path):
        req=urllib.request.Request("http://127.0.0.1:"+str(port)+path,
            headers={"Authorization":"Bearer "+n["token"],"Cache-Control":"no-cache"})
        with opener.open(req,timeout=10) as response:
            raw=response.read(12*1024*1024+1)
        if len(raw)>12*1024*1024:
            raise ValueError("oversized response")
        obj=json.loads(raw)
        assert obj["success"] is True
        return obj
    def inventory():
        obj=fetch(5024,"/accounting/live-batch")
        assert obj["capture_only"] is True and obj["version"]==1 and obj["complete"] is True
        assert isinstance(obj["events"],list)
        usage=fetch(8091,"/usage")
        rows=usage.get("clients",usage.get("data"))
        assert isinstance(rows,list)
        return len(obj["events"]),len(rows)
    def final_inventory():
        events=[];after=""
        for _ in range(32):
            obj=fetch(5024,"/accounting/finals?limit=128&after="+after)
            assert obj["capture_only"] is True and obj["version"]==1 and isinstance(obj["events"],list)
            events.extend(obj["events"])
            cursor=obj["next_after"]
            if cursor is None:return events
            assert re.fullmatch(r"[0-9a-f]{32}",cursor) and cursor>after
            after=cursor
        raise RuntimeError("final inventory page budget exceeded")
    settings={}
    for line in Path("/etc/irangate-db.env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key,value=line.split("=",1);settings[key.strip()]=value.strip()
    def read_db():
        db=psycopg2.connect(settings["IRANGATE_DB_DSN"],connect_timeout=5)
        try:
            db.set_session(readonly=True,isolation_level="REPEATABLE READ")
            with db.cursor() as cur:
                cur.execute("""SELECT c.client_name,c.block_reason,s.rx_bytes,s.tx_bytes,s.total_bytes
                    FROM public.clients c LEFT JOIN public.traffic_sources s
                    ON s.client_name=c.client_name AND s.source_id=%s ORDER BY c.client_name""",(NODE,))
                rows=cur.fetchall()
                cur.execute("SELECT count(*) FROM public.active_sessions WHERE source_id=%s AND last_seen>now()-interval '90 seconds'",(NODE,))
                active=cur.fetchone()[0]
                cur.execute("""SELECT s.source_id,s.client_name,c.block_reason,s.connected,
                    s.session_fingerprint,s.rx_bytes,s.tx_bytes,s.total_bytes
                    FROM public.traffic_sources s JOIN public.clients c USING(client_name)
                    WHERE s.source_id LIKE %s ORDER BY s.source_id,s.client_name""",(NODE+"@v7-%",))
                uuid_rows=cur.fetchall()
            return rows,active,uuid_rows
        finally:db.close()
    path=Path("/opt/irangate/traffic/node_usage_state.json")
    first=inventory()
    state_before=path.read_bytes()
    before=read_db()
    finals=final_inventory()
    time.sleep(2)
    second=inventory()
    state_after=path.read_bytes()
    after=read_db()
    assert first==second==(0,0),"node not verified idle"
    assert before[1]==after[1]==0,"active node source exists"
    canonical_dir=Path("/opt/irangate/database/clients")
    assert canonical_dir.is_dir(),"canonical client inventory missing"
    retained=validate_retired_uuid_history(after[2],canonical_dir)
    print("RETIRED_QA_UUID_HISTORY_PRESERVED",retained,flush=True)
    print("RETIRED_QA_INCOMPLETE_WATERMARKS_PRESERVED",
          sum(r[4].startswith("node-uuid-live:") for r in after[2]),flush=True)
    assert state_before==state_after and before==after,"concurrent accounting update; retry"
    assert finals==final_inventory(),"final inventory changed; retry"
    result=plan(json.loads(state_after),after[0],finals)
    print("NODE_IDLE_LIVE_AND_LEGACY=PASS",flush=True)
    print("NODE_LEGACY_STATE_STABLE=PASS",flush=True)
    print("NODE_CUTOVER_INVENTORY",json.dumps(result,sort_keys=True),flush=True)
    if result["blocking_accounts"]:
        print("NODE_CUTOVER_BLOCKED_UNRECONCILED_HISTORY",flush=True)
        raise SystemExit(2)
    print("NODE_CUTOVER_PREFLIGHT_READ_ONLY=PASS",flush=True)
    print("PRODUCTION_CUTOVER=NOT_ENABLED",flush=True)
    print("DATABASE_AND_NODE_QUEUE_UNCHANGED=YES",flush=True)

if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:
        self_test()
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("Unsupported argument")
