#!/usr/bin/env python3
"""Lab-only real local-kernel VPN probe. Creates and retires one random account.
No package installation or external traffic. On the marked lab only, a
single temporary ICMP exception is scoped to the test WG peer and target.
An external client and remote-node probe remain separate release requirements.
"""
import configparser
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import shutil
import shlex
import signal
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

import psycopg2

REV=os.environ.get("SURENA_QA_REV","9f6291bf042cafe51b60f95fa39239351402d8ba")
assert re.fullmatch(r"[0-9a-f]{40}",REV)
assert os.geteuid()==0
assert os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
assert Path("/etc/surena-isolated-test").read_bytes()==Path("/etc/machine-id").read_bytes()
assert Path("/opt/surena-releases/CURRENT").read_text().strip()==REV
os.umask(0o077)

def run(*args,timeout=30,env=None,required=True):
    p=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=timeout,env=env)
    if required and p.returncode:
        # Never echo credential/config payloads from subprocesses.
        raise RuntimeError(f"command failed: {args[0]} (status {p.returncode})")
    return p

def wait(label,fn,seconds=100):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        if fn():
            print(label+"=PASS",flush=True)
            return
        time.sleep(2)
    raise RuntimeError(label+" did not pass within the observation window")

def stop_signal(signum,frame):
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM,stop_signal)
for cmd in ("ip","wg","openvpn","ping","swanctl","unshare","nsenter","mount","systemctl","iptables"):
    if not shutil.which(cmd):
        raise SystemExit("NOT_RUN: required local client binary missing: "+cmd)
charon=next((str(p) for p in (Path("/usr/sbin/charon-systemd"),Path("/usr/lib/ipsec/charon-systemd"),Path("/usr/lib/ipsec/charon")) if p.is_file()),None)
if charon is None:
    raise SystemExit("NOT_RUN: independent strongSwan client daemon unavailable")
ca=Path("/etc/swanctl/x509ca/irangate-ca-cert.pem")
assert ca.is_file(),"NOT_RUN: lab IKEv2 CA unavailable"
for unit in ("irangate-wireguard.service","irangate-pg-usage-tick.timer","irangate-pg-enforcer.timer","irangate-pg-sync-clients.timer","irangate-ikev2-stats.timer"):
    run("systemctl","is-active","--quiet",unit)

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
    try:
        with opener.open(req,timeout=120) as response:
            result=response.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"panel {method} {path.split('/')[1]} HTTP {e.code}") from None
    if raw:
        return result.decode()
    obj=json.loads(result)
    if obj.get("success") is not True:
        raise RuntimeError("panel API operation unsuccessful")
    return obj.get("data")

dsn=sync.DB_ENV_DATA["IRANGATE_DB_DSN"]
def query(sql,args=()):
    conn=psycopg2.connect(dsn,connect_timeout=5)
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            cur.execute(sql,args)
            return cur.fetchall()
    finally:
        conn.close()

assert query("SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND table_name='traffic_totals_audit' AND column_name='hourly_bucket'")==[(1,)]
# Do not run a mass test or disturb existing connected clients.
assert query("SELECT count(*) FROM active_sessions WHERE last_seen>now()-interval '45 seconds'")==[(0,)],"NOT_RUN: other live sessions present"
suffix=secrets.token_hex(4)
name="surenaqa"+suffix
assert not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
assert not query("SELECT 1 FROM clients WHERE client_name=%s",(name,))
quota=20_000_000
# Select a currently unused benchmark-only subnet. No public traffic needed.
routes=json.loads(run("ip","-j","route","show","table","all").stdout)
networks=[]
for row in routes:
    dst=row.get("dst","default")
    if dst=="default":
        continue
    try:
        networks.append(ipaddress.ip_network(dst,strict=False))
    except ValueError:
        pass
base=ipaddress.ip_network("198.18.0.0/15")
for _ in range(100):
    subnet=ipaddress.ip_network((int(base.network_address)+16*secrets.randbelow(base.num_addresses//16),28))
    if not any(n.version==4 and n.overlaps(subnet) for n in networks):
        break
else:
    raise SystemExit("NOT_RUN: no unused lab subnet")
target=str(subnet.network_address+14)
namespaces=[]
hostlinks=[]
procs={}
created=False
success=False
cleanup_ok=True
qa_rule=None
wg_server_iface=None
with tempfile.TemporaryDirectory(prefix="surena-live-qa-") as directory:
    work=Path(directory)
    nets={}
    def nsrun(kind,*args,**kw):
        return run("ip","netns","exec",nets[kind][0],*args,**kw)
    def launch(kind,key,args,env=None):
        log=(work/(key+".log")).open("wb")
        try:
            p=subprocess.Popen(["ip","netns","exec",nets[kind][0],*args],
                               stdout=log,stderr=subprocess.STDOUT,env=env)
        finally:
            log.close()
        procs[key]=p
        return p
    def halt(key):
        p=procs.pop(key,None)
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(8)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
    def state():
        rows=query("""SELECT c.traffic_limit_bytes,COALESCE(t.total_bytes,0),
            c.max_connections,c.is_blocked,c.block_reason
            FROM clients c LEFT JOIN traffic_totals t USING(client_name)
            WHERE c.client_name=%s""",(name,))
        return rows[0] if rows else None
    def sources():
        return {r[0] for r in query("""SELECT source_id FROM active_sessions
            WHERE client_name=%s AND last_seen>now()-interval '45 seconds'""",(name,))}
    def one_source(source):
        return sources()=={source} and query("""SELECT count(*) FROM active_sessions
            WHERE client_name=%s AND last_seen>now()-interval '45 seconds'""",(name,))==[(1,)]
    def ping(kind,count=3,interval=".2",size=1000,limit=8):
        args=["ping","-n","-q","-c",str(count),"-i",interval,"-W","1","-s",str(size)]
        if kind=="ike" and "ikevip" in nets:
            args+=["-I",nets["ikevip"]]
        return nsrun(kind,*args,target,required=False,timeout=limit).returncode==0
    def wg_handshake():
        rows=nsrun("wg","wg","show","qa0","latest-handshakes",required=False).stdout.splitlines()
        return any(len(row.split())==2 and row.split()[1].isdigit() and int(row.split()[1])>0 for row in rows)
    def diagnostics(kind):
        print("QA_DIAGNOSTIC",kind,"ACCOUNT",state(),"SOURCES",sorted(sources()),flush=True)
        if kind=="wg" and wg_server_iface:
            print("WG_HANDSHAKE_OBSERVED",wg_handshake(),flush=True)
            public=nsrun("wg","wg","show","qa0","public-key",required=False).stdout.strip()
            peers=run("wg","show",wg_server_iface,"peers",required=False).stdout.split()
            print("WG_SERVER_TEST_PEER_ATTACHED",bool(public and public in peers),flush=True)
            # Only numeric transfer counters for this peer, never its key.
            for row in run("wg","show",wg_server_iface,"transfer",required=False).stdout.splitlines():
                fields=row.split()
                if len(fields)==3 and fields[0]==public:
                    print("WG_SERVER_TEST_PEER_RX_TX",fields[1],fields[2],flush=True)
        route=nsrun(kind,"ip","route","get",target,required=False)
        print("QA_TARGET_ROUTE",route.stdout.strip(),flush=True)
    def observe(kind,source,prior,old=None):
        try:
            wait(kind.upper()+"_DATA_PLANE",lambda:ping(kind),seconds=65)
        except RuntimeError:
            diagnostics(kind)
            raise
        # Separate connection priority from actual billable traffic.
        wait(kind.upper()+"_SINGLE_SESSION",lambda:one_source(source),seconds=110)
        def source_bytes():
            return query("""SELECT COALESCE(sum(total_bytes),0)
                FROM traffic_sources WHERE client_name=%s
                AND (source_id=%s OR source_id LIKE %s)""",(name,source,source+"@%"))[0][0]
        before=state()[1]
        source_before=source_bytes()
        args=["ping","-n","-q","-c","160","-i",".025","-W","1","-s","1200"]
        if kind=="ike" and "ikevip" in nets:
            args+=["-I",nets["ikevip"]]
        sent=nsrun(kind,*args,target,required=False,timeout=15)
        received=re.search(r"(\d+) (?:packets )?received",sent.stdout)
        if not received or int(received.group(1))<100:
            diagnostics(kind)
            raise RuntimeError(kind+" traffic burst delivered fewer than 100 replies")
        def accounted():
            return state()[1]-before>=65536 and source_bytes()-source_before>=65536 and one_source(source)
        try:
            wait(kind.upper()+"_USAGE_AND_SINGLE_SESSION",accounted,seconds=110)
        except RuntimeError:
            print("PROTOCOL_USAGE_DIAGNOSTIC",kind,"total_delta",state()[1]-before,
                  "source_delta",source_bytes()-source_before,flush=True)
            diagnostics(kind)
            raise
        print("PROTOCOL_USAGE_DELTA",kind,"total",state()[1]-before,
              "source",source_bytes()-source_before,"replies",int(received.group(1)),flush=True)
        if old is not None:
            if any(ping(old,count=1,limit=4) for _ in range(3)):
                raise RuntimeError("older tunnel still passes traffic: "+old)
            if not ping(kind):
                raise RuntimeError("newest tunnel lost traffic after older probe")
            print(old.upper()+"_TO_"+kind.upper()+"_NEWEST_WINS=PASS")
        print("ACCOUNT",state(),"SOURCES",sorted(sources()),flush=True)
    def event_watermark():
        return query("SELECT COALESCE(max(id),0) FROM enforcement_events WHERE client_name=%s",(name,))[0][0]
    def verified_eviction(source,after=0):
        rows=query("""SELECT details FROM enforcement_events
            WHERE client_name=%s AND event_type='connection_kill'
              AND reason='connection_limit' AND id>%s ORDER BY id""",(name,after))
        return any(isinstance(row[0],dict) and
                   any(item.get("source_id")==source and item.get("ok") is True
                       for item in row[0].get("killed",[])) for row in rows)
    def setup_ns(kind,i):
        ns="sqa"+suffix+str(i)
        link="sqh"+suffix+str(i)
        host=str(subnet.network_address+4*i+1)
        client=str(subnet.network_address+4*i+2)
        run("ip","netns","add",ns)
        namespaces.append(ns)
        run("ip","link","add",link,"type","veth","peer","name","sqc"+suffix+str(i))
        hostlinks.append(link)
        run("ip","link","set","sqc"+suffix+str(i),"netns",ns)
        nets[kind]=(ns,host,client)
        run("ip","addr","add",host+"/30","dev",link)
        run("ip","link","set",link,"up")
        nsrun(kind,"ip","link","set","lo","up")
        nsrun(kind,"ip","link","set","sqc"+suffix+str(i),"name","underlay")
        nsrun(kind,"ip","addr","add",client+"/30","dev","underlay")
        nsrun(kind,"ip","link","set","underlay","up")
    try:
        # Reserve the unique account before creation so partial creation is
        # also retired if the API reports an error.
        created=True
        info=request("POST","/api/clients",{"name":name,"expiration_days":1,
            "traffic_limit_bytes":quota,"connection_limit":1,"nodes":["local"],
            "wireguard_enabled":True})
        ike=info.get("ikev2",{})
        if not ike.get("enabled"):
            raise RuntimeError("IKEv2 provisioning failed")
        print("TEST_CLIENT_CREATED",name,flush=True)
        token=request("GET","/api/clients/"+name+"/subscription")["subscription_token"]
        wgtext=request("GET","/sub/"+token+"/wireguard.conf",raw=True)
        ovtext=request("GET","/sub/"+token+"/download",raw=True)
        run("systemctl","start","irangate-pg-sync-clients.service",timeout=60)
        wait("POLICY_READY",lambda:state() is not None and state()[0]==quota and state()[2]==1 and not state()[3])
        initial=state()[1]
        assert initial==0,"new test account has unexpected prior usage"
        for i,k in enumerate(("wg","ovpn","ike")):
            setup_ns(k,i)
        run("ip","addr","add",target+"/32","dev",hostlinks[0])

        # WireGuard: retain real keys and peer, use only a test destination
        # and a local underlay endpoint. No wg-quick hooks or DNS edits.
        c=configparser.ConfigParser(interpolation=None)
        c.optionxform=str
        c.read_string(wgtext)
        iface=c["Interface"];peer=c["Peer"]
        port=int(peer["Endpoint"].rsplit(":",1)[1])
        cfg=work/"wg.conf"
        cfg.write_text("[Interface]\nPrivateKey = "+iface["PrivateKey"]+
            "\n[Peer]\nPublicKey = "+peer["PublicKey"]+
            ("\nPresharedKey = "+peer["PresharedKey"] if "PresharedKey" in peer else "")+
            "\nAllowedIPs = "+target+"/32\nEndpoint = "+nets["wg"][1]+":"+str(port)+"\n")
        nsrun("wg","ip","link","add","qa0","type","wireguard")
        nsrun("wg","wg","setconf","qa0",str(cfg))
        address=iface["Address"].split(",")[0].strip()
        nsrun("wg","ip","addr","add",address,"dev","qa0")
        nsrun("wg","ip","link","set","qa0","up")
        nsrun("wg","ip","route","add",target+"/32","dev","qa0")
        matches=[i for i in run("wg","show","interfaces").stdout.split()
                 if run("wg","show",i,"public-key").stdout.strip()==peer["PublicKey"].strip()]
        assert len(matches)==1,"could not identify the exact server WireGuard interface"
        wg_server_iface=matches[0]
        # The production policy deliberately rejects ordinary traffic from
        # WG to host services. First prove an authenticated tunnel without
        # changing that policy, then allow only this lab ICMP echo request.
        def handshake_probe():
            ping("wg",count=1,limit=4)
            return wg_handshake()
        try:
            wait("WG_AUTHENTICATED_HANDSHAKE",handshake_probe,45)
        except RuntimeError:
            diagnostics("wg")
            raise
        if not ping("wg"):
            chain=[shlex.split(l) for l in run("iptables","-w","5","-t","filter","-S","INPUT").stdout.splitlines()
                   if l.startswith("-A INPUT ")]
            generic=["-A","INPUT","-i",wg_server_iface,"-j","DROP"]
            positions=[i for i,row in enumerate(chain,1) if row==generic]
            if len(positions)!=1:
                diagnostics("wg")
                raise RuntimeError("QA host ICMP blocked; expected WG host-access rule not uniquely found")
            # Insert before the known generic drop, not before earlier
            # rules. Do not edit the existing production policy.
            candidate=["-i",wg_server_iface,"-s",str(ipaddress.ip_interface(address).ip)+"/32",
                       "-d",target+"/32","-p","icmp","--icmp-type","echo-request",
                       "-m","comment","--comment","surena-live-qa-"+suffix,"-j","ACCEPT"]
            qa_rule=candidate
            run("iptables","-w","5","-t","filter","-I","INPUT",str(positions[0]),*qa_rule)
            print("WG_LAB_SCOPED_ICMP_EXCEPTION_ADDED",flush=True)
        observe("wg","wireguard",initial)

        # OpenVPN: preserve actual certificates, pin remote to lab underlay,
        # ignore pushed routes and never execute profile hooks.
        prior=state()[1]
        pattern=r"(?m)^remote[ \t]+\S+([ \t]+\d+[^\r\n]*)$"
        ovtext,n=re.subn(pattern,lambda m:"remote "+nets["ovpn"][1]+m.group(1),ovtext)
        assert n==1,"unexpected OpenVPN remote layout"
        profile=work/"client.ovpn"
        profile.write_text(ovtext)
        def start_ovpn():
            halt("ovpn")
            return launch("ovpn","ovpn",["openvpn","--config",str(profile),
                "--dev","qa0","--dev-type","tun","--route-nopull","--script-security","1",
                "--connect-retry-max","1","--remap-usr1","SIGTERM"])
        first_switch=event_watermark()
        p=start_ovpn()
        def ovpn_diagnostics():
            # Print only recognized diagnostic categories, not profile,
            # credential material, certificate details or arbitrary logs.
            log=(work/"ovpn.log").read_text(errors="replace")[-65536:]
            patterns={
                "DEVICE_TYPE":r"dev-type|cannot infer TUN/TAP|must define TUN/TAP",
                "OPTIONS":r"Options error|Unrecognized option|missing or extra parameter",
                "TUN":r"Cannot open TUN/TAP|ioctl TUNSETIFF|Cannot ioctl|Operation not permitted",
                "CIPHER":r"no shared cipher|cipher negotiation|failed to negotiate cipher|unsupported cipher",
                "TLS":r"TLS Error|TLS handshake failed|VERIFY ERROR|certificate verification failed",
                "AUTH":r"AUTH_FAILED|authentication failed",
                "CONNECT":r"Connection refused|Connection timed out|Network is unreachable|Connection reset|TCP/UDP: Socket",
                "INIT":r"Initialization Sequence Completed",
                "FATAL":r"Exiting due to fatal error",
            }
            print("OPENVPN_EXIT_CODE",p.poll(),flush=True)
            print("OPENVPN_DIAGNOSTIC",",".join(k for k,v in patterns.items() if re.search(v,log,re.I)) or "UNKNOWN",flush=True)
            # OpenVPN's recognized error lines may contain paths or
            # credentials. Retain the complete log locally with mode 0600.
            destination=Path("/root")/("surena-qa-"+suffix+"-openvpn.log")
            fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,"w") as out:
                out.write(log)
            print("OPENVPN_PRIVATE_DIAGNOSTIC_LOG",str(destination),flush=True)
        def ov_ready():
            if p.poll() is not None:
                raise RuntimeError("OpenVPN client exited before connection")
            return nsrun("ovpn","ip","-4","addr","show","dev","qa0",required=False).returncode==0 and "inet " in nsrun("ovpn","ip","-4","addr","show","dev","qa0",required=False).stdout
        try:
            wait("OPENVPN_TUN_READY",ov_ready,55)
        except RuntimeError:
            ovpn_diagnostics()
            raise
        nsrun("ovpn","ip","route","replace",target+"/32","dev","qa0")
        observe("ovpn","local",prior,"wg")
        assert verified_eviction("wireguard",first_switch),"no successful WG connection-limit eviction event"
        # Stop ONLY the evicted lab client's interface, after proving the
        # server actually evicted it. A queued WG handshake can otherwise
        # reconnect after the 30s hold and legitimately evict the new SA.
        nsrun("wg","ip","link","set","qa0","down")
        print("EVICTED_WG_CLIENT_QUIESCED=PASS",flush=True)

        # IKEv2: separate daemon, network namespace, private /run and VICI
        # socket; use only the lab CA, never skip server identity validation.
        prior=state()[1]
        second_switch=event_watermark()
        identity=str(ike["identifier"])
        username=str(ike["username"])
        password=str(ike["password"])
        if not re.fullmatch(r"[A-Za-z0-9_.:@+-]+",identity) or not re.fullmatch(r"[A-Za-z0-9_.@+-]+",username):
            raise RuntimeError("unsupported IKEv2 identity format")
        if not re.fullmatch(r"[A-Za-z0-9_@+./=-]+",password):
            raise RuntimeError("unsupported IKEv2 credential format")
        ike_dir=work/"ike"
        (ike_dir/"x509ca").mkdir(parents=True)
        shutil.copyfile(ca,ike_dir/"x509ca"/ca.name)
        # A bind-mounted, private runtime directory is visible to the
        # controller outside the daemon mount namespace. Even if a distro
        # ignores the explicit socket option, its default socket remains
        # private and can be found here, never in the host's real /run.
        private_run=work/"ike-run"
        private_run.mkdir(mode=0o700)
        (private_run/"strongswan").mkdir(mode=0o700)
        uri="unix:///run/charon.vici"
        strong=work/"strongswan.conf"
        daemon_log=work/"charon-daemon.log"
        def daemon_section(section):
            return section+" {\n load_modular = yes\n filelog {\n qa {\n path = "+str(daemon_log)+\
                "\n default = 1\n flush_line = yes\n }\n }\n plugins {\n include /etc/strongswan.d/charon/*.conf\n vici {\n load = yes\n socket = "+uri+\
                "\n }\n resolve {\n load = no\n }\n tpm {\n load = no\n }\n stroke {\n load = no\n }\n }\n}\n"
        strong.write_text(daemon_section("charon")+daemon_section("charon-systemd"))
        env=dict(os.environ,STRONGSWAN_CONF=str(strong),SWANCTL_DIR=str(ike_dir))
        for key in ("NOTIFY_SOCKET","LISTEN_PID","LISTEN_FDS","LISTEN_FDNAMES","WATCHDOG_PID","WATCHDOG_USEC","INVOCATION_ID"):
            env.pop(key,None)
        # swanctl uses its normal distro configuration, with an explicit
        # private socket URI for every command, and private credentials.
        ctl_env=dict(env)
        ctl_env.pop("STRONGSWAN_CONF",None)
        ctl_env["SWANCTL_DIR"]="/etc/swanctl"
        socket_paths=[private_run/"charon.vici"]
        chosen_socket=None
        vici_error=""

        conf=ike_dir/"swanctl.conf"
        conf.write_text(f"""connections {{
 qa {{
 version = 2
 local_addrs = {nets['ike'][2]}
 remote_addrs = {nets['ike'][1]}
 vips = 0.0.0.0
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
 remote_ts = {target}/32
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
        # No default route. A narrow underlay route lets kernel-netlink
        # resolve the protected selector; verify a negotiated SA separately.
        nsrun("ike","ip","route","add",target+"/32","via",nets["ike"][1])
        # Prevent a plaintext fallback through the lab underlay if the IPsec
        # policy is absent. This rule lives only inside the disposable client.
        nsrun("ike","iptables","-w","5","-I","OUTPUT","1","-d",target+"/32",
              "-m","policy","--dir","out","--pol","none","-j","REJECT")
        print("IKE_PLAINTEXT_FALLBACK_DENIED=PASS",flush=True)
        ike_proc=launch("ike","charon",["unshare","--mount","--propagation","private",
            "sh","-ec",'mount --bind "$2" /run; mount --bind "$3" /etc/swanctl; echo QA_PRIVATE_RUN_MOUNTED; exec "$1"',"sh",charon,str(private_run),str(ike_dir)],env=env)
        print("IKEV2_CLIENT_DAEMON",Path(charon).name,flush=True)
        def ike_diagnostics():
            logs=[]
            for item in (work/"charon.log",daemon_log):
                if item.is_file():
                    logs.append(item.read_text(errors="replace")[-65536:])
            log="\n".join(logs)
            categories={
                "MOUNT":r"mount:|unshare:|permission denied",
                "PRIVATE_RUN":r"QA_PRIVATE_RUN_MOUNTED",
                "PID":r"already running|pid file",
                "CONFIG":r"syntax error|parse error|parsing.*failed|invalid configuration",
                "PLUGIN":r"critical plugin feature|plugin.*failed|failed to load|unmet dependency",
                "SOCKET":r"address already in use|unable to bind|failed to bind|opening socket|socket.*failed",
                "KERNEL":r"kernel-netlink.*failed|netlink.*failed|operation not permitted",
                "STARTUP":r"Starting IKE charon daemon|Starting charon-systemd",
                "AUTH":r"AUTHENTICATION_FAILED|authentication.*failed|no trusted.*public key",
            }
            print("IKEV2_DAEMON_EXIT_CODE",ike_proc.poll(),flush=True)
            print("IKEV2_PRIVATE_SOCKET_CANDIDATES",[(str(x),x.is_socket()) for x in socket_paths],flush=True)
            print("IKEV2_VICI_ERROR_CATEGORY",vici_error,flush=True)
            if ike_proc.poll() is None:
                try:
                    print("IKEV2_DAEMON_SECURITY_PROFILE",(Path("/proc")/str(ike_proc.pid)/"attr/current").read_text().strip(),flush=True)
                except OSError:
                    pass
            print("IKEV2_DIAGNOSTIC",",".join(k for k,v in categories.items() if re.search(v,log,re.I)) or "UNKNOWN",flush=True)
            destination=Path("/root")/("surena-qa-"+suffix+"-ikev2.log")
            fd=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,"w") as out:
                out.write(log)
            print("IKEV2_PRIVATE_DIAGNOSTIC_LOG",str(destination),flush=True)
        def swan(*args,**kw):
            # Use the normal distribution socket path inside the client's
            # mount namespace, without changing AppArmor or host permissions.
            # Never connect until the private mounts and namespace identities
            # are positively verified, including the actual socket inode.
            assert ike_proc.poll() is None
            proc=Path("/proc")/str(ike_proc.pid)
            def same(a,b):
                return os.path.samestat(os.stat(a),os.stat(b))
            assert not same(proc/"ns/mnt","/proc/self/ns/mnt")
            assert same(proc/"ns/net",Path("/run/netns")/nets["ike"][0])
            assert same(proc/"root/run",private_run)
            assert not same(proc/"root/run","/run")
            assert same(proc/"root/etc/swanctl",ike_dir)
            assert chosen_socket is not None and chosen_socket.is_socket()
            assert same(proc/"root/run/charon.vici",chosen_socket)
            return run("nsenter","--target",str(ike_proc.pid),"--mount","--net","--",
                       "swanctl",*args,"--uri",uri,env=ctl_env,**kw)
        def vici_ready():
            global chosen_socket,vici_error
            if ike_proc.poll() is not None:
                raise RuntimeError("independent IKEv2 daemon exited")
            for candidate in socket_paths:
                if not candidate.is_socket():
                    continue
                chosen_socket=candidate
                result=swan("--list-sas",required=False,timeout=5)
                if result.returncode==0:
                    print("IKEV2_PRIVATE_VICI_SOCKET",str(chosen_socket),flush=True)
                    return True
                err=result.stderr.lower()
                vici_error=next((k for k in ("permission denied","connection refused","no such file","invalid","unknown option","failed","error") if k in err),"UNCLASSIFIED")
                chosen_socket=None
            return False
        def ike_start(required=True):
            return swan("--initiate","--child","qa-child",timeout=55,required=required)
        try:
            wait("IKEV2_PRIVATE_DAEMON",vici_ready,35)
            swan("--load-all","--noprompt","--file","/etc/swanctl/swanctl.conf",timeout=45)
            ike_start()
        except (RuntimeError,subprocess.TimeoutExpired):
            ike_diagnostics()
            raise
        def refresh_ike_vip():
            addresses=json.loads(nsrun("ike","ip","-j","-4","addr","show").stdout)
            vip=[x["local"] for item in addresses for x in item.get("addr_info",[])
                 if x.get("scope")=="global" and x["local"]!=nets["ike"][2]]
            assert len(vip)==1,"IKEv2 virtual IP not assigned"
            nets["ikevip"]=vip[0]
            sas=swan("--list-sas").stdout
            assert "ESTABLISHED" in sas and "INSTALLED" in sas,"IKEv2 child SA not installed"
        refresh_ike_vip()
        observe("ike","ikev2",prior,"ovpn")
        assert verified_eviction("local",second_switch),"no successful OpenVPN connection-limit eviction event"
        halt("ovpn")
        print("EVICTED_OVPN_CLIENT_QUIESCED=PASS",flush=True)

        # Cover the remaining directed pairs with a new successful eviction
        # event for every transition. Old clients are stopped only after
        # server-side eviction, never to manufacture a successful result.
        protocol_sources={"wg":"wireguard","ovpn":"local","ike":"ikev2"}
        def start_again(kind):
            if kind=="wg":
                nsrun("wg","ip","link","set","qa0","up")
                nsrun("wg","ip","route","replace",target+"/32","dev","qa0")
            elif kind=="ovpn":
                process=start_ovpn()
                def ready():
                    if process.poll() is not None:
                        raise RuntimeError("OpenVPN reconnect exited")
                    return "inet " in nsrun("ovpn","ip","-4","addr","show","dev","qa0",required=False).stdout
                wait("OPENVPN_RECONNECT_TUN",ready,55)
                nsrun("ovpn","ip","route","replace",target+"/32","dev","qa0")
            else:
                assert "ESTABLISHED" not in swan("--list-sas").stdout
                ike_start()
                refresh_ike_vip()
        def quiesce(kind):
            if kind=="wg":
                nsrun("wg","ip","link","set","qa0","down")
            elif kind=="ovpn":
                halt("ovpn")
            else:
                wait("EVICTED_IKE_SA_GONE",lambda:"ESTABLISHED" not in swan("--list-sas").stdout,35)
        pairs={("wg","ovpn"),("ovpn","ike")}
        old="ike"
        for new in ("wg","ike","ovpn","wg","ike"):
            assert one_source(protocol_sources[old]),"previous winner missing before transition"
            before_event=event_watermark()
            before_usage=state()[1]
            print("PAIR_TEST",old,"->",new,flush=True)
            start_again(new)
            observe(new,protocol_sources[new],before_usage,old)
            assert verified_eviction(protocol_sources[old],before_event),"fresh successful eviction not recorded"
            quiesce(old)
            pairs.add((old,new))
            old=new
        assert pairs=={(a,b) for a in protocol_sources for b in protocol_sources if a!=b}
        print("ALL_SIX_DIRECTED_PROTOCOL_PAIRS=PASS",flush=True)

        # Cross the real account quota with bounded ICMP traffic on the
        # remaining tunnel. No synthetic SQL usage or forced block.
        print("QUOTA_TRAFFIC_START",flush=True)
        # A long ping can outlive its expected packet interval after the
        # server revokes the SA. Use an iputils deadline per burst and
        # inspect the real accounting state between bursts. A timeout is
        # diagnostic, never evidence of a quota block.
        def quota_blocked():
            row=state()
            return row is not None and row[1]>=quota and row[3] and row[4]=="traffic_limit"
        deadline=time.monotonic()+360
        for burst in range(1,31):
            row=state()
            if quota_blocked() or row[1]>=quota:
                break
            if row[3]:
                raise RuntimeError("unexpected account block reason: "+str(row[4]))
            if time.monotonic()>=deadline:
                break
            args=["ping","-n","-q","-c","1000","-i",".01","-w","12","-W","1",
                  "-s","1200","-I",nets["ikevip"],target]
            try:
                result=nsrun("ike",*args,required=False,timeout=18)
                received=re.search(r"(\d+) (?:packets )?received",result.stdout)
                replies=int(received.group(1)) if received else None
                print("QUOTA_BURST",burst,"replies",replies,"exit",result.returncode,
                      "used",state()[1],"limit",quota,flush=True)
            except subprocess.TimeoutExpired:
                print("QUOTA_BURST_TIMEOUT",burst,"ACCOUNT",state(),flush=True)
            if quota_blocked() or state()[1]>=quota:
                break
            # Give regular accounting and enforcement time to observe the
            # final counters, including when a tunnel stops mid-burst.
            time.sleep(2)
        try:
            wait("AGGREGATE_QUOTA_BLOCK",quota_blocked,seconds=120)
        except RuntimeError:
            print("QUOTA_FINAL_ACCOUNT",state(),"SOURCES",sorted(sources()),flush=True)
            print("QUOTA_FAILURE_EVENTS",query("""SELECT event_type,reason,
                details->'killed' FROM enforcement_events
                WHERE client_name=%s ORDER BY id""",(name,)),flush=True)
            raise
        print("QUOTA_BLOCK_ACCOUNT",state(),flush=True)
        def all_backends_blocked():
            rows=query("""SELECT blocked,reason,details->'block_results'
                FROM quota_blocks WHERE client_name=%s""",(name,))
            if not rows or rows[0][:2]!=(True,"traffic_limit"):
                return False
            details=rows[0][2]
            if not isinstance(details,dict):
                return False
            return (details.get("local") is True
                    and (details.get("wireguard") or {}).get("ok") is True
                    and (details.get("ikev2") or {}).get("ok") is True)
        wait("QUOTA_ALL_LOCAL_BACKENDS_ACK",all_backends_blocked,seconds=120)
        wait("NO_ACTIVE_SESSIONS_AFTER_QUOTA",lambda:not sources(),seconds=100)
        if any(ping("ike",count=1,limit=4) for _ in range(3)):
            raise RuntimeError("blocked IKEv2 account still passes traffic")
        # Reactivate the quiesced client only AFTER the quota block is
        # independently verified. Do not mistake a down link for denial.
        nsrun("wg","ip","link","set","qa0","up")
        nsrun("wg","ip","route","replace",target+"/32","dev","qa0")
        if any(ping("wg",count=1,limit=4) for _ in range(3)):
            raise RuntimeError("blocked WireGuard account still passes traffic")
        # A prior connection-limit kick can also stop WG traffic, so
        # require an actual quota-block acknowledgement and peer removal.
        public=nsrun("wg","wg","show","qa0","public-key").stdout.strip()
        assert public and public not in run("wg","show",wg_server_iface,"peers").stdout.split()
        assert (Path("/etc/openvpn/blocked-clients")/name).is_file()
        print("QUOTA_LOCAL_PEER_AND_BLOCK_MARKER=PASS",flush=True)
        # Attempt actual new connections after quota block.
        halt("ovpn")
        p=start_ovpn()
        time.sleep(12)
        nsrun("ovpn","ip","route","replace",target+"/32","dev","qa0",required=False)
        if any(ping("ovpn",count=1,limit=4) for _ in range(3)):
            raise RuntimeError("blocked OpenVPN account reconnected")
        if not one_source("ikev2") and "ESTABLISHED" in swan("--list-sas").stdout:
            raise RuntimeError("blocked IKEv2 SA remains established")
        result=ike_start(required=False)
        if result.returncode==0 or "ESTABLISHED" in swan("--list-sas").stdout:
            raise RuntimeError("blocked IKEv2 account reauthenticated")
        print("QUOTA_RECONNECT_PROBES_DENIED=PASS")
        # The quota action itself sets a 30s hold. Exercise repeated real
        # traffic attempts well beyond that interval, across normal ticks.
        # The test must not pass merely because of a temporary cooldown.
        hold_check_until=time.monotonic()+75
        attempts=0
        while time.monotonic()<hold_check_until:
            if ping("wg",count=1,limit=4):
                raise RuntimeError("WG traffic resumed after quota block")
            assert quota_blocked(),"quota block disappeared"
            assert public not in run("wg","show",wg_server_iface,"peers").stdout.split(),"blocked WG peer reattached"
            if ping("ovpn",count=1,limit=4):
                raise RuntimeError("OpenVPN traffic resumed after quota block")
            if "ESTABLISHED" in swan("--list-sas").stdout:
                raise RuntimeError("IKEv2 SA reestablished after quota block")
            unexpected=sources()
            if unexpected:
                print("BUG_SOURCE",sorted(unexpected),flush=True)
                print("BUG_ACCOUNT",state(),flush=True)
                print("BUG_ACTIVE_SESSIONS",query(
                    "SELECT source_id,last_seen,connected_since FROM active_sessions WHERE client_name=%s",(name,)),flush=True)
                diagnostics("wg")
                raise AssertionError("blocked account obtained a fresh session")
            attempts+=1
            time.sleep(3)
        print("WG_RECONNECT_AFTER_SESSION_HOLD_EXPIRY=PASS",attempts,flush=True)
        print("OPENVPN_IKEV2_DENIAL_DURING_HOLD_EXPIRY=PASS",attempts,flush=True)
        audit=query("""SELECT COALESCE(sum(delta_total),0),
            COALESCE(sum(hourly_event_count),0)
            FROM traffic_totals_audit
            WHERE client_name=%s AND hourly_bucket IS NOT NULL""",(name,))[0]
        assert audit[0]==state()[1]-initial and audit[1]>0,(audit,state())
        print("LIVE_HOURLY_AUDIT_EXACT=PASS",audit,flush=True)
        success=True
    finally:
        if qa_rule is not None:
            base=("iptables","-w","5","-t","filter")
            present=run(*base,"-C","INPUT",*qa_rule,required=False)
            if present.returncode==0:
                deleted=run(*base,"-D","INPUT",*qa_rule,required=False)
                if deleted.returncode!=0 or run(*base,"-C","INPUT",*qa_rule,required=False).returncode!=1:
                    cleanup_ok=False
                    print("WG_LAB_ICMP_EXCEPTION_CLEANUP_FAILED",suffix,flush=True)
                else:
                    print("WG_LAB_ICMP_EXCEPTION_REMOVED=PASS",flush=True)
            elif present.returncode!=1:
                cleanup_ok=False
                print("WG_LAB_ICMP_EXCEPTION_CHECK_FAILED",suffix,flush=True)
        for key in list(procs):
            halt(key)
        for ns in reversed(namespaces):
            if run("ip","netns","delete",ns,required=False).returncode:
                cleanup_ok=False
        for link in reversed(hostlinks):
            if run("ip","link","show",link,required=False).returncode==0:
                if run("ip","link","delete",link,required=False).returncode:
                    cleanup_ok=False
        if created:
            try:
                request("DELETE","/api/clients/"+name)
                wait("TEST_CLIENT_RETIRED",lambda:state() is not None and state()[4]=="deleted",seconds=30)
            except Exception:
                cleanup_ok=False
                print("CLEANUP_REQUIRED_FOR_TEST_ACCOUNT",name,flush=True)
        print("LOCAL_LAB_CLEANUP="+("PASS" if cleanup_ok else "FAILED"),flush=True)
if not success or not cleanup_ok:
    raise SystemExit(1)
print("LOCAL_THREE_PROTOCOL_LIVE_QA=PASS")
print("EXTERNAL_CLIENT_AND_REMOTE_NODE_PROBE=NOT_TESTED")
print("PRODUCTION_FORWARDING_POLICY_PROBE=NOT_TESTED")
