#!/usr/bin/env python3
"""Real installed EasyRSA/OpenSSL, temporary CA only, never live node paths."""
import hashlib
import ast
import importlib.util
import os
import shutil
import subprocess
import tempfile
import re
from pathlib import Path
from unittest.mock import patch

root=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("compat",root/"easyrsa-compat.py")
compat=importlib.util.module_from_spec(spec);spec.loader.exec_module(compat)
upgrade_spec=importlib.util.spec_from_file_location("upgrade",root/"upgrade-pki-safe.py")
upgrade=importlib.util.module_from_spec(upgrade_spec);upgrade_spec.loader.exec_module(upgrade)
payloads=upgrade.payloads()
serial_fixture="[ org ]\nserialNumber = Device serial\nserialNumber_default = $ENV::EASYRSA_REQ_SERIAL\n"
with patch.object(compat,"probe",side_effect=[RuntimeError("OPENSSL_UNDEFINED_VARIABLE,EASYRSA_REQ_SERIAL"),(None,None)]) as probe:
    fixed,_,_=compat.probe_candidate(root,serial_fixture,"EASYRSA_REQ_SERIAL dependency")
    assert "serialNumber" not in fixed and probe.call_count==2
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
    if supports: assert conf.read_text() in (original,compat.compatible_config(original,"",True))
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
    # Run the real generated client tool against the restored CA, with only
    # filesystem paths redirected. No production service or test CA is used.
    source=(root/"install-node.sh").read_text()
    agent_code=source.split("<<'AGENT_PY_EOF'\n",1)[1].split("\nAGENT_PY_EOF\n",1)[0]
    functions=[item for item in ast.parse(agent_code).body if isinstance(item,ast.FunctionDef)
               and item.name=="profile_for_node_endpoint"]
    agent_api={"re":re}
    exec(compile(ast.Module(body=functions,type_ignores=[]),"<node-agent>","exec"),agent_api)
    work=Path(d)
    root_path=base
    tool=source.split("<<'CLIENT_TOOL_EOF'\n",1)[1].split("\nCLIENT_TOOL_EOF\n",1)[0]
    agent=work/"agent";agent.mkdir()
    server=work/"server";server.mkdir()
    shutil.copy2(pki/"ca.crt",server/"ca.crt")
    subprocess.run(["openvpn","--genkey","secret",str(server/"ta.key")],check=True)
    envfile=work/"node.env"
    envfile.write_text("NODE_PUBLIC_HOST=new-node.example\nNODE_OVPN_PORT=443\nNODE_OVPN_PROTO=udp\n")
    helper=work/"compat-wrapper"
    helper.write_text("#!/bin/sh\nexec python3 '"+str(Path(__file__).with_name("easyrsa-compat.py").resolve())+"' --base '"+str(base)+"' \"$@\"\n")
    helper.chmod(0o700)
    tool=tool.replace("/etc/openvpn/easy-rsa",str(base)).replace("/etc/openvpn/server",str(server)).replace("/opt/irangate-node-agent",str(agent)).replace("/etc/irangate-node-agent.env",str(envfile)).replace("/run/irangate-node-pki.lock",str(work/"pki.lock")).replace("/usr/local/sbin/irangate-node-pki-compat",str(helper))
    tool_path=work/"client.sh";tool_path.write_text(tool)
    def create(name):
        result=subprocess.run(["bash",str(tool_path),"create",name],capture_output=True,text=True)
        assert result.returncode==0,result.stderr
        profile=Path(result.stdout.strip().splitlines()[-1])
        assert profile.is_file() and "remote new-node.example 443" in profile.read_text()
        return profile.read_text()
    existing_before=snapshot(pki)
    existing=create("existing")
    assert snapshot(pki)==existing_before
    assert (pki/"private/existing.key").read_text().strip() in existing
    profile=create("new-client")
    assert "<ca>" in profile and "<tls-crypt>" in profile and "<cert>" in profile and "<key>" in profile
    endpoint=agent_api["profile_for_node_endpoint"]
    assert endpoint(profile,"replacement.example","2443")==profile.replace(
        "remote new-node.example 443", "remote replacement.example 2443")
    multi=profile+"remote alternate.example 1194\n"
    assert endpoint(multi,"replacement.example","2443")==multi
    assert (agent/"clients/new-client.ovpn").read_text()==profile
    subprocess.run(["openssl","verify","-CAfile",str(pki/"ca.crt"),str(pki/"issued/new-client.crt")],check=True)
    assert create("new-client")==profile
    tls_key=server/"ta.key"
    tls_key.rename(server/"ta.key.saved")
    try:
        failed=subprocess.run(["bash",str(tool_path),"create","new-client"],capture_output=True,text=True)
        assert failed.returncode!=0 and (agent/"clients/new-client.ovpn").read_text()==profile
    finally:
        (server/"ta.key.saved").rename(tls_key)
    # A partial request can be resumed without replacing its private key.
    env["EASYRSA_REQ_CN"]="partial"
    run(command+["gen-req","partial","nopass"],env,base)
    partial_key=(pki/"private/partial.key").read_bytes()
    create("partial")
    assert (pki/"private/partial.key").read_bytes()==partial_key
    print("NODE_CLIENT_PROFILE_PASS existing and new profiles, new endpoint, partial CSR recovery")
    # Execute the actual staged restore port normalization in isolation.
    restore_code=source.split("<<'NODE_RESTORE_HELPER_EOF'\n",1)[1].split("\nNODE_RESTORE_HELPER_EOF\n",1)[0]
    scope={"__name__":"restore_test"};exec(compile(restore_code,"restore","exec"),scope)
    staged=work/"staged";conf=staged/"payload/etc/openvpn/server/server.conf";conf.parent.mkdir(parents=True)
    conf.write_text("port 1194\nproto udp\n")
    with patch.dict(os.environ,{"NODE_OPENVPN_LISTEN_PORT":"2443"}):
        scope["align_destination_listener"](staged)
    assert conf.read_text()=="port 2443\nproto udp\n"
    print("NODE_RESTORE_DESTINATION_LISTENER_PASS")
    # Real encrypted Backup V1 archive, produced using the exact node backup
    # helper. Only paths are isolated; the old incompatible config is included.
    backup_code=source.split("<<'NODE_BACKUP_HELPER_EOF'\n",1)[1].split("\nNODE_BACKUP_HELPER_EOF\n",1)[0]
    backup={"__name__":"backup_test"};exec(compile(backup_code,"backup","exec"),backup)
    old_pki=work/"archive-source-pki";shutil.copytree(pki,old_pki)
    (old_pki/"openssl-easyrsa.cnf").write_text(original)
    (old_pki/"safessl-easyrsa.cnf").unlink(missing_ok=True)
    (server/"server.conf").write_text("port 1194\nproto udp\nca /etc/openvpn/server/ca.crt\ntls-crypt /etc/openvpn/server/ta.key\n")
    backup["SOURCES"]=((old_pki,Path("payload/etc/openvpn/easy-rsa/pki")),(server,Path("payload/etc/openvpn/server")),(agent/"clients",Path("payload/opt/irangate-node-agent/clients")))
    backup["LOCK_PATH"]=work/"backup.lock";backup["OUTPUT_DIR"]=work/"archives"
    passphrase="test-only-node-snapshot-secret"
    with patch.dict(os.environ,{"IRANGATE_BACKUP_PASSPHRASE":passphrase}):
        assert backup["main"]()==0
    archive=next((work/"archives").glob("*.enc"))
    archive_hash=hashlib.sha256(archive.read_bytes()).hexdigest()
    unpacked,manifest,checksums=scope["validate_snapshot"](archive,passphrase,work/"unpacked")
    assert checksums>0 and manifest["snapshot_version"]==1
    incoming=unpacked/"payload/etc/openvpn/easy-rsa/pki"
    assert (incoming/"openssl-easyrsa.cnf").read_text()==original
    with patch.dict(os.environ,{"NODE_OPENVPN_LISTEN_PORT":"2443"}):
        scope["align_destination_listener"](unpacked)
    compat.prepare(base,incoming,force=True,safety=safety)
    scope["replace_path"](incoming,pki,True)
    compat.prepare(base,pki,force=True,safety=safety)
    assert snapshot(pki)==snapshot(old_pki)
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==archive_hash
    create("archive-restored")
    assert (pki/"private/existing.key").read_bytes()==(old_pki/"private/existing.key").read_bytes()
    print("NODE_ENCRYPTED_BACKUP_RESTORE_PASS real archive, checksum, normalization, preserved PKI and new profile")
    try:
        compat.safe_probe_config("[ CA_default ]\ndir = /etc/openvpn/easy-rsa/pki\n")
        raise AssertionError("unsafe CA directory accepted")
    except RuntimeError: pass
    assert "PRIVATE KEY" not in compat.diagnose("sign-req","-----BEGIN PRIVATE KEY-----\nsecret",1)

print("NODE_EASYRSA_COMPAT_REAL_PASS: issuance, imported config, preserved CA/keys/index, repeatability")
