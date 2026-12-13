#!/usr/bin/env python3
"""OpenVPN connect/disconnect hook. No database/network operations in daemon."""
import hashlib
import fcntl
from contextlib import contextmanager
import ipaddress
import json
import os
import re
import subprocess
import stat
import sys
import tempfile
import time
import uuid
from datetime import datetime,timezone
from pathlib import Path

SPOOL=Path("/var/lib/surena-openvpn-accounting")
BLOCK_DIR=Path("/etc/openvpn/blocked-clients")
QUARANTINE_WARNING_THRESHOLD=4096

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

def endpoint(env):
    address=str(ipaddress.ip_address(env.get("trusted_ip") or env["trusted_ip6"]))
    port=int(env["trusted_port"])
    if not 1<=port<=65535:
        raise ValueError("invalid remote port")
    return ("["+address+"]" if ":" in address else address)+":"+str(port)


def quarantine_disconnect(listener,env,reason):
    # Keep the evidence out of the billable *.json spool. The filename is
    # unique, and atomic_file creates it with mode 0600.
    event={k:env.get(k) for k in ("common_name","time_unix","ifconfig_pool_remote_ip",
           "trusted_ip","trusted_ip6","trusted_port","bytes_received","bytes_sent")}
    event.update(listener=str(listener),reason=reason,received_ns=time.time_ns())
    # No directory enumeration on the connect/disconnect hot path.
    # Every uncertain record, including records past the warning threshold,
    # keeps the original counters. Never silently replace data with a count.
    directory=SPOOL/"starts"
    atomic_file(directory/("unmatched-"+uuid.uuid4().hex+".event"),event,exclusive=True)
    print("SURENA_OPENVPN_DISCONNECT_QUARANTINED",reason,file=sys.stderr)
    return None


@contextmanager
def journal_lock():
    # A directory inode is stable and does not create one lock file per user.
    fd=os.open(SPOOL/"starts",os.O_RDONLY|os.O_DIRECTORY)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def record_connect(listener,env):
    with journal_lock():
        return _record_connect(listener,env)


def _record_connect(listener,env):
    value,alias=identity(listener,env)
    index=SPOOL/"starts"/(alias+".json")
    previous=None
    try:
        previous=json.loads(index.read_text())
    except FileNotFoundError:
        pass
    if previous:
        old_token=previous["token"]
        if previous.get("identity")!=value or not re.fullmatch(r"[0-9a-f]{32}",old_token):
            raise ValueError("invalid existing session index")
        # A previous v7 final or acknowledged legacy session proves closure.
        # An actually overlapping indistinguishable session remains unsafe.
        if not (previous.get("closed") or (SPOOL/"finals"/(old_token+".json")).is_file() or (SPOOL/"done"/old_token).is_file()):
            raise FileExistsError("indistinguishable active session")
        old_path=SPOOL/"starts"/("token-"+old_token+".json")
        if not old_path.exists():
            atomic_file(old_path,previous,exclusive=True)
    remote=endpoint(env)
    routes=dict(previous.get("routes",{})) if previous else {}
    unknown_previous=bool(previous and (previous.get("unknown_previous") or not previous.get("endpoint")))
    if previous and previous.get("endpoint") and previous["endpoint"] not in routes:
        routes[previous["endpoint"]]=previous["token"]
    token=uuid.uuid4().hex
    # A reused transport endpoint in the same second is indistinguishable to
    # the script interface. Never guess which connection a late hook belongs to.
    routes[remote]=None if remote in routes or unknown_previous else token
    record={"identity":value,"alias":alias,"token":token,"opened_ns":time.time_ns(),
            "reused":bool(previous),"endpoint":remote,"routes":routes,"unknown_previous":unknown_previous}
    atomic_file(SPOOL/"starts"/("token-"+record["token"]+".json"),record,exclusive=True)
    atomic_file(index,record)
    return record


def record_disconnect(listener,env):
    with journal_lock():
        return _record_disconnect(listener,env)


def _record_disconnect(listener,env):
    value,alias=identity(listener,env)
    start=SPOOL/"starts"/(alias+".json")
    try:
        current=json.loads(start.read_text())
    except FileNotFoundError:
        return quarantine_disconnect(listener,env,"missing start")
    remote=endpoint(env)
    if current.get("identity")!=value or current.get("alias")!=alias:
        return quarantine_disconnect(listener,env,"unmatched identity")
    routes=current.get("routes")
    # Legacy records cannot prove the remote endpoint after alias reuse.
    if not isinstance(routes,dict):
        return quarantine_disconnect(listener,env,"legacy start without endpoint proof")
    token=routes.get(remote)
    if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token):
        return quarantine_disconnect(listener,env,"ambiguous or unknown endpoint")
    if (SPOOL/"done"/token).is_file():
        return None
    token_path=SPOOL/"starts"/("token-"+token+".json")
    try:
        record=json.loads(token_path.read_text())
    except FileNotFoundError:
        return quarantine_disconnect(listener,env,"missing immutable start")
    if record.get("identity")!=value or record.get("alias")!=alias or record.get("endpoint")!=remote or record.get("token")!=token:
        return quarantine_disconnect(listener,env,"immutable start mismatch")
    rx,tx=int(env["bytes_received"]),int(env["bytes_sent"])
    if min(rx,tx)<0 or rx+tx>2**63-1:
        raise ValueError("invalid final counter")
    row=dict(client_name=value[1],status_file=value[0],connected_since=datetime.fromtimestamp(value[2],timezone.utc).isoformat().replace("+00:00","Z"),virtual_ip=value[3],real_address=remote,current_received=rx,current_sent=tx,current_total=rx+tx,connected=False,schema_version=6,counter_kind="openvpn_session",final_accounting_id=token)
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
    # The final is durable before closing the live index, so a reconnect
    # can safely allocate a different UUID even in the same second.
    record["closed"]=True
    atomic_file(token_path,record)
    if current.get("token")==token:
        current["closed"]=True
        atomic_file(start,current)
    return row

def quarantine_status():
    # Evidence is immutable after atomic publication. Monitoring need not
    # take the session lock or block a connect/disconnect callback.
    count=0
    oldest=None
    directory=SPOOL/"starts"
    with os.scandir(directory) as entries:
        for entry in entries:
            if not re.fullmatch(r"unmatched-[0-9a-f]{32}\.event",entry.name):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                mtime=entry.stat(follow_symlinks=False).st_mtime
                count+=1
                oldest=mtime if oldest is None else min(oldest,mtime)
            except FileNotFoundError:
                continue
    try:
        legacy=json.loads((directory/"unmatched-overflow.state").read_text())
    except FileNotFoundError:
        legacy={"count":0}
    fs=os.statvfs(directory)
    return {"retained":count,"warning_threshold":QUARANTINE_WARNING_THRESHOLD,
            "oldest_mtime":oldest,"legacy_overflow":int(legacy["count"]),
            "free_bytes":fs.f_bavail*fs.f_frsize,"free_inodes":fs.f_favail,
            "warning":count>=QUARANTINE_WARNING_THRESHOLD or fs.f_favail<1024 or
                       fs.f_bavail*fs.f_frsize<256*1024*1024 or int(legacy["count"])>0}


def require_quota_admission(env):
    # A permission failure must not look like a missing block marker.
    # Preserve the listener-specific ACL hook as a separate gate.
    name=env.get("common_name","")
    if not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",name) or name in (".",".."):
        raise ValueError("invalid client")
    if not stat.S_ISDIR(BLOCK_DIR.stat().st_mode) or not os.access(BLOCK_DIR,os.X_OK):
        raise PermissionError("quota guard unavailable")
    try:
        (BLOCK_DIR/name).lstat()
    except FileNotFoundError:
        if not BLOCK_DIR.is_dir():
            raise PermissionError("quota guard unavailable")
        return
    raise PermissionError("quota blocked")


def main():
    if sys.argv[1:]==["--quarantine-status"]:
        print(json.dumps(quarantine_status(),separators=(",",":")))
        return 0
    action,listener=sys.argv[1:3]
    if action=="connect":
        require_quota_admission(os.environ)
        original=sys.argv[3]
        if original!="-":
            result=subprocess.run([original,*sys.argv[4:]],check=False)
            if result.returncode:
                return result.returncode
        require_quota_admission(os.environ)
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
