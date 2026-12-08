#!/usr/bin/env python3
"""Upgrade only node PKI helpers and Agent, without reinstalling OpenVPN."""
import argparse
import fcntl
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent
AGENT="irangate-node-agent.service"
FILES={
    Path("/usr/local/sbin/irangate-node-pki-compat"):None,
    Path("/usr/local/bin/irangate-node-client"):"CLIENT_TOOL_EOF",
    Path("/usr/local/sbin/irangate-node-restore-v1"):"NODE_RESTORE_HELPER_EOF",
    Path("/opt/irangate-node-agent/agent.py"):"AGENT_PY_EOF",
}
def run(*args,**kw):
    subprocess.run([str(x) for x in args],check=True,timeout=180,**kw)

def payloads():
    source=(ROOT/"install-node.sh").read_text()
    result={}
    for target,tag in FILES.items():
        if tag:
            start="<<'"+tag+"'\n"
            end="\n"+tag+"\n"
            if source.count(start)!=1: raise RuntimeError("Ambiguous installer payload "+tag)
            result[target]=source.split(start,1)[1].split(end,1)[0]+"\n"
        else:
            result[target]=(ROOT/"easyrsa-compat.py").read_text()
        if target.suffix==".py" or tag!="CLIENT_TOOL_EOF":
            compile(result[target],str(target),"exec")
    return result

def install(path,content):
    fd,tmp=tempfile.mkstemp(prefix=".pki-update-",dir=path.parent)
    try:
        with os.fdopen(fd,"w") as out:
            os.fchmod(out.fileno(),0o755);out.write(content);out.flush();os.fsync(out.fileno())
        os.replace(tmp,path)
    finally: Path(tmp).unlink(missing_ok=True)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--apply",action="store_true")
    args=ap.parse_args()
    if os.geteuid()!=0: raise SystemExit("Root required")
    data=payloads()
    for path,tag in FILES.items():
        if path.is_symlink() or (tag and not path.is_file()):
            raise RuntimeError("Missing or unsafe existing node runtime: "+str(path))
    run("systemctl","is-active","--quiet",AGENT)
    run("systemctl","is-active","--quiet","openvpn-server@server.service")
    with tempfile.TemporaryDirectory() as tmp:
        script=Path(tmp)/"client.sh";script.write_text(data[Path("/usr/local/bin/irangate-node-client")])
        run("bash","-n",script)
    with Path("/run/irangate-node-pki.lock").open("a+") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        run("python3",ROOT/"easyrsa-compat.py","--validate-only","--force")
        if not args.apply:
            print("PKI_UPGRADE_PREFLIGHT_OK; no changes made")
            return
        backup=Path(tempfile.mkdtemp(prefix="surena-node-pki-",dir="/root"))
        for path in data:
            if path.exists(): shutil.copy2(path,backup/path.name)
        changed=[]
        try:
            # The helper modifies only .cnf files and saves originals itself.
            run("python3",ROOT/"easyrsa-compat.py","--force")
            if all(path.is_file() and path.read_text()==content for path,content in data.items()):
                print("PKI_UPGRADE_OK; helpers already current; Agent and OpenVPN not restarted")
                return
            run("systemctl","stop",AGENT)
            for path,content in data.items():
                changed.append(path);install(path,content)
            run("systemctl","start",AGENT)
            run("systemctl","is-active","--quiet",AGENT)
            run("systemctl","is-active","--quiet","openvpn-server@server.service")
        except BaseException:
            for path in changed:
                old=backup/path.name
                if old.is_file(): shutil.copy2(old,path)
                else: path.unlink(missing_ok=True)
            subprocess.run(["systemctl","start",AGENT],check=False)
            raise
        print("PKI_UPGRADE_OK; OpenVPN was not restarted; code backup:",backup)
if __name__=="__main__": main()
