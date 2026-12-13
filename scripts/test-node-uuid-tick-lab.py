#!/usr/bin/env python3
"""Exercise the actual mixed-protocol tick, with an isolated DB and filesystem."""
import importlib.util,json,os,subprocess,sys,tempfile,time,uuid
from pathlib import Path
import psycopg2
from psycopg2.extras import execute_values
ROOT=Path(__file__).resolve().parents[1]
SCRIPTS=ROOT/"deploy/master/scripts"
dsn=os.environ["SURENA_FINAL_TEST_DSN"]
parts=psycopg2.extensions.parse_dsn(dsn)
assert parts.get("dbname")=="surena_node_final_test"
assert parts.get("host","").startswith("/var/tmp/surena-final-pg.")
def query(sql,args=None):
    with psycopg2.connect(dsn) as db,db.cursor() as cur:
        cur.execute(sql,args)
        return cur.fetchall() if cur.description else None
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
audit=load("audit",SCRIPTS/"irangate-pg-hourly-audit.py")
with psycopg2.connect(dsn) as db,db.cursor() as cur:
    cur.execute("SELECT to_regclass('public.clients')")
    assert cur.fetchone()==(None,),"Test DB not empty"
    cur.execute("\n".join(l for l in (ROOT/"deploy/master/postgres/schema.sql").read_text().splitlines() if not l.startswith("\\")))
    assert audit.migrate(cur)=="ENABLED"
with tempfile.TemporaryDirectory(prefix="surena-tick-uuid-") as directory:
    root=Path(directory);traffic=root/"traffic";traffic.mkdir()
    clients=root/"database/clients";clients.mkdir(parents=True)
    (root/"db.env").write_text("IRANGATE_DB_DSN="+dsn+"\n")
    for i in range(2,7):(traffic/f"pg_usage_accounting_v{i}.marker").touch()
    spool=root/"journal";spool.mkdir()
    for sub in ("starts","finals","done"):(spool/sub).mkdir()
    monitor=root/"irangate-openvpn-accounting-hook.py"
    monitor.write_text((SCRIPTS/monitor.name).read_text().replace("/var/lib/surena-openvpn-accounting",str(spool)))
    monitor.chmod(0o700)
    (root/"irangate_local_snapshot.py").write_text((SCRIPTS/"irangate_local_snapshot.py").read_text()
        .replace("/var/lib/surena-openvpn-accounting",str(spool))
        .replace("/usr/local/bin/irangate-openvpn-accounting-hook.py",str(monitor)))
    tick=root/"tick.py"
    tick.write_text((SCRIPTS/"irangate-pg-usage-tick.py").read_text()
        .replace("/opt/irangate",str(root))
        .replace('ENV = Path("/etc/irangate-db.env")','ENV = Path('+repr(str(root/"db.env"))+')')
        .replace("/run/lock/irangate-pg-usage-tick.lock",str(root/"tick.lock"))
        .replace("/usr/local/sbin/irangate-wireguard",str(root/"wg")))
    wg=root/"wg";wg.write_text("#!/bin/sh\nexit 0\n");wg.chmod(0o700)
    from datetime import datetime,timezone
    stamp=datetime.now(timezone.utc).isoformat()
    (traffic/"openvpn_session_stats.json").write_text(json.dumps({"schema_version":6,"counter_kind":"openvpn_session","captured_at":stamp,"sessions":[]}))
    (traffic/"ikev2_current_stats.json").write_text("[]")
    (traffic/"wireguard_current_stats.json").write_text("[]")
    def account(name):
        (clients/(name+".json")).write_text(json.dumps({"name":name}))
    def event(name,rx,tx,token=None,final=False):
        return dict(client_name=name,event_id=token or uuid.uuid4().hex,
            connected_since_time_t=int(time.time()),real_address="192.0.2.1:1234",
            virtual_ip="10.88.0.2",bytes_received=rx,bytes_sent=tx,total_bytes=rx+tx,final=final)
    def snap(events,legacy=None):
        (traffic/"node_uuid_lab_stats.json").write_text(json.dumps(dict(version=1,complete=True,node_id="uuid-qa",events=events)))
        (traffic/"node_current_stats.json").write_text(json.dumps(legacy or []))
    def run(ok=True):
        t=time.monotonic()
        p=subprocess.run([sys.executable,str(tick),"--apply","--node-uuid-lab"],capture_output=True,text=True,timeout=120)
        if (p.returncode==0)!=ok:
            print(p.stdout,p.stderr);raise AssertionError("unexpected tick result")
        return time.monotonic()-t
    def totals(name):
        return query("SELECT total_bytes FROM traffic_totals WHERE client_name=%s",(name,))
    # Reuse the exact real node counters, but only in a disposable DB.
    # No production dump or restore command is allowed here.
    ack_file=os.environ.get("SURENA_FINAL_ACK_EVENT")
    if ack_file:
        from unittest.mock import patch
        import re
        assert parts.get("port")=="55439" and parts.get("user")=="postgres"
        assert set(parts)<= {"dbname","host","port","user"}
        evidence=json.loads(Path(ack_file).read_text())
        live=dict(evidence["live"],final=False)
        final=dict(evidence["final"],final=True)
        name=live["client_name"]
        assert re.fullmatch(r"surenaext[0-9a-f]{12}",name)
        assert all(live[k]==final[k] for k in ("event_id","client_name","connected_since_time_t","real_address","virtual_ip"))
        assert final["bytes_received"]>=live["bytes_received"] and final["bytes_sent"]>=live["bytes_sent"]
        assert final["total_bytes"]>live["total_bytes"]
        account(name)
        settings={"IRANGATE_DB_NAME":parts["dbname"],"IRANGATE_DB_HOST":parts["host"],
                  "IRANGATE_DB_PORT":parts["port"],"IRANGATE_DB_USER":parts["user"],
                  "IRANGATE_DB_PASSWORD":"isolated-unix-socket-fixture"}
        exporter=load("backup_export",SCRIPTS/"irangate-backup-v2-export.py")
        importer=load("backup_import",SCRIPTS/"irangate-backup-v2-import.py")
        def dump(label,profile):
            stage=root/label;stage.mkdir()
            with patch.object(exporter,"read_env_file",return_value=settings),patch.dict(os.environ,{"IRANGATE_BACKUP_PROFILE":profile}):
                exporter.run_pg_dump(stage)
            assert importer.validate_pg_dump(stage)>0
            return stage
        def restore(stage):
            with patch.object(importer,"db_settings",return_value=settings):
                importer.restore_postgres(stage)
                assert importer.migrate_restored_hourly_audit()=="ALREADY_ENABLED"
        def exact(expected,finalized):
            assert totals(name)==[(expected["total_bytes"],)]
            rows=query("""SELECT rx_bytes,tx_bytes,total_bytes,connected,session_fingerprint
                FROM public.traffic_sources WHERE source_id=%s AND client_name=%s""",
                ("uuid-qa@v7-"+expected["event_id"],name))
            assert len(rows)==1
            r=rows[0]
            assert r[:4]==(expected["bytes_received"],expected["bytes_sent"],expected["total_bytes"],not finalized)
            assert r[4].startswith("node-uuid-final:" if finalized else "node-uuid-live:")
        snap([live]);run();exact(live,False)
        before=dump("before-final","full")
        snap([final]);run();exact(final,True)
        full=dump("after-final-full","full")
        compact=dump("after-final-compact","compact")
        for stage,profile in ((full,"FULL"),(compact,"COMPACT")):
            restore(stage);exact(final,True)
            snap([live]);run();exact(final,True)
            snap([final]);run();exact(final,True)
            assert not query("SELECT 1 FROM active_sessions WHERE source_id='uuid-qa'")
            audit_total=query("SELECT COALESCE(sum(delta_total),0) FROM traffic_totals_audit WHERE client_name=%s AND hourly_bucket IS NOT NULL",(name,))[0][0]
            assert audit_total==(final["total_bytes"] if profile=="FULL" else 0)
            print("NODE_UUID_"+profile+"_BACKUP_REPLAY=PASS",flush=True)
        restore(before);exact(live,False)
        # Re-submit the retained acknowledged event from the node, as a
        # recovery fixture. This is not an automatic production restore hook.
        snap([final]);run();exact(final,True)
        snap([final]);run();exact(final,True)
        assert query("SELECT sum(delta_total) FROM traffic_totals_audit WHERE client_name=%s AND hourly_bucket IS NOT NULL",(name,))==[(final["total_bytes"],)]
        query("UPDATE traffic_totals SET rx_bytes=0,tx_bytes=0,total_bytes=0 WHERE client_name=%s",(name,))
        snap([final]);run()
        assert totals(name)==[(0,)]
        print("OLDER_BACKUP_RETAINED_ACK_RECOVERY_AND_RESET=PASS",flush=True)
        print("REAL_EVENT_POSTGRES_BACKUP_ROUNDTRIP=PASS",flush=True)
        print("AUTOMATIC_PRODUCTION_RESTORE_NOT_ENABLED",flush=True)
        raise SystemExit(0)
    for name in ("uuiduser","short","other"):account(name)
    live=event("uuiduser",19000,20742)
    final=dict(live,bytes_received=128848,bytes_sent=128855,total_bytes=257703,final=True)
    short=event("short",120000,130000,final=True)
    legacy=[dict(client_name="uuiduser",node_id="uuid-qa",current_received=999999,current_sent=0,current_total=999999,connected=True),
            dict(client_name="other",node_id="legacy-node",current_received=12345,current_sent=0,current_total=12345,connected=True)]
    wire=dict(client_name="uuiduser",session_id="a"*32,current_received=1000,current_sent=0,current_total=1000,connected=True,connected_since=stamp)
    (traffic/"wireguard_current_stats.json").write_text(json.dumps([wire]))
    snap([live],legacy);run()
    assert totals("uuiduser")==[(40742,)] and totals("other")==[(12345,)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name='uuiduser'")==[(2,)]
    assert not query("SELECT 1 FROM traffic_sources WHERE source_id='uuid-qa'")
    print("MIXED_TICK_LEGACY_EXCLUSION=PASS",flush=True)
    snap([live,final,short],legacy);run()
    assert totals("uuiduser")==[(258703,)] and totals("short")==[(250000,)]
    assert query("SELECT source_id FROM active_sessions WHERE client_name='uuiduser'")==[("wireguard",)]
    assert query("SELECT sum(delta_total) FROM traffic_totals_audit WHERE client_name='uuiduser' AND hourly_bucket IS NOT NULL")==[(258703,)]
    print("MIXED_TICK_FINAL_AND_SHARED_USAGE=PASS",flush=True)
    snap([live,short],legacy);run()
    assert totals("uuiduser")==[(258703,)]
    assert query("SELECT source_id FROM active_sessions WHERE client_name='uuiduser'")==[("wireguard",)]
    assert query("SELECT connected,total_bytes FROM traffic_sources WHERE client_name='uuiduser' AND source_id LIKE 'uuid-qa@v7-%'")==[(False,257703)]
    print("FINAL_STALE_LIVE_NO_RESURRECTION=PASS",flush=True)
    snap([dict(final,bytes_received=1,total_bytes=128856)],legacy);run(False)
    assert totals("uuiduser")==[(258703,)]
    snap([dict(final,client_name="other")],legacy);run(False)
    assert totals("other")==[(12345,)]
    print("CONFLICT_ROLLBACK=PASS",flush=True)
    query("UPDATE traffic_totals SET rx_bytes=0,tx_bytes=0,total_bytes=0 WHERE client_name='uuiduser'")
    snap([final],legacy);run()
    assert totals("uuiduser")==[(0,)]
    print("MIXED_TICK_RESET_REPLAY=PASS",flush=True)
    n=int(os.environ.get("SURENA_FINAL_TEST_USERS","10000"));assert 1<=n<=10000
    names=["bulkqa%05d"%i for i in range(n)]
    with psycopg2.connect(dsn) as db,db.cursor() as cur:
        execute_values(cur,"INSERT INTO clients(client_name) VALUES %s",[(name,) for name in names],page_size=500)
    rows=[event(name,30000,20000) for name in names]
    finals=[dict(r,bytes_received=120000,bytes_sent=130000,total_bytes=250000,final=True) for r in rows]
    snap(rows);a=run()
    snap(finals);b=run()
    snap(rows);c=run()
    assert query("SELECT count(*),sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'bulkqa%'")==[(n,n*250000)]
    assert query("SELECT count(*) FROM active_sessions WHERE source_id='uuid-qa'")==[(0,)]
    assert query("SELECT sum(delta_total) FROM traffic_totals_audit WHERE client_name LIKE 'bulkqa%' AND hourly_bucket IS NOT NULL")==[(n*250000,)]
    print("MIXED_TICK_UUID_SCALE=PASS",n,"live_seconds",round(a,3),"final_seconds",round(b,3),"replay_seconds",round(c,3),flush=True)
    print("ACTUAL_TICK_UUID_LAB=PASS",flush=True)
    print("PRODUCTION_CUTOVER=NOT_ENABLED",flush=True)
