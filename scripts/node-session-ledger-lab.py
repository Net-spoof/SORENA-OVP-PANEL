#!/usr/bin/env python3
"""LAB ONLY: one PostgreSQL UUID ledger for live and final node counters.

Only clean, newly-created shadow accounts. No legacy cutover, no live
accounting writer, no remote acknowledgement. The same transaction records
the monotonic per-session watermark, source totals and user totals.
"""
import importlib.util
from pathlib import Path
from psycopg2.extras import execute_values

spec=importlib.util.spec_from_file_location("final_validation",Path(__file__).with_name("node-final-ledger-lab.py"))
validation=importlib.util.module_from_spec(spec);spec.loader.exec_module(validation)

def require_lab(cur):
    cur.execute("SELECT current_database()")
    if cur.fetchone()!=("surena_node_final_test",):
        raise RuntimeError("Dedicated final-counter test database required")

def setup(cur):
    require_lab(cur)
    cur.execute("""CREATE TABLE public.surena_lab_node_sessions(
        node_id text NOT NULL,event_id text NOT NULL,client_name text NOT NULL,
        epoch bigint NOT NULL,endpoint text NOT NULL,vip text NOT NULL,
        rx bigint NOT NULL,tx bigint NOT NULL,final boolean NOT NULL,
        PRIMARY KEY(node_id,event_id),
        UNIQUE(node_id,client_name,epoch,endpoint,vip),
        CHECK(rx>=0 AND tx>=0))""")

def apply_batch(cur,events):
    require_lab(cur)
    if not 1<=len(events)<=512:
        raise ValueError("invalid batch")
    rows=[]
    for event in events:
        node,token,name,epoch,endpoint,vip,rx,tx,final=event
        validation.validate((node,token,name,epoch,endpoint,vip,rx,tx,0,0))
        if type(final) is not bool:
            raise ValueError("invalid final flag")
        rows.append(tuple(event))
    if len({r[:2] for r in rows})!=len(rows):
        raise ValueError("duplicate session in batch")
    cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
    cur.execute("CREATE TEMP TABLE node_uuid_batch (LIKE public.surena_lab_node_sessions INCLUDING CONSTRAINTS) ON COMMIT DROP")
    execute_values(cur,"INSERT INTO pg_temp.node_uuid_batch VALUES %s",rows,page_size=128)
    cur.execute("""SELECT count(*) FROM pg_temp.node_uuid_batch b
        LEFT JOIN public.clients c USING(client_name)
        WHERE c.client_name IS NULL OR c.block_reason='deleted'""")
    if cur.fetchone()[0]:
        raise RuntimeError("unknown or retired account")
    cur.execute("""SELECT count(*) FROM pg_temp.node_uuid_batch b
        JOIN public.surena_lab_node_sessions s USING(node_id,event_id)
        WHERE ROW(b.client_name,b.epoch,b.endpoint,b.vip)
            IS DISTINCT FROM ROW(s.client_name,s.epoch,s.endpoint,s.vip)
        OR (s.final AND (b.rx>s.rx OR b.tx>s.tx OR (b.final AND (b.rx<>s.rx OR b.tx<>s.tx))))
        OR (b.final AND (b.rx<s.rx OR b.tx<s.tx))""")
    if cur.fetchone()[0]:
        raise RuntimeError("conflicting UUID identity or final counters")
    # Stale live samples can arrive after a later live sample or the final.
    # Take the monotonic maximum, never reset an established UUID counter.
    cur.execute("""CREATE TEMP TABLE node_uuid_delta ON COMMIT DROP AS
        SELECT b.node_id,b.event_id,b.client_name,b.epoch,b.endpoint,b.vip,
          GREATEST(b.rx,COALESCE(s.rx,0)) AS rx,
          GREATEST(b.tx,COALESCE(s.tx,0)) AS tx,
          b.final OR COALESCE(s.final,false) AS final,
          GREATEST(b.rx-COALESCE(s.rx,0),0) AS drx,
          GREATEST(b.tx-COALESCE(s.tx,0),0) AS dtx
        FROM pg_temp.node_uuid_batch b
        LEFT JOIN public.surena_lab_node_sessions s USING(node_id,event_id)""")
    cur.execute("""INSERT INTO public.surena_lab_node_sessions
        SELECT node_id,event_id,client_name,epoch,endpoint,vip,rx,tx,final FROM pg_temp.node_uuid_delta
        ON CONFLICT(node_id,event_id) DO UPDATE SET rx=EXCLUDED.rx,tx=EXCLUDED.tx,final=EXCLUDED.final
        WHERE ROW(surena_lab_node_sessions.rx,surena_lab_node_sessions.tx,surena_lab_node_sessions.final)
        IS DISTINCT FROM ROW(EXCLUDED.rx,EXCLUDED.tx,EXCLUDED.final)""")
    cur.execute("""INSERT INTO public.traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes,connected)
        SELECT node_id,client_name,sum(drx),sum(dtx),sum(drx+dtx),false
        FROM pg_temp.node_uuid_delta GROUP BY node_id,client_name
        ON CONFLICT(source_id,client_name) DO UPDATE SET
          rx_bytes=traffic_sources.rx_bytes+EXCLUDED.rx_bytes,
          tx_bytes=traffic_sources.tx_bytes+EXCLUDED.tx_bytes,
          total_bytes=traffic_sources.total_bytes+EXCLUDED.total_bytes,updated_at=now()
        WHERE EXCLUDED.total_bytes>0""")
    cur.execute("""INSERT INTO public.traffic_totals(client_name)
        SELECT DISTINCT client_name FROM pg_temp.node_uuid_delta ON CONFLICT DO NOTHING""")
    cur.execute("SET LOCAL surena.audit_mode='hourly-v1'")
    cur.execute("""UPDATE public.traffic_totals t SET
        rx_bytes=t.rx_bytes+d.rx,tx_bytes=t.tx_bytes+d.tx,
        total_bytes=t.total_bytes+d.rx+d.tx,updated_at=now()
        FROM (SELECT client_name,sum(drx) rx,sum(dtx) tx FROM pg_temp.node_uuid_delta GROUP BY client_name) d
        WHERE t.client_name=d.client_name AND d.rx+d.tx>0""")
    cur.execute("SET LOCAL surena.audit_mode=''")
    cur.execute("SELECT COALESCE(sum(drx+dtx),0) FROM pg_temp.node_uuid_delta")
    return int(cur.fetchone()[0])
