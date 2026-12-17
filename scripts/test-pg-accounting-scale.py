#!/usr/bin/env python3
"""Disposable PostgreSQL integration test. No live VPN services or files."""
import json
import hashlib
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
    # Redirect the configuration assignment only, not the production-path
    # comparisons that protect persistent UUID mode and the lab-only flags.
    env_assignment='ENV = Path("/etc/irangate-db.env")'
    assert code.count(env_assignment)==1
    code=code.replace(env_assignment,'ENV = Path('+repr(str(root/"db.env"))+')')
    code=code.replace("/opt/irangate",str(root)).replace("/run/lock/irangate-pg-usage-tick.lock",str(root/"tick.lock")).replace("/usr/local/sbin/irangate-wireguard",str(root/"wg"))
    assert 'if ENV==Path("/etc/irangate-db.env"):' in code
    print("SCALE_TICK_PRODUCTION_MODE_FENCE_PRESERVED=PASS",flush=True)
    tick=root/"tick.py"; tick.write_text(code)
    spool=root/"journal";spool.mkdir()
    for sub in ("starts","finals"): (spool/sub).mkdir()
    # The monitor subprocess must read the fixture journal, not the
    # installed production hook or its root-owned journal.
    monitor=root/"irangate-openvpn-accounting-hook.py"
    monitor.write_text((SCRIPTS/monitor.name).read_text().replace(
        "/var/lib/surena-openvpn-accounting",str(spool)))
    monitor.chmod(0o700)
    (root/"irangate_local_snapshot.py").write_text(
        (SCRIPTS/"irangate_local_snapshot.py").read_text()
        .replace("/var/lib/surena-openvpn-accounting",str(spool))
        .replace("/usr/local/bin/irangate-openvpn-accounting-hook.py",str(monitor)))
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
    def apply(expect_quota_crossing=None):
        start=time.monotonic()
        result=subprocess.run([sys.executable,str(tick),"--apply"],env=dict(os.environ,PYTHONPATH=str(SCRIPTS)),
                              capture_output=True,text=True,timeout=120)
        elapsed=time.monotonic()-start
        print(result.stdout,end="")
        if result.stderr:
            print(result.stderr,file=sys.stderr,end="")
        result.check_returncode()
        assert "SURENA_OPENVPN_QUARANTINE_MONITOR_FAILED" not in result.stdout
        assert "MIRROR_FAIL" not in result.stdout
        if expect_quota_crossing is not None:
            assert f"quota_threshold_crossed = {expect_quota_crossing}" in result.stdout
        mirror=json.loads((traffic/"global_usage_totals.json").read_text())
        assert mirror["format"]=="postgres-display-v1" and "last" not in mirror
        return elapsed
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
    # A partial or delayed reading for the same IKE epoch may arrive during
    # rekey. Replaying the original counters must not bill either direction.
    write_snapshots([node_row("alive",100),node_row("victim",7)],
                    [local_row("alive",20)],mixed,
                    [dict(ike[0],current_received=20,current_sent=0,current_total=20)])
    apply()
    write_snapshots([node_row("alive",100),node_row("victim",7)],[local_row("alive",20)],mixed,ike)
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(220,)]
    assert query("SELECT rx_bytes,tx_bytes FROM traffic_sources WHERE client_name='alive' AND source_id LIKE 'ikev2@%'")==[(50,0)]
    print("IKEV2_POSTGRES_LATE_SAMPLE_REPLAY=PASS",flush=True)
    ike_path=traffic/"ikev2_current_stats.json"
    proof=ike_path.with_suffix(".meta.json")
    old_seen=query("SELECT last_seen FROM active_sessions WHERE source_id='ikev2' AND client_name='alive'")
    apply()
    assert query("SELECT last_seen FROM active_sessions WHERE source_id='ikev2' AND client_name='alive'")==old_seen
    ike_path.write_text("[]")
    apply()
    assert query("SELECT count(*) FROM active_sessions WHERE source_id='ikev2' AND client_name='alive'")==[(1,)]
    meta={"version":1,"complete":False,"mtime_ns":ike_path.stat().st_mtime_ns,
          "sha256":hashlib.sha256(ike_path.read_bytes()).hexdigest(),
          "boot_id":Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
    proof.write_text(json.dumps(meta))
    apply()
    assert query("SELECT count(*) FROM active_sessions WHERE source_id='ikev2' AND client_name='alive'")==[(1,)]
    proof.write_text(json.dumps(dict(meta,complete=True)))
    apply()
    assert query("SELECT count(*) FROM active_sessions WHERE source_id='ikev2' AND client_name='alive'")==[(0,)]
    assert query("SELECT connected,total_bytes FROM traffic_sources WHERE source_id LIKE 'ikev2@%' AND client_name='alive'")==[(False,50)]
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(220,)]
    ike_path.write_text(json.dumps(ike))
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(220,)]
    assert query("SELECT count(*) FROM active_sessions WHERE source_id='ikev2' AND client_name='alive'")==[(1,)]
    print("IKEV2_AUTHORITATIVE_EMPTY_POSTGRES_PASS")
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
    assert query("UPDATE clients SET traffic_limit_bytes=245 WHERE client_name='alive' RETURNING client_name")==[("alive",)]
    write_snapshots([node_row("alive",110),node_row("victim",999),node_row("never-created",99)],[local_row("alive",40)],mixed,ike)
    apply(expect_quota_crossing=True)
    apply(expect_quota_crossing=False)
    assert query("UPDATE clients SET traffic_limit_bytes=0 WHERE client_name='alive' RETURNING client_name")==[("alive",)]
    print("SHARED_QUOTA_THRESHOLD_CROSSING_AND_REPLAY=PASS")
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(250,)]
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='victim'")==[(7,)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name='victim'")==[(0,)]
    assert query("SELECT count(*) FROM clients WHERE client_name='never-created'")==[(0,)]
    assert "victim" not in json.loads((traffic/"global_usage_totals.json").read_text())["totals"]
    # Real hook/consumer integration: short session, sampled session and replay.
    spec=importlib.util.spec_from_file_location("final_hook",SCRIPTS/"irangate-openvpn-accounting-hook.py")
    hook=importlib.util.module_from_spec(spec);spec.loader.exec_module(hook);hook.SPOOL=spool
    account("short"); account("long")
    env=dict(common_name="short",time_unix=str(int(time.time())),ifconfig_pool_remote_ip="10.8.0.44",trusted_ip="192.0.2.44",trusted_port="1234",bytes_received="1200000",bytes_sent="100")
    hook.record_connect("/test/status",env)
    hook.record_disconnect("/test/status",env)
    env.update(common_name="long",ifconfig_pool_remote_ip="10.8.0.45",bytes_received="100",bytes_sent="20")
    start=hook.record_connect("/test/status",env)
    live=dict(local_row("long",100),current_sent=20,current_total=120,connected_since=datetime.fromtimestamp(int(env["time_unix"]),timezone.utc).isoformat().replace("+00:00","Z"),virtual_ip="10.8.0.45",final_accounting_id=start["token"])
    write_snapshots([node_row("alive",110)],[local_row("alive",40),live],mixed,ike)
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name=%s",("short",))==[(1200100,)]
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name=%s",("long",))==[(120,)]
    env.update(bytes_received="150",bytes_sent="30")
    hook.record_disconnect("/test/status",env)
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name=%s",("long",))==[(180,)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name IN ('short','long')")==[(0,)]
    hook.record_disconnect("/test/status",env)
    apply()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name=%s",("long",))==[(180,)]
    print("OPENVPN_FINAL_POSTGRES_PASS short, live/final delta, stale presence, replay")
    ike_spool=root/"ikev2/finals"
    ike_spool.mkdir(parents=True)
    account("ike-short-qa")
    epoch="6"*24
    final=dict(client_name="ike-short-qa",ike_id="501",ike_epoch=epoch,session_id=f"ike:501:{epoch}",
               connected_since=stamp,connected=False,current_received=8224,current_sent=8224,current_total=16448)
    raw=json.dumps(final,sort_keys=True,separators=(",",":")).encode()
    event=ike_spool/(hashlib.sha256(raw).hexdigest()+".json")
    event.write_bytes(raw)
    apply()
    assert not event.exists()
    assert query("SELECT rx_bytes,tx_bytes,total_bytes FROM traffic_totals WHERE client_name='ike-short-qa'")==[(8224,8224,16448)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name='ike-short-qa'")==[(0,)]
    event.write_bytes(raw)
    apply()
    assert not event.exists()
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='ike-short-qa'")==[(16448,)]
    mirror=json.loads((traffic/"global_usage_totals.json").read_text())
    assert mirror["totals"]["ike-short-qa"]["total"]==16448
    print("IKEV2_FINAL_POSTGRES_PASS short unsampled session, replay and mirror")
    # Synthetic accounts, two remote sessions each, plus mixed protocols.
    n=int(os.environ.get("SURENA_SCALE_USERS","3000"))
    assert 1 <= n <= 20000
    rows=[]
    for i in range(n):
        name=f"load-{i:04d}";account(name);rows.append(node_row(name,100))
    write_snapshots(rows+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
    elapsed=apply()
    assert query("SELECT count(*),sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n,n*100)]
    assert query("SELECT count(*) FROM active_sessions WHERE client_name LIKE 'load-%'")==[(n*2,)]
    # Match the production symptom: a large historical session ledger
    # with a much smaller account inventory. All epochs must survive.
    history=int(os.environ.get("SURENA_SCALE_HISTORY","150000"))
    assert 0 <= history <= 500000
    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        cur.execute("""INSERT INTO traffic_sources
            (source_id,client_name,session_fingerprint,rx_bytes,tx_bytes,total_bytes,connected)
            SELECT 'local@v7-'||md5('history-'||i::text),'load-0000',
                   'history-'||i::text,1,2,3,false
            FROM generate_series(1,%s) AS i""",(history,))
        cur.execute("""INSERT INTO quota_blocks(client_name,blocked,reason,details)
            VALUES('load-0000',true,'traffic_limit','{"fixture":true}'::jsonb)""")
    replay=apply()
    mirror_file=traffic/"global_usage_totals.json"
    mirror=json.loads(mirror_file.read_text())
    assert mirror["totals"]["load-0000"]=={"rx":100,"tx":0,"total":100}
    assert mirror["blocked"]["load-0000"]=={"fixture":True,"reason":"traffic_limit"}
    assert len(mirror["totals"])==n+4
    assert mirror_file.stat().st_size < 180*(n+4)+4096
    assert query("SELECT count(*),COALESCE(sum(total_bytes),0) FROM traffic_sources WHERE session_fingerprint LIKE 'history-%'")==[(history,3*history)]
    print(f"COMPACT_MIRROR_SCALE_PASS accounts={n} historical_epochs={history} bytes={mirror_file.stat().st_size} replay_seconds={replay:.3f}s")
    # Refuse importing the display mirror before reading DB configuration.
    importer=root/"legacy-import-fixture.py"
    importer.write_text((SCRIPTS/"irangate-pg-import-usage-state.py").read_text()
        .replace("/etc/irangate-db.env",str(root/"never-connect.env"))
        .replace("/opt/irangate/traffic/global_usage_totals.json",str(mirror_file)))
    refused=subprocess.run([sys.executable,str(importer)],capture_output=True,text=True,timeout=10)
    assert refused.returncode!=0 and "Display-only PostgreSQL mirror" in refused.stderr
    print("COMPACT_MIRROR_LEGACY_IMPORT_REFUSED=PASS")
    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        cur.execute("DELETE FROM quota_blocks WHERE client_name='load-0000'")
    assert query("SELECT sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n*100,)]
    # All active users gain traffic simultaneously. Replay must not bill twice.
    changed=[node_row(row["name"],125) for row in rows]
    write_snapshots(changed+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
    delta_elapsed=apply()
    assert query("SELECT sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n*125,)]
    apply()
    assert query("SELECT sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n*125,)]
    print(f"ALL_USERS_DELTA_PASS users={n} elapsed={delta_elapsed:.3f}s")
    audit_count, audit_max, audit_delta = query(
        "SELECT count(*),max(length(query_text)),sum(delta_total) FROM traffic_totals_audit "
        "WHERE client_name LIKE 'load-%' AND delta_total=25"
    )[0]
    assert audit_count==n and audit_delta==n*25 and audit_max<512
    print(f"COMPACT_AUDIT_PASS records={audit_count} max_query_chars={audit_max}")

    # An authoritative remote snapshot must remove exactly the missing
    # presence key and replace metadata even when a session id is retained.
    reduced=[dict(row) for row in changed]
    replacement=dict(reduced[0]["node_sessions"][0],connected_since="2026-01-01T00:00:00+00:00")
    reduced[0]["node_sessions"]=[replacement]
    write_snapshots(reduced+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
    apply()
    assert query("SELECT count(*) FROM active_sessions WHERE client_name LIKE 'load-%'")==[(n*2-1,)]
    assert query("SELECT session_fingerprint,connected_since FROM active_sessions WHERE source_id='remote1' AND client_name='load-0000'")==[(
        replacement["session_id"],datetime.fromisoformat(replacement["connected_since"]))]
    assert query("SELECT sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n*125,)]
    write_snapshots(changed+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
    apply()
    assert query("SELECT count(*) FROM active_sessions WHERE client_name LIKE 'load-%'")==[(n*2,)]
    print("PRESENCE_RECONCILIATION_PASS remove, restore, metadata replacement, unchanged usage")

    # Apply the real additive migration to a populated legacy fixture.
    import importlib.util
    migration_spec=importlib.util.spec_from_file_location("hourly_audit",REPO/"scripts/migrate-hourly-audit.py")
    migration=importlib.util.module_from_spec(migration_spec)
    migration_spec.loader.exec_module(migration)
    # Optional real pg_dump / pg_restore rehearsal. Only the disposable
    # loopback test database is ever passed to the actual backup helpers.
    backup_rehearsal=os.environ.get("SURENA_BACKUP_ROUNDTRIP","0")=="1"
    if backup_rehearsal:
        from unittest.mock import patch
        from psycopg2.extensions import parse_dsn
        cfg=parse_dsn(dsn)
        assert cfg["dbname"]=="surena_test" and cfg["host"]=="127.0.0.1"
        assert set(cfg)<= {"dbname","host","port","user","password"}
        settings={"IRANGATE_DB_NAME":cfg["dbname"],"IRANGATE_DB_HOST":cfg["host"],
                  "IRANGATE_DB_PORT":cfg.get("port","5432"),"IRANGATE_DB_USER":cfg["user"],
                  "IRANGATE_DB_PASSWORD":cfg["password"]}
        def load_backup_module(name):
            spec=importlib.util.spec_from_file_location(name,SCRIPTS/name)
            module=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
        backup_export=load_backup_module("irangate-backup-v2-export.py")
        backup_import=load_backup_module("irangate-backup-v2-import.py")
        essential_tables=("clients","traffic_totals","traffic_sources","quota_blocks")
        history_tables=("traffic_totals_audit","enforcement_events","active_sessions")
        def fingerprint(tables):
            return {table:query("SELECT count(*),md5(COALESCE(string_agg(h,',' ORDER BY h),'')) "
                "FROM (SELECT md5(to_jsonb(t)::text) AS h FROM public."+table+" t) AS rows")[0]
                for table in tables}
        def dump_fixture(label,profile):
            stage=root/label
            stage.mkdir()
            with patch.object(backup_export,"read_env_file",return_value=settings),patch.dict(os.environ,{"IRANGATE_BACKUP_PROFILE":profile}):
                backup_export.run_pg_dump(stage)
            assert backup_import.validate_pg_dump(stage)>0
            return stage
        def restore_fixture(stage):
            with patch.object(backup_import,"db_settings",return_value=settings):
                backup_import.restore_postgres(stage)
        def activate_restored_fixture():
            with patch.object(backup_import,"db_settings",return_value=settings):
                return backup_import.migrate_restored_hourly_audit()
        legacy_fingerprint=fingerprint(essential_tables+history_tables)
        legacy_dump=dump_fixture("legacy-full","full")
    raw_before=query("SELECT id,changed_at,client_name,old_total,new_total,delta_total,query_text FROM traffic_totals_audit ORDER BY id")
    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        assert migration.migrate(cur)=="ENABLED"
        assert migration.migrate(cur)=="ALREADY_ENABLED"
    assert query("SELECT id,changed_at,client_name,old_total,new_total,delta_total,query_text FROM traffic_totals_audit ORDER BY id")==raw_before
    # Verify a reset in the middle of an hour is still detailed, while
    # positive accounting deltas remain exact. Roll back the fixture.
    db=psycopg2.connect(dsn)
    try:
        with db.cursor() as cur:
            cur.execute("INSERT INTO clients(client_name) VALUES('hourly-audit-fixture')")
            cur.execute("INSERT INTO traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes) VALUES('hourly-audit-fixture',60,40,100)")
            for rx,tx in [(5,7),(2,3)]:
                cur.execute("SET LOCAL surena.audit_mode = 'hourly-v1'")
                cur.execute("UPDATE traffic_totals SET rx_bytes=rx_bytes+%s,tx_bytes=tx_bytes+%s,total_bytes=total_bytes+%s WHERE client_name='hourly-audit-fixture'",(rx,tx,rx+tx))
            cur.execute("SET LOCAL surena.audit_mode = 'raw'")
            cur.execute("UPDATE traffic_totals SET rx_bytes=0,tx_bytes=0,total_bytes=0 WHERE client_name='hourly-audit-fixture'")
            cur.execute("SET LOCAL surena.audit_mode = 'hourly-v1'")
            cur.execute("UPDATE traffic_totals SET rx_bytes=4,tx_bytes=1,total_bytes=5 WHERE client_name='hourly-audit-fixture'")
            cur.execute("SET LOCAL surena.audit_mode = 'raw'")
            cur.execute("UPDATE traffic_totals SET rx_bytes=6,tx_bytes=1,total_bytes=7 WHERE client_name='hourly-audit-fixture'")
            cur.execute("SELECT hourly_event_count,hourly_rx_delta,hourly_tx_delta,delta_total,old_total,new_total FROM traffic_totals_audit WHERE client_name='hourly-audit-fixture' AND hourly_bucket IS NOT NULL")
            assert cur.fetchall()==[(3,11,11,22,None,None)]
            cur.execute("SELECT old_total,new_total,delta_total FROM traffic_totals_audit WHERE client_name='hourly-audit-fixture' AND hourly_bucket IS NULL ORDER BY id")
            assert cur.fetchall()==[(117,0,-117),(5,7,2)]
    finally:
        db.rollback()
        db.close()
    assert query("SELECT count(*) FROM traffic_totals_audit WHERE client_name='hourly-audit-fixture'")==[(0,)]
    # Real tick with the migrated trigger, followed by a duplicate snapshot.
    changed=[node_row(row["name"],150) for row in rows]
    write_snapshots(changed+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
    apply()
    apply()
    assert query("SELECT sum(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n*150,)]
    assert query("SELECT count(*),sum(hourly_event_count),sum(delta_total) FROM traffic_totals_audit WHERE client_name LIKE 'load-%' AND hourly_bucket IS NOT NULL")==[(n,n,n*25)]
    assert query("SELECT id,changed_at,client_name,old_total,new_total,delta_total,query_text FROM traffic_totals_audit WHERE hourly_bucket IS NULL ORDER BY id")==raw_before
    print("HOURLY_AUDIT_MIGRATION_PASS raw history preserved; reset/correction detailed; transactional rollup and replay exact")


    # Optional sustained synthetic workload. Keep CI's normal regression fast.
    # No production database, services or client inventory are used.
    soak_cycles=int(os.environ.get("SURENA_SOAK_CYCLES","0"))
    assert 0 <= soak_cycles <= 120
    if soak_cycles:
        import math
        import resource
        import statistics
        period=10.0
        changed_times=[]
        replay_times=[]
        cycle_times=[]
        missed=0
        amount=150
        baseline_audit=query("SELECT COALESCE(sum(COALESCE(hourly_event_count,1)),0) FROM traffic_totals_audit WHERE client_name LIKE 'load-%'")[0][0]
        baseline_audit_rows=query("SELECT count(*) FROM traffic_totals_audit WHERE client_name LIKE 'load-%'")[0][0]
        baseline_audit_delta=query("SELECT sum(delta_total) FROM traffic_totals_audit WHERE client_name LIKE 'load-%'")[0][0]
        audit_size_before=query("SELECT pg_total_relation_size('traffic_totals_audit')")[0][0]
        db_size_before=query("SELECT pg_database_size(current_database())")[0][0]
        expected_events=0
        for cycle in range(1,soak_cycles+1):
            started=time.monotonic()
            # Five changing snapshots followed by one identical counter replay.
            if cycle % 6:
                amount+=25
                expected_events+=n
                changed=[node_row(row["name"],amount) for row in rows]
            write_snapshots(changed+[node_row("alive",110)],[local_row("alive",40)],mixed,ike)
            duration=apply()
            (changed_times if cycle % 6 else replay_times).append(duration)
            assert query("SELECT count(*),sum(total_bytes),min(total_bytes),max(total_bytes) FROM traffic_totals WHERE client_name LIKE 'load-%'")==[(n,n*amount,amount,amount)]
            assert query("SELECT count(*) FROM active_sessions WHERE client_name LIKE 'load-%'")==[(n*2,)]
            elapsed_cycle=time.monotonic()-started
            cycle_times.append(elapsed_cycle)
            missed+=int(elapsed_cycle>period)
            size=query("SELECT pg_database_size(current_database())")[0][0]
            print(f"SOAK_CYCLE={cycle} tick_seconds={duration:.3f} cycle_seconds={elapsed_cycle:.3f} db_bytes={size}",flush=True)
            assert size-db_size_before < 1024**3, "Disposable soak database growth exceeded 1 GiB"
            if cycle<soak_cycles:
                time.sleep(max(0,period-(time.monotonic()-started)))
        assert query("SELECT sum(COALESCE(hourly_event_count,1)),sum(delta_total) FROM traffic_totals_audit WHERE client_name LIKE 'load-%'")==[(baseline_audit+expected_events,baseline_audit_delta+expected_events*25)]
        new_physical_rows=query("SELECT count(*) FROM traffic_totals_audit WHERE client_name LIKE 'load-%'")[0][0]-baseline_audit_rows
        assert new_physical_rows<=n*2,"More than two new UTC hourly buckets in a <=20 minute soak"
        print(f"SOAK_HOURLY_AUDIT_PASS logical_events={expected_events} new_physical_rows={new_physical_rows}")
        audit_growth=query("SELECT pg_total_relation_size('traffic_totals_audit')")[0][0]-audit_size_before
        def timing_summary(label,values):
            if values:
                ordered=sorted(values)
                print(f"{label} median={statistics.median(values):.3f}s p95={ordered[math.ceil(0.95*len(values))-1]:.3f}s max={max(values):.3f}s")
        timing_summary("SOAK_CHANGED",changed_times)
        timing_summary("SOAK_REPLAY",replay_times)
        timing_summary("SOAK_CYCLE_TIME",cycle_times)
        print(f"SOAK_AUDIT_GROWTH bytes={audit_growth} new_records={new_physical_rows} logical_events={expected_events}")
        print(f"SOAK_CHILD_MAX_RSS_KIB={resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss}")
        print(f"SOAK_CORRECTNESS_PASS cycles={soak_cycles} missed_10s_deadlines={missed}",flush=True)
        assert missed==0,"Accounting/verification cycle exceeded its 10-second budget"


    # Run production metadata sync against the disposable DB, with only
    # the canonical API boundary mocked. Include a retired name and a new user.
    from unittest.mock import patch
    metadata_names=[r[0] for r in query("SELECT client_name FROM clients WHERE block_reason IS DISTINCT FROM 'deleted' ORDER BY client_name")]
    account("sync-new")
    records=[dict(name=name,traffic_limit_bytes=0,connection_limit=1,expires_at=None)
             for name in metadata_names+["victim","sync-new"]]
    # Keep the no-violation fixture valid even after long soak runs.
    fixture_used=query("SELECT total_bytes FROM traffic_totals WHERE client_name='load-0000'")[0][0]
    fixture_quota=max(1234,fixture_used+1000)
    records[metadata_names.index("load-0000")]["traffic_limit_bytes"]=fixture_quota
    before=query("SELECT COALESCE(sum(total_bytes),0) FROM traffic_totals")
    with patch.object(sync,"api_clients",return_value=records), patch.object(sync,"build_local_api_token",return_value="test"):
        started=time.monotonic()
        sync.main(apply=True)
        print(f"METADATA_BATCH_PASS users={len(records)} elapsed={time.monotonic()-started:.3f}s")
        sync.main(apply=True)
    assert query("SELECT traffic_limit_bytes FROM clients WHERE client_name='load-0000'")==[(fixture_quota,)]
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='sync-new'")==[(0,)]
    assert query("SELECT block_reason FROM clients WHERE client_name='victim'")==[("deleted",)]
    assert query("SELECT COALESCE(sum(total_bytes),0) FROM traffic_totals")==before

    # Exercise the real guarded enforcer with PostgreSQL and no canonical
    # API configured. No actions are necessary when all limits allow usage.
    enforcer=root/"enforcer.py"
    enforcer.write_text((SCRIPTS/"irangate-pg-enforcer.py").read_text()
        .replace("/opt/irangate",str(root))
        .replace("/etc/irangate-db.env",str(root/"db.env"))
        .replace("/etc/irangate/webpanel.env",str(root/"absent-webpanel.env"))
        .replace("/etc/openvpn/blocked-clients",str(root/"blocked-clients")))
    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        cur.execute("UPDATE clients SET max_connections=10 WHERE block_reason IS DISTINCT FROM 'deleted'")
    try:
        started=time.monotonic()
        result=subprocess.run([sys.executable,str(enforcer),"--guarded-dry-run"],
                              capture_output=True,text=True,timeout=120)
        assert result.returncode==0,result.stdout+"\n"+result.stderr
        assert "guarded_panel_inventory = NOT_REQUIRED" in result.stdout,result.stdout
        assert "events_now = 0" in result.stdout
        print(f"ENFORCER_IDLE_PASS elapsed={time.monotonic()-started:.3f}s")
        # A real violation MUST require the API, fail closed when unavailable,
        # and leave database policy unchanged.
        with psycopg2.connect(dsn) as db, db.cursor() as cur:
            cur.execute("UPDATE clients SET max_connections=1 WHERE client_name='load-0000'")
        result=subprocess.run([sys.executable,str(enforcer),"--guarded-dry-run"],
                              capture_output=True,text=True,timeout=120)
        assert result.returncode != 0 and "absent-webpanel.env" in result.stderr,result.stdout+result.stderr
        assert query("SELECT max_connections,is_blocked FROM clients WHERE client_name='load-0000'")==[(1,False)]
        print("ENFORCER_API_FAIL_CLOSED_PASS")
        # A quota violation must also load the canonical API, even when
        # there is no connection-limit violation. Never change live policy.
        with psycopg2.connect(dsn) as db, db.cursor() as cur:
            cur.execute("UPDATE clients SET max_connections=10,traffic_limit_bytes=1 WHERE client_name='load-0000'")
        result=subprocess.run([sys.executable,str(enforcer),"--guarded-dry-run"],
                              capture_output=True,text=True,timeout=120)
        assert result.returncode != 0 and "absent-webpanel.env" in result.stderr,result.stdout+result.stderr
        assert query("SELECT traffic_limit_bytes,is_blocked FROM clients WHERE client_name='load-0000'")==[(1,False)]
        print("ENFORCER_QUOTA_API_FAIL_CLOSED_PASS")
    finally:
        with psycopg2.connect(dsn) as db, db.cursor() as cur:
            cur.execute("UPDATE clients SET traffic_limit_bytes=%s WHERE client_name='load-0000'",(fixture_quota,))
        with psycopg2.connect(dsn) as db, db.cursor() as cur:
            cur.execute("UPDATE clients SET max_connections=1 WHERE block_reason IS DISTINCT FROM 'deleted'")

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
    # Exercise the actual online checkpoint using PostgreSQL MVCC, not a
    # mocked database. Only the systemd checkpoint and filesystem stores are isolated.
    from unittest.mock import patch
    import fcntl
    # The disposable database has no UUID generation. Its backup checkpoint
    # must consult its own filesystem marker, never the active master's marker.
    marker=root/"fixture-uuid-mode.json"
    exporter_source=(SCRIPTS/"irangate-backup-v2-export.py").read_text()
    marker_assignment='marker=Path("/etc/surena-node-uuid-persistent-lab.json")'
    assert exporter_source.count(marker_assignment)==1
    exporter_fixture=root/"irangate-backup-v2-export.py"
    exporter_fixture.write_text(exporter_source.replace(marker_assignment,'marker=Path('+repr(str(marker))+')'))
    spec=importlib.util.spec_from_file_location("live_backup",exporter_fixture)
    export=importlib.util.module_from_spec(spec);spec.loader.exec_module(export)
    stage=root/"checkpoint";stage.mkdir()
    with psycopg2.connect(dsn) as db,db.cursor() as cur:
        assert export.capture_uuid_lab_checkpoint(stage,cur) is False
        marker.touch()
        try:
            export.capture_uuid_lab_checkpoint(stage,cur)
        except RuntimeError as exc:
            assert "UUID" in str(exc)
        else:
            raise AssertionError("Orphaned UUID marker incorrectly accepted")
        finally:
            marker.unlink()
    print("SCALE_BACKUP_UUID_MARKER_ISOLATION=PASS",flush=True)
    state=root/"wg-state.json";state.write_text(json.dumps({"peers":{}}))
    with patch.object(export,"read_env_file",return_value={"IRANGATE_DB_DSN":dsn}), patch.object(export,"systemctl_is_active",return_value=True), patch.object(export.subprocess,"run") as systemd, patch.object(export,"copy_final_accounting_spool",return_value=True),patch.object(export,"copy_traffic_state",return_value=True):
        with export.live_accounting_checkpoint(stage,root/"checkpoint.lock",state,root/"wg.lock") as (snapshot,final_present,traffic_present):
            assert final_present and traffic_present
            assert (stage/"config/wireguard-master.json").read_text()==state.read_text()
            with (root/"checkpoint.lock").open("a") as testlock:
                fcntl.flock(testlock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with psycopg2.connect(dsn) as writer:
                with writer.cursor() as cur:
                    cur.execute("UPDATE traffic_totals SET total_bytes=total_bytes+10 WHERE client_name='alive'")
            with psycopg2.connect(dsn) as reader:
                reader.set_session(isolation_level="REPEATABLE READ",readonly=True)
                with reader.cursor() as cur:
                    cur.execute("SET TRANSACTION SNAPSHOT %s",(snapshot,))
                    cur.execute("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")
                    assert cur.fetchone()==(250,)
        assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='alive'")==[(260,)]
        assert systemd.call_count==1 and systemd.call_args.args[0]==["systemctl","start","irangate-pg-usage-tick.service"]
    print("ONLINE_BACKUP_CHECKPOINT_PASS MVCC consistent, tick lock released, no VPN stop")
    # Reset a test account without erasing its source ledger or block state.
    spec=importlib.util.spec_from_file_location("reset_test",SCRIPTS/"irangate-pg-reset-client.py")
    reset=importlib.util.module_from_spec(spec);spec.loader.exec_module(reset);reset.CLIENTS=clients
    with psycopg2.connect(dsn) as db:
        with db.cursor() as cur:
            cur.execute("UPDATE clients SET is_blocked=true,block_reason='manual' WHERE client_name='long'")
            cur.execute("SELECT count(*) FROM traffic_sources WHERE client_name='long'")
            prior=cur.fetchone()
            assert reset.reset_total(cur,"long")==180
            cur.execute("SELECT is_blocked,block_reason FROM clients WHERE client_name='long'")
            assert cur.fetchone()==(True,"manual")
            cur.execute("SELECT count(*) FROM traffic_sources WHERE client_name='long'")
            assert cur.fetchone()==prior
    assert query("SELECT total_bytes FROM traffic_totals WHERE client_name='long'")==[(0,)]
    print("RESET_BLOCK_PRESERVATION_PASS")
    if backup_rehearsal:
        full_fingerprint=fingerprint(essential_tables+history_tables)
        full_dump=dump_fixture("hourly-full","full")
        compact_dump=dump_fixture("hourly-compact","compact")
        restore_fixture(compact_dump)
        assert fingerprint(essential_tables)=={t:full_fingerprint[t] for t in essential_tables}
        assert all(v[0]==0 for v in fingerprint(history_tables).values())
        assert activate_restored_fixture()=="ALREADY_ENABLED"
        print("HOURLY_COMPACT_RESTORE_PASS essential state exact; historical data intentionally omitted")
        restore_fixture(legacy_dump)
        assert fingerprint(essential_tables+history_tables)==legacy_fingerprint
        assert query("SELECT to_regclass('public.surena_hourly_audit_uidx')") == [(None,)]
        legacy_raw=query("SELECT id,changed_at,client_name,old_total,new_total,delta_total,query_text FROM traffic_totals_audit ORDER BY id")
        assert activate_restored_fixture()=="ENABLED"
        assert activate_restored_fixture()=="ALREADY_ENABLED"
        assert fingerprint(essential_tables)=={t:legacy_fingerprint[t] for t in essential_tables}
        assert query("SELECT id,changed_at,client_name,old_total,new_total,delta_total,query_text FROM traffic_totals_audit ORDER BY id")==legacy_raw
        print("LEGACY_BACKUP_REMIGRATION_PASS automatic restore helper; prior usage and audit preserved")
        restore_fixture(full_dump)
        assert fingerprint(essential_tables+history_tables)==full_fingerprint
        assert activate_restored_fixture()=="ALREADY_ENABLED"
        assert fingerprint(essential_tables+history_tables)==full_fingerprint
        # An old code writer does not opt in to hourly rollups. It must
        # remain usable after a code-only rollback. Roll back this fixture
        # transaction so the full-backup fingerprint stays exact.
        with psycopg2.connect(dsn) as db,db.cursor() as cur:
            cur.execute("UPDATE traffic_totals SET rx_bytes=rx_bytes+1,total_bytes=total_bytes+1 WHERE client_name='load-0000'")
            cur.execute("SELECT hourly_bucket,delta_total FROM traffic_totals_audit WHERE client_name='load-0000' ORDER BY id DESC LIMIT 1")
            assert cur.fetchone()==(None,1)
            db.rollback()
        assert fingerprint(essential_tables+history_tables)==full_fingerprint
        print("LEGACY_WRITER_AFTER_MIGRATION_PASS")
        print("HOURLY_FULL_RESTORE_PASS essential state and complete audit history exact")
    print("NEWEST_SESSION_PRIORITY_PASS 20 ordered protocol/port pairs and limit=3")
    print(f"POSTGRES_INTEGRATION_PASS {n} accounts / {n*2} node sessions: first={elapsed:.2f}s replay={replay:.2f}s")

# Actual PostgreSQL continuity guard, using only this disposable database.
import importlib.util as _importlib
spec = _importlib.spec_from_file_location("data_guard", REPO/"scripts/upgrade-data-guard.py")
data_guard = _importlib.module_from_spec(spec)
spec.loader.exec_module(data_guard)
def read_guard():
    c = psycopg2.connect(dsn)
    try:
        return data_guard.capture(c)
    finally:
        c.close()
def change_guard(sql):
    with psycopg2.connect(dsn) as c, c.cursor() as cur:
        cur.execute(sql)
change_guard("INSERT INTO public.clients(client_name,traffic_limit_bytes,expire_at,is_enabled,is_blocked,block_reason) VALUES ('upgrade-guard-fixture',1000,'2030-01-01',true,true,'traffic_limit')")
change_guard("INSERT INTO public.traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes) VALUES ('upgrade-guard-fixture',10,20,30)")
change_guard("INSERT INTO public.quota_blocks(client_name,blocked,reason) VALUES ('upgrade-guard-fixture',true,'traffic_limit')")
baseline = read_guard()
change_guard("UPDATE public.traffic_totals SET rx_bytes=11,tx_bytes=21,total_bytes=32 WHERE client_name='upgrade-guard-fixture'")
assert data_guard.compare(baseline,read_guard())==[]
change_guard("UPDATE public.traffic_totals SET total_bytes=29 WHERE client_name='upgrade-guard-fixture'")
assert 'accounting row missing or counter decreased' in data_guard.compare(baseline,read_guard())
change_guard("UPDATE public.traffic_totals SET total_bytes=32 WHERE client_name='upgrade-guard-fixture'")
change_guard("UPDATE public.clients SET expire_at=NULL WHERE client_name='upgrade-guard-fixture'")
assert 'quota/expiry/connection limit/enabled changed' in data_guard.compare(baseline,read_guard())
change_guard("UPDATE public.clients SET expire_at='2030-01-01',is_blocked=false WHERE client_name='upgrade-guard-fixture'")
assert 'existing client block changed' in data_guard.compare(baseline,read_guard())
change_guard("UPDATE public.clients SET is_blocked=true WHERE client_name='upgrade-guard-fixture'")
change_guard("DELETE FROM public.quota_blocks WHERE client_name='upgrade-guard-fixture'")
assert 'existing quota block missing' in data_guard.compare(baseline,read_guard())
print("POSTGRES_UPGRADE_DATA_CONTINUITY=PASS")

# Run the actual orphan quota and retry transaction on the disposable
# PostgreSQL database. All runtime/VPN calls are replaced by test doubles.
# Existing fixture accounts are disabled only after the other scale tests.
with tempfile.TemporaryDirectory() as orphan_tmp:
    root = Path(orphan_tmp)
    directory = root/"database/clients"
    directory.mkdir(parents=True)
    (directory/"qa-present.json").write_text("{}")
    (directory/"qa-orphan-canonical.json").write_text("{}")
    (root/"db.env").write_text("IRANGATE_DB_DSN="+dsn+"\n")
    (root/"web.env").write_text("IRANGATE_DATA_DIR="+str(root)+"\n")
    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        cur.execute("UPDATE clients SET is_enabled=false,is_blocked=true")
        cur.execute("""INSERT INTO clients(client_name,is_enabled,is_blocked,traffic_limit_bytes,expire_at,max_connections)
            VALUES ('qa-orphan-expired',true,false,0,now()-interval '1 day',1),
                   ('qa-orphan-over',true,false,100,NULL,1),
                   ('qa-orphan-valid',true,false,1000,NULL,1),
                   ('qa-orphan-canonical',true,false,0,now()-interval '1 day',1)""")
        cur.execute("""INSERT INTO traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes)
            VALUES ('qa-orphan-expired',11,12,23),('qa-orphan-over',50,51,101),
                   ('qa-orphan-valid',50,51,101),('qa-orphan-canonical',0,0,0)""")
        cur.execute("""INSERT INTO active_sessions(source_id,client_name,session_fingerprint,last_seen)
            VALUES ('qa-node','qa-orphan-expired','qa-session',now())""")
    api = {"qa-present":{"traffic_limit_bytes":0}}
    (root/"api.json").write_text(json.dumps(api))
    fixture_code = (SCRIPTS/"irangate-pg-enforcer.py").read_text().replace("/opt/irangate",str(root)).replace("/etc/irangate-db.env",str(root/"db.env")).replace("/etc/irangate/webpanel.env",str(root/"web.env")).replace("/etc/openvpn/blocked-clients",str(root/"blocked"))
    injection = r'''
def load_live_panel_clients():
    return json.loads((ENV.parent/"api.json").read_text())
def get_nodes():
    return [{"id":"qa-node","agent_url":"http://192.0.2.1:8091"}]
get_block_nodes = get_nodes
def block_everywhere(name, configured_nodes):
    assert configured_nodes == get_nodes()
    assert name in ("qa-orphan-expired","qa-orphan-over"), name
    print("FIXTURE_BLOCK",name)
    return {"local":True,"ikev2":{"ok":True},"wireguard":{"ok":True},
            "nodes":[{"node":"qa-node","ok":name!="qa-orphan-expired",
                      "transport":node_transport_identity(get_nodes()[0])}]}
def call_node(node,path,name):
    assert node["id"]=="qa-node" and path=="/block-client" and name=="qa-orphan-expired"
    print("FIXTURE_RETRY",name)
    return True,"ok"
def unblock_everywhere(name):
    raise AssertionError("Unexpected unblock "+name)
'''
    anchor = "ap = argparse.ArgumentParser()"
    assert fixture_code.count(anchor)==1
    fixture = root/"orphan-enforcer.py"
    fixture.write_text(fixture_code.replace(anchor,injection+"\n"+anchor))
    def orphan_run():
        r = subprocess.run([sys.executable,str(fixture),"--guarded-apply"],capture_output=True,text=True,timeout=60)
        assert r.returncode==0,r.stdout+"\n"+r.stderr
        return r.stdout
    def orphan_state():
        return query("""SELECT c.client_name,c.is_blocked,t.total_bytes
             FROM clients c JOIN traffic_totals t USING(client_name)
             WHERE c.client_name LIKE 'qa-orphan-%' ORDER BY c.client_name""")
    before = orphan_state()
    out = orphan_run()
    assert "ORPHAN_INVENTORY_UNVERIFIED" in out and "FIXTURE_BLOCK" not in out
    assert orphan_state()==before
    # The canonical user's metadata disagrees with PG, so it remains
    # protected even when the API inventory becomes complete.
    api["qa-orphan-canonical"]={"traffic_limit_bytes":0,"expires_at":"2030-01-01T00:00:00Z"}
    (root/"api.json").write_text(json.dumps(api))
    out = orphan_run()
    assert out.count("FIXTURE_BLOCK")==2 and "FIXTURE_RETRY qa-orphan-expired" in out,out
    assert orphan_state()==[("qa-orphan-canonical",False,0),("qa-orphan-expired",True,23),("qa-orphan-over",True,101),("qa-orphan-valid",False,101)]
    assert query("SELECT details->'block_results'->'nodes'->0->>'ok' FROM quota_blocks WHERE client_name='qa-orphan-expired'")==[("true",)]
    out = orphan_run()
    assert "FIXTURE_BLOCK" not in out and "FIXTURE_RETRY" not in out,out
    with psycopg2.connect(dsn) as db, db.cursor() as cur:
        cur.execute("UPDATE clients SET expire_at=NULL,traffic_limit_bytes=1000 WHERE client_name IN ('qa-orphan-expired','qa-orphan-over')")
    out = orphan_run()
    assert "GUARDED_SKIP_UNBLOCK" in out and orphan_state()==[("qa-orphan-canonical",False,0),("qa-orphan-expired",True,23),("qa-orphan-over",True,101),("qa-orphan-valid",False,101)]
    print("PG_ONLY_QUOTA_BLOCK_RETRY_HISTORY_AND_UNBLOCK_FENCE=PASS")
