#!/usr/bin/env python3
"""Lab-only recovery of immutable closed node evidence into a NEW spool.

The existing daemon journal is never overwritten. No receipt is invented
and no pending event is dropped. Reuse the actual node verification code.
"""
import ast,fcntl,hashlib,heapq,ipaddress,json,os,re,stat,tempfile,time
from datetime import datetime
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
def node_functions():
    code=(ROOT/"node/install-node.sh").read_text().split("<<'CONTROL_PY_EOF'\n",1)[1].split("\nCONTROL_PY_EOF\n",1)[0]
    names={"clean_name","capture_json","verified_capture_final","main_lab_receipt","capture_lab_archive","capture_final_page"}
    funcs=[n for n in ast.parse(code).body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert {n.name for n in funcs}==names
    ns=dict(hashlib=hashlib,heapq=heapq,ipaddress=ipaddress,json=json,os=os,re=re,
            stat=stat,time=time,datetime=datetime,FINAL_CAPTURE_LIMIT=128,fcntl=fcntl,tempfile=tempfile,Path=Path)
    exec(compile(ast.Module(body=funcs,type_ignores=[]),"node_checkpoint_verification","exec"),ns)
    return ns
def publish(path,value):
    raw=json.dumps(value,separators=(",",":")).encode()
    if len(raw)>16384:raise ValueError("oversized journal item")
    with path.open("xb") as out:
        os.fchmod(out.fileno(),0o600)
        out.write(raw);out.flush();os.fsync(out.fileno())
def canonical(checkpoint):
    if (not isinstance(checkpoint,dict) or checkpoint.get("success") is not True
            or checkpoint.get("version")!=1 or checkpoint.get("capture_only") is not True
            or checkpoint.get("complete") is not True or not isinstance(checkpoint.get("records"),list)
            or len(checkpoint["records"])>4096):
        raise ValueError("invalid checkpoint envelope")
    seen=set()
    for rec in checkpoint["records"]:
        token=rec.get("event_id")
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token) or token in seen:
            raise ValueError("invalid or duplicate checkpoint token")
        if set(rec)-{"event_id","pending","receipt"} or not ("pending" in rec or "receipt" in rec):
            raise ValueError("invalid checkpoint record")
        seen.add(token)
    return dict(checkpoint,records=sorted(checkpoint["records"],key=lambda r:r["event_id"]))
def rebuild(checkpoint,destination):
    """Reconstruct exact closed evidence in a fresh private directory."""
    expected=canonical(checkpoint)
    destination=Path(destination)
    if os.path.lexists(destination):raise ValueError("destination already exists")
    ns=node_functions()
    with tempfile.TemporaryDirectory(prefix=".uuid-rebuild-",dir=destination.parent) as tmp:
        stage=Path(tmp)/"spool"
        stage.mkdir(mode=0o700)
        for sub in ("starts","finals","done"):(stage/sub).mkdir(mode=0o700)
        for name in ("capture-only","lab-ack-enabled"):(stage/name).touch(mode=0o600)
        for rec in expected["records"]:
            token=rec["event_id"]
            pending,receipt=rec.get("pending"),rec.get("receipt")
            data=pending if pending is not None else receipt
            if receipt is not None and receipt.get("kind") not in ("main-lab-ack-v1","shadow-lab-ack-v1"):
                raise ValueError("unknown receipt kind")
            if pending is not None and receipt is not None:
                if any(pending[k]!=receipt[k] for k in ("event","start","raw_final")):
                    raise ValueError("conflicting receipt and pending event")
            event=data["event"]
            if event["event_id"]!=token:raise ValueError("record identity mismatch")
            start=stage/"starts"/("token-"+token+".json")
            final=stage/"finals"/(token+".json")
            publish(start,data["start"])
            publish(final,data["raw_final"])
            if ns["verified_capture_final"](stage,token)!=event:
                raise ValueError("reconstructed final differs")
            if receipt is not None:
                publish(stage/"done"/token,receipt)
                if receipt["kind"]=="main-lab-ack-v1" and ns["main_lab_receipt"](stage,token)!=event:
                    raise ValueError("reconstructed receipt differs")
            if pending is None:final.unlink()
        actual=ns["capture_lab_archive"](stage)
        if canonical(actual)!=expected:raise ValueError("reconstructed checkpoint differs")
        for directory in (stage/"starts",stage/"finals",stage/"done",stage):
            fd=os.open(directory,os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
        # This is only a private fresh staging destination, never the active spool.
        os.rename(stage,destination)
        fd=os.open(destination.parent,os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)
    return len(expected["records"])
