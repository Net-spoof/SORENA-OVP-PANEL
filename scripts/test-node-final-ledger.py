#!/usr/bin/env python3
"""Dedicated empty DB only; never connects to configured production DSN."""
import importlib.util,os,time,uuid
from pathlib import Path
import psycopg2
from psycopg2.extras import execute_values
ROOT=Path(__file__).resolve().parents[1]
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
ledger=load("ledger",ROOT/"scripts/node-final-ledger-lab.py")
audit=load("audit",ROOT/"deploy/master/scripts/irangate-pg-hourly-audit.py")
dsn=os.environ["SURENA_FINAL_TEST_DSN"]
def connect():
    db=psycopg2.connect(dsn,connect_timeout=5)
    assert db.info.dbname=="surena_node_final_test"
    return db
def query(sql,args=None):
    with connect() as db,db.cursor() as cur:
        cur.execute(sql,args)
        return cur.fetchall() if cur.description else None
with connect() as db,db.cursor() as cur:
    cur.execute("SELECT to_regclass('public.clients')")
    assert cur.fetchone()==(None,),"Test DB not empty"
    cur.execute("\n".join(l for l in (ROOT/"deploy/master/postgres/schema.sql").read_text().splitlines() if not l.startswith("\\")))
    assert audit.migrate(cur)=="ENABLED"
    ledger.setup(cur)
    cur.execute("INSERT INTO public.clients(client_name) VALUES ('alice'),('bob'),('retired')")
    cur.execute("UPDATE public.clients SET block_reason='deleted' WHERE client_name='retired'")
    cur.execute("INSERT INTO public.traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes) VALUES ('alice',19000,20742,39742)")
    cur.execute("INSERT INTO public.traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes) VALUES ('sweden-qa','alice',19000,20742,39742)")
def event(name,rx,tx,prx=0,ptx=0):
    return ("sweden-qa",uuid.uuid4().hex,name,1797120000,"192.0.2.1:1234","10.88.0.2",rx,tx,prx,ptx)
# Reproduce measured totals using synthetic directional baseline split.
partial=event("alice",128848,128855,19000,20742)
fresh=event("bob",128848,128855)
def apply(rows):
    with connect() as db,db.cursor() as cur:
        return ledger.apply_batch(cur,rows)
def state(name):
    return query("""SELECT t.total_bytes,s.total_bytes,
        (SELECT COALESCE(sum(delta_total),0) FROM public.traffic_totals_audit a WHERE a.client_name=t.client_name AND hourly_bucket IS NOT NULL)
        FROM public.traffic_totals t JOIN public.traffic_sources s USING(client_name)
        WHERE t.client_name=%s AND s.source_id='sweden-qa'""",(name,))
assert apply([partial,fresh])==(2,217961+257703)
assert state("alice")==[(257703,257703,217961)]
assert state("bob")==[(257703,257703,257703)]
print("PARTIAL_AND_UNSEEN_FINAL_COUNTER=PASS",flush=True)
assert apply([partial,fresh])==(0,0)
assert state("alice")==[(257703,257703,217961)]
print("REPLAY_NEW_CONNECTION=PASS",flush=True)
# Rollback a real transaction after both receipt and counters were written.
extra=list(event("alice",1000,2000));extra[3]+=1;extra=tuple(extra)
with connect() as db,db.cursor() as cur:
    assert ledger.apply_batch(cur,[extra])==(1,3000)
    db.rollback()
assert state("alice")==[(257703,257703,217961)]
assert query("SELECT count(*) FROM public.surena_lab_final_receipts WHERE event_id=%s",(extra[1],))==[(0,)]
assert apply([extra])==(1,3000)
assert apply([extra])==(0,0)
print("PRECOMMIT_ROLLBACK_AND_RETRY=PASS",flush=True)
def reject(rows):
    try:apply(rows)
    except (RuntimeError,ValueError,psycopg2.Error):return
    raise AssertionError("invalid batch accepted")
before=state("alice")
changed=list(partial);changed[6]+=1
reject([tuple(changed)])
duplicate=list(partial);duplicate[1]=uuid.uuid4().hex
reject([tuple(duplicate)])
reject([event("retired",1,2)])
reject([event("unknown",1,2)])
bad=list(event("alice",1,1));bad[8]=2
reject([tuple(bad)])
assert state("alice")==before
print("IDENTITY_CONFLICT_AND_RETIRED_REJECTION=PASS",flush=True)
# A manual reset must not delete receipts or re-charge an acknowledged event.
query("UPDATE public.traffic_totals SET rx_bytes=0,tx_bytes=0,total_bytes=0 WHERE client_name='alice'")
assert apply([partial,extra])==(0,0)
assert state("alice")[0][0]==0
print("RESET_PRESERVES_DEDUPLICATION=PASS",flush=True)
n=int(os.environ.get("SURENA_FINAL_TEST_USERS","10000"))
assert 1<=n<=20000
names=["nodeqa%05d"%i for i in range(n)]
with connect() as db,db.cursor() as cur:
    execute_values(cur,"INSERT INTO public.clients(client_name) VALUES %s",[(name,) for name in names],page_size=500)
events=[event(name,120000,130000) for name in names]
def sweep():
    start=time.monotonic();counts=[0,0]
    for i in range(0,n,512):
        count,delta=apply(events[i:i+512]);counts[0]+=count;counts[1]+=delta
    return counts,time.monotonic()-start
first,elapsed=sweep()
replay,replay_elapsed=sweep()
assert first==[n,n*250000] and replay==[0,0]
assert query("SELECT count(*),sum(total_bytes) FROM public.traffic_totals WHERE client_name LIKE 'nodeqa%'")==[(n,n*250000)]
assert query("SELECT sum(delta_total),sum(hourly_event_count) FROM public.traffic_totals_audit WHERE client_name LIKE 'nodeqa%' AND hourly_bucket IS NOT NULL")==[(n*250000,n)]
assert query("SELECT count(*) FROM public.surena_lab_final_receipts WHERE client_name LIKE 'nodeqa%'")==[(n,)]
print("FINAL_BATCH_SCALE=PASS",n,"first_seconds",round(elapsed,3),"replay_seconds",round(replay_elapsed,3),"delta_bytes",first[1],flush=True)
print("NODE_FINAL_TRANSACTION_LAB=PASS",flush=True)
print("LIVE_CONSUMER_AND_ACK=NOT_INSTALLED",flush=True)

# Fresh UUID path shares live and final watermarks; no caller-supplied baseline.
unified=load("unified",ROOT/"scripts/node-session-ledger-lab.py")
with connect() as db,db.cursor() as cur:
    unified.setup(cur)
    cur.execute("INSERT INTO public.clients(client_name) VALUES ('uuidqa'),('uuidshort')")
def uuid_apply(rows):
    with connect() as db,db.cursor() as cur:
        return unified.apply_batch(cur,rows)
live=(*event("uuidqa",19000,20742)[:8],False)
final=(*live[:6],128848,128855,True)
short=(*event("uuidshort",120000,130000)[:8],True)
assert uuid_apply([live])==39742
assert uuid_apply([live])==0
assert uuid_apply([final,short])==217961+250000
assert uuid_apply([live,short])==0
assert uuid_apply([final])==0
assert state("uuidqa")==[(257703,257703,257703)]
assert state("uuidshort")==[(250000,250000,250000)]
assert query("SELECT final,rx,tx FROM public.surena_lab_node_sessions WHERE client_name='uuidqa'")==[(True,128848,128855)]
for bad in ((*final[:6],128849,128855,False),(*final[:6],1,2,True),(*final[:2],"uuidshort",*final[3:])):
    try:uuid_apply([bad])
    except (RuntimeError,ValueError,psycopg2.Error):pass
    else:raise AssertionError("conflicting live/final UUID accepted")
print("UUID_LIVE_FINAL_STALE_REPLAY=PASS",flush=True)
# Batch test on another fresh set, not the previously charged legacy fixtures.
names2=["uuidscale%05d"%i for i in range(n)]
with connect() as db,db.cursor() as cur:
    execute_values(cur,"INSERT INTO public.clients(client_name) VALUES %s",[(name,) for name in names2],page_size=500)
live_rows=[(*event(name,30000,20000)[:8],False) for name in names2]
final_rows=[(*r[:6],120000,130000,True) for r in live_rows]
def uuid_sweep(rows):
    start=time.monotonic()
    delta=sum(uuid_apply(rows[i:i+512]) for i in range(0,n,512))
    return delta,round(time.monotonic()-start,3)
a,ta=uuid_sweep(live_rows);b,tb=uuid_sweep(final_rows);c,tc=uuid_sweep(live_rows);d,td=uuid_sweep(final_rows)
assert (a,b,c,d)==(n*50000,n*200000,0,0)
assert query("SELECT count(*),sum(total_bytes) FROM public.traffic_totals WHERE client_name LIKE 'uuidscale%'")==[(n,n*250000)]
assert query("SELECT count(*),sum(delta_total) FROM public.traffic_totals_audit WHERE client_name LIKE 'uuidscale%' AND hourly_bucket IS NOT NULL")==[(n,n*250000)]
assert query("SELECT count(*) FROM public.surena_lab_node_sessions WHERE client_name LIKE 'uuidscale%' AND final")==[(n,)]
print("UUID_LIVE_FINAL_SCALE=PASS",n,"live_seconds",ta,"final_seconds",tb,"stale_seconds",tc,"replay_seconds",td,flush=True)
