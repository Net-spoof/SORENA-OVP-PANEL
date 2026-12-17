#!/usr/bin/env python3
"""External WG probe from the designated second lab, without host route/NAT changes.
WireGuard's UDP socket remains in the original network namespace when its
interface is moved into the disposable client namespace. Only the test HTTPS
destination is routed into the tunnel. Existing local VPN services are untouched.
"""
import configparser
import json
import os
import ipaddress
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import time

RELEASE="9f6291bf042cafe51b60f95fa39239351402d8ba"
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
        WHERE s.client_name=c.client_name AND (s.source_id='wireguard' OR s.source_id LIKE 'wireguard@%%')),
      (SELECT count(*) FROM active_sessions s WHERE s.client_name=c.client_name
        AND s.source_id='wireguard' AND s.last_seen>now()-interval '45 seconds'),
      (SELECT COALESCE(sum(delta_total),0) FROM traffic_totals_audit a
        WHERE a.client_name=c.client_name AND a.hourly_bucket IS NOT NULL)
      FROM clients c LEFT JOIN traffic_totals t USING(client_name) WHERE c.client_name=%s""",(name,))
    return [int(x) if hasattr(x,"as_tuple") else x for x in rows[0]] if rows else None
if action=="preflight":
    for unit in ("irangate-wireguard.service","irangate-pg-usage-tick.timer","irangate-pg-enforcer.timer","irangate-pg-sync-clients.timer"):
        subprocess.run(["systemctl","is-active","--quiet",unit],check=True)
    active=query("SELECT count(*) FROM active_sessions WHERE last_seen>now()-interval '45 seconds'")[0][0]
    if active:
        print("MASTER_QA_ACTIVE_SESSIONS="+str(active),file=sys.stderr)
        raise RuntimeError("Other active sessions present")
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    print(json.dumps({"ready":True}))
elif action=="create":
    assert not status() and not (Path("/opt/irangate/database/clients")/(name+".json")).exists()
    request("POST","/api/clients",{"name":name,"expiration_days":1,"traffic_limit_bytes":20000000,
                                  "connection_limit":1,"nodes":["local"],"wireguard_enabled":True})
    token=request("GET","/api/clients/"+name+"/subscription")["subscription_token"]
    config=request("GET","/sub/"+token+"/wireguard.conf",raw=True)
    subprocess.run(["systemctl","start","irangate-pg-sync-clients.service"],check=True,stdout=subprocess.DEVNULL,timeout=60)
    for _ in range(25):
        row=status()
        if row and row[0]==20000000 and row[1]==0 and not row[2]:
            break
        time.sleep(2)
    else:
        raise RuntimeError("test policy not ready")
    print(json.dumps({"config":config}))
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
link="sqw"+suffix
assert len(link)<=15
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
    interface=False
    success=False
    cleanup=True
    try:
        assert remote("preflight")["ready"]
        print("EXTERNAL_MASTER_PREFLIGHT=PASS",flush=True)
        attempted=True
        info=remote("create")
        print("EXTERNAL_TEST_CLIENT_CREATED",name,flush=True)
        c=configparser.ConfigParser(interpolation=None)
        c.optionxform=str
        c.read_string(info["config"])
        iface=c["Interface"];peer=c["Peer"]
        port=int(peer["Endpoint"].rsplit(":",1)[1])
        cfg=work/"client.conf"
        cfg.write_text("[Interface]\nPrivateKey = "+iface["PrivateKey"]+
            "\n[Peer]\nPublicKey = "+peer["PublicKey"]+
            ("\nPresharedKey = "+peer["PresharedKey"] if "PresharedKey" in peer else "")+
            "\nAllowedIPs = "+TARGET+"/32\nEndpoint = "+MASTER+":"+str(port)+"\n")
        run(["ip","netns","add",ns]);namespace=True
        run(["ip","link","add",link,"type","wireguard"]);interface=True
        run(["ip","link","set",link,"netns",ns]);interface=False
        def inside(*args,**kw):
            return run(["ip","netns","exec",ns,*args],**kw)
        inside("ip","link","set","lo","up")
        inside("wg","setconf",link,str(cfg))
        inside("ip","addr","add",iface["Address"].split(",")[0].strip(),"dev",link)
        inside("ip","link","set",link,"mtu","1280","up")
        inside("ip","route","add",TARGET+"/32","dev",link)
        assert not inside("ip","route","show","default").stdout.strip()
        def trace():
            p=inside("curl","--noproxy","*","-4","--proto","=https","-fsS",
                     "--connect-timeout","8","--max-time","15","https://"+TARGET+"/cdn-cgi/trace",
                     required=False,timeout=20)
            if p.returncode:
                return None
            return dict(row.split("=",1) for row in p.stdout.splitlines() if "=" in row).get("ip")
        print("EXTERNAL_WG_PORT",port,flush=True)
        for _ in range(5):
            egress=trace()
            if egress==MASTER:
                break
            if egress:
                raise RuntimeError("unexpected egress IP: "+egress)
            time.sleep(2)
        else:
            hs=inside("wg","show",link,"latest-handshakes").stdout.split()
            print("EXTERNAL_WG_HANDSHAKE_OBSERVED",bool(hs and hs[-1].isdigit() and int(hs[-1])>0),flush=True)
            raise RuntimeError("external HTTPS egress probe failed")
        print("EXTERNAL_WG_HTTPS_EGRESS=PASS",egress,flush=True)
        before=remote("status")
        assert before and not before[2]
        for _ in range(8):
            assert trace()==MASTER,"HTTPS egress changed"
        for _ in range(50):
            row=remote("status")
            if row and row[1]-before[1]>=1024 and row[4]-before[4]>=1024 and row[5]==1 and row[1]==row[6] and not row[2]:
                break
            time.sleep(2)
        else:
            print("EXTERNAL_WG_ACCOUNT_DIAGNOSTIC",row,flush=True)
            raise RuntimeError("external accounting did not reconcile")
        print("EXTERNAL_WG_ACCOUNTING=PASS",row,flush=True)
        success=True
    finally:
        if namespace:
            if run(["ip","netns","delete",ns],required=False).returncode:
                cleanup=False
        if interface:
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
print("EXTERNAL_MASTER_WIREGUARD_QA=PASS")
print("EXTERNAL_OPENVPN_IKEV2_AND_REMOTE_NODE=NOT_TESTED")
