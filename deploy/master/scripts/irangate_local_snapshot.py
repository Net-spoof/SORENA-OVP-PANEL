#!/usr/bin/env python3
"""Strict v6 contract for *OpenVPN session* counters, never panel totals.

A missing/stale/legacy/cumulative file is not a billable local snapshot.
"""
import hashlib
import ipaddress
import json
import time
import re
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 6
COUNTER_KIND = "openvpn_session"
SESSION_FILE = Path("/opt/irangate/traffic/openvpn_session_stats.json")
FINAL_SPOOL = Path("/var/lib/surena-openvpn-accounting")


def peer_ip(value):
    raw = str(value or "").strip()
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:raw.index("]")]
    else:
        try:
            ipaddress.ip_address(raw)
        except ValueError:
            host, separator, port = raw.rpartition(":")
            if separator and port.isdigit():
                raw = host
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return ""


def has_valid_connection_time(value):
    raw = str(value or "").strip()
    if not raw:
        return False
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed.year >= 2000
    except ValueError:
        pass
    try:
        return datetime.strptime(raw, "%a %b %d %H:%M:%S %Y").year >= 2000
    except ValueError:
        return False


def valid_session(row):
    if not isinstance(row, dict):
        return False
    if row.get("schema_version") != SCHEMA_VERSION or row.get("counter_kind") != COUNTER_KIND:
        return False
    name = str(row.get("client_name") or "").strip()
    if not name or name.upper() == "UNDEF" or row.get("connected") is not True:
        return False
    if not str(row.get("status_file") or "").strip():
        return False
    if not has_valid_connection_time(row.get("connected_since")):
        return False
    remote = peer_ip(row.get("real_address"))
    if not remote:
        return False
    client_id = str(row.get("client_id") or row.get("peer_id") or "").strip()
    virtual_ip = str(row.get("virtual_ip") or "").strip()
    # A legacy v1 row without a per-connection id AND VPN address is ambiguous.
    if not client_id and not virtual_ip:
        return False
    for key in ("current_received", "current_sent", "current_total"):
        value = row.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False
    return row["current_total"] == row["current_received"] + row["current_sent"]


def read_spool_json(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"r") as handle:
        info=os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size>16384:
            raise ValueError("Invalid accounting event file")
        data=json.load(handle)
        if not isinstance(data,dict):
            raise ValueError("Invalid accounting event")
        return data


def tracked_start_path(row):
    try:
        date=datetime.fromisoformat(str(row["connected_since"]).replace("Z","+00:00"))
        if date.tzinfo is None:
            return None
        epoch=int(date.timestamp())
        ip=str(ipaddress.IPv4Address(row["virtual_ip"]))
        status_file=row["status_file"]
        if str(status_file).startswith("management:"):
            mapping=read_spool_json(FINAL_SPOOL/"listener-map.json")
            status_file=mapping.get(status_file,status_file)
        listener=str(Path(status_file).resolve())
        value=[listener,row["client_name"],epoch,ip]
        alias=hashlib.sha256(json.dumps(value,separators=(",",":")).encode()).hexdigest()
        path=FINAL_SPOOL/"starts"/(alias+".json")
        record=read_spool_json(path)
        if record.get("alias")==alias and record.get("identity")==value:
            return path
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        pass
    return None


def tracked_session_id(row):
    path=tracked_start_path(row)
    if path is None:
        return None
    try:
        token=read_spool_json(path).get("token","")
        return token if isinstance(token,str) and re.fullmatch(r"[0-9a-f]{32}",token) else None
    except (OSError,ValueError,TypeError):
        return None


def is_finalized(row):
    token=row.get("final_accounting_id","")
    return isinstance(token,str) and bool(re.fullmatch(r"[0-9a-f]{32}",token)) and (FINAL_SPOOL/"done"/token).is_file()


def acknowledge_final(path,row):
    token=row["final_accounting_id"]
    done=FINAL_SPOOL/"done"
    done.mkdir(mode=0o700,exist_ok=True)
    (done/token).touch(mode=0o600,exist_ok=True)
    path.unlink(missing_ok=True)


def final_events(limit=10000,paths=None):
    result=[]
    directory=FINAL_SPOOL/"finals"
    if not directory.is_dir():
        return result
    for path in (sorted(directory.glob("*.json"))[:limit] if paths is None else paths):
        try:
            row=read_spool_json(path)
            token=row.get("final_accounting_id","")
            if not re.fullmatch(r"[0-9a-f]{32}",token) or path.name!=token+".json":
                raise ValueError("Invalid final event token")
            if tracked_session_id(row)!=token or not valid_session(dict(row,connected=True)):
                raise ValueError("Unmatched final event")
            result.append((path,dict(row,connected=False,_source_id="local",_final_event=True)))
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            print("OPENVPN_FINAL_EVENT_QUARANTINED",path.name)
    return result


def session_key(row):
    if not valid_session(dict(row,connected=True) if row.get("_final_event") else row):
        raise ValueError("Unverified OpenVPN session identity; refusing billing")
    token=row.get("final_accounting_id")
    if isinstance(token,str) and re.fullmatch(r"[0-9a-f]{32}",token):
        return "local@v7-"+token
    remote = peer_ip(row["real_address"])
    client_id = str(row.get("client_id") or row.get("peer_id") or "").strip()
    seed = "\x1f".join((
        "local",
        str(row["status_file"]).strip(),
        str(row["connected_since"]).strip(),
        client_id or remote,
        str(row.get("virtual_ip") or "").strip(),
    ))
    return "local@" + hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:24]


def make_payload(rows, captured_at):
    accepted = []
    quarantined = 0
    for item in rows:
        row = dict(item, schema_version=SCHEMA_VERSION, counter_kind=COUNTER_KIND)
        if valid_session(row):
            accepted.append(row)
        else:
            quarantined += 1
    return {
        "schema_version": SCHEMA_VERSION,
        "counter_kind": COUNTER_KIND,
        "captured_at": captured_at,
        "sessions": accepted,
    }, quarantined


def read_snapshot(path=SESSION_FILE, max_age_seconds=90):
    """Return (trusted_envelope, valid_rows, quarantined_rows). Fail closed."""
    try:
        age = time.time() - path.stat().st_mtime
        if age < -30 or age > max_age_seconds:
            return False, [], 0
        payload = json.loads(path.read_text())
    except (OSError, ValueError, UnicodeError):
        return False, [], 0
    if not isinstance(payload, dict):
        return False, [], 0
    if (payload.get("schema_version") != SCHEMA_VERSION
            or payload.get("counter_kind") != COUNTER_KIND
            or not isinstance(payload.get("sessions"), list)):
        return False, [], 0
    seen = set()
    accepted = []
    quarantined = 0
    for row in payload["sessions"]:
        if not valid_session(row):
            quarantined += 1
            continue
        key = (row["client_name"], session_key(row))
        if key in seen:
            quarantined += 1
            continue
        seen.add(key)
        accepted.append(row)
    return True, [row for row in accepted if not is_finalized(row)], quarantined
