#!/usr/bin/env python3
"""Real installed EasyRSA/OpenSSL, temporary CA only, never live node paths."""
import hashlib
import json
import shlex
import sys
import importlib.util
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

root=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("compat",root/"easyrsa-compat.py")
compat=importlib.util.module_from_spec(spec);spec.loader.exec_module(compat)
upgrade_spec=importlib.util.spec_from_file_location("upgrade",root/"upgrade-pki-safe.py")
upgrade=importlib.util.module_from_spec(upgrade_spec);upgrade_spec.loader.exec_module(upgrade)
payloads=upgrade.payloads()
def run(argv,env=None,cwd=None):
    subprocess.run([str(x) for x in argv],env=env,cwd=cwd,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=90)
def snapshot(pki):
    return {str(p.relative_to(pki)):hashlib.sha256(p.read_bytes()).hexdigest()
            for p in pki.rglob("*") if p.is_file() and p.name not in ("openssl-easyrsa.cnf","safessl-easyrsa.cnf",".surena-easyrsa-compat-v1")}
with tempfile.TemporaryDirectory() as d:
    base=Path(d)/"easy";shutil.copytree("/usr/share/easy-rsa",base,symlinks=False)
    pki=base/"pki";safety=Path(d)/"safety"
    env={k:v for k,v in os.environ.items() if not k.startswith("EASYRSA_") and k not in ("OPENSSL_CONF","EASYRSA")}
    env.update(EASYRSA=str(base),EASYRSA_PKI=str(pki),EASYRSA_NO_VARS="1",EASYRSA_BATCH="1",EASYRSA_KEY_SIZE="2048",EASYRSA_REQ_CN="test CA")
    command=[base/"easyrsa","--batch"]
    run(command+["init-pki"],env,base)
    compat.prepare(base,pki,force=True,safety=safety)
    run(command+["build-ca","nopass"],env,base)
    env["EASYRSA_REQ_CN"]="existing"
    run(command+["gen-req","existing","nopass"],env,base)
    run(command+["sign-req","client","existing"],env,base)
    before=snapshot(pki)
    conf=pki/"openssl-easyrsa.cnf"
    original=conf.read_text()
    if "EASYRSA_REQ_SERIAL" not in original:
        original=original.replace("[ org ]","[ org ]\nserialNumber = Device serial\nserialNumber_default = $ENV::EASYRSA_REQ_SERIAL")
    conf.write_text(original)
    safe=pki/"safessl-easyrsa.cnf";safe.unlink(missing_ok=True)
    supports=compat.compatible_config(original,(base/"easyrsa").read_text())==original
    assert compat.prepare(base,pki,validate_only=True,force=True,safety=safety) in (True,False)
    assert conf.read_text()==original and not safe.exists()
    compat.prepare(base,pki,force=True,safety=safety)
    assert snapshot(pki)==before,"existing CA, certificate, keys or index changed"
    if supports: assert conf.read_text()==original,"supported serial configuration was deleted"
    else: assert "EASYRSA_REQ_SERIAL" not in conf.read_text()
    saved=conf.read_bytes();safe_saved=safe.read_bytes() if safe.exists() else None
    assert not compat.prepare(base,pki,safety=safety)
    assert conf.read_bytes()==saved and (safe.read_bytes() if safe.exists() else None)==safe_saved
    env["EASYRSA_REQ_CN"]="after-restore"
    run(command+["gen-req","after-restore","nopass"],env,base)
    run(command+["sign-req","client","after-restore"],env,base)
    run(["openssl","verify","-purpose","sslclient","-CAfile",pki/"ca.crt",pki/"issued/after-restore.crt"])
    assert (pki/"private/existing.key").is_file()
    # A damaged existing CA must fail instead of generating a replacement.
    key=pki/"private/ca.key";original_key=key.read_bytes()
    key.write_bytes((pki/"private/existing.key").read_bytes())
    try:
        compat.prepare(base,pki,force=True,safety=safety)
        raise AssertionError("mismatched CA accepted")
    except RuntimeError as exc:
        assert "mismatch" in str(exc)
    finally:
        key.write_bytes(original_key)
    client=Path(d)/"client.sh";client.write_text(payloads[Path("/usr/local/bin/irangate-node-client")])
    run(["bash","-n",client])
    assert "private secret" not in compat.diagnose("sign-req","error private secret",1)

    # Exercise the actual encrypted node backup/restore helpers. Only the
    # filesystem roots and service control are isolated; OpenSSL encryption,
    # archive checksums, certificate issuance and PKI replacement are real.
    sandbox=Path(d)/"migration";sandbox.mkdir()
    installer=(root/"install-node.sh").read_text()
    def embedded(tag):
        return installer.split("<<'"+tag+"'\n",1)[1].split("\n"+tag+"\n",1)[0]+"\n"
    def sandbox_code(code,host):
        for prefix in ("/etc/openvpn", "/opt/irangate-node-agent", "/run/irangate-node"):
            code=code.replace('Path("'+prefix,'Path("'+str(host)+prefix)
        return code
    def execute(script,*args):
        result=subprocess.run([sys.executable,str(script),*[str(x) for x in args]],env=restore_env,check=False,capture_output=True,text=True,timeout=180)
        if result.returncode: raise RuntimeError("sandbox helper failed: "+result.stderr[-1500:])
        return result.stdout.strip()
    def build_node(host):
        easy=host/"etc/openvpn/easy-rsa"
        easy.parent.mkdir(parents=True)
        shutil.copytree("/usr/share/easy-rsa",easy,symlinks=False)
        ep=easy/"pki"
        local_env=dict(env,EASYRSA=str(easy),EASYRSA_PKI=str(ep),EASYRSA_REQ_CN="independent CA")
        local_cmd=[easy/"easyrsa","--batch"]
        run(local_cmd+["init-pki"],local_env,easy)
        compat.prepare(easy,ep,force=True,safety=host/"config-safety")
        run(local_cmd+["build-ca","nopass"],local_env,easy)
        local_env["EASYRSA_REQ_CN"]="server"
        run(local_cmd+["gen-req","server","nopass"],local_env,easy)
        run(local_cmd+["sign-req","server","server"],local_env,easy)
        server=host/"etc/openvpn/server";server.mkdir()
        for src,dst in [(ep/"ca.crt","ca.crt"),(ep/"issued/server.crt","server.crt"),(ep/"private/server.key","server.key")]:
            shutil.copy2(src,server/dst)
        (server/"server.conf").write_text("ca ca.crt\ncert server.crt\nkey server.key\n")
        (host/"opt/irangate-node-agent/clients").mkdir(parents=True)
        return easy,ep,local_env,local_cmd
    source=sandbox/"source";target=sandbox/"target"
    se,sp,senv,scmd=build_node(source)
    te,tp,tenv,tcmd=build_node(target)
    senv["EASYRSA_REQ_CN"]="retained"
    run(scmd+["gen-req","retained","nopass"],senv,se)
    run(scmd+["sign-req","client","retained"],senv,se)
    profile=source/"opt/irangate-node-agent/clients/retained.ovpn"
    profile.write_text("client\nremote old.example 1194\n")
    source_hashes=snapshot(sp)
    original_target=snapshot(tp)
    assert (sp/"ca.crt").read_bytes()!=(tp/"ca.crt").read_bytes()
    (sp/"openssl-easyrsa.cnf").write_text(original)
    (sp/"safessl-easyrsa.cnf").unlink(missing_ok=True)
    fakebin=sandbox/"bin";fakebin.mkdir()
    service_log=sandbox/"services.log"
    systemctl=fakebin/"systemctl"
    systemctl.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> "+shlex.quote(str(service_log))+"\nexit 0\n")
    systemctl.chmod(0o700)
    restore_env=dict(os.environ,PATH=str(fakebin)+":"+os.environ["PATH"],IRANGATE_BACKUP_PASSPHRASE="isolated-test-backup-password")
    backup_code=embedded("NODE_BACKUP_HELPER_EOF")
    source_backup=source/"backup.py";source_backup.write_text(sandbox_code(backup_code,source))
    target_backup=target/"backup.py";target_backup.write_text(sandbox_code(backup_code,target));target_backup.chmod(0o700)
    archive=Path(execute(source_backup))
    wrapper=target/"compat.sh"
    # Explicit base and safety paths guarantee no live CA or filesystem
    # is touched by the helper under test.
    compat_code=(root/"easyrsa-compat.py").read_text().replace('Path("/opt/irangate-node-agent/easyrsa-config-safety")','Path('+repr(str(target/"config-safety"))+')')
    local_helper=target/"compat.py";local_helper.write_text(compat_code)
    wrapper.write_text("#!/bin/sh\nexec "+shlex.quote(sys.executable)+" "+shlex.quote(str(local_helper))+" --base "+shlex.quote(str(te))+" \"$@\"\n")
    wrapper.chmod(0o700)
    restore_code=sandbox_code(embedded("NODE_RESTORE_HELPER_EOF"),target)
    restore_code=restore_code.replace('Path("/usr/local/sbin/irangate-node-backup-v1")','Path('+repr(str(target_backup))+')').replace('compat = "/usr/local/sbin/irangate-node-pki-compat"','compat = '+repr(str(wrapper)))
    restore_script=target/"restore.py";restore_script.write_text(restore_code)
    valid=json.loads(execute(restore_script,archive,"--validate-only"))
    assert valid["validated_only"] and valid["pki_compatibility"] and snapshot(tp)==original_target
    assert not service_log.exists(),"validation unexpectedly touched service"
    applied=json.loads(execute(restore_script,archive))
    assert applied["restored"] and applied["pki_compatibility"] and applied["openvpn_active"]
    assert snapshot(tp)==source_hashes,"restored CA/client certificates/keys/index differ from source"
    assert (target/"opt/irangate-node-agent/clients/retained.ovpn").read_bytes()==profile.read_bytes()
    tenv["EASYRSA_REQ_CN"]="new-client-after-migration"
    run(tcmd+["gen-req","new-client-after-migration","nopass"],tenv,te)
    run(tcmd+["sign-req","client","new-client-after-migration"],tenv,te)
    run(["openssl","verify","-purpose","sslclient","-CAfile",tp/"ca.crt",tp/"issued/new-client-after-migration.crt"])
    print("NODE_ENCRYPTED_RESTORE_PASS: incompatible source config, independent destination CA, actual archive and preserved source keys")
print("NODE_EASYRSA_COMPAT_REAL_PASS: issuance, imported config, preserved CA/keys/index, repeatability")
