#!/usr/bin/env python3
"""Exercise embedded capture export without running its HTTP server."""
import ast,hashlib,heapq,ipaddress,json,os,re,stat,tempfile,time,fcntl
from datetime import datetime,timezone
from pathlib import Path
src=(Path(__file__).resolve().parents[1]/"node/install-node.sh").read_text()
code=src.split("<<'CONTROL_PY_EOF'\n",1)[1].split("\nCONTROL_PY_EOF\n",1)[0]
compile(code,"node_control_server.py","exec")
wanted={"clean_name","capture_json","verified_capture_final","capture_final_page","capture_ack","fsync_dir","verified_capture_live","main_lab_receipt","main_lab_ack_batch","capture_lab_archive"}
ns=dict(hashlib=hashlib,heapq=heapq,ipaddress=ipaddress,json=json,os=os,re=re,
        stat=stat,time=time,datetime=datetime,FINAL_CAPTURE_LIMIT=128,fcntl=fcntl,tempfile=tempfile,Path=Path)
funcs=[n for n in ast.parse(code).body if isinstance(n,ast.FunctionDef) and n.name in wanted]
assert {n.name for n in funcs}==wanted
exec(compile(ast.Module(body=funcs,type_ignores=[]),"capture","exec"),ns)
page=ns["capture_final_page"]
def reject(fn):
    try:fn()
    except (OSError,ValueError,KeyError,TypeError):return
    raise AssertionError("invalid event accepted")
with tempfile.TemporaryDirectory() as d:
    root=Path(d)
    for sub in ("starts","finals","done"):(root/sub).mkdir()
    reject(lambda:page(root))
    (root/"capture-only").touch()
    epoch=int(time.time())
    def fixture(token,rx,tx):
        name="alice";vip="10.88.0.2";endpoint="192.0.2.1:1234"
        identity=["/etc/openvpn/openvpn-status.log",name,epoch,vip]
        alias=hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest()
        start=dict(token=token,identity=identity,alias=alias,endpoint=endpoint,closed=True)
        row=dict(final_accounting_id=token,client_name=name,status_file=identity[0],
                 connected_since=datetime.fromtimestamp(epoch,timezone.utc).isoformat(),
                 virtual_ip=vip,real_address=endpoint,connected=False,counter_kind="openvpn_session",
                 schema_version=6,current_received=rx,current_sent=tx,current_total=rx+tx)
        path=root/"finals"/(token+".json")
        (root/"starts"/("token-"+token+".json")).write_text(json.dumps(start))
        path.write_text(json.dumps(row))
        return path,row
    a,b="a"*32,"b"*32
    path,row=fixture(a,128848,128855)
    fixture(b,10,20)
    p=page(root,limit=1)
    assert p["events"][0]["total_bytes"]==257703 and p["next_after"]==a
    assert page(root,limit=1)==p
    assert page(root,after=a,limit=1)["events"][0]["event_id"]==b
    assert page(root,after=b)["events"]==[]
    assert len(list((root/"finals").glob("*.json")))==2 and not list((root/"done").iterdir())
    reject(lambda:page(root,after="../x"))
    reject(lambda:page(root,limit=129))
    path.write_text(json.dumps(dict(row,current_total=1)))
    reject(lambda:page(root))
    path.write_text(json.dumps(dict(row,connected=True)))
    reject(lambda:page(root))
    path.unlink();path.symlink_to(root/"finals"/(b+".json"))
    reject(lambda:page(root))
    path.unlink()
    token="c"*32
    path,row=fixture(token,100,200)
    name="surenaext123456abcdef"
    row["client_name"]=name
    path.write_text(json.dumps(row))
    startpath=root/"starts"/("token-"+token+".json")
    start=json.loads(startpath.read_text())
    start["identity"][1]=name
    start["alias"]=hashlib.sha256(json.dumps(start["identity"],separators=(",",":")).encode()).hexdigest()
    startpath.write_text(json.dumps(start))
    event=ns["verified_capture_final"](root,token)
    reject(lambda:ns["capture_ack"](root,event))
    (root/"lab-ack-enabled").touch()
    reject(lambda:ns["capture_ack"](root,dict(event,total_bytes=301)))
    assert path.exists()
    assert ns["capture_ack"](root,event)["already_acknowledged"] is False
    assert not path.exists()
    assert ns["capture_ack"](root,event)["already_acknowledged"] is True
    assert json.loads((root/"done"/token).read_text())["raw_final"]==row
    reject(lambda:ns["capture_ack"](root,dict(event,total_bytes=301)))
    # Interrupted cleanup after durable marker publication.
    path.write_text(json.dumps(row))
    assert ns["capture_ack"](root,event)["already_acknowledged"] is True
    assert not path.exists()
    # Main-DB receipts must never mistake old shadow acknowledgements for
    # a real committed master ledger.
    reject(lambda:ns["main_lab_receipt"](root,token))
    reject(lambda:ns["capture_ack"](root,event,"main-lab-ack-v1"))
    new="d"*32
    path,row=fixture(new,300,400)
    row["client_name"]=name
    path.write_text(json.dumps(row))
    startpath=root/"starts"/("token-"+new+".json")
    start=json.loads(startpath.read_text())
    start["identity"][1]=name
    start["alias"]=hashlib.sha256(json.dumps(start["identity"],separators=(",",":")).encode()).hexdigest()
    startpath.write_text(json.dumps(start))
    event2=ns["verified_capture_final"](root,new)
    batch=ns["main_lab_ack_batch"](root,[event2])
    assert len(batch["accepted"])==1 and not batch["refused"]
    assert not path.exists() and ns["main_lab_receipt"](root,new)==event2
    assert ns["main_lab_ack_batch"](root,[event2])["accepted"][0]["already_acknowledged"] is True
    reject(lambda:ns["main_lab_ack_batch"](root,[event2,event2]))
    assert ns["main_lab_ack_batch"](root,[dict(event2,total_bytes=1)])["refused"]==[new]
    checkpoint=ns["capture_lab_archive"](root)
    records={r["event_id"]:r for r in checkpoint["records"]}
    assert records[new]["receipt"]["event"]==event2
    assert records[token]["receipt"]["kind"]=="shadow-lab-ack-v1"
    assert records[b]["pending"]["event"]["total_bytes"]==30
    assert ns["capture_lab_archive"](root)==checkpoint
    import importlib.util
    spec=importlib.util.spec_from_file_location("recovery",Path(__file__).resolve().parent/"node-uuid-journal-recovery-lab.py")
    recovery=importlib.util.module_from_spec(spec);spec.loader.exec_module(recovery)
    rebuilt=root/"new-spool"
    assert recovery.rebuild(checkpoint,rebuilt)==len(checkpoint["records"])
    assert ns["capture_lab_archive"](rebuilt)==checkpoint
    reject(lambda:recovery.rebuild(checkpoint,rebuilt))
    broken=json.loads(json.dumps(checkpoint))
    broken["records"][0]["pending"]["raw_final"]["current_total"]+=1
    reject(lambda:recovery.rebuild(broken,root/"invalid-spool"))
    assert not (root/"invalid-spool").exists()
    assert ns["capture_lab_archive"](root)==checkpoint
    print("FRESH_NODE_JOURNAL_REBUILD_REGRESSION=PASS")
    print("NODE_JOURNAL_CHECKPOINT=PASS")
    print("NODE_MAIN_ACK_KIND_AND_REPLAY=PASS")
print("NODE_CAPTURE_EXPORT_REGRESSION=PASS")

# Complete batch uses a single management response and two indexed start
# reads per session. A non-lab or ambiguous session invalidates the batch.
from unittest.mock import patch
sample=time.time_ns()
epoch=int(time.time())
header="HEADER\tCLIENT_LIST\tCommon Name\tReal Address\tVirtual Address\tBytes Received\tBytes Sent\tConnected Since (time_t)"
records={}
lines=[header]
n=10000
for i in range(n):
    name="surenaext%012x"%i
    token="%032x"%(i+1)
    vip=str(ipaddress.IPv4Address(0x0a580001+i))
    remote="192.0.2.1:1234"
    ident=["/etc/openvpn/openvpn-status.log",name,epoch,vip]
    alias=hashlib.sha256(json.dumps(ident,separators=(",",":")).encode()).hexdigest()
    rec=dict(token=token,identity=ident,alias=alias,endpoint=remote,opened_ns=sample-1,
             closed=False,routes={remote:token})
    records[alias+".json"]=rec
    records["token-"+token+".json"]=rec
    lines.append("\t".join(("CLIENT_LIST",name,remote,vip,"100","200",str(epoch))))
status="\n".join(lines+["END"])+"\n"
original=ns["capture_json"]
calls=[0]
def read_fixture(path):
    calls[0]+=1
    return records[path.name]
try:
    ns["capture_json"]=read_fixture
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        start=time.monotonic()
        result=ns["verified_capture_live"](root,status,sample,None)
        assert len(result)==n and calls[0]==2*n
        assert all(r["total_bytes"]==300 for r in result)
        print("NODE_BULK_LIVE_IDENTITY_SCALE=PASS",n,"seconds",round(time.monotonic()-start,3))
        reject(lambda:ns["verified_capture_live"](root,status.replace("END\n",""),sample,None))
        reject(lambda:ns["verified_capture_live"](root,status.replace("surenaext000000000000","otheruser",1),sample,None))
finally:
    ns["capture_json"]=original

# Test the real HTTP dispatch (not merely the helper), with an ephemeral
# loopback listener and isolated spool. No installed daemon is accessed.
import hmac,threading,urllib.request,urllib.error
from urllib.parse import urlparse,parse_qs
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
tree=ast.parse(code)
handler=[n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="H"]
helpers=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ("send_json","auth_ok","parse_master_allowlist","valid_node_token","bearer_auth_ok","client_ip_allowed","require_master","security_status","tls_enabled","accounting_installation_id")]
assert len(handler)==1 and len(helpers)==10
ns.update(hmac=hmac,urlparse=urlparse,parse_qs=parse_qs,BaseHTTPRequestHandler=BaseHTTPRequestHandler,TOKEN="t"*64)
exec(compile(ast.Module(body=helpers+handler,type_ignores=[]),"capture_http","exec"),ns)
with tempfile.TemporaryDirectory() as d:
    root=Path(d)
    for sub in ("starts","finals","done"):(root/sub).mkdir()
    (root/"capture-only").touch()
    (root/"lab-ack-enabled").touch()
    ns["FINAL_CAPTURE_ROOT"]=root
    with ThreadingHTTPServer(("127.0.0.1",0),ns["H"]) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def call(path,auth=True):
            method="POST" if path.startswith("/kick-session") else "GET"
            req=urllib.request.Request("http://127.0.0.1:"+str(server.server_port)+path,method=method,data=b"" if method=="POST" else None,
                headers={"Authorization":"Bearer "+"t"*64} if auth else {})
            try:
                with opener.open(req,timeout=3) as r:return r.status,json.load(r)
            except urllib.error.HTTPError as e:return e.code,json.load(e)
        try:
            path="/accounting/main-lab-receipt?event_id="+"0"*32
            assert call(path)==(404,{"success":False,"message":"Receipt pending"})
            assert call(path,False)[0]==401
            assert call("/accounting/main-lab-receipt?event_id=bad")[0]==409
            assert call("/kick-session")[0]==400
            assert call("/accounting/lab-journal-checkpoint",False)[0]==401
            status,archive=call("/accounting/lab-journal-checkpoint")
            assert status==200 and archive["complete"] is True and archive["records"]==[]
            print("NODE_JOURNAL_HTTP_CHECKPOINT=PASS")
            print("NODE_MAIN_RECEIPT_HTTP_DISPATCH=PASS")
        finally:
            server.shutdown();thread.join(3)
