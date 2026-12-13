#!/usr/bin/env python3
"""Exercise embedded capture export without running its HTTP server."""
import ast,hashlib,heapq,ipaddress,json,os,re,stat,tempfile,time,fcntl
from datetime import datetime,timezone
from pathlib import Path
src=(Path(__file__).resolve().parents[1]/"node/install-node.sh").read_text()
code=src.split("<<'CONTROL_PY_EOF'\n",1)[1].split("\nCONTROL_PY_EOF\n",1)[0]
compile(code,"node_control_server.py","exec")
wanted={"clean_name","capture_json","verified_capture_final","capture_final_page","capture_ack","fsync_dir"}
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
print("NODE_CAPTURE_EXPORT_REGRESSION=PASS")
