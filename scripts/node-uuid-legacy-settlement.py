#!/usr/bin/env python3
"""Transactional migration primitive for a drained legacy node.

No CLI, network access, service changes or implicit commit. The caller must
hold the tick lock, freeze node admission and legacy collection, and obtain
a complete stable snapshot. Ambiguous historic session finals are refused.
"""
import hashlib
import json
import re
from psycopg2.extras import execute_values

MAX=(1<<63)-1

def pair(rx,tx):
    if any(type(x) is not int or x<0 for x in (rx,tx)) or rx+tx>MAX:
        raise ValueError("invalid legacy counters")
    return rx,tx

def name_ok(name):
    return isinstance(name,str) and re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name) and name not in (".","..")

def make_plan(node,state,rows,finals):
    """rows: account, reason, legacy rx/tx/total, aggregate rx/tx/total.

    Only monotonic directional deltas with an existing proven legacy
    watermark can be charged. Deleted accounts are retained but not billed.
    A nonzero JSON counter without a DB watermark is intentionally refused.
    """
    if not isinstance(node,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}",node) or node in ("local","wireguard","ikev2",".",".."):
        raise ValueError("invalid node ID")
    totals=state["totals"]
    if not isinstance(totals,dict):raise ValueError("invalid legacy state")
    prefix=node+":"
    old={}
    for key,value in totals.items():
        if isinstance(key,str) and key.startswith(prefix):
            name=key[len(prefix):]
            if not name_ok(name):raise ValueError("invalid legacy name")
            old[name]=pair(value["rx"],value["tx"])
    current={}
    for name,reason,rx,tx,total,arx,atx,atotal in rows:
        if not name_ok(name) or name in current:raise ValueError("invalid database name")
        source=None if (rx,tx,total)==(None,None,None) else pair(rx,tx)
        aggregate=None if (arx,atx,atotal)==(None,None,None) else pair(arx,atx)
        if source is not None and (type(total) is not int or total!=sum(source)):
            raise ValueError("invalid source total")
        if aggregate is not None and (type(atotal) is not int or atotal!=sum(aggregate)):
            raise ValueError("invalid aggregate total")
        current[name]=(reason,source,aggregate)
    blockers=[]
    staged=[]
    retired=0
    for name in sorted(set(old)|{n for n,(_,p,_) in current.items() if p is not None}):
        if name not in current:
            blockers.append((name,"unknown_legacy_account"));continue
        reason,source,aggregate=current[name]
        if reason=="deleted":
            retired+=1
            continue
        if source is None or name not in old:
            blockers.append((name,"missing_legacy_watermark"));continue
        if aggregate is None:
            blockers.append((name,"missing_aggregate"));continue
        nrx,ntx=old[name]
        rx,tx=source
        drx,dtx=nrx-rx,ntx-tx
        if min(drx,dtx)<0:
            blockers.append((name,"legacy_state_behind_database"));continue
        if sum(aggregate)+drx+dtx>MAX:
            blockers.append((name,"aggregate_overflow"));continue
        staged.append((name,rx,tx,nrx,ntx,*aggregate,drx,dtx))
    seen=set()
    retired_finals=0
    for event in finals:
        token=event["event_id"];name=event["client_name"]
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token) or token in seen or not name_ok(name):
            raise ValueError("invalid legacy final identity")
        seen.add(token)
        if type(event["total_bytes"]) is not int or sum(pair(event["bytes_received"],event["bytes_sent"]))!=event["total_bytes"]:
            raise ValueError("invalid legacy final counters")
        if name in current and current[name][0]=="deleted":
            retired_finals+=1
        else:
            blockers.append((name,"unresolved_session_final"))
    # Bind approval to the complete state, DB watermark, policy and finals.
    # No credentials are needed in this digest.
    digest=hashlib.sha256(json.dumps([node,sorted(old.items()),sorted(current.items()),
        sorted(finals,key=lambda e:e["event_id"])],sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return dict(node=node,digest=digest,rows=staged,blockers=sorted(blockers),
        matched=sum(not (r[-2] or r[-1]) for r in staged),
        pending_accounts=sum(bool(r[-2] or r[-1]) for r in staged),
        pending_bytes=sum(r[-2]+r[-1] for r in staged),retired=retired,retired_finals=retired_finals)

def read_rows(cur,node):
    cur.execute("""SELECT c.client_name,c.block_reason,s.rx_bytes,s.tx_bytes,s.total_bytes,
        t.rx_bytes,t.tx_bytes,t.total_bytes FROM public.clients c
        LEFT JOIN public.traffic_sources s ON s.client_name=c.client_name AND s.source_id=%s
        LEFT JOIN public.traffic_totals t ON t.client_name=c.client_name
        ORDER BY c.client_name""",(node,))
    rows=cur.fetchall()
    cur.execute("""SELECT s.client_name FROM public.traffic_sources s
        LEFT JOIN public.clients c USING(client_name) WHERE s.source_id=%s AND c.client_name IS NULL LIMIT 1""",(node,))
    if cur.fetchone():raise RuntimeError("orphan legacy source")
    return rows

def settle(cur,node,state,finals,approved_digest):
    """Apply exactly an approved plan and record frozen legacy watermarks.

    Caller owns transaction and installs the writer fence in this same
    transaction before commit. No automatic retry of a stale approved plan.
    """
    cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
    cur.execute("SELECT 1 FROM public.active_sessions WHERE source_id=%s LIMIT 1",(node,))
    if cur.fetchone():raise RuntimeError("legacy node still has active presence")
    cur.execute("SELECT 1 FROM public.surena_node_uuid_mode WHERE node_id=%s",(node,))
    if cur.fetchone():raise RuntimeError("node already migrated")
    cur.execute("SELECT 1 FROM public.surena_node_uuid_legacy_seal WHERE node_id=%s LIMIT 1",(node,))
    if cur.fetchone():raise RuntimeError("existing legacy seal")
    plan=make_plan(node,state,read_rows(cur,node),finals)
    if plan["blockers"] or plan["digest"]!=approved_digest:
        raise RuntimeError("unapproved or unresolved legacy settlement")
    if not plan["rows"]:return plan
    cur.execute("""CREATE TEMP TABLE surena_legacy_settlement(
        name text PRIMARY KEY,old_rx bigint,old_tx bigint,new_rx bigint,new_tx bigint,
        aggregate_rx bigint,aggregate_tx bigint,drx bigint,dtx bigint) ON COMMIT DROP""")
    execute_values(cur,"INSERT INTO pg_temp.surena_legacy_settlement VALUES %s",plan["rows"],page_size=500)
    cur.execute("SET LOCAL surena.audit_mode='hourly-v1'")
    cur.execute("""UPDATE public.traffic_totals t SET rx_bytes=t.rx_bytes+v.drx,
        tx_bytes=t.tx_bytes+v.dtx,total_bytes=t.total_bytes+v.drx+v.dtx,updated_at=now()
        FROM pg_temp.surena_legacy_settlement v WHERE t.client_name=v.name
        AND (t.rx_bytes,t.tx_bytes,t.total_bytes)=(v.aggregate_rx,v.aggregate_tx,v.aggregate_rx+v.aggregate_tx)
        AND (v.drx<>0 OR v.dtx<>0)""")
    if cur.rowcount!=plan["pending_accounts"]:raise RuntimeError("aggregate settlement changed concurrently")
    cur.execute("SET LOCAL surena.audit_mode='raw'")
    cur.execute("""UPDATE public.traffic_sources s SET rx_bytes=v.new_rx,tx_bytes=v.new_tx,
        total_bytes=v.new_rx+v.new_tx,connected=false,updated_at=now()
        FROM pg_temp.surena_legacy_settlement v
        WHERE s.source_id=%s AND s.client_name=v.name
        AND (s.rx_bytes,s.tx_bytes,s.total_bytes)=(v.old_rx,v.old_tx,v.old_rx+v.old_tx)""",(node,))
    if cur.rowcount!=len(plan["rows"]):raise RuntimeError("source settlement changed concurrently")
    cur.execute("""INSERT INTO public.surena_node_uuid_legacy_seal(node_id,client_name,rx_bytes,tx_bytes,total_bytes,plan_sha256)
        SELECT %s,name,new_rx,new_tx,new_rx+new_tx,%s FROM pg_temp.surena_legacy_settlement""",(node,plan["digest"]))
    return plan


def activate_settled(cur,node,state,finals,approved_digest,not_before,machine_id):
    """Atomically bind a settled boundary to the durable mode.

    The caller must install the schema/fence, retain the maintenance lock,
    freeze admission and coordinate the matching root-only marker. This
    helper deliberately does not commit or manipulate files.
    """
    if node!="sweden-qa" or type(not_before) is not int or not 946684800<=not_before:
        raise ValueError("invalid isolated activation epoch")
    if not isinstance(machine_id,str) or not re.fullmatch(r"[0-9a-f]{32}",machine_id):
        raise ValueError("invalid machine binding")
    plan=settle(cur,node,state,finals,approved_digest)
    cur.execute("""INSERT INTO public.surena_node_uuid_mode(node_id,not_before,machine_id)
                   VALUES(%s,%s,%s)""",(node,not_before,machine_id))
    return plan
