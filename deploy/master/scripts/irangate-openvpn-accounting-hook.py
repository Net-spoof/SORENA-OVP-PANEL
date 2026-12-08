#!/usr/bin/env python3
"""OpenVPN connect/disconnect hook. No database/network operations in daemon."""
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime,timezone
from pathlib import Path

SPOOL=Path("/var/lib/surena-openvpn-accounting")

def atomic_file(path,data,exclusive=False):
    path=Path(path)
    fd,tmp=tempfile.mkstemp(prefix=".event-",dir=path.parent)
    try:
        with os.fdopen(fd,"w") as out:
            json.dump(data,out,separators=(",",":"))
            out.flush()
            os.fsync(out.fileno())
        if exclusive:
            os.link(tmp,path)
        else:
            os.replace(tmp,path)
        directory=os.open(path.parent,os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)

def identity(listener,env):
    name=env["common_name"]
    if not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name) or name in (".",".."):
        raise ValueError("invalid client")
    epoch=int(env["time_unix"])
    if not 946684800<=epoch<=time.time()+60:
        raise ValueError("invalid start time")
    ip=str(ipaddress.IPv4Address(env["ifconfig_pool_remote_ip"]))
    value=[str(Path(listener).resolve()),name,epoch,ip]
    alias=hashlib.sha256(json.dumps(value,separators=(",",":")).encode()).hexdigest()
    return value,alias

def record_connect(listener,env):
    value,alias=identity(listener,env)
    record={"identity":value,"alias":alias,"token":uuid.uuid4().hex}
    atomic_file(SPOOL/"starts"/(alias+".json"),record,exclusive=True)
    return record

def record_disconnect(listener,env):
    value,alias=identity(listener,env)
    start=SPOOL/"starts"/(alias+".json")
    record=json.loads(start.read_text())
    token=record["token"]
    if record["identity"]!=value or record["alias"]!=alias or not re.fullmatch(r"[0-9a-f]{32}",token):
        raise ValueError("unmatched disconnect")
    rx,tx=int(env["bytes_received"]),int(env["bytes_sent"])
    if min(rx,tx)<0 or rx+tx>2**63-1:
        raise ValueError("invalid final counter")
    remote=str(ipaddress.ip_address(env.get("trusted_ip") or env["trusted_ip6"]))
    port=int(env["trusted_port"])
    if not 1<=port<=65535:
        raise ValueError("invalid remote port")
    if ":" in remote: remote="["+remote+"]"
    row=dict(client_name=value[1],status_file=value[0],connected_since=datetime.fromtimestamp(value[2],timezone.utc).isoformat().replace("+00:00","Z"),virtual_ip=value[3],real_address=remote+":"+str(port),current_received=rx,current_sent=tx,current_total=rx+tx,connected=False,schema_version=6,counter_kind="openvpn_session",final_accounting_id=token)
    # Retain the greatest final counters on duplicate notification.
    target=SPOOL/"finals"/(token+".json")
    try:
        prior=json.loads(target.read_text())
        row["current_received"]=max(rx,prior["current_received"])
        row["current_sent"]=max(tx,prior["current_sent"])
        row["current_total"]=row["current_received"]+row["current_sent"]
    except FileNotFoundError:
        pass
    atomic_file(target,row)
    return row

def main():
    action,listener=sys.argv[1:3]
    if action=="connect":
        original=sys.argv[3]
        if original!="-":
            result=subprocess.run([original,*sys.argv[4:]],check=False)
            if result.returncode:
                return result.returncode
        record_connect(listener,os.environ)
    elif action=="disconnect":
        record_disconnect(listener,os.environ)
    else:
        raise ValueError("unknown hook")
    return 0

if __name__=="__main__":
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError,TypeError,IndexError,subprocess.SubprocessError) as exc:
        print("SURENA_OPENVPN_ACCOUNTING_HOOK_FAILED",type(exc).__name__,file=sys.stderr)
        sys.exit(1)
