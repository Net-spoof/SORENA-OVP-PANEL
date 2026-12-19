#!/usr/bin/env python3
"""Exercise the actual embedded control implementation without touching a VPN."""
import ast,csv,hashlib,hmac,ipaddress,os,re,socket,stat,threading,time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
src=(Path(__file__).resolve().parents[1]/"node/install-node.sh").read_text()
code=src.split("<<'CONTROL_PY_EOF'\n",1)[1].split("\nCONTROL_PY_EOF\n",1)[0]
compile(code,"node_control_server.py","exec")
wanted={"clean_name","management_command","kill_exact_session","kill_client","client_is_connected",
        "disconnect_client","node_block_runtime","node_has_client_files","store_client_block","block_client_and_verify"}
ns=dict(csv=csv,hashlib=hashlib,ipaddress=ipaddress,os=os,re=re,socket=socket,stat=stat,
        threading=threading,time=time,MANAGEMENT_LOCK=threading.Lock())
functions=[n for n in ast.parse(code).body if isinstance(n,ast.FunctionDef) and n.name in wanted]
assert {n.name for n in functions}==wanted
exec(compile(ast.Module(body=functions,type_ignores=[]),"control","exec"),ns)
header=b"HEADER\tCLIENT_LIST\tCommon Name\tReal Address\tVirtual Address\n"
row=b"CLIENT_LIST\talice\t192.0.2.1:1234\t10.88.0.2\n"
class Fake:
    def __init__(self,status,kill,after=None):
        self.status=status;self.kill=kill;self.pending=[];self.commands=[]
        self.after=after
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def settimeout(self,*args):pass
    def sendall(self,data):
        self.commands.append(data)
        assert not self.pending
        if data==b"status 3\n":
            self.pending=list(self.status if self.after is None or len(self.commands)==1 else self.after)
        else:
            self.pending=list(self.kill)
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
for after,expected in [([header,b"END\n"],True),([header,row,b"END\n"],False),([b"END\n"],False)]:
    fake=Fake([header,row,b"END\n"],[b"SUCCESS: killed\n"],after)
    with patch.object(socket,"create_connection",return_value=fake):
        assert ns["kill_client"]("alice") is expected
    assert fake.commands==[statuscmd,b"kill alice\n",statuscmd]
# Exercise the real HTTP handler over loopback with a synthetic management
# channel. AST extraction avoids touching host paths or starting the installer.
import json, urllib.request, urllib.error
from urllib.parse import urlparse, parse_qs, urlencode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
wanted_http={"send_json","auth_ok","parse_master_allowlist","valid_node_token","bearer_auth_ok","client_ip_allowed","require_master","security_status","tls_enabled","accounting_installation_id","remove_marker","durable_marker","fsync_dir"}
http_nodes=[n for n in ast.parse(code).body
            if (isinstance(n,ast.FunctionDef) and n.name in wanted_http)
            or (isinstance(n,ast.ClassDef) and n.name=="H")]
assert len(http_nodes)==14
ns.update(hmac=hmac,json=json,Path=Path,tempfile=__import__("tempfile"),urlparse=urlparse,parse_qs=parse_qs,
          BaseHTTPRequestHandler=BaseHTTPRequestHandler,TOKEN="t"*64,MASTER_ALLOWLIST=(),TLS_MODE_RAW="off",TLS_CLIENT_CA_FILE="",BIND_HOST="127.0.0.1",ACCOUNTING_ROOT=Path("/nonexistent-surena-test"))
exec(compile(ast.Module(body=http_nodes,type_ignores=[]),"control-http","exec"),ns)
server=ThreadingHTTPServer(("127.0.0.1",0),ns["H"])
thread=threading.Thread(target=server.serve_forever,daemon=True)
thread.start()
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
base="http://127.0.0.1:"+str(server.server_address[1])
args=dict(name="alice",real_address="192.0.2.1:1234",virtual_ip="10.88.0.2")
def request(path,token="t"*64):
    method="POST" if path.split("?")[0] in ("/kick-session","/deny-node-client","/allow-node-client","/block-client","/block-client-if-present","/unblock-client") else "GET"
    req=urllib.request.Request(base+path,method=method,data=b"" if method=="POST" else None,headers={"Authorization":"Bearer "+token})
    try:
        with opener.open(req,timeout=3) as response:
            return response.status,json.load(response)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code,json.load(exc)
try:
    assert request("/health","wrong")[0]==401
    with TemporaryDirectory() as tmp:
        root=Path(tmp)
        boot=root/"boot"
        boot.write_text("3b7349b3-8764-431f-9f2d-cd9043d47fe3")
        for folder in ("blocked", "issued", "profiles"):
            (root/folder).mkdir()
        with patch.dict(ns, BOOT_ID=boot, BLOCK_DIR=root/"blocked",
                        QUOTA_CERT_DIR=root/"issued", QUOTA_PROFILE_DIR=root/"profiles"):
            _, health=request("/health")
            assert health["kick_session_api"]==2 and health["block_client_api"]==2
            assert len(health["node_instance"])==len(health["client_inventory"])==64
            endpoint="/block-client-if-present?"+urlencode({"name":"alice","node_instance":health["node_instance"]})
            assert request(endpoint,"wrong")[0]==401
            real_connect=socket.create_connection
            empty=[header,b"END\n"]

            def block_with(fake):
                def connect(address, *args, **kwargs):
                    return fake if address==("127.0.0.1",7505) else real_connect(address,*args,**kwargs)
                with patch.object(socket,"create_connection",side_effect=connect):
                    return request(endpoint)

            marker=root/"blocked/alice"
            absent=Fake(empty,[])
            code, reply=block_with(absent)
            assert code==200 and reply["block_state"]=="absent"
            assert absent.commands==[statuscmd] and not marker.exists()

            (root/"issued/alice.crt").touch()
            staying=Fake([header,row,b"END\n"],[b"SUCCESS: killed\n"],[header,row,b"END\n"])
            assert block_with(staying)[0]==503
            assert marker.is_file() and staying.commands==[statuscmd,b"kill alice\n",statuscmd]
            gone=Fake([header,row,b"END\n"],[b"SUCCESS: killed\n"],empty)
            code, reply=block_with(gone)
            assert code==200 and reply["block_state"]=="blocked"
            assert reply["client_inventory"]!=health["client_inventory"]
            already_gone=Fake(empty,[])
            assert block_with(already_gone)[0]==200 and already_gone.commands==[statuscmd]
            assert request("/unblock-client?name=alice")[0]==200 and not marker.exists()

            boot.write_text("8f74fdb4-3c28-4bd0-9d6f-4fa9aa1f55f1")
            stale=Fake(empty,[])
            assert block_with(stale)[0]==503 and not stale.commands and not marker.exists()
            assert request("/health")[1]["node_instance"]!=health["node_instance"]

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
print("NODE_BLOCK_HTTP_VERIFIED_ABSENCE_RETRY_AND_INSTANCE_FENCE=PASS")
