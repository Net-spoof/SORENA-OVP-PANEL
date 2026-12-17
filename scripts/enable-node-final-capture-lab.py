#!/usr/bin/env python3
"""Lab-only capture rehearsal. No change to usage API or master billing.
Reuse the proven local OpenVPN hook, preserving node status-version 2.
Refuse populated/live listeners; keep captured evidence on failure.
"""
import argparse,grp,importlib.util,os,shlex,shutil,subprocess,tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CONF=Path("/etc/openvpn/server/server.conf")
HOOK=Path("/usr/local/bin/irangate-openvpn-accounting-hook.py")
GUARD=Path("/etc/openvpn/irangate-client-connect.sh")
SPOOL=Path("/var/lib/surena-openvpn-accounting")
UNIT="openvpn-server@server.service"
STATUS="/etc/openvpn/openvpn-status.log"
def run(*args,**kw):
    return subprocess.run(args,check=True,text=True,**kw)
def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    client_marker = Path("/etc/surena-isolated-client")
    assert client_marker.is_file() and not client_marker.is_symlink()
    assert client_marker.stat().st_uid == 0 and client_marker.stat().st_mode & 0o777 == 0o600
    assert client_marker.read_bytes() == Path("/etc/machine-id").read_bytes()
    assert os.geteuid()==0 and os.uname().nodename==Path("/etc/surena-lab-hostname").read_text().strip()
    assert "172.31.18.89/" in run("ip","-4","addr","show","dev","ens5",capture_output=True).stdout
    assert not Path("/etc/irangate-db.env").exists() and not Path("/etc/surena-isolated-test").exists()
    assert Path("/etc/irangate-node-agent.env").is_file()
    run("systemctl","is-active","--quiet",UNIT)
    for path in (CONF,GUARD):
        assert path.is_file() and not path.is_symlink()
    assert not HOOK.exists() and not HOOK.is_symlink() and not SPOOL.exists() and not SPOOL.is_symlink(),"existing capture data: refusing overwrite"
    spec=importlib.util.spec_from_file_location("activation",ROOT/"scripts/enable-openvpn-final-accounting.py")
    activation=importlib.util.module_from_spec(spec);spec.loader.exec_module(activation)
    lines=CONF.read_text().splitlines()
    directives={}
    for line in lines:
        if line.strip() and not line.lstrip().startswith((";","#")):
            fields=shlex.split(line,comments=True)
            if fields: directives.setdefault(fields[0],[]).append(fields[1:])
    for key,value in {"user":["nobody"],"group":["nogroup"],"status-version":["2"],
                      "status":[STATUS,"10"],"script-security":["2"],"management":["127.0.0.1","7505"],
                      "client-connect":[str(GUARD)]}.items():
        assert directives.get(key)==[value],"unsupported node directive: "+key
    assert "client-disconnect" not in directives
    source=ROOT/"deploy/master/scripts/irangate-openvpn-accounting-hook.py"
    compile(source.read_text(),str(source),"exec")
    activation.require_idle(7505)
    print("NODE_CAPTURE_PREFLIGHT=PASS",flush=True)
    if not args.apply:return
    backup=Path(tempfile.mkdtemp(prefix="surena-node-capture-",dir="/root"))
    shutil.copy2(CONF,backup/"server.conf")
    gid=grp.getgrnam("nogroup").gr_gid
    # Hook is identical to the master implementation. Capture only:
    # no enabled marker, no consumer, and no acknowledgements yet.
    SPOOL.mkdir(mode=0o750)
    os.chown(SPOOL,0,gid);SPOOL.chmod(0o750)
    for name in ("starts","finals"):
        p=SPOOL/name;p.mkdir(mode=0o770);os.chown(p,0,gid);p.chmod(0o770)
    p=SPOOL/"done";p.mkdir(mode=0o711);p.chmod(0o711)
    run("install","-m","0755",str(source),str(HOOK))
    new=[]
    for line in lines:
        if line.strip().split()[:1]==["client-connect"]:
            new.append(f'client-connect "{HOOK} connect {STATUS} {GUARD}"')
        else:new.append(line)
    new.append(f'client-disconnect "{HOOK} disconnect {STATUS}"')
    changed=False
    try:
        # This is the dedicated test node only. Operator must keep it idle.
        activation.require_idle(7505)
        changed=True
        run("systemctl","stop",UNIT)
        activation.replace_file(CONF,"\n".join(new)+"\n")
        run("systemctl","start",UNIT)
        run("systemctl","is-active","--quiet",UNIT)
        activation.require_idle(7505)
        (SPOOL/"capture-only").touch(mode=0o600)
        print("NODE_CAPTURE_ONLY_ACTIVATION=PASS",flush=True)
    except BaseException:
        if changed:
            subprocess.run(["systemctl","stop",UNIT],check=False)
            shutil.copy2(backup/"server.conf",CONF)
            run("systemctl","start",UNIT)
            run("systemctl","is-active","--quiet",UNIT)
        print("NODE_CAPTURE_FAILED_BACKUP",backup,flush=True)
        raise
    print("NODE_CAPTURE_BACKUP",backup,flush=True)
    print("NODE_FINAL_COUNTER_CONSUMER=NOT_INSTALLED",flush=True)
if __name__=="__main__":main()
