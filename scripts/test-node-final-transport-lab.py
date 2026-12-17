#!/usr/bin/env python3
"""Read-only isolated master proof of final-event transport and legacy delta.
This script must not be used to charge a retired test account.
"""
import importlib.util,json,os,re,sys,urllib.request
from pathlib import Path
import psycopg2
assert os.geteuid()==0 and os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
assert Path("/etc/surena-isolated-test").read_bytes()==Path("/etc/machine-id").read_bytes()
assert Path("/opt/surena-releases/CURRENT").read_text().strip()=="cb28a45d83355ab2695eec942a2f67b2b0120c80"
name=sys.argv[1]
assert re.fullmatch(r"surenaext[0-9a-f]{12}",name)
def module(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
sync=module("sync","/usr/local/bin/irangate-node-usage-sync.py")
db=module("db","/usr/local/bin/irangate-pg-sync-clients.py")
nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
selected=[n for n in nodes if n["id"]=="sweden-qa"]
assert len(selected)==1
node=selected[0]
assert node["agent_url"]=="http://127.0.0.1:8091" and node["public_ip"]==Path("/etc/surena-lab-node-ip").read_text().strip() and node["token"]
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def fetch():
    req=urllib.request.Request("http://127.0.0.1:5024/accounting/finals?limit=128",
        headers={"Authorization":"Bearer "+node["token"],"Cache-Control":"no-cache"})
    with opener.open(req,timeout=10) as response:
        raw=response.read(2*1024*1024+1)
    assert len(raw)<=2*1024*1024
    obj=json.loads(raw)
    assert obj["success"] is True and obj["capture_only"] is True and obj["version"]==1
    assert obj["next_after"] is None,"lab probe expects a single page"
    events=[e for e in obj["events"] if e["client_name"]==name]
    assert len(events)==1
    return events[0]
final=fetch()
assert fetch()==final,"final changed between repeated reads"
assert re.fullmatch(r"[0-9a-f]{32}",final["event_id"])
assert final["total_bytes"]==final["bytes_received"]+final["bytes_sent"]==257703
print("NODE_FINAL_TRANSPORT=PASS",final["total_bytes"],flush=True)
print("NODE_FINAL_REPLAY_IDENTICAL=PASS",flush=True)
state=json.loads(Path("/opt/irangate/traffic/node_usage_state.json").read_text())
key="sweden-qa:"+name
session_key=key+":"+sync.stable_session_id(final)
prior=state["sessions"].get(session_key)
assert isinstance(prior,dict),"legacy session evidence not retained; reconciliation refused"
assert prior["real_address"]==final["real_address"],"endpoint mismatch"
assert type(prior["rx"]) is int and type(prior["tx"]) is int
rx,tx=prior["rx"],prior["tx"]
assert 0<=rx<=final["bytes_received"] and 0<=tx<=final["bytes_sent"]
assert state["totals"][key]=={"rx":rx,"tx":tx},"legacy aggregate contains other usage; reconciliation refused"
with psycopg2.connect(db.DB_ENV_DATA["IRANGATE_DB_DSN"],connect_timeout=5) as conn:
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("""SELECT c.block_reason,t.total_bytes,
            (SELECT sum(delta_total) FROM traffic_totals_audit a WHERE a.client_name=c.client_name AND a.hourly_bucket IS NOT NULL)
            FROM clients c JOIN traffic_totals t USING(client_name) WHERE c.client_name=%s""",(name,))
        row=cur.fetchone()
assert row and row[0]=="deleted","test account not retired"
assert row[1]==row[2]==rx+tx==39742,"historical ledger mismatch"
print("LEGACY_SESSION_IDENTITY_MATCH=PASS")
print("PREVIOUSLY_BILLED_BYTES",rx+tx)
print("UNBILLED_FINAL_DELTA",final["total_bytes"]-rx-tx)
print("READ_ONLY_RECONCILIATION=PASS")
print("RETIRED_ACCOUNT_BILLING_UNCHANGED=PASS")
print("NODE_FINAL_ACK_AND_DATABASE_CONSUMER=NOT_INSTALLED")
