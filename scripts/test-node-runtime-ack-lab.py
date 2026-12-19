#!/usr/bin/env python3
"""External OpenVPN probe through a private veth and single-client UDP relay.
The relay forwards encrypted OpenVPN datagrams to the real master UDP port.
No host NAT, forwarding, firewall or existing VPN service changes are needed.
Only the test HTTPS destination is routed through the disposable client tunnel.
"""
import ipaddress
import importlib.util
import sys
import psycopg2
import select
import socket
import threading
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import time

NODE=str(ipaddress.IPv4Address(Path("/etc/surena-lab-node-ip").read_text().strip()))
RELEASE="cb28a45d83355ab2695eec942a2f67b2b0120c80"
TARGET="1.1.1.1"
assert os.geteuid()==0
assert os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip(), "Wrong master lab"
assert Path("/etc/surena-isolated-test").read_bytes()==Path("/etc/machine-id").read_bytes()
os.umask(0o077)

ROOT=Path(__file__).resolve().parents[1]
ENV={}
for line in Path("/etc/irangate-db.env").read_text().splitlines():
    if "=" in line and not line.startswith("#"):
        key,value=line.split("=",1);ENV[key.strip()]=value.strip()
dsn=ENV["IRANGATE_DB_DSN"]
UNIT="irangate-pg-usage-tick.service"
TIMER="irangate-pg-usage-tick.timer"
CONFIG=Path("/etc/surena-node-uuid-runtime-lab.json")
DROP=Path("/etc/systemd/system")/(UNIT+".d")/"90-surena-node-uuid-runtime-lab.conf"
candidate=ROOT/"deploy/master/scripts/irangate-pg-usage-tick.py"
assert re.fullmatch(r"/root/surena-node-runtime\.[A-Za-z0-9]+/deploy/master/scripts/irangate-pg-usage-tick\.py",str(candidate))
def query(sql,args=()):
    with psycopg2.connect(dsn,connect_timeout=5) as db,db.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(sql,args)
        return cur.fetchall()
def state(name):
    rows=query("""SELECT COALESCE(t.total_bytes,0),
         (SELECT COALESCE(sum(total_bytes),0) FROM traffic_sources WHERE client_name=c.client_name AND source_id LIKE 'sweden-qa@v7-%%'),
         (SELECT COALESCE(sum(delta_total),0) FROM traffic_totals_audit WHERE client_name=c.client_name AND hourly_bucket IS NOT NULL),
         (SELECT count(*) FROM traffic_sources WHERE client_name=c.client_name AND source_id LIKE 'sweden-qa@v7-%%' AND session_fingerprint LIKE 'node-uuid-final:%%'),
         (SELECT count(*) FROM active_sessions WHERE client_name=c.client_name AND source_id='sweden-qa'),
         (SELECT count(*) FROM traffic_sources WHERE client_name=c.client_name AND source_id='sweden-qa')
         FROM clients c LEFT JOIN traffic_totals t USING(client_name) WHERE c.client_name=%s""",(name,))
    return [int(v) for v in rows[0]]
def receipt(token):
    import urllib.request,urllib.error
    assert re.fullmatch(r"[0-9a-f]{32}",token)
    n=[n for n in json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"] if n["id"]=="sweden-qa"]
    assert len(n)==1 and n[0]["agent_url"]=="http://127.0.0.1:8091" and n[0]["public_ip"]==NODE and n[0]["token"]
    req=urllib.request.Request("http://127.0.0.1:5024/accounting/main-lab-receipt?event_id="+token,
        headers={"Authorization":"Bearer "+n[0]["token"]})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5) as response:
            obj=json.load(response)
    except urllib.error.HTTPError as e:
        try:
            body=json.loads(e.read(4096))
            message=body.get("message","")
        except (ValueError,TypeError,AttributeError):
            message=""
        if e.code==404 and message=="Receipt pending":return None
        known=("Invalid name","Not found","Unauthorized","Receipt unverified","Receipt pending")
        print("NODE_RECEIPT_HTTP_ERROR",e.code,message if message in known else "unexpected response",flush=True)
        raise RuntimeError("Node receipt API not ready") from None
    assert obj["success"] is True and obj["version"]==1 and obj["event"]["event_id"]==token
    return obj["event"]
def systemd(*args):
    subprocess.run(["systemctl",*args],check=True,timeout=120,stdout=subprocess.DEVNULL)
WG_UNIT="irangate-wireguard.service"
WG_SUSPENDED=Path("/run/irangate-wireguard-accounting-suspended.json")
def wg_interfaces():
    names=subprocess.check_output(["wg","show","interfaces"],text=True).split()
    if not names:
        raise RuntimeError("No WireGuard kernel interfaces")
    return set(names)
def assert_runtime_health(expected=None):
    for unit in (TIMER,WG_UNIT,"irangate-pg-enforcer.timer","irangate-node-usage-sync.timer"):
        systemd("is-active","--quiet",unit)
    if WG_SUSPENDED.exists():
        raise RuntimeError("WireGuard accounting suspension marker exists")
    names=wg_interfaces()
    if expected is not None and names!=expected:
        raise RuntimeError("WireGuard interfaces changed during rehearsal")
    return names
def wait_tick_idle():
    # Never stop the accounting timer: WireGuard BindsTo this timer.
    # A oneshot invocation already in flight must finish before changing
    # its ExecStart or removing the lab configuration.
    end=time.monotonic()+100
    while time.monotonic()<end:
        status=subprocess.check_output(["systemctl","show",UNIT,"-p","ActiveState","--value"],text=True).strip()
        if status=="inactive":return
        if status=="failed":raise RuntimeError("accounting service failed")
        time.sleep(.25)
    raise RuntimeError("accounting tick did not become idle")
def verify_writer(expected):
    actual=subprocess.check_output(["systemctl","show",UNIT,"-p","ExecStart","--value"],text=True)
    if expected not in actual:
        raise RuntimeError("Unexpected accounting writer after reload")
def activate_writer(expected):
    # Reload definitions without stopping the timer or WireGuard. No QA
    # account is active at either boundary. Finish any old invocation,
    # then exercise the selected writer.
    systemd("daemon-reload")
    verify_writer(expected)
    wait_tick_idle()
    systemd("start",UNIT)
    verify_writer(expected)
    assert_runtime_health(initial_wg)
ORIGINAL_WRITER="/usr/local/bin/irangate-local-status-snapshot.py && /usr/local/bin/irangate-pg-usage-tick.py --apply"
initial_wg=assert_runtime_health()
print("WIREGUARD_RUNTIME_PREFLIGHT=PASS",len(initial_wg),flush=True)
# A missing, syntactically valid UUID must return the new API's explicit
# pending response. Reject older Control versions before changing the timer
# or creating any account.
assert receipt(secrets.token_hex(16)) is None
print("NODE_MAIN_RECEIPT_API_PREFLIGHT=PASS",flush=True)
def configure(name):
    assert not CONFIG.exists() and not CONFIG.is_symlink() and not DROP.exists() and not DROP.is_symlink()
    assert not query("""SELECT 1 FROM traffic_sources s JOIN clients c USING(client_name)
        WHERE s.source_id='sweden-qa' AND c.block_reason IS DISTINCT FROM 'deleted'""")
    assert not query("SELECT 1 FROM clients WHERE client_name=%s",(name,))
    assert not query("SELECT 1 FROM active_sessions WHERE last_seen>now()-interval '90 seconds'")
    subprocess.run([sys.executable,str(ROOT/"scripts/inspect-node-uuid-cutover-lab.py")],check=True,timeout=90)
    assert subprocess.check_output(["systemctl","show",UNIT,"-p","DropInPaths","--value"],text=True).strip()==""
    verify_writer(ORIGINAL_WRITER)
    assert_runtime_health(initial_wg)
    # Preserve the old binaries and release identity. The persistent drop-in
    # prevents reboot from silently switching this QA account to legacy billing.
    try:
        wait_tick_idle()
        CONFIG.write_text(json.dumps(dict(node_id="sweden-qa",client_name=name,not_before=int(time.time()),main_ack=True)))
        CONFIG.chmod(0o600)
        DROP.parent.mkdir(parents=True,exist_ok=True)
        DROP.write_text("[Service]\nExecStart=\nExecStart=/bin/bash -lc '/usr/local/bin/irangate-local-status-snapshot.py && /usr/bin/python3 "+str(candidate)+" --apply --node-uuid-runtime-lab'\n")
        DROP.chmod(0o600)
        activate_writer(str(candidate)+" --apply --node-uuid-runtime-lab")
    except BaseException:
        DROP.unlink(missing_ok=True)
        activate_writer(ORIGINAL_WRITER)
        CONFIG.unlink(missing_ok=True)
        raise
    print("RUNTIME_LAB_TICK_ENABLED=PASS",flush=True)
def restore(name):
    # No rollback while this QA account could still be billed by the old writer.
    rows=query("SELECT block_reason FROM clients WHERE client_name=%s",(name,))
    assert not rows or rows==[("deleted",)],"retire QA account before restoring legacy writer"
    assert not query("SELECT 1 FROM active_sessions WHERE client_name=%s",(name,))
    wait_tick_idle()
    DROP.unlink()
    # Keep config present until in-flight candidate work is finished.
    activate_writer(ORIGINAL_WRITER)
    CONFIG.unlink()
    print("ORIGINAL_TICK_RESTORED=PASS",flush=True)
    print("WIREGUARD_RUNTIME_PRESERVED=PASS",flush=True)


REMOTE=r'''
import importlib.util,json,os,re,subprocess,sys,time,urllib.request
from pathlib import Path
import psycopg2
# Report only exception type, source line and SQLSTATE. Never print
# exception messages, query parameters, credentials or profile contents.
def safe_error(kind,exc,tb):
    while tb and tb.tb_next:
        tb=tb.tb_next
    print("MASTER_QA_ERROR type="+kind.__name__+
          " line="+str(tb.tb_lineno if tb else 0)+
          " sqlstate="+str(getattr(exc,"pgcode",None)),file=sys.stderr)
sys.excepthook=safe_error
action,name,rev=sys.argv[1:]
assert os.geteuid()==0 and os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
marker=Path("/etc/surena-isolated-test")
assert not marker.is_symlink() and marker.stat().st_uid==0
assert marker.read_bytes()==Path("/etc/machine-id").read_bytes()
assert Path("/opt/surena-releases/CURRENT").read_text().strip()==rev
assert re.fullmatch(r"surenaext[0-9a-f]{12}",name)
spec=importlib.util.spec_from_file_location("sync_api","/usr/local/bin/irangate-pg-sync-clients.py")
sync=importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def request(method,path,data=None,raw=False):
    headers={"Authorization":"Bearer "+sync.build_local_api_token(),"Cache-Control":"no-cache"}
    payload=None
    if data is not None:
        headers["Content-Type"]="application/json"
        payload=json.dumps(data).encode()
    req=urllib.request.Request(sync.BASE+path,data=payload,headers=headers,method=method)
    with opener.open(req,timeout=120) as response:
        result=response.read()
    if raw:
        return result.decode()
    obj=json.loads(result)
    if obj.get("success") is not True:
        raise RuntimeError("API operation unsuccessful")
    return obj.get("data")
def query(sql,args=()):
    with psycopg2.connect(sync.DB_ENV_DATA["IRANGATE_DB_DSN"],connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql,args)
            return cur.fetchall()
def status():
    rows=query("""SELECT c.traffic_limit_bytes,COALESCE(t.total_bytes,0),c.is_blocked,
      c.block_reason,
      (SELECT COALESCE(sum(total_bytes),0) FROM traffic_sources s
        WHERE s.client_name=c.client_name AND s.source_id='sweden-qa'),
      (SELECT count(*) FROM active_sessions s WHERE s.client_name=c.client_name
        AND s.source_id='sweden-qa' AND s.last_seen>now()-interval '45 seconds'),
      (SELECT COALESCE(sum(delta_total),0) FROM traffic_totals_audit a
        WHERE a.client_name=c.client_name AND a.hourly_bucket IS NOT NULL)
      FROM clients c LEFT JOIN traffic_totals t USING(client_name) WHERE c.client_name=%s""",(name,))
    return [int(x) if hasattr(x,"as_tuple") else x for x in rows[0]] if rows else None
if action=="preflight":
    for unit in ("openvpn@server.service","irangate-pg-usage-tick.timer","irangate-pg-enforcer.timer","irangate-pg-sync-clients.timer"):
        subprocess.run(["systemctl","is-active","--quiet",unit],check=True)
    nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
    matches=[n for n in nodes if n["id"]=="sweden-qa"]
    assert len(matches)==1
    n=matches[0]
    assert n["enabled"] and not n["is_local"] and n["public_ip"]==Path("/etc/surena-lab-node-ip").read_text().strip()
    assert n["agent_url"]=="http://127.0.0.1:8091" and n["token"]
    for url in ("http://127.0.0.1:8091/status","http://127.0.0.1:5024/health"):
        req=urllib.request.Request(url,headers={"Authorization":"Bearer "+n["token"]})
        with opener.open(req,timeout=10) as response:
            assert json.load(response)["success"] is True
    subprocess.run(["systemctl","is-active","--quiet","irangate-node-usage-sync.timer"],check=True)
    active=query("SELECT count(*) FROM active_sessions WHERE last_seen>now()-interval '45 seconds'")[0][0]
    if active:
        print("MASTER_QA_ACTIVE_SESSIONS="+str(active),file=sys.stderr)
        raise RuntimeError("Other active sessions present")
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    print(json.dumps({"ready":True}))
elif action=="create":
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    request("POST","/api/clients",{"name":name,"expiration_days":1,"traffic_limit_bytes":20000000,
                                  "connection_limit":1,"nodes":["sweden-qa"],"wireguard_enabled":False})
    token=request("GET","/api/clients/"+name+"/subscription")["subscription_token"]
    config=request("GET","/sub/"+token+"/node/sweden-qa/download",raw=True)
    subprocess.run(["systemctl","start","irangate-pg-sync-clients.service"],check=True,stdout=subprocess.DEVNULL,timeout=60)
    for _ in range(25):
        row=status()
        if row and row[0]==20000000 and row[1]==0 and not row[2]:
            break
        time.sleep(2)
    else:
        raise RuntimeError("test policy not ready")
    print(json.dumps({"config":config}))
elif action in ("live","final"):
    n=[n for n in json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"] if n["id"]=="sweden-qa"]
    assert len(n)==1 and n[0]["agent_url"]=="http://127.0.0.1:8091" and n[0]["public_ip"]==Path("/etc/surena-lab-node-ip").read_text().strip() and n[0]["token"]
    def page(path):
        req=urllib.request.Request("http://127.0.0.1:5024"+path,
            headers={"Authorization":"Bearer "+n[0]["token"],"Cache-Control":"no-cache"})
        with opener.open(req,timeout=10) as response:
            raw=response.read(2*1024*1024+1)
        assert len(raw)<=2*1024*1024
        obj=json.loads(raw)
        assert obj["success"] is True and obj["capture_only"] is True and obj["version"]==1
        return obj
    if action=="live":
        rows=page("/accounting/live?name="+name)["events"]
    else:
        rows=[];after=""
        for _ in range(16):
            obj=page("/accounting/finals?limit=128&after="+after)
            rows.extend(e for e in obj["events"] if e["client_name"]==name)
            cursor=obj["next_after"]
            if cursor is None:break
            assert re.fullmatch(r"[0-9a-f]{32}",cursor) and cursor>after
            after=cursor
        else:raise RuntimeError("lab final page budget exceeded")
    assert all(r["client_name"]==name for r in rows)
    print(json.dumps(rows))
elif action=="status":
    print(json.dumps(status()))
elif action=="retire":
    if (Path("/opt/irangate/database/clients")/(name+".json")).exists():
        request("DELETE","/api/clients/"+name)
    row=status()
    assert row is None or row[3]=="deleted","test account needs retirement review"
    print(json.dumps({"retired":True}))
else:
    raise RuntimeError("unknown test operation")
'''

def run(args,timeout=30,required=True,stdin=None):
    try:
        p=subprocess.run(args,input=stdin,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("command timeout: "+args[0]) from None
    if required and p.returncode:
        # Never echo credential/config payloads.
        raise RuntimeError("command failed: "+args[0]+" status="+str(p.returncode))
    return p

def interrupt(signum,frame):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM,interrupt)

suffix=secrets.token_hex(6)
name="surenaext"+suffix
ns="sqext"+suffix
link="sqh"+suffix
peerlink="sqp"+suffix
assert len(link)<=15 and len(peerlink)<=15
with tempfile.TemporaryDirectory(prefix="surena-external-qa-") as directory:
    work=Path(directory)
    def remote(action):
        p=run(["python3","-",action,name,RELEASE],timeout=210,stdin=REMOTE,required=False)
        if p.returncode:
            for line in p.stderr.splitlines():
                if re.fullmatch(r"MASTER_QA_ERROR type=[A-Za-z_][A-Za-z_0-9]* line=\d+ sqlstate=(?:None|[A-Z0-9]{5})",line) or re.fullmatch(r"MASTER_QA_ACTIVE_SESSIONS=\d+",line):
                    print(line,flush=True)
            raise RuntimeError("local master "+action+" failed (exit "+str(p.returncode)+")")
        return json.loads(p.stdout)
    attempted=False
    configured=False
    retired=False
    namespace=False
    interface=False
    success=False
    cleanup=True
    proc=None
    relay=None
    udp_in=None
    udp_out=None
    stop=threading.Event()
    relay_errors=[]
    relay_counts=[0,0]
    try:
        assert remote("preflight")["ready"]
        print("EXTERNAL_MASTER_PREFLIGHT=PASS",flush=True)
        if os.path.lexists("/etc/surena-node-uuid-persistent-lab.json"):
            assert query("SELECT node_id FROM public.surena_node_uuid_mode")==[("sweden-qa",)]
            verify_writer(ORIGINAL_WRITER)
            assert_runtime_health(initial_wg)
            print("PERSISTENT_NORMAL_WRITER_QA=PASS",flush=True)
        else:
            configure(name)
            configured=True
        attempted=True
        info=remote("create")
        print("EXTERNAL_TEST_CLIENT_CREATED",name,flush=True)
        assert state(name)==[0,0,0,0,0,0]
        # Select a non-overlapping link subnet. Only the temporary connected
        # route is added to the host; the client namespace has no default route.
        routes=json.loads(run(["ip","-j","route","show","table","all"]).stdout)
        occupied=[]
        for r in routes:
            try:
                n=ipaddress.ip_network(r.get("dst","default"),strict=False)
            except ValueError:
                continue
            if n.version==4 and n.prefixlen:
                occupied.append(n)
        base=ipaddress.ip_network("198.18.0.0/15")
        for _ in range(100):
            subnet=ipaddress.ip_network((int(base.network_address)+4*secrets.randbelow(base.num_addresses//4),30))
            if not any(n.overlaps(subnet) for n in occupied):
                break
        else:
            raise RuntimeError("no unused test subnet")
        host_ip=str(subnet.network_address+1)
        client_ip=str(subnet.network_address+2)
        run(["ip","netns","add",ns]);namespace=True
        run(["ip","link","add",link,"type","veth","peer","name",peerlink]);interface=True
        run(["ip","link","set",peerlink,"netns",ns])
        run(["ip","addr","add",host_ip+"/30","dev",link])
        run(["ip","link","set",link,"up"])
        def inside(*args,**kw):
            return run(["ip","netns","exec",ns,*args],**kw)
        inside("ip","link","set","lo","up")
        inside("ip","link","set",peerlink,"name","underlay")
        inside("ip","addr","add",client_ip+"/30","dev","underlay")
        inside("ip","link","set","underlay","up")
        assert not inside("ip","route","show","default").stdout.strip()
        profile=info["config"]
        matches=list(re.finditer(r"(?m)^remote[ \t]+\S+[ \t]+(\d+)([^\r\n]*)$",profile))
        assert len(matches)==1,"unexpected OpenVPN remote layout"
        port=int(matches[0].group(1))
        assert port==1194,"unexpected node OpenVPN port"
        assert re.search(r"(?m)^remote[ \t]+13\.61\.148\.112[ \t]+1194(?:[ \t]|$)",profile),"unexpected node endpoint"
        assert not re.search(r"(?mi)^proto[ \t]+tcp",profile),"expected UDP profile"
        udp_in=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        udp_in.bind((host_ip,0))
        relay_port=udp_in.getsockname()[1]
        udp_out=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        udp_out.connect((NODE,port))
        def relay_loop():
            peer=None
            try:
                while not stop.is_set():
                    ready,_,_=select.select([udp_in,udp_out],[],[],0.25)
                    for sock_in in ready:
                        if sock_in is udp_in:
                            payload,addr=udp_in.recvfrom(65535)
                            if addr[0]!=client_ip:
                                continue
                            if peer is None:
                                peer=addr
                            if addr!=peer:
                                continue
                            udp_out.send(payload)
                            relay_counts[0]+=1
                        else:
                            payload=udp_out.recv(65535)
                            if peer is not None:
                                udp_in.sendto(payload,peer)
                                relay_counts[1]+=1
            except OSError as exc:
                if not stop.is_set():
                    relay_errors.append(type(exc).__name__)
        relay=threading.Thread(target=relay_loop,daemon=True)
        relay.start()
        profile=re.sub(r"(?m)^remote[ \t]+\S+[ \t]+\d+[^\r\n]*$",
                       "remote "+host_ip+" "+str(relay_port),profile)
        cfg=work/"client.ovpn"
        cfg.write_text(profile)
        started=time.monotonic()
        with (work/"openvpn.log").open("wb") as log:
            proc=subprocess.Popen(["ip","netns","exec",ns,"openvpn","--config",str(cfg),
                "--proto","udp4","--dev","qa0","--dev-type","tun","--route-nopull",
                "--script-security","1","--connect-retry-max","1","--remap-usr1","SIGTERM",
                "--explicit-exit-notify","3"],
                stdout=log,stderr=subprocess.STDOUT)
        for _ in range(80):
            if relay_errors or proc.poll() is not None:
                break
            if "inet " in inside("ip","-4","addr","show","dev","qa0",required=False).stdout:
                break
            time.sleep(.1)
        else:
            raise RuntimeError("OpenVPN readiness timeout")
        if relay_errors or proc.poll() is not None or "inet " not in inside("ip","-4","addr","show","dev","qa0",required=False).stdout:
            log=(work/"openvpn.log").read_text(errors="replace")[-65536:]
            categories={"TLS":r"TLS Error|VERIFY ERROR|TLS handshake failed","AUTH":r"AUTH_FAILED",
                        "OPTIONS":r"Options error|Unrecognized option","TUN":r"Cannot open TUN|TUNSETIFF",
                        "CIPHER":r"cipher negotiation|no shared cipher","NETWORK":r"Connection refused|Network is unreachable"}
            print("NODE_OVPN_DIAGNOSTIC",",".join(k for k,v in categories.items() if re.search(v,log,re.I)) or "UNKNOWN",
                  "relay_tx_rx",relay_counts,"exit",proc.poll(),flush=True)
            raise RuntimeError("external OpenVPN client not ready")
        inside("ip","route","replace",TARGET+"/32","dev","qa0")
        assert "dev qa0" in inside("ip","route","get",TARGET).stdout
        assert not inside("ip","route","show","default").stdout.strip()
        print("NODE_OVPN_TUN_READY=PASS",flush=True)
        def burst():
            result=inside("ping","-n","-q","-c","100","-i",".02","-w","4","-W","1","-s","1200",TARGET,required=False,timeout=6)
            replies=re.search(r"(\d+) (?:packets )?received",result.stdout)
            count=int(replies.group(1)) if replies else 0
            assert count>=80,"insufficient ICMP replies"
            return count*2400
        floor1=burst()
        live=remote("live")
        assert len(live)==1
        live=live[0]
        assert live["total_bytes"]>=floor1
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            systemd("start",UNIT)
            s=state(name)
            if s[0]>=live["total_bytes"] and s[0]==s[1]==s[2] and s[3:]==[0,1,0]:
                break
            time.sleep(2)
        else:raise RuntimeError("real live UUID accounting not observed")
        print("REAL_MAIN_DB_LIVE=PASS",s,flush=True)
        floor2=burst()
        proc.terminate();proc.wait(timeout=15)
        assert proc.returncode==0
        deadline=time.monotonic()+90
        while time.monotonic()<deadline:
            # Let the real tick commit and acknowledge. Read the durable
            # receipt, not a pending file that may vanish during pagination.
            systemd("start",UNIT)
            final=receipt(live["event_id"])
            if final is not None:break
            time.sleep(2)
        else:raise RuntimeError("committed main ACK receipt not observed")
        assert final["event_id"]==live["event_id"]
        assert final["total_bytes"]>=floor1+floor2
        expected=[final["total_bytes"]]*3+[1,0,0]
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            systemd("start",UNIT)
            s=state(name)
            if s==expected:break
            time.sleep(2)
        else:
            print("REAL_MAIN_DB_DIAGNOSTIC",s,expected,flush=True)
            raise RuntimeError("real final UUID accounting not exact")
        print("REAL_MAIN_DB_FINAL_EXACT=PASS",s,flush=True)
        for _ in range(3):
            time.sleep(11)
            assert state(name)==expected
        assert remote("final")==[]
        assert receipt(final["event_id"])==final
        import urllib.request
        nodes=json.loads(Path("/opt/irangate/webpanel/nodes.json").read_text())["nodes"]
        n=[n for n in nodes if n["id"]=="sweden-qa"]
        assert len(n)==1 and n[0]["agent_url"]=="http://127.0.0.1:8091" and n[0]["public_ip"]==NODE and n[0]["token"]
        req=urllib.request.Request("http://127.0.0.1:5024/accounting/main-lab-ack-batch",
            data=json.dumps([final]).encode(),method="POST",
            headers={"Authorization":"Bearer "+n[0]["token"],"Content-Type":"application/json"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5) as response:
            replay=json.load(response)
        assert replay["success"] is True and not replay["refused"] and len(replay["accepted"])==1
        assert replay["accepted"][0]["event_id"]==final["event_id"] and replay["accepted"][0]["already_acknowledged"] is True
        assert state(name)==expected
        print("REAL_MAIN_DB_ACK_RETRY=PASS",flush=True)
        print("REAL_TIMER_REPLAY_AND_LEGACY_EXCLUSION=PASS",flush=True)
        print("REAL_MAIN_DB_AUTOMATIC_ACK_AND_RETAINED_EVIDENCE=PASS",flush=True)
        # Keep a root-only copy of this exact event for isolated restore QA.
        (ROOT/"main-lab-ack-event.json").write_text(json.dumps({"live":live,"final":final},separators=(",",":")))
        success=True
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        stop.set()
        if relay is not None:
            relay.join(2)
            if relay.is_alive():
                cleanup=False
        for udp in (udp_in,udp_out):
            if udp is not None:
                udp.close()
        if namespace:
            if run(["ip","netns","delete",ns],required=False).returncode:
                cleanup=False
        if interface and run(["ip","link","show",link],required=False).returncode==0:
            if run(["ip","link","delete",link],required=False).returncode:
                cleanup=False
        if attempted:
            try:
                assert remote("retire")["retired"]
                retired=True
                print("EXTERNAL_TEST_CLIENT_RETIRED=PASS",flush=True)
            except Exception:
                cleanup=False
                print("MASTER_TEST_ACCOUNT_CLEANUP_REQUIRED",name,flush=True)
        if configured:
            if retired or not attempted:
                try:restore(name)
                except Exception:
                    cleanup=False
                    print("RUNTIME_LAB_RESTORE_REVIEW_REQUIRED",flush=True)
            else:
                cleanup=False
                print("RUNTIME_LAB_OVERRIDE_RETAINED_UNTIL_RETIREMENT",flush=True)
        print("EXTERNAL_LAB_CLEANUP="+("PASS" if cleanup else "FAILED"),flush=True)
    if not success or not cleanup:
        raise SystemExit(1)
assert_runtime_health(initial_wg)
print("WIREGUARD_AND_ACCOUNTING_SERVICES_ACTIVE=PASS")
print("REAL_MAIN_DB_UUID_REHEARSAL=PASS")
print("AUTOMATIC_MAIN_DB_ACK_REHEARSAL=PASS")
if os.path.lexists("/etc/surena-node-uuid-persistent-lab.json"):
    verify_writer(ORIGINAL_WRITER)
    assert query("SELECT node_id FROM public.surena_node_uuid_mode")==[("sweden-qa",)]
    print("PERSISTENT_LAB_ACCOUNTING_AND_ACK=PASS")
print("PERMANENT_PRODUCTION_CUTOVER=NOT_ENABLED")
