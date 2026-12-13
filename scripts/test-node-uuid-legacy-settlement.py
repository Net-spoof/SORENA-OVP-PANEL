#!/usr/bin/env python3
"""Real PostgreSQL settlement of historical accounts, no production DB."""
import importlib.util,os,time
from pathlib import Path
import psycopg2
from psycopg2.extras import execute_values
ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location("settlement",ROOT/"scripts/node-uuid-legacy-settlement.py")
mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
dsn=os.environ["SURENA_FINAL_TEST_DSN"]
parts=psycopg2.extensions.parse_dsn(dsn)
assert parts["dbname"]=="surena_node_final_test" and parts.get("host")=="127.0.0.1"
db=psycopg2.connect(dsn)
try:
    with db.cursor() as cur:
        # Keep the existing scale fixtures intact. Use a transaction and
        # remove their legacy node rows only inside that rolled-back fixture.
        cur.execute("DELETE FROM public.traffic_sources WHERE source_id='sweden-qa'")
        cur.execute((ROOT/"scripts/node-uuid-persistent-lab.sql").read_text())
        names=["migrationfixture%05d"%i for i in range(10000)]
        execute_values(cur,"INSERT INTO public.clients(client_name) VALUES %s",[(n,) for n in names],page_size=500)
        execute_values(cur,"INSERT INTO public.traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes) VALUES %s",
                       [("sweden-qa",n,100,200,300) for n in names],page_size=500)
        # Half have reset their quota in the past; the legacy watermark is
        # deliberately above the currently billed aggregate for those users.
        execute_values(cur,"INSERT INTO public.traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes) VALUES %s",
                       [(n,0,0,0) if i%2 else (n,150,350,500) for i,n in enumerate(names)],page_size=500)
        state={"totals":{"sweden-qa:"+n:{"rx":110,"tx":220} for n in names}}
        rows=mod.read_rows(cur,"sweden-qa")
        plan=mod.make_plan("sweden-qa",state,rows,[])
        assert not plan["blockers"] and plan["pending_accounts"]==10000 and plan["pending_bytes"]==300000
        # Incomplete and nonmonotonic old counters cannot be guessed.
        bad={"totals":dict(state["totals"])}
        bad["totals"]["sweden-qa:"+names[0]]={"rx":99,"tx":220}
        assert (names[0],"legacy_state_behind_database") in mod.make_plan("sweden-qa",bad,rows,[])["blockers"]
        bad["totals"]["sweden-qa:unknown-user"]={"rx":1,"tx":2}
        assert mod.make_plan("sweden-qa",bad,rows,[])["blockers"]
        final=dict(event_id="a"*32,client_name=names[0],bytes_received=1,bytes_sent=2,total_bytes=3)
        assert mod.make_plan("sweden-qa",state,rows,[final])["blockers"]
        for invalid in ("0"*64,):
            cur.execute("SAVEPOINT invalid_plan")
            try:mod.settle(cur,"sweden-qa",state,[],invalid)
            except RuntimeError:cur.execute("ROLLBACK TO SAVEPOINT invalid_plan")
            else:raise AssertionError("unapproved migration accepted")
        # A failed attempt can roll back all changes including seals/audit.
        cur.execute("SAVEPOINT first_attempt")
        t=time.monotonic()
        result=mod.settle(cur,"sweden-qa",state,[],plan["digest"])
        elapsed=time.monotonic()-t
        assert result["pending_bytes"]==300000
        cur.execute("ROLLBACK TO SAVEPOINT first_attempt")
        cur.execute("SELECT count(*) FROM public.surena_node_uuid_legacy_seal")
        assert cur.fetchone()==(0,)
        assert mod.make_plan("sweden-qa",state,mod.read_rows(cur,"sweden-qa"),[])==plan
        mod.settle(cur,"sweden-qa",state,[],plan["digest"])
        cur.execute("INSERT INTO public.surena_node_uuid_mode VALUES('sweden-qa',1797151697,%s)",("a"*32,))
        cur.execute("SELECT count(*),sum(total_bytes) FROM public.surena_node_uuid_legacy_seal")
        assert cur.fetchone()==(10000,3300000)
        cur.execute("SELECT sum(total_bytes) FROM public.traffic_totals WHERE client_name LIKE 'migrationfixture%'")
        assert cur.fetchone()==(2800000,)
        cur.execute("""SELECT sum(delta_total) FROM public.traffic_totals_audit
            WHERE client_name LIKE 'migrationfixture%' AND hourly_bucket IS NOT NULL""")
        assert cur.fetchone()==(300000,)
        cur.execute("SAVEPOINT replay")
        try:mod.settle(cur,"sweden-qa",state,[],plan["digest"])
        except RuntimeError:cur.execute("ROLLBACK TO SAVEPOINT replay")
        else:raise AssertionError("migration replay accepted")
        cur.execute("SAVEPOINT old_writer")
        try:cur.execute("UPDATE public.traffic_sources SET total_bytes=999 WHERE source_id='sweden-qa' AND client_name=%s",(names[0],))
        except psycopg2.Error as exc:
            assert "legacy writer forbidden" in str(exc)
            cur.execute("ROLLBACK TO SAVEPOINT old_writer")
        else:raise AssertionError("legacy writer changed sealed baseline")
        print("LEGACY_EXISTING_ACCOUNT_SETTLEMENT=PASS 10000 bytes=300000 seconds=%.3f"%elapsed,flush=True)
        print("LEGACY_RESET_ROLLBACK_REPLAY_AND_FENCE=PASS",flush=True)
finally:db.rollback();db.close()
