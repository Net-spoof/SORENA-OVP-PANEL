#!/usr/bin/env python3
"""Safely activate final accounting, deferring until every changed listener is idle."""
import argparse
import grp
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

HOOK="/usr/local/bin/irangate-openvpn-accounting-hook.py"
SPOOL=Path("/var/lib/surena-openvpn-accounting")
ROOT=Path("/etc/openvpn")
TIMER_UNIT="irangate-openvpn-final-accounting-activate.timer"

class NotIdle(RuntimeError):
    """The listener is active or its management status cannot be verified."""
def run(*args,**kwargs):
    return subprocess.run(args,check=True,text=True,**kwargs)

def active_units():
    listing=run("systemctl","list-units","--type=service","--state=running","--no-legend","--plain",capture_output=True).stdout
    units=[line.split()[0] for line in listing.splitlines() if line.strip()]
    return sorted(x for x in units if re.fullmatch(r"openvpn@server(?:-[a-zA-Z0-9-]+)?\.service",x))

def widen_main_listener(content):
    """Widen the main 10.8.0.0 listener to /16 topology subnet in the same
    restart that activates final accounting.  Port-location listeners keep
    their /24 subnets; client configs/credentials are never touched.  This
    mirrors scripts/normalize-master-capacity.py for masters whose V7
    activation is still pending (already-enabled masters are widened by the
    upgrader's normalization step instead)."""
    lines=content.splitlines()
    def fields(line):
        stripped=line.strip()
        return [] if not stripped or stripped.startswith(("#",";")) else stripped.split()
    server=[i for i,line in enumerate(lines)
            if len(fields(line))>=3 and fields(line)[0]=="server" and fields(line)[1]=="10.8.0.0"]
    if not server:
        return content
    if len(server)>1:
        raise RuntimeError("Duplicate server 10.8.0.0 directives; refusing to guess")
    at=server[0]
    if fields(lines[at])[2] not in ("255.255.255.0","255.255.0.0"):
        return content
    has_topology=any(fields(line)[:1]==["topology"] for line in lines)
    has_max=any(fields(line)[:1]==["max-clients"] for line in lines)
    out=[];seen_topology=False;seen_max=False
    for i,line in enumerate(lines):
        f=fields(line)
        if f[:1]==["topology"]:
            if seen_topology: continue
            seen_topology=True;out.append("topology subnet")
        elif f[:1]==["max-clients"]:
            if seen_max: continue
            seen_max=True
            try: current=int(f[1])
            except (IndexError,ValueError) as exc:
                raise RuntimeError(f"Invalid max-clients directive: {line!r}") from exc
            out.append(f"max-clients {max(current,8192)}")
        elif i==at:
            if not has_topology: out.append("topology subnet")
            out.append("server 10.8.0.0 255.255.0.0")
            if not has_max: out.append("max-clients 8192")
        else:
            out.append(line)
    result="\n".join(out)
    return result+"\n" if result else result

def plan(conf):
    if not conf.is_file() or conf.is_symlink():
        raise RuntimeError(f"Unsupported configuration: {conf}")
    content=widen_main_listener(conf.read_text())
    parsed=[]
    for line in content.splitlines():
        fields=shlex.split(line,comments=True) if line.strip() and not line.lstrip().startswith((";","#")) else []
        parsed.append((line,fields))
    def one(name):
        rows=[fields[1:] for _,fields in parsed if fields and fields[0]==name]
        if len(rows)>1: raise RuntimeError(f"Duplicate {name}: {conf}")
        return rows[0] if rows else []
    status=one("status")
    if not status: raise RuntimeError(f"Missing status directive: {conf}")
    path=Path(status[0])
    if not path.is_absolute(): path=ROOT/path
    path=path.resolve()
    if path.parent!=ROOT or not re.fullmatch(r"openvpn-status(?:-[A-Za-z0-9-]+)?\.log",path.name):
        raise RuntimeError(f"Unsupported status file: {path}")
    if one("user") not in ([],["nobody"]) or one("group") not in ([],["nogroup"]):
        raise RuntimeError("This staging helper supports nobody:nogroup only")
    management=one("management")
    if len(management)<2 or management[0] not in ("127.0.0.1","localhost"):
        raise RuntimeError(f"Unsupported management socket: {conf}")
    port=int(management[1])
    if not 1<=port<=65535: raise RuntimeError("Invalid management port")
    original=one("client-connect")
    disconnect=one("client-disconnect")
    existing_connect=list(original)
    if original and len(original)==1 and original[0].startswith(HOOK+" connect "):
        original=[shlex.split(original[0])[-1]]
    if len(original)>1 or (original and original[0]!="-" and (not original[0].startswith("/etc/openvpn/") or not Path(original[0]).is_file())):
        raise RuntimeError(f"Unsupported existing connect hook: {conf}")
    if disconnect and disconnect!=[f"{HOOK} disconnect {path}"]:
        raise RuntimeError(f"Existing custom disconnect hook requires manual integration: {conf}")
    guard=original[0] if original else "-"
    connect=f"{HOOK} connect {path} {guard}"
    close=f"{HOOK} disconnect {path}"
    # A previous activation must not cause another restart just because
    # whitespace differs. Preserve an already correct configuration exactly.
    if (existing_connect==[connect] and disconnect==[close]
            and one("status-version")==["3"] and one("script-security")==["2"]):
        return content,f"management:{port}",str(path)
    lines=[line for line,fields in parsed if not fields or fields[0] not in ("client-connect","client-disconnect","status-version","script-security")]
    lines += ["","status-version 3","script-security 2",f'client-connect "{connect}"',f'client-disconnect "{close}"',""]
    return "\n".join(lines),f"management:{port}",str(path)

def verified_idle_response(text):
    # A timeout, authentication prompt, incomplete or malformed status
    # must never be treated as an empty listener.
    rows=text.splitlines()
    return (any(row.startswith("HEADER\tCLIENT_LIST\t") for row in rows)
            and any(row=="END" for row in rows)
            and not any(row.startswith("CLIENT_LIST\t") for row in rows))

def require_idle(port):
    try:
        with socket.create_connection(("127.0.0.1",port),timeout=5) as conn:
            conn.settimeout(5)
            conn.sendall(b"status 3\n")
            data=b""
            while len(data)<4*1024*1024:
                chunk=conn.recv(65536)
                if not chunk:
                    break
                data+=chunk
                if b"\nEND\r\n" in data or b"\nEND\n" in data:
                    break
    except (OSError, TimeoutError) as exc:
        raise NotIdle(f"Management port {port}: status unavailable; activation deferred") from exc

    response=data.decode("utf-8",errors="replace")
    if not verified_idle_response(response):
        rows=response.splitlines()
        reason="active sessions" if any(row.startswith("CLIENT_LIST\t") for row in rows) else "unverified management status"
        raise NotIdle(f"Management port {port}: {reason}; activation deferred")


def replace_file(path,content):
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".surena-accounting-")
    try:
        with os.fdopen(fd,"w") as out:
            os.fchmod(out.fileno(),0o600)
            out.write(content);out.flush();os.fsync(out.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)

def mark_pending(reason):
    try:
        SPOOL.mkdir(mode=0o750,exist_ok=True)
        (SPOOL/"activation-pending").write_text(
            json.dumps({"reason":str(reason),"at":datetime.now().isoformat()})+"\n")
        (SPOOL/"activation-pending").chmod(0o600)
    except OSError:
        pass

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--apply",action="store_true")
    ap.add_argument("--force-restart",action="store_true",help="maintenance-window activation: restart busy listeners instead of deferring")
    ap.add_argument("--defer-if-busy",action="store_true",
                    help="leave activation pending when listeners are active or management status is unverified")
    args=ap.parse_args()
    if args.defer_if_busy and not args.apply:
        ap.error("--defer-if-busy requires --apply")
    if args.force_restart and not args.apply:
        ap.error("--force-restart requires --apply")
    if os.geteuid()!=0: raise SystemExit("Root required")
    if not Path(HOOK).is_file(): raise SystemExit("Install the updated master first")

    enabled=SPOOL/"enabled"
    pending=SPOOL/"activation-pending"
    if enabled.is_symlink() or pending.is_symlink():
        raise SystemExit("Unsafe OpenVPN accounting activation marker")
    if enabled.is_file():
        pending.unlink(missing_ok=True)
        subprocess.run(["systemctl","disable","--now",TIMER_UNIT],
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
        print("OPENVPN_V7_ALREADY_ENABLED")
        return

    for version in range(2,7):
        marker=Path(f"/opt/irangate/traffic/pg_usage_accounting_v{version}.marker")
        if not marker.is_file() or marker.is_symlink():
            raise SystemExit(f"Accounting migration v{version} incomplete; refuse activation")

    try:
        units=active_units()
    except (subprocess.CalledProcessError,OSError) as exc:
        if args.defer_if_busy:
            mark_pending(exc); print(f"OPENVPN_V7_DEFERRED: cannot inspect running OpenVPN listeners: {exc}")
            return
        raise
    if not units:
        if args.defer_if_busy:
            mark_pending("no supported running OpenVPN listener"); print("OPENVPN_V7_DEFERRED: no supported running OpenVPN listener")
            return
        raise SystemExit("No supported running OpenVPN service found")

    plans=[]
    mapping={}
    for unit in units:
        conf=ROOT/(unit.split("@",1)[1].removesuffix(".service")+".conf")
        new,key,status=plan(conf)
        if key in mapping or status in mapping.values(): raise SystemExit("Duplicate listener identity")
        mapping[key]=status
        plans.append((unit,conf,new))
        print(unit,status,"requires restart" if new!=conf.read_text() else "already configured")

    if not args.apply:
        print("Preflight only; no changes made")
        return

    # Check every changed listener before any mutation. A busy or unverifiable
    # listener is a deferred task in automatic mode, never a forced restart.
    try:
        for unit,conf,new in plans:
            if new!=conf.read_text() and not args.force_restart:
                require_idle(int(plan(conf)[1].split(":")[1]))
    except NotIdle as exc:
        if args.defer_if_busy:
            mark_pending(exc); print(f"OPENVPN_V7_DEFERRED: {exc}")
            return
        raise

    backup=Path(tempfile.mkdtemp(prefix="surena-openvpn-accounting-",dir="/root"))
    for _,conf,_ in plans: shutil.copy2(conf,backup/conf.name)
    SPOOL.mkdir(mode=0o750,exist_ok=True)
    gid=grp.getgrnam("nogroup").gr_gid
    os.chown(SPOOL,0,gid);os.chmod(SPOOL,0o750)
    for name in ("starts","finals"):
        directory=SPOOL/name
        directory.mkdir(exist_ok=True)
        os.chown(directory,0,gid);os.chmod(directory,0o770)
    (SPOOL/"done").mkdir(mode=0o711,exist_ok=True)
    (SPOOL/"done").chmod(0o711)
    old_map=(SPOOL/"listener-map.json").read_text() if (SPOOL/"listener-map.json").exists() else None
    prior_enabled=enabled.exists()
    changed=[]
    try:
        replace_file(SPOOL/"listener-map.json",json.dumps(mapping))
        for unit,conf,new in plans:
            if new==conf.read_text(): continue
            # Recheck immediately before each listener restart unless the
            # operator explicitly chose a maintenance-window forced restart.
            if not args.force_restart:
                require_idle(int(plan(conf)[1].split(":")[1]))
            changed.append((unit,conf))
            run("systemctl","stop",unit)
            replace_file(conf,new)
            run("systemctl","start",unit)
            run("systemctl","is-active","--quiet",unit)
        enabled.touch(mode=0o600)
        pending.unlink(missing_ok=True)
        subprocess.run(["systemctl","disable","--now",TIMER_UNIT],
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
        print("OPENVPN_V7_ACTIVATION=PASS")
    except BaseException as exc:
        for unit,conf in reversed(changed):
            subprocess.run(["systemctl","stop",unit],check=False)
            shutil.copy2(backup/conf.name,conf)
            subprocess.run(["systemctl","start",unit],check=False)
        if old_map is None: (SPOOL/"listener-map.json").unlink(missing_ok=True)
        else: replace_file(SPOOL/"listener-map.json",old_map)
        if not prior_enabled: enabled.unlink(missing_ok=True)
        if isinstance(exc,NotIdle) and args.defer_if_busy:
            mark_pending(exc); print(f"OPENVPN_V7_DEFERRED: {exc}")
            return
        raise
    print("Final accounting enabled; backup:",backup)

if __name__=="__main__":
    main()
