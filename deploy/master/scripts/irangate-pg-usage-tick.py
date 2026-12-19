#!/usr/bin/env python3
import json
import os
import argparse
import hashlib
import fcntl
import re
import subprocess
import time
from pathlib import Path
from datetime import datetime, timezone
from irangate_local_snapshot import read_snapshot, session_key, valid_session, SCHEMA_VERSION, COUNTER_KIND, final_events, acknowledge_final, prune_acknowledged_if_due

ENV = Path("/etc/irangate-db.env")
LOCAL = Path("/opt/irangate/traffic/openvpn_session_stats.json")
NODE = Path("/opt/irangate/traffic/node_current_stats.json")
IKEV2 = Path("/opt/irangate/traffic/ikev2_current_stats.json")
IKEV2_FINALS = Path("/opt/irangate/ikev2/finals")
WIREGUARD = Path("/opt/irangate/traffic/wireguard_current_stats.json")
WIREGUARD_TOOL = Path("/usr/local/sbin/irangate-wireguard")
GLOBAL_MIRROR = Path("/opt/irangate/traffic/global_usage_totals.json")
ACCOUNTING_V2_MARKER = Path("/opt/irangate/traffic/pg_usage_accounting_v2.marker")
ACCOUNTING_V3_MARKER = Path("/opt/irangate/traffic/pg_usage_accounting_v3.marker")
ACCOUNTING_V4_MARKER = Path("/opt/irangate/traffic/pg_usage_accounting_v4.marker")
ACCOUNTING_V5_MARKER = Path("/opt/irangate/traffic/pg_usage_accounting_v5.marker")
ACCOUNTING_V6_MARKER = Path("/opt/irangate/traffic/pg_usage_accounting_v6.marker")
NODE_FINAL_ACK_RECEIPTS = Path("/opt/irangate/traffic/node_final_ack_receipts.json")


def load_env():
    d = {}
    for line in ENV.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


def load_json(path):
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def load_fresh_node_json(path, max_age_seconds=90):
    """Do not bill an old node snapshot or treat its sessions as connected."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return []
    if age < -30 or age > max_age_seconds:
        print("NODE_SNAPSHOT_SKIPPED_STALE age_seconds=", round(age))
        return []
    return load_json(path)


def load_lab_node_uuid_snapshot(path):
    """Test-only complete live inventory and retained finals."""
    import ipaddress,re
    if not path.is_file() or abs(time.time()-path.stat().st_mtime)>90:
        raise ValueError("missing or stale UUID lab snapshot")
    return parse_lab_node_uuid_snapshot(json.loads(path.read_text()))


def parse_lab_node_uuid_snapshot(data,expected_source="uuid-qa"):
    import ipaddress,re
    if not isinstance(data,dict) or data.get("version")!=1 or data.get("complete") is not True:
        raise ValueError("incomplete UUID lab snapshot")
    source=data.get("node_id")
    if source!=expected_source:
        raise ValueError("unexpected UUID test source")
    events=data.get("events")
    if not isinstance(events,list) or len(events)>30000:
        raise ValueError("invalid UUID lab batch")
    merged={}
    for e in events:
        token=e["event_id"];name=e["client_name"];epoch=e["connected_since_time_t"]
        remote=e["real_address"];vip=e["virtual_ip"]
        rx=e["bytes_received"];tx=e["bytes_sent"];final=e["final"]
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
            raise ValueError("invalid UUID")
        if not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name) or name in (".",".."):
            raise ValueError("invalid client")
        if type(epoch) is not int or not 946684800<=epoch<=time.time()+60:
            raise ValueError("invalid connection epoch")
        host,sep,port=remote.rpartition(":")
        if not sep or not port.isdecimal() or not 1<=int(port)<=65535:
            raise ValueError("invalid endpoint")
        addr=str(ipaddress.ip_address(host.strip("[]")))
        if remote!=("["+addr+"]" if ":" in addr else addr)+":"+str(int(port)):
            raise ValueError("noncanonical endpoint")
        if str(ipaddress.IPv4Address(vip))!=vip:
            raise ValueError("invalid virtual address")
        if type(final) is not bool or any(type(v) is not int for v in (rx,tx)) or min(rx,tx)<0 or rx+tx>2**63-1:
            raise ValueError("invalid UUID counters")
        if type(e["total_bytes"]) is not int or e["total_bytes"]!=rx+tx:
            raise ValueError("invalid total")
        identity=(name,epoch,remote,vip)
        if token in merged:
            old_identity,old=merged[token]
            if old_identity!=identity or old["connected"]==(not final):
                raise ValueError("duplicate or conflicting UUID")
            if final:
                if rx<old["current_received"] or tx<old["current_sent"]:
                    raise ValueError("final below live")
            else:
                if rx>old["current_received"] or tx>old["current_sent"]:
                    raise ValueError("live above final")
                continue
        row=dict(_source_id=source,_node_uuid=token,client_name=name,
            current_received=rx,current_sent=tx,current_total=rx+tx,
            connected=not final,real_address=remote,virtual_ip=vip,
            connected_since=datetime.fromtimestamp(epoch,timezone.utc).isoformat(),
            session_id=token,_node_identity=hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest(),
            _node_event={k:e[k] for k in ("event_id","client_name","connected_since_time_t","real_address","virtual_ip","bytes_received","bytes_sent","total_bytes")})
        merged[token]=(identity,row)
    return source,[row for _,row in merged.values()]



def parse_production_node_row(x):
    """Validate one sync-published production UUID row for the DB ledger."""
    import ipaddress
    if not isinstance(x,dict) or x.get("accounting_kind")!="node_session_uuid_v1":
        raise ValueError("invalid production node row kind")
    install=str(x.get("node_installation_id") or "")
    token=str(x.get("session_uuid") or "")
    name=str(x.get("client_name") or x.get("name") or "").strip()
    epoch=x.get("connected_since_time_t")
    rx,tx=x.get("current_received"),x.get("current_sent")
    connected=x.get("connected")
    remote=str(x.get("real_address") or "");vip=str(x.get("virtual_ip") or "")
    host,sep,port=remote.rpartition(":")
    try:
        address=str(ipaddress.ip_address(host.strip("[]")))
        canonical_vip=str(ipaddress.IPv4Address(vip))
    except ValueError as exc:
        raise ValueError("invalid production node address") from exc
    endpoint=("["+address+"]" if ":" in address else address)+":"+str(int(port)) if sep and port.isdigit() else ""
    if (not re.fullmatch(r"[0-9a-f]{32}",install)
            or not re.fullmatch(r"[0-9a-f]{32}",token)
            or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name)
            or name in (".","..","ca","server")
            or type(epoch) is not int or not 946684800<=epoch<=time.time()+60
            or type(rx) is not int or type(tx) is not int or min(rx,tx)<0
            or rx+tx>2**63-1 or x.get("current_total")!=rx+tx
            or type(connected) is not bool or remote!=endpoint or vip!=canonical_vip):
        raise ValueError("invalid production node identity/counters")
    event=x.get("final_event")
    exact=False
    if event is not None:
        if not isinstance(event,dict):
            raise ValueError("invalid production final event")
        disconnected=event.get("disconnected_at_time_t")
        erx,etx=event.get("bytes_received"),event.get("bytes_sent")
        if (event.get("event_id")!=token or event.get("session_uuid")!=token
                or event.get("installation_id")!=install
                or event.get("client_name")!=name
                or event.get("connected_since_time_t")!=epoch
                or type(disconnected) is not int or disconnected<epoch-60
                or disconnected>time.time()+300
                or event.get("real_address")!=remote or event.get("virtual_ip")!=vip
                or type(erx) is not int or type(etx) is not int or min(erx,etx)<0
                or event.get("total_bytes")!=erx+etx or event.get("final") is not True
                or connected):
            raise ValueError("production final event mismatch")
        # The published watermark may exceed the exact final if a live sample
        # was already billed; it must never be below the exact final.
        if rx<erx or tx<etx:
            raise ValueError("production watermark below exact final")
        exact=True
    identity=(name,epoch,remote,vip)
    return dict(x,_source_id="node-uuid:"+install,_node_uuid=token,
        _node_production=True,_node_final_exact=exact,
        _node_identity=hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest(),
        _node_event=event,client_name=name,current_received=rx,
        current_sent=tx,current_total=rx+tx,connected=connected,
        real_address=remote,virtual_ip=vip,
        connected_since=datetime.fromtimestamp(epoch,timezone.utc).isoformat(),
        session_id=token)


def merge_node_ack_receipts(existing,new,limit=10000):
    merged={}
    for receipt in list(existing or [])+list(new or []):
        if not isinstance(receipt,dict):
            continue
        event=receipt.get("event") if isinstance(receipt.get("event"),dict) else receipt
        if not isinstance(event,dict):
            continue
        key=(str(event.get("installation_id") or ""),str(event.get("event_id") or ""))
        if all(re.fullmatch(r"[0-9a-f]{32}",part) for part in key):
            merged[key]={"installation_id":key[0],"event":event}
    if len(merged)>limit:
        raise ValueError("node final ack receipt backlog exceeds limit")
    return [merged[key] for key in sorted(merged)]


def write_node_ack_receipts(new_receipts):
    if not new_receipts:
        return
    try:
        existing=json.loads(NODE_FINAL_ACK_RECEIPTS.read_text())
        if isinstance(existing,dict):
            existing=existing.get("receipts",[])
    except (OSError,ValueError):
        existing=[]
    merged=merge_node_ack_receipts(existing,new_receipts)
    NODE_FINAL_ACK_RECEIPTS.parent.mkdir(parents=True,exist_ok=True)
    tmp=NODE_FINAL_ACK_RECEIPTS.with_name(NODE_FINAL_ACK_RECEIPTS.name+".tmp")
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as handle:
            json.dump(merged,handle,separators=(",",":"),sort_keys=True)
            handle.write("\n");handle.flush();os.fsync(handle.fileno())
        os.chmod(tmp,0o600);os.replace(tmp,NODE_FINAL_ACK_RECEIPTS)
        directory=os.open(NODE_FINAL_ACK_RECEIPTS.parent,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


def isolated_lab_identity(name):
    import stat

    path = Path("/etc/surena-lab-" + name)
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise RuntimeError("Invalid root-only lab identity file")
    value = path.read_text().strip()
    if not value:
        raise RuntimeError("Empty lab identity file")
    return value


def runtime_lab_config():
    """Machine-bound, one fresh QA client only; never production activation."""
    import re,stat
    marker=Path("/etc/surena-isolated-test")
    config=Path("/etc/surena-node-uuid-runtime-lab.json")
    for p in (marker,config):
        st=p.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or stat.S_IMODE(st.st_mode)!=0o600:
            raise RuntimeError("invalid root-only lab marker")
    if (os.geteuid()!=0 or os.uname().nodename!=isolated_lab_identity("hostname") or
            marker.read_bytes()!=Path("/etc/machine-id").read_bytes() or
            Path("/opt/surena-releases/CURRENT").read_text().strip()!="cb28a45d83355ab2695eec942a2f67b2b0120c80"):
        raise RuntimeError("wrong runtime lab host/release")
    data=json.loads(config.read_text())
    if (data.get("node_id")!="sweden-qa" or not re.fullmatch(r"surenaext[0-9a-f]{12}",data.get("client_name",""))
            or type(data.get("not_before")) is not int or data["not_before"]>time.time()+60
            or type(data.get("main_ack",False)) is not bool):
        raise RuntimeError("invalid runtime lab configuration")
    return data

def verify_uuid_legacy_boundary(cur,source,persistent):
    """Reject missing, mutable or orphaned legacy watermarks."""
    cur.execute("SELECT to_regclass('public.surena_node_uuid_legacy_seal')")
    has_seal=cur.fetchone()[0] is not None
    if persistent and has_seal:
        cur.execute("""SELECT EXISTS(
            SELECT 1 FROM traffic_sources s LEFT JOIN clients c USING(client_name)
            LEFT JOIN public.surena_node_uuid_legacy_seal m
            ON m.node_id=s.source_id AND m.client_name=s.client_name
            WHERE s.source_id=%s AND (c.client_name IS NULL OR
                (c.block_reason IS DISTINCT FROM 'deleted' AND m.client_name IS NULL) OR
                (m.client_name IS NOT NULL AND
                 (s.connected OR (s.rx_bytes,s.tx_bytes,s.total_bytes) IS DISTINCT FROM
                                (m.rx_bytes,m.tx_bytes,m.total_bytes))))
            UNION ALL
            SELECT 1 FROM public.surena_node_uuid_legacy_seal m
            LEFT JOIN traffic_sources s ON s.source_id=m.node_id AND s.client_name=m.client_name
            WHERE m.node_id=%s AND s.client_name IS NULL)""",(source,source))
    else:
        cur.execute("""SELECT EXISTS(SELECT 1 FROM traffic_sources s LEFT JOIN clients c USING(client_name)
            WHERE s.source_id=%s AND (c.client_name IS NULL OR c.block_reason IS DISTINCT FROM 'deleted'))""",(source,))
    if cur.fetchone()[0]:
        raise RuntimeError("Legacy source history present: UUID cutover refused")


def persistent_lab_config(db):
    """Durable, database-bound activation on the isolated master only.

    The marker alone never enables accounting. PostgreSQL owns the mode;
    a mismatched disk/database pair must not fall back to legacy billing.
    """
    import stat
    marker=Path("/etc/surena-node-uuid-persistent-lab.json")
    try:
        with db.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT to_regclass('public.surena_node_uuid_mode')")
            exists=cur.fetchone()[0] is not None
            if exists:
                cur.execute("SELECT node_id,not_before,machine_id FROM public.surena_node_uuid_mode ORDER BY node_id")
                rows=cur.fetchall()
            else:rows=[]
    finally:db.rollback()
    if not rows and not os.path.lexists(marker):
        return None
    if len(rows)!=1 or not os.path.lexists(marker):
        raise RuntimeError("UUID mode database/marker mismatch")
    host_marker=Path("/etc/surena-isolated-test")
    for p in (marker,host_marker):
        st=p.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or stat.S_IMODE(st.st_mode)!=0o600:
            raise RuntimeError("invalid persistent lab marker")
    machine=Path("/etc/machine-id").read_text().strip()
    if os.geteuid()!=0 or os.uname().nodename!=isolated_lab_identity("hostname") or host_marker.read_text().strip()!=machine:
        raise RuntimeError("persistent UUID mode is lab-only")
    sid,epoch,mid=rows[0]
    expected=dict(node_id="sweden-qa",not_before=epoch,machine_id=machine)
    if (sid!="sweden-qa" or mid!=machine or type(epoch) is not int
            or not 946684800<=epoch<=time.time()+60
            or json.loads(marker.read_text())!=expected):
        raise RuntimeError("persistent UUID activation mismatch")
    return dict(expected,persistent=True,main_ack=True)


def fetch_runtime_lab_snapshot(config):
    import re,urllib.request
    nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
    matches=[n for n in nodes if n["id"]=="sweden-qa"]
    if len(matches)!=1:
        raise ValueError("node inventory changed")
    n=matches[0]
    if (n["agent_url"]!="http://127.0.0.1:8091" or n["public_ip"]!=isolated_lab_identity("node-ip")
            or not n["token"] or not n["enabled"] or n["is_local"]):
        raise ValueError("node transport changed")
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def page(path):
        req=urllib.request.Request("http://127.0.0.1:5024"+path,
            headers={"Authorization":"Bearer "+n["token"],"Cache-Control":"no-cache"})
        with opener.open(req,timeout=5) as response:
            raw=response.read(12*1024*1024+1)
        if len(raw)>12*1024*1024:raise ValueError("oversized response")
        obj=json.loads(raw)
        if obj.get("success") is not True or obj.get("capture_only") is not True or obj.get("version")!=1 or not isinstance(obj.get("events"),list):
            raise ValueError("invalid capture response")
        return obj
    obj=page("/accounting/live-batch")
    if obj.get("complete") is not True:raise ValueError("incomplete live inventory")
    events=[]
    for e in obj["events"]:
        if not re.fullmatch(r"surenaext[0-9a-f]{12}",e["client_name"]) or (not config.get("persistent") and e["client_name"]!=config["client_name"]):
            raise ValueError("unexpected live client during isolated rehearsal")
        events.append(dict(e,final=False))
    after=""
    for _ in range(8):
        obj=page("/accounting/finals?limit=128&after="+after)
        if config.get("persistent"):
            # Old lab finals belong to the legacy epoch. Leave them intact.
            events.extend(dict(e,final=True) for e in obj["events"]
                          if e["connected_since_time_t"]>=config["not_before"])
        else:
            events.extend(dict(e,final=True) for e in obj["events"] if e["client_name"]==config["client_name"])
        cursor=obj["next_after"]
        if cursor is None:break
        if not isinstance(cursor,str) or not re.fullmatch(r"[0-9a-f]{32}",cursor) or cursor<=after:
            raise ValueError("invalid final cursor")
        after=cursor
    else:raise ValueError("final page budget exceeded")
    if any(not re.fullmatch(r"surenaext[0-9a-f]{12}",e["client_name"]) or type(e.get("connected_since_time_t")) is not int or e["connected_since_time_t"]<config["not_before"] for e in events):
        raise ValueError("pre-cutover session refused")
    return parse_lab_node_uuid_snapshot(dict(version=1,complete=True,node_id="sweden-qa",events=events),"sweden-qa")[1]


def committed_runtime_ack_rows(dsn,rows):
    """Select exact committed final watermarks using a separate read-only connection."""
    pending={("sweden-qa@v7-"+r["_node_uuid"],r["client_name"]):r
             for r in rows if not r["connected"]}
    if not pending:return []
    db=psycopg2.connect(dsn,connect_timeout=5)
    try:
        db.set_session(readonly=True)
        with db.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='5s'")
            found=execute_values(cur,"""SELECT s.source_id,s.client_name,s.session_fingerprint,
                s.rx_bytes,s.tx_bytes,s.total_bytes,s.connected,c.block_reason
                FROM public.traffic_sources s JOIN (VALUES %s) AS v(source_id,client_name)
                USING(source_id,client_name) JOIN public.clients c USING(client_name)""",
                sorted(pending),page_size=500,fetch=True)
        out=[]
        for sid,name,fp,rx,tx,total,connected,reason in found:
            r=pending[(sid,name)]
            if (reason!="deleted" and connected is False and fp=="node-uuid-final:"+r["_node_identity"]
                    and (rx,tx,total)==(r["current_received"],r["current_sent"],r["current_total"])):
                out.append(r["_node_event"])
        return out
    finally:
        db.close()

def acknowledge_runtime_finals(dsn,config,rows):
    """Only invoked after the main accounting transaction commits.

    Lab receipts retain raw final/start evidence on disk. Neither older
    shadow receipts nor unmatched/retired accounts are acknowledged here.
    """
    import urllib.request
    events=committed_runtime_ack_rows(dsn,rows)
    if not events:return
    nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
    matches=[n for n in nodes if n["id"]=="sweden-qa"]
    if len(matches)!=1:raise ValueError("node inventory changed")
    n=matches[0]
    if (n["agent_url"]!="http://127.0.0.1:8091" or n["public_ip"]!=isolated_lab_identity("node-ip")
            or not n["token"] or not n["enabled"] or n["is_local"]):
        raise ValueError("node transport changed")
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # Keep ACK work bounded per tick. Unacknowledged finals stay on node.
    batch=events[:128]
    if any(not config.get("persistent") and e["client_name"]!=config["client_name"] for e in batch):
        raise ValueError("unexpected acknowledgement account")
    req=urllib.request.Request("http://127.0.0.1:5024/accounting/main-lab-ack-batch",
        data=json.dumps(batch,separators=(",",":")).encode(),method="POST",
        headers={"Authorization":"Bearer "+n["token"],"Content-Type":"application/json"})
    with opener.open(req,timeout=5) as response:
        raw=response.read(128*1024+1)
    if len(raw)>128*1024:raise ValueError("oversized ack response")
    obj=json.loads(raw)
    if obj.get("success") is not True or obj.get("version")!=1:
        raise ValueError("invalid ack response")
    accepted=obj["accepted"]
    refused=obj["refused"]
    if (not isinstance(accepted,list) or not isinstance(refused,list)
            or not all(a.get("success") is True and a.get("evidence_retained") is True for a in accepted)
            or sorted([a["event_id"] for a in accepted]+refused)!=sorted(e["event_id"] for e in batch)):
        raise ValueError("incomplete ack response")
    print("NODE_MAIN_LAB_ACK",len(accepted),"pending",len(refused),flush=True)


def load_ike_snapshot(path, max_age_seconds=90):
    """Distinguish a verified empty inventory from missing/partial data."""
    try:
        with path.open("rb") as handle:
            observed = os.fstat(handle.fileno()).st_mtime_ns
            raw = handle.read()
        age = time.time() - observed / 1e9
        if age < -30 or age > max_age_seconds:
            return [], False, None
        rows = json.loads(raw)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return [], False, None
    except (OSError, ValueError):
        return [], False, None
    sample_time = datetime.fromtimestamp(observed / 1e9, timezone.utc)
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text())
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        verified = (
            isinstance(meta, dict) and meta.get("version") == 1
            and meta.get("mtime_ns") == observed
            and meta.get("sha256") == hashlib.sha256(raw).hexdigest()
        )
        if verified and meta.get("boot_id") != boot_id:
            return [], False, None
        complete = verified and meta.get("complete") is True
    except (OSError, ValueError):
        complete = False
    return rows, complete, sample_time


def load_ike_final_events(directory, limit=2048):
    events = []
    for path in sorted(directory.glob("*.json"), key=lambda entry: entry.name):
        try:
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name) or path.is_symlink():
                continue
            with path.open("rb") as handle:
                raw = handle.read(8193)
            if len(raw) > 8192 or hashlib.sha256(raw).hexdigest() != path.stem:
                continue
            row = json.loads(raw)
            name, epoch, identity = (row.get(key, "") for key in ("client_name", "ike_epoch", "ike_id"))
            rx, tx, total = (row.get(key) for key in ("current_received", "current_sent", "current_total"))
            if (not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", name) or not re.fullmatch(r"[0-9a-f]{24}", epoch)
                    or not re.fullmatch(r"[0-9]{1,10}", identity)
                    or row.get("session_id") not in (f"ike:{identity}", f"ike:{identity}:{epoch}")
                    or row.get("connected") is not False or parse_time(row.get("connected_since")) is None
                    or any(type(value) is not int or value < 0 for value in (rx, tx, total))
                    or rx + tx != total or total > 2**63 - 1):
                continue
            events.append((path, row))
            if len(events) == limit:
                break
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return events


def merge_ike_final_counters(rows, events):
    merged = {(name_of(row), row.get("session_id") or session_of(row)): row for row in rows}
    for _, final in events:
        key = (final["client_name"], final["session_id"])
        row = merged.setdefault(key, dict(final))
        rx = max(rx_of(row), final["current_received"])
        tx = max(tx_of(row), final["current_sent"])
        row.update(current_received=rx, current_sent=tx, current_total=rx + tx, _ikev2_final=True)
    return list(merged.values())


def v5_should_baseline_local(is_migration, source, historical_local, existing_total):
    """Baseline every currently observed local connection on the v5 cutover.

    Existing OpenVPN session counters can reflect unbilled bytes, already-billed
    bytes, a manually reset account, or the same bytes under a former source ID.
    These possibilities cannot be distinguished reliably on first observation.
    In a live migration, skip the entire first sample for ALL local sessions,
    establish durable per-session baselines, and charge only subsequent deltas.
    The historical aggregate is never modified. Newly created sessions after
    the v5 marker is written follow the usual first-sample policy.
    """
    return bool(is_migration and source == "local")


def empty_v5_initialization_safe(snapshot_valid, quarantined, items, known_clients, canonical_inventory):
    # Explicit fresh-install path only. A populated or ambiguous runtime
    # must continue through the existing conservative migration workflow.
    return (snapshot_valid and not quarantined and not items
            and not known_clients and not canonical_inventory)


def write_accounting_v5_marker():
    ACCOUNTING_V5_MARKER.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTING_V5_MARKER.with_suffix(".marker.tmp")
    tmp.write_text(json.dumps({
        "version": 5,
        "activated_at": datetime.now(timezone.utc).isoformat(),
        "policy": "baseline existing local clients after source-key migration",
    }, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(ACCOUNTING_V5_MARKER)


def write_accounting_v6_marker():
    ACCOUNTING_V6_MARKER.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTING_V6_MARKER.with_suffix(".marker.tmp")
    tmp.write_text(json.dumps({
        "version": 6,
        "activated_at": datetime.now(timezone.utc).isoformat(),
        "policy": "strict v6 OpenVPN sessions; baseline unknown epochs; preserve historical totals",
    }, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(ACCOUNTING_V6_MARKER)


def local_delta(old, rx, tx, migration=False):
    """Never bill first sightings, replays or counter resets as historical traffic."""
    if migration:
        return 0, 0, 0, "LOCAL_V6_MIGRATION_BASELINE_ONLY"
    if old is None:
        return 0, 0, 0, "LOCAL_FIRST_SAMPLE_BASELINE_ONLY"
    old_rx, old_tx = int(old[1] or 0), int(old[2] or 0)
    if rx < old_rx or tx < old_tx:
        return 0, 0, 0, "LOCAL_COUNTER_RESET_BASELINE_ONLY"
    drx, dtx = rx - old_rx, tx - old_tx
    return drx, dtx, drx + dtx, "LOCAL_ADD_DELTA" if drx + dtx else "LOCAL_NO_DELTA"


def tracked_local_delta(old,rx,tx):
    before_rx,before_tx=(int(old[1]),int(old[2])) if old else (0,0)
    rx,tx=max(rx,before_rx),max(tx,before_tx)
    drx,dtx=rx-before_rx,tx-before_tx
    return rx,tx,drx,dtx,drx+dtx


def request_quota_enforcement(run=subprocess.run):
    unit = "irangate-pg-enforcer"
    kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 5}
    if run(["systemctl", "is-active", "--quiet", unit + ".timer"], **kwargs).returncode != 0:
        return False
    return run(["systemctl", "start", "--no-block", unit + ".service"], **kwargs).returncode == 0


def to_int(v):
    try:
        return int(v or 0)
    except (ValueError, TypeError, OverflowError):
        try:
            return int(float(v or 0))
        except (ValueError, TypeError, OverflowError):
            return 0


def pick(x, *keys):
    for k in keys:
        if k in x and x.get(k) not in (None, ""):
            return x.get(k)
    return None


def name_of(x):
    return pick(x, "client_name", "name", "common_name", "username")


def rx_of(x):
    return to_int(pick(x, "current_received", "bytes_received", "rx", "received"))


def tx_of(x):
    return to_int(pick(x, "current_sent", "bytes_sent", "tx", "sent"))


def total_of(x):
    total = to_int(pick(x, "current_total", "total_bytes", "total", "used_bytes"))
    if total <= 0:
        total = rx_of(x) + tx_of(x)
    return total


def bool_of(v, default=True):
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "y", "connected", "active")


def connected_of(x):
    if "connected" in x:
        return bool_of(x.get("connected"), False)
    if "is_connected" in x:
        return bool_of(x.get("is_connected"), False)
    if "active" in x:
        return bool_of(x.get("active"), False)
    return True


def parse_time(v):
    if not v or str(v).startswith("0001-01-01"):
        return None
    s = str(v).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def session_of(x):
    parts = []
    for k in (
        "session_id",
        "ike_id",
        "ike_epoch",
        "connected_since",
        "real_address",
        "virtual_ip",
        "virtual_address",
    ):
        v = x.get(k)
        if v:
            parts.append(f"{k}={v}")
    if not parts:
        parts.append("unknown_session")
    return "|".join(parts)


def active_presence_rows(source, row, fallback_session):
    if source in ("local","ikev2","wireguard") or "node_sessions" not in row:
        return [(fallback_session, pick(row,"real_address","remote_address"),
                 pick(row,"virtual_ip","virtual_address"),
                 parse_time(pick(row,"connected_since","last_connection")))]
    entries = row["node_sessions"]
    if not isinstance(entries,list):
        raise ValueError("Invalid node presence list")
    result = {}
    for item in entries:
        sid = item.get("session_id","") if isinstance(item,dict) else ""
        if not isinstance(sid,str) or not sid.startswith("node@") or len(sid)!=29 or any(c not in "0123456789abcdef" for c in sid[5:]):
            raise ValueError("Invalid node presence identity")
        result[sid] = (sid,item.get("real_address"),item.get("virtual_ip"),parse_time(item.get("connected_since")))
    return list(result.values())


def peer_ip(address):
    """Normalize a remote peer address without its ephemeral NAT port."""
    from ipaddress import ip_address
    raw = str(address or "").strip()
    if not raw:
        return ""
    if raw.startswith("[") and "]" in raw:
        return raw[1:raw.index("]")]
    try:
        return str(ip_address(raw))
    except ValueError:
        pass
    host, sep, port = raw.rpartition(":")
    if sep and port.isdigit():
        return host
    return raw


def likely_replayed_local_counter(new_total, previous_total):
    """Guard a first large sample for the same client from the same peer IP."""
    return (
        new_total >= 1_000_000_000
        and previous_total >= 1_000_000_000
        and previous_total * 75 <= new_total * 100
        and new_total * 100 <= previous_total * 150
    )


def local_replay_baseline(cur, client_name, real_address, total):
    """Find a likely already-charged legacy snapshot; never rewrite history."""
    ip = peer_ip(real_address)
    if not ip or total < 1_000_000_000:
        return None
    cur.execute("""
        SELECT total_bytes, real_address
        FROM traffic_sources
        WHERE client_name = %s AND source_id LIKE 'local@%%'
          AND real_address IS NOT NULL
          AND updated_at > now() - interval '30 days'
        ORDER BY updated_at DESC LIMIT 1000
    """, (client_name,))
    candidates = [
        int(old_total or 0)
        for old_total, old_peer in cur.fetchall()
        if peer_ip(old_peer) == ip
        and likely_replayed_local_counter(total, int(old_total or 0))
    ]
    return max(candidates) if candidates else None


def counter_mode(source):
    source = str(source or "").strip().lower()
    # The separate, schema-validated OpenVPN file contains session counters.
    # IKEv2 is per-SA. Remote node snapshots are cumulative per node/CN.
    return "session" if source in ("local", "ikev2") else "cumulative"


def counter_epoch_key(source, x, session):
    """Return a durable accounting stream key for one counter epoch."""
    source = str(source or "").strip()
    if "_node_uuid" in x:
        return source+"@v7-"+x["_node_uuid"]
    if source == "wireguard":
        identity = str(x.get("session_id") or "")
        if len(identity) != 32 or any(c not in "0123456789abcdef" for c in identity):
            raise ValueError("invalid WireGuard credential identity")
        return "wireguard@" + identity
    if counter_mode(source) != "session":
        # Node counters are cumulative per node/client, so reconnects must keep
        # using the same durable source row.
        return source

    if source.lower() == "local":
        # Only the validated session-v6 envelope can yield a local stream id.
        return session_key(x)

    connected_since = str(x.get("connected_since") or "").strip()
    real_address = str(
        x.get("real_address") or x.get("remote_address") or ""
    ).strip()

    if source.lower() == "ikev2":
        # One IKE SA is one counter epoch. Prefer the strongSwan IKE id,
        # which is stable for the life of the SA and separates simultaneous
        # SAs even when connected_since timestamps fall in the same second.
        stable_session_id = str(
            x.get("session_id") or x.get("ike_id") or ""
        ).strip()
        seed = stable_session_id or connected_since or session or "unknown_session"
    else:
        # A NAT port is not a session identity. OpenVPN v2/v3 Client ID and
        # Connected Since identify a stable per-daemon connection; the status
        # file also scopes IDs across different local OpenVPN listeners.
        # For v1/missing time, fall back to public IP + VPN IP, never port.
        status_file = str(x.get("status_file") or "")
        vpn_ip = str(x.get("virtual_ip") or x.get("virtual_address") or "")
        cid = str(x.get("client_id") or x.get("peer_id") or "").strip()
        if connected_since:
            parts = ("local", status_file, connected_since,
                     cid or peer_ip(real_address), vpn_ip)
        else:
            parts = ("missing-connected-since", status_file,
                     peer_ip(real_address), vpn_ip)
        seed = "\x1f".join(parts) if any(parts) else session

    digest = hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:24]
    return f"{source}@{digest}"

def gb(n):
    return f"{int(n) / 1_000_000_000:.3f} GB"


def write_accounting_v2_marker():
    ACCOUNTING_V2_MARKER.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTING_V2_MARKER.with_suffix(".marker.tmp")
    tmp.write_text(
        json.dumps(
            {
                "version": 2,
                "activated_at": datetime.now(timezone.utc).isoformat(),
                "policy": "local+node cumulative; ikev2 session epochs",
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    )
    tmp.replace(ACCOUNTING_V2_MARKER)



def write_accounting_v3_marker():
    ACCOUNTING_V3_MARKER.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTING_V3_MARKER.with_suffix(".marker.tmp")
    tmp.write_text(
        json.dumps(
            {
                "version": 3,
                "activated_at": datetime.now(timezone.utc).isoformat(),
                "policy": "local+ikev2 session epochs; node cumulative; exact client identity",
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    )
    tmp.replace(ACCOUNTING_V3_MARKER)


def write_accounting_v4_marker():
    ACCOUNTING_V4_MARKER.parent.mkdir(parents=True, exist_ok=True)
    tmp = ACCOUNTING_V4_MARKER.with_suffix(".marker.tmp")
    tmp.write_text(
        json.dumps(
            {
                "version": 4,
                "activated_at": datetime.now(timezone.utc).isoformat(),
                "policy": "ikev2 stable SA identity rollout baseline",
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    )
    tmp.replace(ACCOUNTING_V4_MARKER)


def self_test_accounting_identity():
    # Distinct OpenVPN Client IDs represent concurrent sessions, even with
    # identical peer IP and connection time. A NAT port alone does not.
    local_a = {
        "schema_version": SCHEMA_VERSION,
        "counter_kind": COUNTER_KIND,
        "client_name": "test",
        "connected": True,
        "current_received": 100,
        "current_sent": 25,
        "current_total": 125,
        "connected_since": "2026-09-15 10:00:00",
        "real_address": "1.2.3.4:10001",
        "client_id": "101",
        "status_file": "/etc/openvpn/openvpn-status.log",
    }
    local_b = dict(local_a, real_address="1.2.3.4:10002", client_id="102")
    assert counter_mode("local") == "session"
    assert counter_mode("ikev2") == "session"
    assert counter_mode("turkey") == "cumulative"
    node_row = {"node_sessions":[{"session_id":"node@"+"a"*24},{"session_id":"node@"+"b"*24}]}
    assert len(active_presence_rows("turkey",node_row,"fallback")) == 2
    assert len(active_presence_rows("turkey",{"node_sessions":node_row["node_sessions"]*2},"fallback")) == 2
    assert len(active_presence_rows("wireguard",{},"wireguard@"+"a"*32)) == 1
    key_a = counter_epoch_key("local", local_a, "a")
    key_b = counter_epoch_key("local", local_b, "b")
    assert key_a != key_b, (key_a, key_b)
    assert key_a == counter_epoch_key("local", dict(local_a), "replay")
    # Same OpenVPN session with a rebound NAT port retains one ledger key.
    assert key_a == counter_epoch_key(
        "local", dict(local_a, real_address="1.2.3.4:33333"), "port-rebind"
    )
    assert counter_epoch_key("turkey", local_a, "a") == "turkey"

    ike_a = {
        "ike_id": "101",
        "session_id": "ike:101",
        "connected_since": "2026-09-15T10:00:00Z",
    }
    ike_b = {
        "ike_id": "102",
        "session_id": "ike:102",
        "connected_since": "2026-09-15T10:00:00Z",
    }
    ike_key_a = counter_epoch_key("ikev2", ike_a, "same-fallback")
    ike_key_b = counter_epoch_key("ikev2", ike_b, "same-fallback")
    assert counter_epoch_key("wireguard", {"session_id": "a"*32}, "roam") == "wireguard@" + "a"*32
    assert counter_epoch_key("wireguard", {"session_id": "a"*32}, "roam") != counter_epoch_key("wireguard", {"session_id": "b"*32}, "roam")
    assert ike_key_a != ike_key_b, (ike_key_a, ike_key_b)
    assert ike_key_a == counter_epoch_key("ikev2", dict(ike_a), "replay")
    no_time_1 = dict(local_a, connected_since="")
    no_time_2 = dict(local_a, connected_since="", real_address="1.2.3.4:54321")
    assert not valid_session(no_time_1) and not valid_session(no_time_2)
    try:
        counter_epoch_key("local", no_time_1, "a")
        assert False, "missing timestamp must be quarantined"
    except ValueError:
        pass
    with_time_1 = dict(local_a, real_address="1.2.3.4:12345", virtual_ip="10.8.0.7",
                       connected_since="2026-10-07T11:00:00Z", client_id="10",
                       status_file="/etc/openvpn/status-a.log")
    with_time_2 = dict(with_time_1, real_address="1.2.3.4:55555")
    assert counter_epoch_key("local", with_time_1, "a") == counter_epoch_key("local", with_time_2, "b")
    with_time_3 = dict(with_time_1, client_id="11")
    assert counter_epoch_key("local", with_time_1, "a") != counter_epoch_key("local", with_time_3, "b")
    import tempfile
    assert peer_ip("[2001:db8::1]:54321") == "2001:db8::1"
    assert local_delta(None, 69_790_000_000, 0)[:3] == (0, 0, 0)
    assert local_delta(("s", 69_790_000_000, 0, 69_790_000_000),
                       69_790_000_000, 0)[:3] == (0, 0, 0)
    assert local_delta(("s", 69_790_000_000, 0, 69_790_000_000),
                       69_790_000_100, 20)[:3] == (100, 20, 120)
    assert local_delta(("s", 69_790_000_000, 0, 69_790_000_000),
                       20, 0)[:3] == (0, 0, 0)
    assert local_delta(("s", 1, 2, 3), 9_000_000_000, 2, True)[:3] == (0, 0, 0)
    with tempfile.TemporaryDirectory() as d:
        v6_path = Path(d) / "openvpn_session_stats.json"
        display_data = [{"client_name": "test", "current_total": 69_790_000_000}]
        v6_path.write_text(json.dumps(display_data))
        assert read_snapshot(v6_path)[0] is False
        envelope = {
            "schema_version": SCHEMA_VERSION, "counter_kind": COUNTER_KIND,
            "captured_at": "2026-10-30T10:00:00Z", "sessions": [local_a],
        }
        v6_path.write_text(json.dumps(envelope))
        ok, rows, bad = read_snapshot(v6_path)
        assert ok and len(rows) == 1 and bad == 0
        v6_path.write_text(json.dumps(envelope))
        assert read_snapshot(v6_path)[1] == rows  # tick replay/restart is idempotent
        envelope["sessions"][0].pop("connected_since")
        v6_path.write_text(json.dumps(envelope))
        assert read_snapshot(v6_path) == (True, [], 1)
    assert likely_replayed_local_counter(11_100_000_000, 11_090_000_000)
    assert not likely_replayed_local_counter(30_000, 11_090_000_000)
    assert not likely_replayed_local_counter(50_000_000_000, 11_090_000_000)
    assert v5_should_baseline_local(True, "local", True, 11_000_000_000)
    assert not v5_should_baseline_local(False, "local", True, 11_000_000_000)
    assert v5_should_baseline_local(True, "local", False, 11_000_000_000)
    assert not v5_should_baseline_local(True, "ikev2", True, 11_000_000_000)
    assert v5_should_baseline_local(True, "local", True, 0)
    assert v5_should_baseline_local(True, "local", False, 0)
    assert not v5_should_baseline_local(False, "local", False, 0)
    import os
    import tempfile
    with tempfile.TemporaryDirectory() as dirname:
        p = Path(dirname) / "nodes.json"
        p.write_text('[{"client_name": "test"}]')
        then = time.time()
        os.utime(p, (then - 604800, then - 604800))
        assert load_fresh_node_json(p) == []
        os.utime(p, (then, then))
        assert len(load_fresh_node_json(p)) == 1
        p.write_text("[]")
        proof=p.with_suffix(".meta.json")
        assert load_ike_snapshot(p)[:2] == ([],False)
        meta={"version":1,"complete":True,"mtime_ns":p.stat().st_mtime_ns,
              "sha256":hashlib.sha256(p.read_bytes()).hexdigest(),
              "boot_id":Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
        proof.write_text(json.dumps(meta))
        assert load_ike_snapshot(p)[:2] == ([],True)
        proof.write_text(json.dumps(dict(meta,complete=False)))
        assert load_ike_snapshot(p)[:2] == ([],False)
        proof.write_text(json.dumps(dict(meta,sha256="wrong")))
        assert load_ike_snapshot(p)[:2] == ([],False)
        proof.write_text(json.dumps(meta))
        os.utime(p,(then-120,then-120))
        assert load_ike_snapshot(p) == ([],False,None)
    assert empty_v5_initialization_safe(True,0,[],{},False)
    assert not empty_v5_initialization_safe(False,0,[],{},False)
    assert not empty_v5_initialization_safe(True,1,[],{},False)
    assert not empty_v5_initialization_safe(True,0,[{}],{},False)
    assert not empty_v5_initialization_safe(True,0,[],{"old":None},False)
    assert not empty_v5_initialization_safe(True,0,[],{},True)
    assert tracked_local_delta(None,100,20)==(100,20,100,20,120)
    assert tracked_local_delta(("s",100,20,120),130,25)==(130,25,30,5,35)
    assert tracked_local_delta(("s",130,25,155),100,20)==(130,25,0,0,0)
    from unittest.mock import Mock
    run = Mock(side_effect=[Mock(returncode=1)])
    assert not request_quota_enforcement(run) and run.call_count == 1
    run = Mock(side_effect=[Mock(returncode=0), Mock(returncode=0)])
    assert request_quota_enforcement(run) and run.call_args.args[0][-2:] == ["--no-block", "irangate-pg-enforcer.service"]
    install_id="1"*32;session_uuid="2"*32;epoch=int(time.time())-10
    production=parse_production_node_row({
        "accounting_kind":"node_session_uuid_v1","node_installation_id":install_id,
        "session_uuid":session_uuid,"client_name":"alice",
        "connected_since_time_t":epoch,"current_received":150,"current_sent":250,
        "current_total":400,"connected":False,"real_address":"192.0.2.1:1234",
        "virtual_ip":"10.88.0.2","final_event":{
            "event_id":session_uuid,"session_uuid":session_uuid,
            "installation_id":install_id,"client_name":"alice",
            "connected_since_time_t":epoch,"disconnected_at_time_t":epoch+5,
            "real_address":"192.0.2.1:1234","virtual_ip":"10.88.0.2",
            "bytes_received":150,"bytes_sent":250,"total_bytes":400,"final":True}})
    assert production["_source_id"]=="node-uuid:"+install_id
    assert production["_node_final_exact"] and production["current_total"]==400
    receipt={"installation_id":install_id,"event":production["_node_event"]}
    assert merge_node_ack_receipts([receipt],[receipt])==[receipt]
    print("accounting_identity_self_test = PASS")

ap = argparse.ArgumentParser()
ap.add_argument("--apply", action="store_true")
ap.add_argument("--verbose", action="store_true")
ap.add_argument("--initialize-empty-local-v5", action="store_true",
                help="Fresh install only: finish migration with verified empty inventory")
ap.add_argument("--self-test", action="store_true")
ap.add_argument("--node-uuid-lab", action="store_true", help="Disposable database integration only")
ap.add_argument("--node-uuid-runtime-lab",action="store_true",help="One fresh QA account on isolated master only")
args = ap.parse_args()

if args.self_test:
    self_test_accounting_identity()
    raise SystemExit(0)

if args.initialize_empty_local_v5 and not args.apply:
    ap.error("--initialize-empty-local-v5 requires --apply")

import psycopg2  # production-only dependency; self-test needs no live DB
from psycopg2.extras import execute_values

# Reject the lab path before collecting or touching any runtime.
if args.node_uuid_lab:
    settings=psycopg2.extensions.parse_dsn(load_env()["IRANGATE_DB_DSN"])
    if (ENV==Path("/etc/irangate-db.env") or settings.get("dbname")!="surena_node_final_test"
            or not settings.get("host","").startswith("/var/tmp/surena-final-pg.")):
        raise RuntimeError("UUID lab flag requires dedicated local test DB and filesystem")

runtime_config=runtime_lab_config() if args.node_uuid_runtime_lab else None
if runtime_config and (args.node_uuid_lab or not args.apply):
    raise RuntimeError("runtime lab requires exclusive apply mode")

# Serialize snapshot and commit, including reset-triggered manual ticks.
tick_lock = open("/run/lock/irangate-pg-usage-tick.lock", "a")
fcntl.flock(tick_lock, fcntl.LOCK_EX)
env=load_env()
conn=psycopg2.connect(env["IRANGATE_DB_DSN"],connect_timeout=5)
conn.autocommit=False
if ENV==Path("/etc/irangate-db.env"):
    persistent_config=persistent_lab_config(conn)
    if persistent_config:
        if runtime_config or args.node_uuid_lab:
            raise RuntimeError("persistent mode and temporary QA mode cannot coexist")
        runtime_config=persistent_config
items = []
if args.apply and WIREGUARD_TOOL.is_file():
    try:
        subprocess.run([str(WIREGUARD_TOOL), "snapshot"], check=True, timeout=90)
    except (OSError, subprocess.SubprocessError):
        print("ACCOUNTING_WARNING WireGuard snapshot failed; suspending WireGuard")
        try:
            subprocess.run([str(WIREGUARD_TOOL), "accounting-failed"], check=True, timeout=90)
        except (OSError, subprocess.SubprocessError):
            subprocess.run(["systemctl", "--no-block", "stop", "irangate-wireguard.service"], check=False, timeout=30)
        raise

local_snapshot_valid, local_rows, local_quarantined = read_snapshot(LOCAL)
if not local_snapshot_valid:
    print("ACCOUNTING_WARNING local_session_v6_snapshot_missing_stale_or_invalid: local billing disabled")
if local_quarantined:
    print("ACCOUNTING_WARNING local_sessions_quarantined=", local_quarantined)
for x in local_rows:
    x["_source_id"] = "local"
    items.append(x)
final_batch = final_events()
items.extend(row for _,row in final_batch)

lab_source=None
lab_rows=[]
lab_complete=False
complete_node_sources=set()
production_final_receipts=[]
if args.node_uuid_lab:
    lab_source,lab_rows=load_lab_node_uuid_snapshot(NODE.with_name("node_uuid_lab_stats.json"))
    lab_complete=True
elif runtime_config:
    lab_source="sweden-qa"
    try:
        lab_rows=fetch_runtime_lab_snapshot(runtime_config)
        lab_complete=True
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError) as exc:
        print("NODE_UUID_LAB_FETCH_DEFERRED",type(exc).__name__)
        # Never fall back to legacy counters for the migrated source.
        # Other sources still get their normal accounting transaction.
for x in load_fresh_node_json(NODE):
    if x.get("accounting_kind")=="node_inventory_v1":
        if x.get("inventory_complete") is True:
            complete_node_sources.add(str(pick(x,"source_id","node_id") or ""))
        continue
    if x.get("accounting_kind")=="node_session_uuid_v1":
        try:
            items.append(parse_production_node_row(x))
        except (ValueError,TypeError,KeyError) as exc:
            print("ACCOUNTING_WARNING invalid_production_node_row",type(exc).__name__)
        continue
    if "_node_uuid" in x:
        raise ValueError("UUID counter in legacy snapshot")
    x["_source_id"] = str(
        pick(x, "source_id", "node_id", "node_name", "node") or "node"
    )
    if x["_source_id"]==lab_source:
        continue
    items.append(x)
items.extend(lab_rows)

ike_rows, ike_snapshot_complete, ike_sample_time = load_ike_snapshot(IKEV2)
ike_finals = load_ike_final_events(IKEV2_FINALS)
for x in merge_ike_final_counters(ike_rows, ike_finals):
    x["_source_id"] = "ikev2"
    items.append(x)

if args.apply and WIREGUARD_TOOL.is_file():
    for x in load_fresh_node_json(WIREGUARD):
        identity = str(x.get("session_id") or "")
        if len(identity) != 32 or any(c not in "0123456789abcdef" for c in identity):
            raise ValueError("malformed WireGuard snapshot")
        x["_source_id"] = "wireguard"
        items.append(x)

migration_mode = not ACCOUNTING_V2_MARKER.exists()
local_session_v3_migration = not ACCOUNTING_V3_MARKER.exists()
local_v3_legacy_source_present = False
ike_session_v4_migration = not ACCOUNTING_V4_MARKER.exists()
local_v5_migration = not ACCOUNTING_V5_MARKER.exists()
local_v6_migration = not ACCOUNTING_V6_MARKER.exists()
ike_v4_legacy_sources_present = False
processed = 0
first_seen = 0
first_sample_added = 0
migration_baselines = 0
session_reset = 0
counter_reset = 0
delta_count = 0
added_total = 0
local_added_total = 0
wireguard_added_total = 0
active_count = 0
quota_crossed = False

with conn.cursor() as cur:
    cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
    cur.execute("SELECT client_name,block_reason FROM clients")
    known_clients = {name:reason for name,reason in cur.fetchall()}
    if args.node_uuid_lab or runtime_config:
        if runtime_config:
            verify_uuid_legacy_boundary(cur,lab_source,bool(runtime_config.get("persistent")))
        else:
            cur.execute("SELECT EXISTS(SELECT 1 FROM traffic_sources WHERE source_id=%s)",(lab_source,))
            if cur.fetchone()[0]:
                raise RuntimeError("Legacy source history present: UUID cutover refused")
        expected_names={lab_source+"@v7-"+r["_node_uuid"]:r["client_name"] for r in lab_rows}
        if expected_names:
            cur.execute("SELECT source_id,client_name FROM traffic_sources WHERE source_id=ANY(%s)",(list(expected_names),))
            if any(expected_names[sid]!=name for sid,name in cur.fetchall()):
                raise RuntimeError("UUID reused for different account")
    production_rows=[x for x in items if x.get("_node_production")]
    if production_rows:
        expected={}
        for row in production_rows:
            source_id=row["_source_id"]+"@v7-"+row["_node_uuid"]
            if source_id in expected and expected[source_id]!=row["client_name"]:
                row["_node_conflict"]=True
            expected.setdefault(source_id,row["client_name"])
        cur.execute("SELECT source_id,client_name FROM traffic_sources WHERE source_id=ANY(%s)",(list(expected),))
        existing_names=dict(cur.fetchall())
        for row in production_rows:
            source_id=row["_source_id"]+"@v7-"+row["_node_uuid"]
            if source_id in existing_names and existing_names[source_id]!=row["client_name"]:
                row["_node_conflict"]=True
                print("ACCOUNTING_WARNING production_uuid_identity_conflict",source_id)
    canonical_dir = Path("/opt/irangate/database/clients")
    if not canonical_dir.is_dir():
        raise RuntimeError("Canonical client inventory missing")
    if args.initialize_empty_local_v5:
        if not empty_v5_initialization_safe(
                local_snapshot_valid, local_quarantined, items, known_clients,
                any(canonical_dir.glob("*.json"))):
            raise RuntimeError("Fresh V5 initialization refused: nonempty or unverified inventory")
        cur.execute("""SELECT EXISTS(SELECT 1 FROM traffic_totals)
            OR EXISTS(SELECT 1 FROM traffic_sources)
            OR EXISTS(SELECT 1 FROM traffic_totals_audit)
            OR EXISTS(SELECT 1 FROM active_sessions)""")
        if cur.fetchone()[0]:
            raise RuntimeError("Fresh V5 initialization refused: existing accounting history")
    # Only unknown names need a canonical-file lookup. Never accept a path
    # outside the inventory; cache both hits and misses for this transaction.
    canonical_names = set()
    checked_names = set()
    for x in items:
        name = str(name_of(x) or "").strip()
        if not name or name.upper() == "UNDEF" or name in known_clients or name in checked_names:
            continue
        checked_names.add(name)
        filename = name + ".json"
        if Path(filename).name == filename and (canonical_dir / filename).is_file():
            canonical_names.add(name)
    if local_session_v3_migration:
        cur.execute("""
            SELECT EXISTS (
                SELECT 1
                FROM traffic_sources
                WHERE source_id = 'local'
            )
        """)
        row = cur.fetchone()
        local_v3_legacy_source_present = bool(row and row[0])

    if ike_session_v4_migration:
        cur.execute("""
            SELECT EXISTS (
                SELECT 1
                FROM traffic_sources
                WHERE source_id LIKE 'ikev2@%'
            )
        """)
        row = cur.fetchone()
        ike_v4_legacy_sources_present = bool(row and row[0])

    cur.execute("DELETE FROM active_sessions WHERE last_seen < now() - interval '90 seconds'")

    # Authoritative sources replace their presence inventory. Reconcile only
    # missing keys below instead of deleting and reinserting every live row.
    # Accounting stream ids remain separate from runtime source ids.
    snapshot_sources = sorted(
        set(["local", "wireguard"])
        | {str(x.get("_source_id")) for x in items
           if x.get("_source_id") and x.get("_source_id") != "ikev2"
           and (not x.get("_node_production")
                or str(x.get("_source_id")) in complete_node_sources)}
        | complete_node_sources
        | ({"ikev2"} if ike_snapshot_complete else set())
        | ({lab_source} if lab_complete else set())
    )
    if ike_snapshot_complete:
        # Only presence flags change. Reinsert observed live epochs below;
        # historical counters and deduplication identities stay untouched.
        cur.execute("UPDATE traffic_sources SET connected=false WHERE connected AND source_id LIKE 'ikev2@%'")

    # Session-scoped IKEv2 counter rows are durable for restart/replay
    # idempotency, but old epochs do not need to live forever.
    cur.execute("""
        DELETE FROM traffic_sources
        WHERE (source_id LIKE 'ikev2@%' OR source_id LIKE 'local@%')
          AND source_id NOT LIKE 'local@v7-%'
          AND updated_at < now() - interval '30 days'
    """)

    # Prefetch only current stream keys, not the entire historical ledger.
    # All accounting writers use the same tick lock; metadata retirement uses
    # the shared advisory lock acquired above. Keep migration semantics intact.
    stream_keys = set()
    names = set()
    for x in items:
        name = str(name_of(x) or "").strip()
        production_final = bool(x.get("_node_production") and not x.get("connected"))
        if (not name or name.upper() == "UNDEF" or x.get("_node_conflict")
                or (known_clients.get(name) == "deleted"
                    and not x.get("_ikev2_final") and not production_final)
                or (name not in known_clients and name not in canonical_names)):
            continue
        source = str(x["_source_id"])
        stream_keys.add((counter_epoch_key(source,x,session_of(x)),name))
        names.add(name)
    if names:
        new_names = sorted(names.difference(known_clients))
        if new_names:
            execute_values(cur,"INSERT INTO clients(client_name,display_name,updated_at) VALUES %s ON CONFLICT(client_name) DO NOTHING",[(n,n) for n in new_names],template="(%s,%s,now())",page_size=500)
        cur.execute("SELECT client_name,total_bytes FROM traffic_totals WHERE client_name=ANY(%s)",(sorted(names),))
        aggregate_totals = dict(cur.fetchall())
        missing_totals = sorted(names.difference(aggregate_totals))
        if missing_totals:
            execute_values(cur,"INSERT INTO traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes,updated_at) VALUES %s ON CONFLICT(client_name) DO NOTHING",[(n,) for n in missing_totals],template="(%s,0,0,0,now())",page_size=500)
            cur.execute("SELECT client_name,total_bytes FROM traffic_totals WHERE client_name=ANY(%s)",(missing_totals,))
            aggregate_totals.update(cur.fetchall())
        ledger = {(source,name):(session,rx,tx,total) for source,name,session,rx,tx,total in execute_values(cur,"""SELECT t.source_id,t.client_name,t.session_fingerprint,t.rx_bytes,t.tx_bytes,t.total_bytes FROM traffic_sources t JOIN (VALUES %s) AS k(source_id,client_name) USING(source_id,client_name) FOR UPDATE OF t""",sorted(stream_keys),page_size=500,fetch=True)}
    else:
        aggregate_totals, ledger = {}, {}
    deltas, last_seen_by_name, source_rows, presence_rows = {}, {}, {}, {}

    for x in items:
        raw_name = name_of(x)
        name = str(raw_name or "").strip()

        if not name or name.upper() == "UNDEF":
            if args.verbose:
                print(
                    "SKIP_INVALID_CLIENT",
                    "source=",
                    x.get("_source_id"),
                    "name=",
                    repr(name),
                )
            continue

        production_final = bool(x.get("_node_production") and not x.get("connected"))
        if x.get("_node_conflict") or ((known_clients.get(name) == "deleted" and not x.get("_ikev2_final") and not production_final) or (name not in known_clients and name not in canonical_names)):
            continue
        source = str(x["_source_id"])
        mode = counter_mode(source)
        rx = max(0, rx_of(x))
        tx = max(0, tx_of(x))
        total = max(0, total_of(x))
        if "_node_uuid" in x:
            rx,tx,total=x["current_received"],x["current_sent"],x["current_total"]
        connected = connected_of(x) and known_clients.get(name) != "deleted"
        session = session_of(x)
        accounting_source = counter_epoch_key(source, x, session)
        if source in ("local", "wireguard"):
            # Stable credential/session identity, independent of roaming endpoints.
            session = accounting_source
        real_address = pick(x, "real_address", "remote_address")
        virtual_ip = pick(x, "virtual_ip", "virtual_address")
        last_seen = parse_time(pick(x, "last_seen", "updated_at"))
        connected_since = parse_time(pick(x, "connected_since", "last_connection"))

        processed += 1
        observed_presence = active_presence_rows(source,x,session) if connected else []
        active_count += len(observed_presence)

        if last_seen is not None:
            prior_seen = last_seen_by_name.get(name)
            if prior_seen is None or last_seen > prior_seen:
                last_seen_by_name[name] = last_seen
        aggregate_total_before = int(aggregate_totals.get(name,0) or 0)
        old = ledger.get((accounting_source,name))

        drx = dtx = dtotal = 0
        action = "baseline"

        def add_usage_delta(action_name, add_rx, add_tx, add_total):
            global delta_count, added_total, local_added_total, wireguard_added_total
            if add_total <= 0:
                return action_name + "_NO_BYTES"

            delta_count += 1
            added_total += add_total
            if source == "local":
                local_added_total += add_total
            if source == "wireguard":
                wireguard_added_total += add_total

            previous = deltas.get(name,(0,0,0))
            deltas[name] = (previous[0]+max(0,add_rx),previous[1]+max(0,add_tx),previous[2]+max(0,add_total))
            aggregate_totals[name] = int(aggregate_totals.get(name,0) or 0) + max(0,add_total)

            return action_name

        if "_node_uuid" in x:
            production=bool(x.get("_node_production"))
            if production:
                if migration_mode or local_v5_migration or local_v6_migration:
                    raise RuntimeError("Complete legacy accounting migrations before production Node UUID accounting")
            elif not (args.node_uuid_lab or runtime_config) or source!=lab_source or migration_mode or local_v5_migration or local_v6_migration:
                raise RuntimeError("UUID lab path or accounting migration invalid")
            identity=x["_node_identity"]
            live_session="node-uuid-live:"+identity
            final_session="node-uuid-final:"+identity
            if old is not None:
                if old[0] not in (live_session,final_session):
                    raise RuntimeError("UUID identity conflict")
                if old[0]==final_session:
                    if connected:
                        if not production and (rx>old[1] or tx>old[2]):
                            raise RuntimeError("conflicting finalized UUID counters")
                        # Stale live presence after a final/provisional final
                        # never resurrects or re-bills the session.
                        rx,tx=old[1],old[2]
                        active_count-=len(observed_presence)
                        observed_presence=[]
                        connected=False
                    elif not production and (rx!=old[1] or tx!=old[2]):
                        raise RuntimeError("conflicting finalized UUID counters")
                    # Production exact finals may increase a provisional
                    # watermark; tracked_local_delta charges only the increase
                    # and never decreases an already-billed watermark.
                elif not connected and (rx<old[1] or tx<old[2]) and not production:
                    raise RuntimeError("final UUID counter decreased")
            session=live_session if connected else final_session
            rx,tx,drx,dtx,dtotal=tracked_local_delta(old,rx,tx)
            total=rx+tx
            action=add_usage_delta("NODE_UUID_TRACKED_DELTA",drx,dtx,dtotal)
            if production and x.get("_node_final_exact"):
                production_final_receipts.append({
                    "installation_id":x["_node_event"]["installation_id"],
                    "event":x["_node_event"],
                })
        elif source == "local" and accounting_source.startswith("local@v7-"):
            if local_v6_migration or local_v5_migration:
                raise RuntimeError("Complete legacy accounting migrations before enabling final counters")
            rx,tx,drx,dtx,dtotal=tracked_local_delta(old,rx,tx)
            total=rx+tx
            action=add_usage_delta("LOCAL_TRACKED_DELTA",drx,dtx,dtotal)
        elif source == "local":
            if old is None:
                first_seen += 1
            drx, dtx, dtotal, action = local_delta(
                old, rx, tx, migration=local_v6_migration
            )
            if local_v6_migration:
                migration_baselines += 1
            if action == "LOCAL_COUNTER_RESET_BASELINE_ONLY":
                counter_reset += 1
            if dtotal:
                action = add_usage_delta(action, drx, dtx, dtotal)

        elif source == "ikev2" and old is not None:
            # A sample from one IKE epoch may arrive late or include only a
            # subset of its CHILD_SAs. Keep durable directional watermarks.
            rx,tx,drx,dtx,dtotal=tracked_local_delta(old,rx,tx)
            total=rx+tx
            action=add_usage_delta("IKEV2_TRACKED_DELTA",drx,dtx,dtotal)

        elif old is None:
            first_seen += 1
            local_v5_replay = False
            if source == "local" and local_v5_migration:
                # A formerly billed local session obtains a new stream ID
                # when upgrading from the old port-based epoch identity.
                # Do not charge the same full counter at the migration boundary.
                cur.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM traffic_sources
                        WHERE client_name = %s
                          AND (source_id LIKE 'local@%%' OR source_id = 'local')
                          AND source_id <> %s
                    )
                """, (name, accounting_source))
                local_v5_replay = bool(cur.fetchone()[0])

            # At this one-time v5 deployment, ALL active local streams are
            # ambiguous: old source identity changes, prior quota resets, and
            # long-paused timers can make their first counters replay traffic.
            # Baseline every new local stream now; charge subsequent deltas.
            # Post-migration sessions follow normal accounting policy.
            if source == "ikev2" and ike_session_v4_migration and ike_v4_legacy_sources_present:
                # v3 keyed IKEv2 epochs by connected_since. v4 prefers the
                # stable strongSwan SA identity. Baseline active SAs once so
                # changing key formats cannot charge the same bytes twice.
                migration_baselines += 1
                action = "FIRST_IKEV2_V4_BASELINE_ONLY"
            elif source == "local" and local_session_v3_migration and local_v3_legacy_source_present:
                # v2 stored every simultaneous local session in source_id=local.
                # Baseline each live local session exactly once during v3
                # rollout so already-accounted bytes are not charged again.
                migration_baselines += 1
                action = "FIRST_LOCAL_V3_BASELINE_ONLY"
            elif v5_should_baseline_local(
                local_v5_migration, source, local_v5_replay, aggregate_total_before
            ):
                migration_baselines += 1
                action = "FIRST_LOCAL_V5_BASELINE_ONLY"
            elif source != "wireguard" and migration_mode and aggregate_total_before > 0:
                migration_baselines += 1
                action = "FIRST_MIGRATION_BASELINE_ONLY"
            else:
                prior = (
                    local_replay_baseline(cur, name, real_address, total)
                    if source == "local" else None
                )
                if prior is not None:
                    # Existing totals are historical records and stay intact.
                    # Charge only the unambiguously increasing portion.
                    dtotal = max(0, total - prior)
                    if total > 0:
                        drx = (rx * dtotal) // total
                        dtx = dtotal - drx
                    action = add_usage_delta(
                        "SUSPICIOUS_LOCAL_REPLAY_DELTA_ONLY", drx, dtx, dtotal
                    )
                    print(
                        "ACCOUNTING_WARNING likely_duplicate_local_snapshot",
                        "name=", name, "prior=", prior, "current=", total,
                        "charged=", dtotal,
                    )
                else:
                    drx = rx
                    dtx = tx
                    dtotal = total
                    action = add_usage_delta(
                        "FIRST_SAMPLE_ADD", drx, dtx, dtotal,
                    )
                    if dtotal > 0:
                        first_sample_added += 1

        else:
            old_session, old_rx, old_tx, old_total = old

            if old_session != session:
                session_reset += 1

            # local and node inputs are cumulative counters. IKEv2 counters are
            # per-SA, but each SA has its own accounting_source epoch key, so the
            # same monotonic/reset math is safe for every persisted stream.
            if source == "wireguard" and total < old_total:
                raise RuntimeError("WireGuard durable counter decreased; refusing duplicate billing")
            if total >= old_total:
                drx = max(0, rx - old_rx)
                dtx = max(0, tx - old_tx)
                dtotal = total - old_total

                if dtotal > 0:
                    action = add_usage_delta(
                        "ADD_DELTA",
                        drx,
                        dtx,
                        dtotal,
                    )
                else:
                    action = "NO_DELTA"
            else:
                # Counter decreased inside the same durable source stream.
                # Treat this as a new counter epoch and charge the new epoch's
                # current value once. The persisted source row makes replay and
                # service restart idempotent on the next tick.
                counter_reset += 1
                drx = rx
                dtx = tx
                dtotal = total
                action = add_usage_delta(
                    "COUNTER_RESET_ADD_NEW_EPOCH",
                    drx,
                    dtx,
                    dtotal,
                )

        ledger[(accounting_source,name)] = (session,rx,tx,total)
        observed_at = ike_sample_time if source == "ikev2" else None
        source_rows[(accounting_source,name)] = (accounting_source,name,session,rx,tx,total,connected,real_address,virtual_ip,observed_at)
        if connected:
            for presence_id,presence_remote,presence_vip,presence_since in observed_presence:
                presence_rows[(source,name,presence_id)] = (source,name,presence_id,presence_remote,presence_vip,presence_since,observed_at)
        else:
            presence_rows.pop((source,name,session),None)

        if args.verbose:
            print(
                action,
                "source=",
                source,
                "accounting_source=",
                accounting_source,
                "mode=",
                mode,
                "name=",
                name,
                "delta=",
                dtotal,
                "total=",
                total,
            )

    # Bounded-size batches replace per-session SQL round trips. One transaction
    # retains the original all-or-nothing counters and migration guards.
    if deltas:
        # The existing row-level audit trigger records current_query().
        # Keep the counter update statement constant-size rather than copying
        # an entire 500-user VALUES statement into each audit record.
        # All staged values and writes remain in the same transaction.
        cur.execute("""CREATE TEMP TABLE surena_tick_deltas (
            name text NOT NULL, rx bigint NOT NULL, tx bigint NOT NULL,
            total bigint NOT NULL
        ) ON COMMIT DROP""")
        execute_values(cur,"INSERT INTO pg_temp.surena_tick_deltas(name,rx,tx,total) VALUES %s",
                       [(n,*v) for n,v in sorted(deltas.items())],page_size=500)
        cur.execute("""
            SELECT EXISTS (
                SELECT 1 FROM pg_temp.surena_tick_deltas d
                JOIN clients c ON c.client_name = d.name
                JOIN traffic_totals t ON t.client_name = d.name
                WHERE c.is_enabled AND NOT c.is_blocked
                  AND c.traffic_limit_bytes > t.total_bytes
                  AND c.traffic_limit_bytes - t.total_bytes <= d.total
            )
        """)
        quota_crossed = cur.fetchone()[0]
        # Legacy trigger functions ignore this opt-in and keep raw audit.
        # The migration changes only routine monotonic accounting writes.
        cur.execute("SET LOCAL surena.audit_mode = 'hourly-v1'")
        cur.execute("""UPDATE traffic_totals t SET rx_bytes=t.rx_bytes+v.rx,
            tx_bytes=t.tx_bytes+v.tx,total_bytes=t.total_bytes+v.total,
            updated_at=now() FROM pg_temp.surena_tick_deltas v
            WHERE t.client_name=v.name""")
        cur.execute("SET LOCAL surena.audit_mode = 'raw'")
    if last_seen_by_name:
        execute_values(cur,"""UPDATE clients c SET last_seen=GREATEST(c.last_seen,v.seen),updated_at=now() FROM (VALUES %s) AS v(name,seen) WHERE c.client_name=v.name AND c.block_reason IS DISTINCT FROM 'deleted'""",
                       sorted(last_seen_by_name.items()),template="(%s,%s::timestamptz)",page_size=500)
    if source_rows:
        execute_values(cur,"""INSERT INTO traffic_sources(source_id,client_name,session_fingerprint,rx_bytes,tx_bytes,total_bytes,connected,real_address,virtual_ip,updated_at) VALUES %s
            ON CONFLICT(source_id,client_name) DO UPDATE SET session_fingerprint=EXCLUDED.session_fingerprint,rx_bytes=EXCLUDED.rx_bytes,tx_bytes=EXCLUDED.tx_bytes,total_bytes=EXCLUDED.total_bytes,connected=EXCLUDED.connected,real_address=EXCLUDED.real_address,virtual_ip=EXCLUDED.virtual_ip,updated_at=EXCLUDED.updated_at""",
            list(source_rows.values()),template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz,now()))",page_size=500)
    if presence_rows:
        # Stage each unique presence key once. An authoritative empty source
        # still removes every old session, while a partial IKEv2 snapshot
        # never deletes sessions it did not report.
        cur.execute("""CREATE TEMP TABLE surena_tick_presence (
            source_id text NOT NULL, client_name text NOT NULL,
            session_fingerprint text NOT NULL, real_address text,
            virtual_ip text, connected_since timestamptz, last_seen timestamptz NOT NULL
        ) ON COMMIT DROP""")
        execute_values(cur,"""INSERT INTO pg_temp.surena_tick_presence
            (source_id,client_name,session_fingerprint,real_address,virtual_ip,connected_since,last_seen)
            VALUES %s""",list(presence_rows.values()),
            template="(%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz,now()))",page_size=500)
        cur.execute("""DELETE FROM active_sessions s
            WHERE s.source_id = ANY(%s) AND NOT EXISTS (
                SELECT 1 FROM pg_temp.surena_tick_presence p
                WHERE p.source_id=s.source_id AND p.client_name=s.client_name
                  AND p.session_fingerprint=s.session_fingerprint
            )""",(snapshot_sources,))
        cur.execute("""INSERT INTO active_sessions
            (source_id,client_name,session_fingerprint,real_address,virtual_ip,connected_since,last_seen)
            SELECT source_id,client_name,session_fingerprint,real_address,virtual_ip,connected_since,last_seen
            FROM pg_temp.surena_tick_presence
            ON CONFLICT(source_id,client_name,session_fingerprint) DO UPDATE SET
                real_address=EXCLUDED.real_address,virtual_ip=EXCLUDED.virtual_ip,
                connected_since=CASE WHEN active_sessions.source_id = ANY(%s)
                    THEN EXCLUDED.connected_since
                    ELSE COALESCE(active_sessions.connected_since,EXCLUDED.connected_since) END,
                last_seen=EXCLUDED.last_seen""",(snapshot_sources,))
    else:
        cur.execute("DELETE FROM active_sessions WHERE source_id = ANY(%s)",(snapshot_sources,))


# Accounting epochs remain durable, but a long-gone session is not connected.
# Never delete its already-booked usage or its deduplication ledger here.
with conn.cursor() as cur:
    cur.execute("""
        UPDATE traffic_sources SET connected = false
        WHERE connected = true
          AND (source_id LIKE 'local@%' OR source_id LIKE 'ikev2@%'
               OR source_id LIKE 'node-uuid:%@v7-%')
          AND updated_at < now() - interval '90 seconds'
    """)

if args.apply:
    # Strict fail-closed migration: first v5 activation on a populated Master
    # must NOT increase anyone's historical usage, even if a node/SA suddenly
    # reports a fresh counter between dry-run and the actual commit.
    # The whole transaction is rolled back before any DB write is committed.
    if local_v6_migration and local_added_total != 0:
        conn.rollback()
        conn.close()
        raise SystemExit(
            "V6_MIGRATION_REFUSED_LOCAL_DELTA bytes=" + str(local_added_total)
        )
    # Fresh, uniquely identified WireGuard credentials have no pre-v5 history.
    if local_v5_migration and added_total - wireguard_added_total != 0:
        conn.rollback()
        conn.close()
        raise SystemExit(
            "V5_MIGRATION_REFUSED_NONZERO_DELTA bytes=" + str(added_total)
        )
    conn.commit()
    if production_final_receipts:
        try:
            write_node_ack_receipts(production_final_receipts)
        except (OSError,ValueError) as exc:
            # DB commit succeeded; unacknowledged finals will replay and the
            # DB watermark makes that replay idempotent.
            print("NODE_FINAL_ACK_RECEIPT_DEFERRED",type(exc).__name__,flush=True)
    if runtime_config and runtime_config.get("main_ack") and lab_complete:
        try:
            acknowledge_runtime_finals(env["IRANGATE_DB_DSN"],runtime_config,lab_rows)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,psycopg2.Error) as exc:
            # Commit already succeeded; the node will offer unacknowledged
            # events again. Do not mark the whole accounting tick failed.
            print("NODE_MAIN_LAB_ACK_DEFERRED",type(exc).__name__,flush=True)
    # Acknowledge only after PostgreSQL commits. An interrupted ack is safe to replay.
    for path,row in final_batch:
        try:
            acknowledge_final(path,row)
        except OSError as exc:
            print("OPENVPN_FINAL_ACK_PENDING",path.name,exc)
    for path, row in ike_finals:
        if row["client_name"] in known_clients or row["client_name"] in canonical_names:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                print("IKEV2_FINAL_ACK_PENDING", type(exc).__name__)

    try:
        prune_acknowledged_if_due()
    except (OSError,ValueError) as exc:
        print("OPENVPN_JOURNAL_CLEANUP_DEFERRED",type(exc).__name__)

    if migration_mode:
        write_accounting_v2_marker()

    if local_session_v3_migration:
        write_accounting_v3_marker()

    if ike_session_v4_migration:
        write_accounting_v4_marker()

    if local_v5_migration and (args.initialize_empty_local_v5 or any(x.get("_source_id") == "local" for x in items)):
        write_accounting_v5_marker()
        if args.initialize_empty_local_v5:
            print("FRESH_EMPTY_V5_INITIALIZATION=PASS")
    if local_v6_migration and local_snapshot_valid:
        write_accounting_v6_marker()

    try:
        # PostgreSQL owns all counter epochs and recovery state. This is a
        # disposable per-account read model, not an importable counter ledger.
        # One statement supplies a consistent snapshot of totals and blocks;
        # its cost is bounded by accounts, not historical session count.
        mirror = {"format": "postgres-display-v1", "totals": {}, "blocked": {}}

        with conn.cursor() as cur:
            cur.execute("""
                SELECT c.client_name, t.client_name IS NOT NULL,
                       t.rx_bytes, t.tx_bytes, t.total_bytes,
                       COALESCE(q.blocked, false), q.reason, q.details
                FROM clients c
                LEFT JOIN traffic_totals t USING(client_name)
                LEFT JOIN quota_blocks q USING(client_name)
                WHERE c.block_reason IS DISTINCT FROM 'deleted'
                  AND (t.client_name IS NOT NULL OR q.blocked IS TRUE)
                ORDER BY c.client_name
            """)
            for name, has_total, rx, tx, total, blocked, reason, details in cur.fetchall():
                if has_total:
                    mirror["totals"][name] = {
                        "rx": int(rx or 0),
                        "tx": int(tx or 0),
                        "total": int(total or 0),
                    }
                if blocked:
                    item = dict(details) if isinstance(details, dict) else {}
                    item["reason"] = reason
                    mirror["blocked"][name] = item

        tmp = GLOBAL_MIRROR.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(mirror, ensure_ascii=False, separators=(",", ":")))
        tmp.replace(GLOBAL_MIRROR)

    except Exception as e:
        print("MIRROR_FAIL", e)
    else:
        if quota_crossed and ENV == Path("/etc/irangate-db.env"):
            # Ask the enforcer to read the committed total and the new
            # mirror now. The timer retries when a notification is lost.
            try:
                if request_quota_enforcement():
                    print("QUOTA_ENFORCEMENT_WAKE_REQUESTED")
            except (OSError, subprocess.SubprocessError) as exc:
                print("QUOTA_ENFORCEMENT_WAKE_DEFERRED", type(exc).__name__)

else:
    conn.rollback()

conn.close()

print("mode =", "APPLY" if args.apply else "DRY-RUN")
print("quota_threshold_crossed =", quota_crossed)
print("accounting_v2_migration_mode =", migration_mode)
print("accounting_v3_local_migration_mode =", local_session_v3_migration)
print("accounting_v3_legacy_local_source =", local_v3_legacy_source_present)
print("accounting_v4_ikev2_migration_mode =", ike_session_v4_migration)
print("accounting_v5_local_migration_mode =", local_v5_migration)
print("accounting_v6_local_migration_mode =", local_v6_migration)
print("accounting_v6_valid_local_snapshot =", local_snapshot_valid)
print("accounting_v6_local_added_bytes =", local_added_total)
print("accounting_v4_legacy_ikev2_sources =", ike_v4_legacy_sources_present)
print("processed =", processed)
print("active =", active_count)
print("first_seen =", first_seen)
print("first_sample_added =", first_sample_added)
print("migration_baselines =", migration_baselines)
print("session_fingerprint_changes =", session_reset)
print("counter_reset =", counter_reset)
print("delta_count =", delta_count)
print("added_total_bytes =", added_total)
print("added_total_human =", gb(added_total))
