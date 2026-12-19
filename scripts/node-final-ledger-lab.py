#!/usr/bin/env python3
"""LAB ONLY: transaction prototype for verified remote final counter deltas.

Not wired to the live accounting timer. Baselines must come from verified
session evidence, not from an untrusted final event or aggregate guess.
The legacy polling writer must be excluded at cutover; this prototype does
not yet implement that cutover or remote acknowledgement.
"""
import ipaddress,re
from psycopg2.extras import execute_values

def require_lab(cur):
    cur.execute("SELECT current_database(),to_regclass('public.surena_lab_final_receipts')")
    name,table=cur.fetchone()
    if name!="surena_node_final_test" or table is None:
        raise RuntimeError("Dedicated final-counter test database required")

def setup(cur):
    cur.execute("SELECT current_database()")
    if cur.fetchone()!=("surena_node_final_test",):
        raise RuntimeError("Dedicated final-counter test database required")
    cur.execute("""CREATE TABLE public.surena_lab_final_receipts(
        node_id text NOT NULL,event_id text NOT NULL,client_name text NOT NULL,
        epoch bigint NOT NULL,endpoint text NOT NULL,vip text NOT NULL,
        rx bigint NOT NULL,tx bigint NOT NULL,prior_rx bigint NOT NULL,prior_tx bigint NOT NULL,
        PRIMARY KEY(node_id,event_id),
        UNIQUE(node_id,client_name,epoch,endpoint,vip),
        CHECK(prior_rx>=0 AND prior_tx>=0 AND rx>=prior_rx AND tx>=prior_tx))""")

def validate(event):
    node,token,name,epoch,endpoint,vip,rx,tx,prx,ptx=event
    if not isinstance(node,str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}",node) or node in ("local","wireguard","ikev2"):
        raise ValueError("invalid node")
    if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
        raise ValueError("invalid event id")
    if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name) or name in (".",".."):
        raise ValueError("invalid client")
    if type(epoch) is not int or not 946684800<=epoch<=4102444800:
        raise ValueError("invalid epoch")
    host,sep,port=endpoint.rpartition(":")
    if not sep or not port.isdecimal() or not 1<=int(port)<=65535:
        raise ValueError("invalid endpoint")
    addr=str(ipaddress.ip_address(host.strip("[]")))
    if endpoint!=("["+addr+"]" if ":" in addr else addr)+":"+str(int(port)):
        raise ValueError("noncanonical endpoint")
    if str(ipaddress.IPv4Address(vip))!=vip:
        raise ValueError("noncanonical virtual address")
    if any(type(x) is not int for x in (rx,tx,prx,ptx)) or not (0<=prx<=rx and 0<=ptx<=tx and rx+tx<=2**63-1):
        raise ValueError("invalid counters")
    return tuple(event)

def apply_batch(cur,events):
    """Return newly registered receipts and billable bytes, without committing.

    Caller owns transaction; receipt and counters commit together. Any
    identity/counter conflict aborts the entire batch. No acknowledgement
    may be sent before the caller has committed successfully.
    """
    require_lab(cur)
    if not 1<=len(events)<=512:
        raise ValueError("invalid batch size")
    rows=[validate(e) for e in events]
    if len({(r[0],r[1]) for r in rows})!=len(rows):
        raise ValueError("duplicate event in batch")
    cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
    cur.execute("""CREATE TEMP TABLE node_final_batch (LIKE public.surena_lab_final_receipts INCLUDING CONSTRAINTS) ON COMMIT DROP""")
    execute_values(cur,"INSERT INTO pg_temp.node_final_batch VALUES %s",rows,page_size=128)
    # Reject retired/unknown accounts, never recreate or charge them.
    cur.execute("""SELECT count(*) FROM pg_temp.node_final_batch b LEFT JOIN public.clients c USING(client_name)
        WHERE c.client_name IS NULL OR c.block_reason='deleted'""")
    if cur.fetchone()[0]:
        raise RuntimeError("unknown or retired account")
    # Previously processed UUID must represent precisely the same event.
    cur.execute("""SELECT count(*) FROM pg_temp.node_final_batch b JOIN public.surena_lab_final_receipts r USING(node_id,event_id)
        WHERE ROW(b.client_name,b.epoch,b.endpoint,b.vip,b.rx,b.tx,b.prior_rx,b.prior_tx)
        IS DISTINCT FROM ROW(r.client_name,r.epoch,r.endpoint,r.vip,r.rx,r.tx,r.prior_rx,r.prior_tx)""")
    if cur.fetchone()[0]:
        raise RuntimeError("receipt conflict")
    cur.execute("""CREATE TEMP TABLE node_final_new ON COMMIT DROP AS
        SELECT b.* FROM pg_temp.node_final_batch b
        WHERE NOT EXISTS (SELECT 1 FROM public.surena_lab_final_receipts r
        WHERE r.node_id=b.node_id AND r.event_id=b.event_id)""")
    # Nonzero baselines must already be present in the cumulative source.
    # This aggregate check is additional to the caller's per-session proof.
    cur.execute("""SELECT count(*) FROM (
        SELECT node_id,client_name,sum(prior_rx) rx,sum(prior_tx) tx
        FROM pg_temp.node_final_new GROUP BY node_id,client_name
        ) b LEFT JOIN public.traffic_sources s ON s.source_id=b.node_id AND s.client_name=b.client_name
        WHERE b.rx>COALESCE(s.rx_bytes,0) OR b.tx>COALESCE(s.tx_bytes,0)""")
    if cur.fetchone()[0]:
        raise RuntimeError("unproven baseline")
    cur.execute("""INSERT INTO public.surena_lab_final_receipts SELECT * FROM pg_temp.node_final_new""")
    cur.execute("""SELECT count(*),COALESCE(sum(rx-prior_rx+tx-prior_tx),0) FROM pg_temp.node_final_new""")
    count,delta=map(int,cur.fetchone())
    # One grouped upsert per node/account; preserve existing presence flags.
    cur.execute("""INSERT INTO public.traffic_sources(source_id,client_name,rx_bytes,tx_bytes,total_bytes,connected)
        SELECT node_id,client_name,sum(rx-prior_rx),sum(tx-prior_tx),
            sum(rx-prior_rx+tx-prior_tx),false
        FROM pg_temp.node_final_new GROUP BY node_id,client_name
        ON CONFLICT(source_id,client_name) DO UPDATE SET
            rx_bytes=traffic_sources.rx_bytes+EXCLUDED.rx_bytes,
            tx_bytes=traffic_sources.tx_bytes+EXCLUDED.tx_bytes,
            total_bytes=traffic_sources.total_bytes+EXCLUDED.total_bytes,updated_at=now()""")
    cur.execute("""INSERT INTO public.traffic_totals(client_name)
        SELECT DISTINCT client_name FROM pg_temp.node_final_new ON CONFLICT DO NOTHING""")
    cur.execute("SET LOCAL surena.audit_mode='hourly-v1'")
    cur.execute("""UPDATE public.traffic_totals t SET
        rx_bytes=t.rx_bytes+d.rx,tx_bytes=t.tx_bytes+d.tx,
        total_bytes=t.total_bytes+d.rx+d.tx,updated_at=now()
        FROM (SELECT client_name,sum(rx-prior_rx) rx,sum(tx-prior_tx) tx
              FROM pg_temp.node_final_new GROUP BY client_name) d
        WHERE t.client_name=d.client_name AND d.rx+d.tx>0""")
    cur.execute("SET LOCAL surena.audit_mode=''")
    return count,delta
