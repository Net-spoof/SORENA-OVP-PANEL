#!/usr/bin/env python3
import hashlib,importlib.util,os,shutil,subprocess,tempfile
from pathlib import Path
spec=importlib.util.spec_from_file_location("compat",Path(__file__).with_name("easyrsa-compat.py"))
compat=importlib.util.module_from_spec(spec);spec.loader.exec_module(compat)
def run(root,*args,cn="test-client"):
    env=dict(os.environ,EASYRSA_BATCH="1",EASYRSA_REQ_CN=cn,EASYRSA_PKI=str(root/"pki"),EASYRSA=str(root))
    result=subprocess.run([str(root/"easyrsa"),"--batch",*args],cwd=root,env=env,capture_output=True,text=True)
    if result.returncode: raise AssertionError(result.stderr[-1000:]+result.stdout[-1000:])
    return result
def hashes(pki):
    return {str(x.relative_to(pki)):hashlib.sha256(x.read_bytes()).hexdigest() for x in pki.rglob("*") if x.is_file() and x.name not in (compat.CONFIG,compat.SAFE)}
with tempfile.TemporaryDirectory() as tmp:
    work=Path(tmp);root=work/"destination"
    shutil.copytree("/usr/share/easy-rsa",root,symlinks=False)
    run(root,"init-pki")
    compat.repair(root,root/"pki",work/"backups",full=True)
    run(root,"build-ca","nopass",cn="test-ca")
    run(root,"gen-req","existing","nopass",cn="existing")
    run(root,"sign-req","client","existing",cn="existing")
    pki=root/"pki";before=hashes(pki)
    old=(root/"easyrsa").read_bytes()
    print("EasyRSA version:",subprocess.run([str(root/"easyrsa"),"--version"],cwd=root,capture_output=True,text=True).stdout[:500])
    restore=work/"restored-pki";shutil.copytree(pki,restore)
    config=restore/compat.CONFIG
    if not config.exists(): shutil.copy2(root/compat.CONFIG,config)
    if b"$ENV::EASYRSA_REQ_SERIAL" not in config.read_bytes():
        data=config.read_text()
        assert "[ org ]" in data
        config.write_text(data.replace("[ org ]","[ org ]\nserialNumber = Device serial\nserialNumber_default = $ENV::EASYRSA_REQ_SERIAL",1))
    original=config.read_bytes()
    (restore/compat.SAFE).unlink(missing_ok=True)
    compat.repair(root,restore,work/"backups",full=True,require_ca=True)
    assert hashes(restore)==before, "CA/issued/private/index/serial modified"
    if compat.runtime_version(root) < (3,1,0):
        assert b"EASYRSA_REQ_SERIAL" not in config.read_bytes()
        assert (restore/compat.SAFE).is_file()
        assert any(x.read_bytes()==original for x in (work/"backups").rglob(compat.CONFIG))
    else:
        assert config.read_bytes()==original, "compatible config modified"
    assert compat.repair(root,restore,work/"backups",full=True,require_ca=True)==0
    shutil.rmtree(pki);shutil.copytree(restore,pki)
    run(root,"gen-req","after-restore","nopass",cn="after-restore")
    result=run(root,"sign-req","client","after-restore",cn="after-restore")
    assert "safessl-easyrsa.cnf" not in result.stderr or "No such file" not in result.stderr
    subprocess.run(["openssl","verify","-CAfile",str(pki/"ca.crt"),str(pki/"issued/existing.crt"),str(pki/"issued/after-restore.crt")],check=True)
    for name in ("ca.crt","private/ca.key","private/existing.key","issued/existing.crt"):
        assert (pki/name).read_bytes()==(restore/name).read_bytes()
    print("NODE_PKI_RESTORE_PASS preserved old CA and user credentials, issued new certificate")
    try:
        compat.validate_probe_config(b"[ CA_default ]\ndir = /etc/openvpn/easy-rsa/pki\n")
        raise AssertionError("unsafe CA directory accepted")
    except RuntimeError: pass
    assert "PRIVATE KEY" not in compat.diagnostic("-----BEGIN PRIVATE KEY-----\nsecret")
