#!/usr/bin/env python3
"""Exercise the actual embedded control implementation without touching a VPN."""
import ast,csv,ipaddress,re,socket,threading,time
from pathlib import Path
from unittest.mock import patch
src=(Path(__file__).resolve().parents[1]/"node/install-node.sh").read_text()
code=src.split("<<'CONTROL_PY_EOF'\n",1)[1].split("\nCONTROL_PY_EOF\n",1)[0]
compile(code,"node_control_server.py","exec")
wanted={"clean_name","management_command","kill_exact_session","kill_client"}
ns=dict(csv=csv,ipaddress=ipaddress,re=re,socket=socket,threading=threading,time=time,MANAGEMENT_LOCK=threading.Lock())
functions=[n for n in ast.parse(code).body if isinstance(n,ast.FunctionDef) and n.name in wanted]
assert {n.name for n in functions}==wanted
exec(compile(ast.Module(body=functions,type_ignores=[]),"control","exec"),ns)
header=b"HEADER\tCLIENT_LIST\tCommon Name\tReal Address\tVirtual Address\n"
row=b"CLIENT_LIST\talice\t192.0.2.1:1234\t10.88.0.2\n"
class Fake:
    def __init__(self,status,kill):
        self.status=status;self.kill=kill;self.pending=[];self.commands=[]
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def settimeout(self,*args):pass
    def sendall(self,data):
        self.commands.append(data)
        assert not self.pending
        self.pending=list(self.status if data==b"status 3\n" else self.kill)
    def recv(self,n):
        return self.pending.pop(0) if self.pending else b""
def check(status,kill,expected,commands):
    fake=Fake(status,kill)
    with patch.object(socket,"create_connection",return_value=fake):
        assert ns["kill_exact_session"]("alice","192.0.2.1:1234","10.88.0.2") is expected
    assert fake.commands==commands,fake.commands
statuscmd=b"status 3\n"
killcmd=b"kill 192.0.2.1:1234\n"
check([header,row,b"E",b"ND\r\n"],[b"SUCC",b"ESS: killed\n"],True,[statuscmd,killcmd])
check([header,row],[],False,[statuscmd])
check([header,row.replace(b"alice",b"bob"),b"END\n"],[],False,[statuscmd])
check([header,row,row,b"END\n"],[],False,[statuscmd])
check([header,row,row.replace(b"alice",b"bob"),b"END\n"],[],False,[statuscmd])
check([header,row,b"END\n"],[b"ERROR: no match\n"],False,[statuscmd,killcmd])
check([header,row,b"END\n"],[b"SUCCESS: partial"],False,[statuscmd,killcmd])
for reply,expected in [([b"SUCCESS: killed\n"],True),([b"ERROR: client not found\n"],True),([],False),([b"ERROR: unknown command\n"],False)]:
    fake=Fake([],reply)
    with patch.object(socket,"create_connection",return_value=fake):
        assert ns["kill_client"]("alice") is expected
    assert fake.commands==[b"kill alice\n"]
# Exercise the real HTTP handler over loopback with a synthetic management
# channel. AST extraction avoids touching host paths or starting the installer.
import json, urllib.request, urllib.error
from urllib.parse import urlparse, parse_qs, urlencode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
wanted_http={"send_json","auth_ok"}
http_nodes=[n for n in ast.parse(code).body
            if (isinstance(n,ast.FunctionDef) and n.name in wanted_http)
            or (isinstance(n,ast.ClassDef) and n.name=="H")]
assert len(http_nodes)==3
ns.update(json=json,urlparse=urlparse,parse_qs=parse_qs,
          BaseHTTPRequestHandler=BaseHTTPRequestHandler,TOKEN="test-token")
exec(compile(ast.Module(body=http_nodes,type_ignores=[]),"control-http","exec"),ns)
server=ThreadingHTTPServer(("127.0.0.1",0),ns["H"])
thread=threading.Thread(target=server.serve_forever,daemon=True)
thread.start()
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
base="http://127.0.0.1:"+str(server.server_address[1])
args=dict(name="alice",real_address="192.0.2.1:1234",virtual_ip="10.88.0.2")
def request(path,token="test-token"):
    req=urllib.request.Request(base+path,headers={"Authorization":"Bearer "+token})
    try:
        with opener.open(req,timeout=3) as response:
            return response.status,json.load(response)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code,json.load(exc)
try:
    assert request("/health")== (200,{"success":True,"status":"ok","kick_session_api":2})
    assert request("/health","wrong")[0]==401
    path="/kick-session?"+urlencode(args)
    with patch.dict(ns,kill_exact_session=Mock(return_value=True)):
        assert request(path,"wrong")[0]==401
        ns["kill_exact_session"].assert_not_called()
        status,payload=request(path)
        assert status==200 and payload["success"] is True
        assert payload["kick_session_api"]==2
        assert all(payload[k]==v for k,v in args.items())
        ns["kill_exact_session"].assert_called_once_with(args["name"],args["real_address"],args["virtual_ip"])
    with patch.dict(ns,kill_exact_session=Mock(return_value=False)):
        status,payload=request(path)
        assert status==409 and payload["success"] is False
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=3)
print("NODE_MANAGEMENT_RESPONSE_REGRESSION=PASS")
print("NODE_TARGETED_HTTP_CONTRACT=PASS")
