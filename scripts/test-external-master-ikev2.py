#!/usr/bin/env python3
"""External IKEv2 with a private client and relay network namespace.
Only encrypted UDP 500/4500 is relayed via host sockets; no host firewall,
forwarding, routing or existing strongSwan service changes.
The client authenticates the real master CA and identity, with forced NAT-T.
"""
import ipaddress
import ctypes
import shutil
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

RELEASE="746852513de40caf407b3a688fbe3bd140452786"
TARGET="1.1.1.1"
assert os.geteuid()==0
client_marker = Path("/etc/surena-isolated-client")
assert client_marker.is_file() and not client_marker.is_symlink()
assert client_marker.stat().st_uid == 0 and client_marker.stat().st_mode & 0o777 == 0o600
assert client_marker.read_bytes() == Path("/etc/machine-id").read_bytes()
assert os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip(), "Wrong external lab"
MASTER=str(ipaddress.IPv4Address(Path("/etc/surena-lab-master-ip").read_text().strip()))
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
        WHERE s.client_name=c.client_name AND (s.source_id='ikev2' OR s.source_id LIKE 'ikev2@%%')),
      (SELECT count(*) FROM active_sessions s WHERE s.client_name=c.client_name
        AND s.source_id='ikev2' AND s.last_seen>now()-interval '45 seconds'),
      (SELECT COALESCE(sum(delta_total),0) FROM traffic_totals_audit a
        WHERE a.client_name=c.client_name AND a.hourly_bucket IS NOT NULL)
      FROM clients c LEFT JOIN traffic_totals t USING(client_name) WHERE c.client_name=%s""",(name,))
    return [int(x) if hasattr(x,"as_tuple") else x for x in rows[0]] if rows else None
if action=="preflight":
    for unit in ("strongswan.service","irangate-ikev2-stats.timer","irangate-pg-usage-tick.timer","irangate-pg-enforcer.timer","irangate-pg-sync-clients.timer"):
        subprocess.run(["systemctl","is-active","--quiet",unit],check=True)
    assert Path("/etc/swanctl/x509ca/irangate-ca-cert.pem").is_file(),"master CA missing"
    active=query("SELECT count(*) FROM active_sessions WHERE last_seen>now()-interval '45 seconds'")[0][0]
    if active:
        print("MASTER_QA_ACTIVE_SESSIONS="+str(active),file=sys.stderr)
        raise RuntimeError("Other active sessions present")
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    print(json.dumps({"ready":True}))
elif action=="create":
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    info=request("POST","/api/clients",{"name":name,"expiration_days":1,"traffic_limit_bytes":20000000,
                                  "connection_limit":1,"nodes":["local"],"wireguard_enabled":False})
    ike=info.get("ikev2",{})
    assert ike.get("enabled"),"IKE provisioning failed"
    ca=Path("/etc/swanctl/x509ca/irangate-ca-cert.pem").read_text()
    subprocess.run(["systemctl","start","irangate-pg-sync-clients.service"],check=True,stdout=subprocess.DEVNULL,timeout=60)
    for _ in range(25):
        row=status()
        if row and row[0]==20000000 and row[1]==0 and not row[2]:
            break
        time.sleep(2)
    else:
        raise RuntimeError("test policy not ready")
    print(json.dumps({"ike":ike,"ca":ca}))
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
relayns="sqr"+suffix
assert len(link)<=15 and len(peerlink)<=15
with tempfile.TemporaryDirectory(prefix="surena-external-qa-") as directory:
    work=Path(directory)
    sock=str(work/"ssh")
    ssh=["ssh","-S",sock,"-o","StrictHostKeyChecking=yes","-o","ConnectTimeout=10"]
    host="root@"+MASTER
    # SSH prompts for the password on the terminal; no credentials on disk.
    subprocess.run(ssh+["-M","-f","-N","-o","ControlPersist=no",host],check=True)
    def remote(action):
        p=run(ssh+["-o","BatchMode=yes",host,"python3 - "+action+" "+name+" "+RELEASE],
              timeout=210,stdin=REMOTE,required=False)
        if p.returncode:
            for line in p.stderr.splitlines():
                if re.fullmatch(r"MASTER_QA_ERROR type=[A-Za-z_][A-Za-z_0-9]* line=\d+ sqlstate=(?:None|[A-Z0-9]{5})",line) or re.fullmatch(r"MASTER_QA_ACTIVE_SESSIONS=\d+",line):
                    print(line,flush=True)
            raise RuntimeError("remote "+action+" failed (exit "+str(p.returncode)+")")
        return json.loads(p.stdout)
    attempted=False
    namespace=False
    relay_namespace=False
    interface=False
    success=False
    cleanup=True
    proc=None
    relay=None
    sockets=[]
    stop=threading.Event()
    relay_errors=[]
    relay_counts={500:[0,0],4500:[0,0]}
    try:
        assert remote("preflight")["ready"]
        print("EXTERNAL_MASTER_PREFLIGHT=PASS",flush=True)
        attempted=True
        info=remote("create")
        print("EXTERNAL_TEST_CLIENT_CREATED",name,flush=True)
        # Direct veth between two disposable namespaces; no host route.
        subnet=ipaddress.ip_network("198.18.0.0/30")
        host_ip=str(subnet.network_address+1)
        client_ip=str(subnet.network_address+2)
        run(["ip","netns","add",ns]);namespace=True
        run(["ip","netns","add",relayns]);relay_namespace=True
        run(["ip","link","add",link,"type","veth","peer","name",peerlink]);interface=True
        run(["ip","link","set",peerlink,"netns",ns])
        run(["ip","link","set",link,"netns",relayns]);interface=False
        def inside(*args,**kw):
            return run(["ip","netns","exec",ns,*args],**kw)
        def relay_inside(*args):
            return run(["ip","netns","exec",relayns,*args])
        relay_inside("ip","link","set","lo","up")
        relay_inside("ip","addr","add",host_ip+"/30","dev",link)
        relay_inside("ip","link","set",link,"up")
        inside("ip","link","set","lo","up")
        inside("ip","link","set",peerlink,"name","underlay")
        inside("ip","addr","add",client_ip+"/30","dev","underlay")
        inside("ip","link","set","underlay","up")
        inside("ip","route","add",TARGET+"/32","via",host_ip)
        inside("iptables","-w","5","-I","OUTPUT","1","-d",TARGET+"/32",
               "-m","policy","--dir","out","--pol","none","-j","REJECT")
        assert not inside("ip","route","show","default").stdout.strip()
        # Socket creation in the relay namespace is confined to a worker
        # thread. Host-side sockets only carry encrypted datagrams.
        libc=ctypes.CDLL(None,use_errno=True)
        def setns(fd):
            if libc.setns(fd,0x40000000)!=0:
                raise OSError(ctypes.get_errno(),"setns")
        ready=threading.Event()
        def relay_loop():
            own=os.open("/proc/thread-self/ns/net",os.O_RDONLY)
            other=os.open("/run/netns/"+relayns,os.O_RDONLY)
            pairs={}
            try:
                for port in (500,4500):
                    setns(other)
                    incoming=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
                    sockets.append(incoming)
                    incoming.bind((host_ip,port))
                    setns(own)
                    outgoing=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
                    sockets.append(outgoing)
                    outgoing.connect((MASTER,port))
                    pairs[port]=(incoming,outgoing)
                ready.set()
                peers={}
                while not stop.is_set():
                    readable,_,_=select.select(sockets,[],[],0.25)
                    for port,(incoming,outgoing) in pairs.items():
                        if incoming in readable:
                            payload,addr=incoming.recvfrom(65535)
                            if addr[0]==client_ip:
                                if port not in peers:
                                    peers[port]=addr
                                if peers[port]==addr:
                                    outgoing.send(payload)
                                    relay_counts[port][0]+=1
                        if outgoing in readable:
                            payload=outgoing.recv(65535)
                            if port in peers:
                                incoming.sendto(payload,peers[port])
                                relay_counts[port][1]+=1
            except Exception as exc:
                if not stop.is_set():
                    relay_errors.append(type(exc).__name__)
            finally:
                try:
                    setns(own)
                finally:
                    os.close(own)
                    os.close(other)
                    ready.set()
        relay=threading.Thread(target=relay_loop,daemon=True)
        relay.start()
        assert ready.wait(10) and not relay_errors,"private UDP relay unavailable"
        charon=next((str(p) for p in (Path("/usr/sbin/charon-systemd"),Path("/usr/lib/ipsec/charon-systemd"),Path("/usr/lib/ipsec/charon")) if p.is_file()),None)
        assert charon,"charon unavailable"
        ike=info["ike"]
        identity=str(ike["identifier"])
        username=str(ike["username"])
        password=str(ike["password"])
        assert re.fullmatch(r"[A-Za-z0-9_.:@+-]+",identity)
        assert re.fullmatch(r"[A-Za-z0-9_.@+-]+",username)
        assert re.fullmatch(r"[A-Za-z0-9_@+./=-]+",password)
        ike_dir=work/"ike"
        (ike_dir/"x509ca").mkdir(parents=True)
        (ike_dir/"x509ca"/"master-ca.pem").write_text(info["ca"])
        private_run=work/"ike-run"
        private_run.mkdir(mode=0o700)
        (private_run/"strongswan").mkdir(mode=0o700)
        uri="unix:///run/charon.vici"
        strong=work/"strongswan.conf"
        daemon_log=work/"charon-daemon.log"
        def daemon_section(section):
            return section+" {\n load_modular = yes\n filelog {\n qa {\n path = "+str(daemon_log)+"\n default = 1\n flush_line = yes\n }\n }\n plugins {\n include /etc/strongswan.d/charon/*.conf\n vici {\n load = yes\n socket = "+uri+"\n }\n resolve {\n load = no\n }\n tpm {\n load = no\n }\n stroke {\n load = no\n }\n }\n}\n"
        strong.write_text(daemon_section("charon")+daemon_section("charon-systemd"))
        env=dict(os.environ,STRONGSWAN_CONF=str(strong),SWANCTL_DIR=str(ike_dir))
        for key in ("NOTIFY_SOCKET","LISTEN_PID","LISTEN_FDS","LISTEN_FDNAMES","WATCHDOG_PID","WATCHDOG_USEC","INVOCATION_ID"):
            env.pop(key,None)
        ctl_env=dict(env)
        ctl_env.pop("STRONGSWAN_CONF",None)
        ctl_env["SWANCTL_DIR"]="/etc/swanctl"
        conf=ike_dir/"swanctl.conf"
        conf.write_text(f"""connections {{
 qa {{
 version = 2
 local_addrs = {client_ip}
 remote_addrs = {host_ip}
 vips = 0.0.0.0
 encap = yes
 mobike = no
 proposals = aes256-sha256-modp2048,aes128-sha256-modp2048
 local {{
 auth = eap-mschapv2
 id = {username}
 eap_id = {username}
 }}
 remote {{
 auth = pubkey
 id = {identity}
 }}
 children {{
 qa-child {{
 local_ts = dynamic
 remote_ts = {TARGET}/32
 esp_proposals = aes256-sha256,aes128-sha256
 }}
 }}
 }}
}}
secrets {{
 eap-qa {{
 id = {username}
 secret = "{password}"
 }}
}}
""")
        with (work/"charon.log").open("wb") as log:
            proc=subprocess.Popen(["ip","netns","exec",ns,"unshare","--mount","--propagation","private",
                "sh","-ec",'mount --bind "$2" /run; mount --bind "$3" /etc/swanctl; exec "$1"',"sh",charon,str(private_run),str(ike_dir)],
                stdout=log,stderr=subprocess.STDOUT,env=env)
        chosen=private_run/"charon.vici"
        def swan(*args,timeout=30,required=True):
            assert proc.poll() is None
            p=Path("/proc")/str(proc.pid)
            def same(a,b):
                return os.path.samestat(os.stat(a),os.stat(b))
            assert not same(p/"ns/mnt","/proc/self/ns/mnt")
            assert same(p/"ns/net",Path("/run/netns")/ns)
            assert same(p/"root/run",private_run) and not same(p/"root/run","/run")
            assert same(p/"root/etc/swanctl",ike_dir)
            assert chosen.is_socket() and same(p/"root/run/charon.vici",chosen)
            cmd=["nsenter","--target",str(proc.pid),"--mount","--net","--","swanctl",*args,"--uri",uri]
            result=subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,env=ctl_env,timeout=timeout)
            if required and result.returncode:
                raise RuntimeError("private swanctl failed: "+args[0])
            return result
        try:
            for _ in range(35):
                if proc.poll() is not None:
                    raise RuntimeError("private charon exited")
                if chosen.is_socket() and swan("--list-sas",timeout=5,required=False).returncode==0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("private charon readiness timeout")
            print("EXTERNAL_IKE_PRIVATE_DAEMON=PASS",flush=True)
            swan("--load-all","--noprompt","--file","/etc/swanctl/swanctl.conf",timeout=45)
            swan("--initiate","--child","qa-child",timeout=65)
            sas=swan("--list-sas").stdout
            assert "ESTABLISHED" in sas and "INSTALLED" in sas
            addresses=json.loads(inside("ip","-j","-4","addr","show").stdout)
            vip=[x["local"] for item in addresses for x in item.get("addr_info",[])
                 if x.get("scope")=="global" and x["local"]!=client_ip]
            assert len(vip)==1,"IKE virtual address missing"
            vip=vip[0]
            print("EXTERNAL_IKE_AUTHENTICATED_SA=PASS",flush=True)
        except Exception:
            text="\n".join(p.read_text(errors="replace")[-65536:] for p in (work/"charon.log",daemon_log) if p.is_file())
            categories={"AUTH":r"AUTHENTICATION_FAILED|authentication.*failed|no trusted",
                        "PROPOSAL":r"NO_PROPOSAL_CHOSEN|no proposal found",
                        "SOCKET":r"permission denied|address already in use|failed to bind",
                        "TIMEOUT":r"retransmit|giving up","CONFIG":r"syntax error|parse error|failed to load"}
            print("EXTERNAL_IKE_DIAGNOSTIC",",".join(k for k,v in categories.items() if re.search(v,text,re.I)) or "UNKNOWN",
                  "relay_tx_rx",relay_counts,"exit",proc.poll(),flush=True)
            raise
        def trace():
            p=inside("curl","--interface",vip,"--noproxy","*","-4","--proto","=https","-fsS",
                     "--connect-timeout","8","--max-time","15","https://"+TARGET+"/cdn-cgi/trace",
                     required=False,timeout=20)
            if p.returncode:
                return None
            return dict(row.split("=",1) for row in p.stdout.splitlines() if "=" in row).get("ip")
        print("EXTERNAL_IKE_PORTS",500,4500,flush=True)
        for _ in range(5):
            egress=trace()
            if egress==MASTER:
                break
            if egress:
                raise RuntimeError("unexpected egress IP: "+egress)
            time.sleep(2)
        else:
            print("EXTERNAL_IKE_RELAY_TX_RX",relay_counts,"errors",relay_errors,flush=True)
            raise RuntimeError("external HTTPS egress probe failed")
        print("EXTERNAL_IKE_HTTPS_EGRESS=PASS",egress,flush=True)
        before=remote("status")
        assert before and not before[2]
        for _ in range(8):
            assert trace()==MASTER,"HTTPS egress changed"
        for _ in range(50):
            row=remote("status")
            if row and row[1]-before[1]>=1024 and row[4]-before[4]>=1024 and row[5]==1 and row[1]==row[4]==row[6] and not row[2]:
                break
            time.sleep(2)
        else:
            print("EXTERNAL_IKE_ACCOUNT_DIAGNOSTIC",row,flush=True)
            raise RuntimeError("external accounting did not reconcile")
        print("EXTERNAL_IKE_ACCOUNTING=PASS",row,flush=True)
        assert all(all(v) for v in relay_counts.values()) and not relay_errors
        print("EXTERNAL_IKE_UDP_RELAY_TX_RX",relay_counts,flush=True)
        # IKE is accounted by periodic SA samples. Verify termination and
        # absence of active sessions, not unsupported durable final counters.
        swan("--terminate","--ike","qa",timeout=30)
        for _ in range(50):
            row=remote("status")
            if row and row[5]==0 and row[1]==row[4]==row[6] and not row[2]:
                break
            time.sleep(2)
        else:
            print("EXTERNAL_IKE_DISCONNECT_DIAGNOSTIC",row,flush=True)
            raise RuntimeError("IKE session not cleared")
        print("EXTERNAL_IKE_SESSION_CLEARED=PASS",row,flush=True)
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
        for udp in sockets:
            udp.close()
        if namespace:
            if run(["ip","netns","delete",ns],required=False).returncode:
                cleanup=False
        if relay_namespace:
            if run(["ip","netns","delete",relayns],required=False).returncode:
                cleanup=False
        if interface and run(["ip","link","show",link],required=False).returncode==0:
            if run(["ip","link","delete",link],required=False).returncode:
                cleanup=False
        if attempted:
            try:
                assert remote("retire")["retired"]
                print("EXTERNAL_TEST_CLIENT_RETIRED=PASS",flush=True)
            except Exception:
                cleanup=False
                print("MASTER_TEST_ACCOUNT_CLEANUP_REQUIRED",name,flush=True)
        run(ssh+["-O","exit",host],required=False)
        print("EXTERNAL_LAB_CLEANUP="+("PASS" if cleanup else "FAILED"),flush=True)
    if not success or not cleanup:
        raise SystemExit(1)
print("EXTERNAL_MASTER_IKEV2_QA=PASS")
print("EXTERNAL_REMOTE_NODE=NOT_TESTED")
print("IKEV2_DURABLE_FINAL_COUNTER=NOT_TESTED")
