#!/usr/bin/env python3
"""Disposable PostgreSQL integration test. No live VPN services or files."""
import json
import os
import sys
import tempfile
import subprocess
import time
from datetime import datetime,timezone
from pathlib import Path
import psycopg2

REPO=Path(__file__).resolve().parents[1]
SCRIPTS=REPO/"deploy/master/scripts"
sys.path.insert(0,str(SCRIPTS))
from irangate_local_snapshot import make_payload
dsn=os.environ["SURENA_TEST_DSN"]
assert dsn.endswith("/surena_test"),"Use the disposable test database only"
with psycopg2.connect(dsn) as db:
    with db.cursor() as cur:
        cur.execute("SELECT to_regclass('public.clients')")
        assert cur.fetchone()[0] is None,"Test database must be empty"
        cur.execute("\n".join(line for line in (REPO/"deploy/master/postgres/schema.sql").read_text().splitlines() if not line.startswith("\\")))

with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    traffic=root/"traffic"; traffic.mkdir()
    clients=root/"database/clients"; clients.mkdir(parents=True)
    (root/"db.env").write_text("IRANGATE_DB_DSN="+dsn+"\n")
    for i in range(2,7):
        (traffic/f"pg_usage_accounting_v{i}.marker").touch()
    # Run the actual production consumer in a temporary filesystem sandbox.
    code=(SCRIPTS/"irangate-pg-usage-tick.py").read_text()
    code=code.replace("/opt/irangate",str(root)).replace("/etc/irangate-db.env",str(root/"db.env")).replace("/run/lock/irangate-pg-usage-tick.lock",str(root/"tick.lock")).replace("/usr/local/sbin/irangate-wireguard",str(root/"wg"))
    tick=root/"tick.py"; tick.write_text(code)
    wg=root/"wg"; wg.write_text("#!/bin/sh\nexit 0\n"); wg.chmod(0o700)
    stamp=datetime.now(timezone.utc).isoformat()
    def account(name):
        (clients/(name+".json")).write_text(json.dumps({"name":name}))
    def node_row(name,amount):
        return dict(name=name,node_id="remote1",connected=True,current_received=amount,current_sent=0,current_total=amount,node_sessions=[dict(session_id="node@"+"a"*24,real_address="192.0.2.1:1111",virtual_ip="10.8.0.2",connected_since=stamp),dict(session_id="node@"+"b"*24,real_address="192.0.2.1:2222",virtual_ip="10.8.0.3",connected_since=stamp)])
    def local_row(name,amount):
        return dict(client_name=name,connected=True,current_received=amount,current_sent=0,current_total=amount,connected_since=stamp,real_address="192.0.2.2:3333",virtual_ip="10.20.0.2",client_id="1",status_file="/test/status")
    def wg_row(name,identity,amount):
        return dict(client_name=name,session_id=identity,current_received=amount,current_sent=0,current_total=amount,connected=True,connected_since=stamp)
    def write_snapshots(node,local,wire,ike):
        (traffic/"node_current_stats.json").write_text(json.dumps(node))
        payload,rejected=make_payload(local,datetime.now(timezone.utc).isoformat())
        assert rejected==0
        (traffic/"openvpn_session_stats.json").write_text(json.dumps(payload))
        (traffic/"wireguard_current_stats.json").write_text(json.dumps(wire))
        (traffic/"ikev2_current_stats.json").write_text(json.dumps(ike))
    def apply():
        start=time.monotonic()
        subprocess.run([sys.executable,str(tick),"--apply"],env=dict(os.environ,PYTHONPATH=str(SCRIPTS)),check=True,timeout=120)
        return time.monotonic()-start
    def query(sql,args=()):
        with psycopg2.connect(dsn) as db:
            with db.cursor() as cur:
                cur.execute(sql,args if args else None)
                return cur.fetchall()
    account("alive");account("victim")
    mixed=[wg_row("alive","c"*32,30),wg_row("alive","d"*32,40)]
    ike=[dict(client_name="alive",session_id="ike:101",ike_id="101",current_received=50,current_sent=0,current_total=50,connected=True,connected_since=stamp)]
    write_snapshots([node_row("alive",100),node_row("victim",7)],[local_row("alive",20)],mixed,ike)
    apply()
    # Local OpenVPN first sighting establishes a baseline; only subsequent deltas are billed.
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(220,)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name='alive'")==[(6,)]
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(220,)]
    # Load the actual retirement helper with isolated config.
    import importlib.util
    old_argv=sys.argv[:];sys.argv.append("--self-test")
    spec=importlib.util.spec_from_file_location("sync_test",SCRIPTS/"irangate-pg-sync-clients.py")
    sync=importlib.util.module_from_spec(spec);spec.loader.exec_module(sync);sys.argv=old_argv
    sync.DB_ENV_DATA={"IRANGATE_DB_DSN":dsn};sync.IRANGATE_DATA_DIR=root
    try:
        sync.retirement_command("alive")
        raise AssertionError("Live account retirement accepted")
    except RuntimeError:
        pass
    (clients/"victim.json").unlink()
    sync.retirement_command("victim")
    assert query("SELECT count(*) FROM clients WHERE block_reason IS DISTINCT FROM 'deleted'")==[(1,)]
    assert sync.min_api_client_count(1)==1
    write_snapshots([node_row("alive",110),node_row("victim",999),node_row("never-created",99)],[local_row("alive",40)],mixed,ike)
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(250,)]
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='victim'")==[(7,)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name='victim'")==[(0,)]
    assert query("SELECT count(*) FROM clients WHERE client_name='never-created'")==[(0,)]
    assert "victim" not in json.loads((traffic/"global_usage_totals.json").read_text())["totals"]
    # 3,000 synthetic accounts, two remote sessions each, plus mixed protocols.
    rows=[]
    for i in range(3000):
        name=f"load-{i:04d}";account(name);rows.append(node_row(name,100))
    write_snapshots(rows+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
    elapsed=apply()
    assert query("SELECT count(*),sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(3000,300000)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name LIKE 'load-%'")==[(6000,)]
    replay=apply()
    assert query("SELECT sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(300000,)]
    # Execute the actual production ranking SQL over every ordered pair of
    # protocol/listener sources; no privileged VPN services are required.
    import ast
    from itertools import permutations
    tree=ast.parse((SCRIPTS/"irangate-pg-enforcer.py").read_text())
    rank_sql=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="OLDEST_EXCESS_SESSIONS_SQL" for t in n.targets))
    with psycopg2.connect(dsn) as db:
        with db.cursor() as cur:
            cur.execute("INSERT INTO clients(client_name,max_connections) VALUES('rank-test',1)")
            variants=[("wireguard","primary"),("wireguard","extra"),("local","master"),("remote1","node"),("ikev2","sa")]
            for older,newer in permutations(variants,2):
                cur.execute("DELETE FROM active_sessions WHERE client_name='rank-test'")
                for (source,fp),age in [(older,20),(newer,5)]:
                    cur.execute("INSERT INTO active_sessions(source_id,client_name,session_fingerprint,connected_since,last_seen) VALUES(%s,'rank-test',%s,now()-(%s*interval '1 second'),now())",(source,fp,age))
                cur.execute(rank_sql,("rank-test",1,1))
                got=cur.fetchall()
                assert len(got)==1 and (got[0][0],got[0][2])==older,(older,newer,got)
                cur.execute(rank_sql,("rank-test",2,1))
                assert not cur.fetchall(),"Do not evict within the limit"
            cur.execute("DELETE FROM active_sessions WHERE client_name='rank-test'")
            for idx,(source,fp) in enumerate(variants):
                cur.execute("INSERT INTO active_sessions(source_id,client_name,session_fingerprint,connected_since,last_seen) VALUES(%s,'rank-test',%s,now()-(%s*interval '1 second'),now())",(source,fp,50-idx*10))
            cur.execute(rank_sql,("rank-test",3,10))
            assert [(row[0],row[2]) for row in cur.fetchall()]==variants[:2]
    print("NEWEST_SESSION_PRIORITY_PASS 20 ordered protocol/port pairs and limit=3")
    print(f"POSTGRES_INTEGRATION_PASS 3000 accounts / 6000 node sessions: first={elapsed:.2f}s replay={replay:.2f}s")
