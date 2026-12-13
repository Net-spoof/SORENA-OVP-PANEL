#!/usr/bin/env python3
"""Exercise persistent-mode SQL fence using disposable PostgreSQL only."""
import os
from pathlib import Path
import psycopg2
dsn=os.environ["SURENA_FINAL_TEST_DSN"]
parts=psycopg2.extensions.parse_dsn(dsn)
assert parts["dbname"]=="surena_node_final_test" and parts.get("host")=="127.0.0.1"
root=Path(__file__).resolve().parents[1]
db=psycopg2.connect(dsn)
try:
    with db.cursor() as cur:
        name="persistent-fence-fixture"
        cur.execute("INSERT INTO public.clients(client_name) VALUES(%s)",(name,))
        cur.execute("INSERT INTO public.traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes) VALUES ('sweden-qa',%s,10,20,30)",(name,))
        cur.execute((root/"scripts/node-uuid-persistent-lab.sql").read_text())
        cur.execute("INSERT INTO public.surena_node_uuid_mode VALUES('sweden-qa',1797151697,%s)",("a"*32,))
        def reject(sql,args):
            cur.execute("SAVEPOINT old_writer")
            try:cur.execute(sql,args)
            except psycopg2.Error as exc:
                assert "legacy writer forbidden" in str(exc)
                cur.execute("ROLLBACK TO SAVEPOINT old_writer")
            else:raise AssertionError("legacy writer accepted")
            cur.execute("RELEASE SAVEPOINT old_writer")
        reject("INSERT INTO traffic_sources(source_id,client_name) VALUES('sweden-qa',%s)",(name,))
        reject("UPDATE traffic_sources SET total_bytes=31 WHERE source_id='sweden-qa' AND client_name=%s",(name,))
        reject("UPDATE traffic_sources SET connected=true WHERE source_id='sweden-qa' AND client_name=%s",(name,))
        reject("UPDATE traffic_sources SET source_id='renamed' WHERE source_id='sweden-qa' AND client_name=%s",(name,))
        reject("DELETE FROM traffic_sources WHERE source_id='sweden-qa' AND client_name=%s",(name,))
        cur.execute("UPDATE traffic_sources SET connected=false WHERE source_id='sweden-qa' AND client_name=%s",(name,))
        cur.execute("INSERT INTO traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes) VALUES(%s,%s,3,4,7)",("sweden-qa@v7-"+"b"*32,name))
        cur.execute("SELECT total_bytes FROM traffic_sources WHERE source_id='sweden-qa' AND client_name=%s",(name,))
        assert cur.fetchone()==(30,)
    print("PERSISTENT_UUID_SQL_FENCE=PASS")
finally:db.rollback();db.close()
