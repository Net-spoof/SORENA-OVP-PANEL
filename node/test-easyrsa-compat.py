#!/usr/bin/env python3
"""Real installed EasyRSA/OpenSSL, temporary CA only, never live node paths."""
import hashlib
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
print("NODE_EASYRSA_COMPAT_REAL_PASS: issuance, imported config, preserved CA/keys/index, repeatability")
