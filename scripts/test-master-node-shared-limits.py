#!/usr/bin/env python3
"""Real isolated master/node quota and newest-session-wins QA.
Two independent UDP relays and network namespaces; no global routing/firewall
changes. A unique disposable account; secrets remain in private temp files.
"""
import ipaddress,json,os,re,secrets,select,signal,socket,subprocess,sys,tempfile,threading,time
from pathlib import Path
MASTER=str(ipaddress.IPv4Address(Path("/etc/surena-lab-master-ip").read_text().strip()))
NODE=str(ipaddress.IPv4Address(Path("/etc/surena-lab-node-ip").read_text().strip()))
TARGET="1.1.1.1"
QUOTA=2000000
if len(sys.argv)!=2 or not re.fullmatch(r"[a-f0-9]{40}",sys.argv[1]):
    raise SystemExit("Usage: test-master-node-shared-limits.py EXACT_INSTALLED_COMMIT")
RELEASE=sys.argv[1]
if not __debug__:
    raise SystemExit("Do not disable QA assertions")
marker=Path("/etc/surena-isolated-test")
if (os.geteuid()!=0 or os.uname().nodename!=Path("/etc/surena-lab-hostname").read_text().strip()
        or not marker.is_file() or marker.is_symlink()
        or marker.stat().st_uid!=0 or marker.stat().st_mode & 0o077
        or marker.read_bytes()!=Path("/etc/machine-id").read_bytes()):
    raise SystemExit("Isolated lab only")
if Path("/opt/surena-releases/CURRENT").read_text().strip()!=RELEASE:
    raise SystemExit("Installed release does not match the requested candidate")
os.umask(0o077)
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
            payload=json.load(response)
            assert payload["success"] is True
            if url.endswith("/health"):
                assert payload.get("kick_session_api")==2, "Update isolated node control agent first"
    subprocess.run(["systemctl","is-active","--quiet","irangate-node-usage-sync.timer"],check=True)
    active=query("SELECT count(*) FROM active_sessions WHERE last_seen>now()-interval '45 seconds'")[0][0]
    if active:
        print("MASTER_QA_ACTIVE_SESSIONS="+str(active),file=sys.stderr)
        raise RuntimeError("Other active sessions present")
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    print(json.dumps({"ready":True}))
elif action=="create":
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    request("POST","/api/clients",{"name":name,"expiration_days":1,"traffic_limit_bytes":2000000,
                                  "connection_limit":1,"nodes":["local","sweden-qa"],"wireguard_enabled":False})
    token=request("GET","/api/clients/"+name+"/subscription")["subscription_token"]
    config=request("GET","/sub/"+token+"/node/sweden-qa/download",raw=True)
    local=request("GET","/sub/"+token+"/download",raw=True)
    subprocess.run(["systemctl","start","irangate-pg-sync-clients.service"],check=True,stdout=subprocess.DEVNULL,timeout=60)
    for _ in range(25):
        row=status()
        if row and row[0]==2000000 and row[1]==0 and not row[2]:
            break
        time.sleep(2)
    else:
        raise RuntimeError("test policy not ready")
    print(json.dumps({"node":config,"local":local}))
elif action=="status":
    row=query("""SELECT c.traffic_limit_bytes,COALESCE(t.total_bytes,0),c.is_blocked,c.block_reason,
        (SELECT COALESCE(sum(total_bytes),0) FROM traffic_sources WHERE client_name=c.client_name AND source_id='sweden-qa'),
        (SELECT COALESCE(sum(total_bytes),0) FROM traffic_sources WHERE client_name=c.client_name AND source_id LIKE 'local@v7-%%'),
        (SELECT COALESCE(sum(delta_total),0) FROM traffic_totals_audit WHERE client_name=c.client_name AND hourly_bucket IS NOT NULL),
        c.max_connections,
        (SELECT COALESCE(json_agg(source_id ORDER BY source_id),'[]'::json) FROM active_sessions
          WHERE client_name=c.client_name AND last_seen>now()-interval '45 seconds')
        FROM clients c LEFT JOIN traffic_totals t USING(client_name) WHERE c.client_name=%s""",(name,))[0]
    print(json.dumps(list(row),default=int))
elif action=="events":
    rows=query("""SELECT id,details FROM enforcement_events
        WHERE client_name=%s AND event_type='connection_kill' AND reason='connection_limit'
        ORDER BY id""",(name,))
    print(json.dumps([{"id":i,"killed":[{"source":k.get("source_id"),"ok":k.get("ok")} for k in d.get("killed",[])]} for i,d in rows]))
elif action=="block":
    rows=query("SELECT blocked,reason,details->'block_results' FROM quota_blocks WHERE client_name=%s",(name,))
    if rows:
        blocked,reason,d=rows[0]
        d=d or {}
        print(json.dumps({"blocked":blocked,"reason":reason,"local":d.get("local") is True,
            "ikev2":(d.get("ikev2") or {}).get("ok") is True,
            "wireguard":(d.get("wireguard") or {}).get("ok") is True,
            "node":any(x.get("node")=="sweden-qa" and x.get("ok") is True for x in d.get("nodes",[])),
            "marker":(Path("/etc/openvpn/blocked-clients")/name).is_file()}))
    else:
        print("{}")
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
    p=subprocess.run(args,input=stdin,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=timeout)
    if required and p.returncode:
        raise RuntimeError("command failed: "+args[0]+" status="+str(p.returncode))
    return p

def interrupt(signum,frame):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM,interrupt)
suffix=secrets.token_hex(5)
name="surenaext"+secrets.token_hex(6)
def remote(action):
    p=run(["python3","-",action,name,RELEASE],timeout=210,stdin=REMOTE,required=False)
    if p.returncode:
        for line in p.stderr.splitlines():
            if re.fullmatch(r"MASTER_QA_ERROR type=[A-Za-z_][A-Za-z_0-9]* line=\d+ sqlstate=(?:None|[A-Z0-9]{5})",line) or re.fullmatch(r"MASTER_QA_ACTIVE_SESSIONS=\d+",line):
                print(line,flush=True)
        raise RuntimeError("master operation failed: "+action)
    return json.loads(p.stdout)

def state():
    row=remote("status")
    assert row[0]==QUOTA and row[7]==1
    return row

def exact(row):
    return row[1]==row[4]+row[5]==row[6]

def wait(label,fn,seconds=140):
    until=time.monotonic()+seconds
    while time.monotonic()<until:
        if fn():
            print(label+"=PASS",flush=True)
            return
        time.sleep(2)
    print("QA_DIAGNOSTIC",label,state(),remote("events"),remote("block"),flush=True)
    raise RuntimeError(label+" timeout")

class Tunnel:
    def __init__(self,kind,index,profile,work,subnet):
        self.kind=kind
        self.ns="sqt"+suffix+str(index)
        self.link="sqh"+suffix+str(index)
        self.peer="sqp"+suffix+str(index)
        self.hostip=str(subnet.network_address+1)
        self.clientip=str(subnet.network_address+2)
        self.profile=profile
        self.work=work
        self.proc=None
        self.stop_event=threading.Event()
        self.thread=None
        self.sockets=[]
        self.namespace=False
        self.hostlink=False
        self.errors=[]
        self.count=[0,0]
    def inside(self,*args,**kw):
        return run(["ip","netns","exec",self.ns,*args],**kw)
    def setup(self):
        run(["ip","netns","add",self.ns]);self.namespace=True
        run(["ip","link","add",self.link,"type","veth","peer","name",self.peer]);self.hostlink=True
        run(["ip","link","set",self.peer,"netns",self.ns])
        run(["ip","addr","add",self.hostip+"/30","dev",self.link])
        run(["ip","link","set",self.link,"up"])
        self.inside("ip","link","set","lo","up")
        self.inside("ip","link","set",self.peer,"name","underlay")
        self.inside("ip","addr","add",self.clientip+"/30","dev","underlay")
        self.inside("ip","link","set","underlay","up")
        assert not self.inside("ip","route","show","default").stdout.strip()
    def start(self):
        assert self.proc is None and not self.sockets
        matches=list(re.finditer(r"(?m)^remote[ \t]+(\S+)[ \t]+(\d+)[^\r\n]*$",self.profile))
        assert len(matches)==1 and int(matches[0].group(2))==1194
        if self.kind=="node":
            assert matches[0].group(1)==NODE
        assert not re.search(r"(?mi)^proto[ \t]+tcp",self.profile)
        self.stop_event.clear()
        self.errors.clear()
        self.count=[0,0]
        incoming=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        self.sockets.append(incoming)
        incoming.bind((self.hostip,0))
        outgoing=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        self.sockets.append(outgoing)
        outgoing.connect((NODE if self.kind=="node" else "127.0.0.1",1194))
        def loop():
            peer=None
            try:
                while not self.stop_event.is_set():
                    for sock in select.select(self.sockets,[],[],.25)[0]:
                        if sock is incoming:
                            data,addr=incoming.recvfrom(65535)
                            if addr[0]!=self.clientip or (peer is not None and peer!=addr):
                                continue
                            peer=addr
                            outgoing.send(data);self.count[0]+=1
                        else:
                            data=outgoing.recv(65535)
                            if peer is not None:
                                incoming.sendto(data,peer);self.count[1]+=1
            except OSError as exc:
                if not self.stop_event.is_set():
                    self.errors.append(type(exc).__name__)
        self.thread=threading.Thread(target=loop,daemon=True);self.thread.start()
        cfg=self.work/(self.kind+".ovpn")
        cfg.write_text(re.sub(r"(?m)^remote[ \t]+\S+[ \t]+\d+[^\r\n]*$",
            "remote "+self.hostip+" "+str(incoming.getsockname()[1]),self.profile))
        self.log=self.work/(self.kind+".log")
        with self.log.open("wb") as out:
            self.proc=subprocess.Popen(["ip","netns","exec",self.ns,"openvpn","--config",str(cfg),
                "--proto","udp4","--dev","qa0","--dev-type","tun","--route-nopull",
                "--script-security","1","--connect-retry-max","1","--remap-usr1","SIGTERM",
                "--explicit-exit-notify","3"],stdout=out,stderr=subprocess.STDOUT)
    def ready(self):
        return self.proc is not None and self.proc.poll() is None and "inet " in self.inside("ip","-4","addr","show","dev","qa0",required=False).stdout
    def connect(self):
        self.start()
        until=time.monotonic()+80
        while time.monotonic()<until:
            if self.ready():
                self.inside("ip","route","replace",TARGET+"/32","dev","qa0")
                assert not self.inside("ip","route","show","default").stdout.strip()
                return
            if self.proc.poll() is not None or self.errors:
                break
            time.sleep(1)
        print("TUNNEL_FAILURE",self.kind,"auth",self.auth_failed(),"relay",self.count,flush=True)
        raise RuntimeError("tunnel unavailable: "+self.kind)
    def auth_failed(self):
        return self.log.exists() and "AUTH_FAILED" in self.log.read_text(errors="replace")[-65536:]
    def trace(self):
        if not self.ready():
            return None
        p=self.inside("curl","--noproxy","*","-4","--proto","=https","-fsS","--connect-timeout","4",
            "--max-time","7","https://"+TARGET+"/cdn-cgi/trace",required=False,timeout=12)
        if p.returncode:
            return None
        return dict(x.split("=",1) for x in p.stdout.splitlines() if "=" in x).get("ip")
    def expected(self):
        return NODE if self.kind=="node" else MASTER
    def source(self):
        return "sweden-qa" if self.kind=="node" else "local"
    def bytes_index(self):
        return 4 if self.kind=="node" else 5
    def halt(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:self.proc.wait(15)
                except subprocess.TimeoutExpired:
                    self.proc.kill();self.proc.wait()
            self.proc=None
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(3)
            assert not self.thread.is_alive()
            self.thread=None
        for sock in self.sockets:sock.close()
        self.sockets.clear()
    def cleanup(self):
        self.halt()
        if self.namespace:
            run(["ip","netns","delete",self.ns])
            self.namespace=False
        if self.hostlink and run(["ip","link","show",self.link],required=False).returncode==0:
            run(["ip","link","delete",self.link])
        self.hostlink=False

attempted=False
success=False
tunnels=[]
with tempfile.TemporaryDirectory(prefix="surena-node-shared-qa-") as directory:
    work=Path(directory)
    try:
        assert remote("preflight")["ready"]
        print("MASTER_NODE_SHARED_PREFLIGHT=PASS",flush=True)
        attempted=True
        profiles=remote("create")
        print("SHARED_TEST_CLIENT_CREATED",name,flush=True)
        occupied=[]
        for r in json.loads(run(["ip","-j","route","show","table","all"]).stdout):
            try:n=ipaddress.ip_network(r.get("dst","default"),strict=False)
            except ValueError:continue
            if n.version==4 and n.prefixlen:occupied.append(n)
        base=ipaddress.ip_network("198.18.0.0/15")
        for index,kind in enumerate(("node","local")):
            for _ in range(100):
                subnet=ipaddress.ip_network((int(base.network_address)+4*secrets.randbelow(base.num_addresses//4),30))
                if not any(n.overlaps(subnet) for n in occupied):break
            else:raise RuntimeError("no unused test subnet")
            occupied.append(subnet)
            tunnel=Tunnel(kind,index,profiles[kind],work,subnet)
            tunnels.append(tunnel);tunnel.setup()
        node,local=tunnels
        def observed(tunnel):
            wait(tunnel.kind.upper()+"_SINGLE_SESSION",lambda:state()[8]==[tunnel.source()])
            assert tunnel.trace()==tunnel.expected(),"incorrect tunnel egress"
            before=state()[tunnel.bytes_index()]
            for _ in range(8):
                assert tunnel.trace()==tunnel.expected()
            wait(tunnel.kind.upper()+"_BILLABLE_TRAFFIC",lambda:(lambda r:exact(r) and r[8]==[tunnel.source()] and r[tunnel.bytes_index()]-before>=1024 and not r[2])(state()))
            print("SHARED_ACCOUNT",state(),flush=True)
        node.connect();observed(node)
        def switch(old,new):
            watermark=max((e["id"] for e in remote("events")),default=0)
            new.connect()
            wait(old.kind.upper()+"_EVICTION_ACK",lambda:any(e["id"]>watermark and any(k["source"]==old.source() and k["ok"] is True for k in e["killed"]) for e in remote("events")))
            wait(new.kind.upper()+"_ONLY_NEW_SESSION",lambda:state()[8]==[new.source()])
            assert all(old.trace() is None for _ in range(3)),"old tunnel still carries data"
            assert new.trace()==new.expected(),"new tunnel lost egress"
            old.halt()
            observed(new)
            print(old.kind.upper()+"_TO_"+new.kind.upper()+"_NEWEST_WINS=PASS",flush=True)
        switch(node,local)
        switch(local,node)
        row=state()
        assert exact(row) and row[4]>0 and row[5]>0 and row[1]<QUOTA and not row[2]
        print("BOTH_SOURCES_ACCOUNTED=PASS",row,flush=True)
        deadline=time.monotonic()+360
        for burst in range(1,13):
            row=state()
            if row[2] or row[1]>=QUOTA or time.monotonic()>=deadline:break
            assert node.ready(),"node disconnected before quota"
            result=node.inside("ping","-n","-q","-c","400","-i",".05","-w","22","-W","1","-s","1200",TARGET,required=False,timeout=28)
            print("QUOTA_BURST",burst,"exit",result.returncode,"state",state(),flush=True)
            time.sleep(5)
        wait("SHARED_QUOTA_BLOCK",lambda:(lambda r:r[1]>=QUOTA and r[2] and r[3]=="traffic_limit")(state()))
        def ack():
            d=remote("block")
            return d.get("blocked") is True and d.get("reason")=="traffic_limit" and all(d.get(k) is True for k in ("local","node","wireguard","ikev2","marker"))
        wait("ALL_BACKENDS_BLOCK_ACK",ack)
        wait("NO_ACTIVE_SESSIONS",lambda:not state()[8])
        assert all(node.trace() is None for _ in range(3))
        node.halt();local.halt()
        # Explicit fresh connection attempts must receive server AUTH_FAILED.
        for tunnel in (node,local):
            tunnel.start()
            wait(tunnel.kind.upper()+"_QUOTA_RECONNECT_DENIED",tunnel.auth_failed,seconds=80)
            assert not tunnel.ready()
            tunnel.halt()
        wait("FINAL_SHARED_LEDGER",lambda:(lambda r:exact(r) and r[4]>0 and r[5]>0 and r[1]>=QUOTA and r[2] and not r[8])(state()))
        row=state()
        print("SHARED_QUOTA_FINAL",row,"overshoot_bytes",row[1]-QUOTA,flush=True)
        success=True
    finally:
        clean=True
        for tunnel in reversed(tunnels):
            try:tunnel.cleanup()
            except Exception:
                clean=False;print("NAMESPACE_CLEANUP_REQUIRED",tunnel.ns,flush=True)
        if attempted:
            try:
                assert remote("retire")["retired"]
                print("SHARED_TEST_CLIENT_RETIRED=PASS",flush=True)
            except Exception:
                clean=False;print("TEST_ACCOUNT_CLEANUP_REQUIRED",name,flush=True)
        print("SHARED_QA_CLEANUP="+("PASS" if clean else "FAILED"),flush=True)
    if not success or not clean:raise SystemExit(1)
print("MASTER_NODE_SHARED_QUOTA_AND_CONNECTION_QA=PASS")
print("NODE_DURABLE_FINAL_COUNTER=NOT_TESTED")
