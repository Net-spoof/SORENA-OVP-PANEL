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
    # Run the real generated client tool against the restored CA, with only
    # filesystem paths redirected. No production service or test CA is used.
    source=Path(__file__).with_name("install-node.sh").read_text()
    tool=source.split("<<'CLIENT_TOOL_EOF'\n",1)[1].split("\nCLIENT_TOOL_EOF\n",1)[0]
    agent=work/"agent";agent.mkdir()
    server=work/"server";server.mkdir()
    shutil.copy2(pki/"ca.crt",server/"ca.crt")
    subprocess.run(["openvpn","--genkey","secret",str(server/"ta.key")],check=True)
    envfile=work/"node.env"
    envfile.write_text("NODE_PUBLIC_HOST=new-node.example\nNODE_OVPN_PORT=443\nNODE_OVPN_PROTO=udp\n")
    helper=work/"compat-wrapper"
    helper.write_text("#!/bin/sh\nexec python3 '"+str(Path(__file__).with_name("easyrsa-compat.py").resolve())+"' --root '"+str(root)+"' --backup-dir '"+str(work/"backups")+"' \"$@\"\n")
    helper.chmod(0o700)
    tool=tool.replace("/etc/openvpn/easy-rsa",str(root)).replace("/etc/openvpn/server",str(server)).replace("/opt/irangate-node-agent",str(agent)).replace("/etc/irangate-node-agent.env",str(envfile)).replace("/run/irangate-node-pki.lock",str(work/"pki.lock")).replace("/usr/local/sbin/irangate-node-pki-compat",str(helper))
    tool_path=work/"client.sh";tool_path.write_text(tool)
    def create(name):
        result=subprocess.run(["bash",str(tool_path),"create",name],capture_output=True,text=True)
        assert result.returncode==0,result.stderr
        profile=Path(result.stdout.strip().splitlines()[-1])
        assert profile.is_file() and "remote new-node.example 443" in profile.read_text()
        return profile.read_text()
    existing_before=hashes(pki)
    existing=create("existing")
    assert hashes(pki)==existing_before
    assert (pki/"private/existing.key").read_text().strip() in existing
    profile=create("new-client")
    assert "<ca>" in profile and "<tls-crypt>" in profile and "<cert>" in profile and "<key>" in profile
    subprocess.run(["openssl","verify","-CAfile",str(pki/"ca.crt"),str(pki/"issued/new-client.crt")],check=True)
    assert create("new-client")==profile
    # A partial request can be resumed without replacing its private key.
    run(root,"gen-req","partial","nopass",cn="partial")
    partial_key=(pki/"private/partial.key").read_bytes()
    create("partial")
    assert (pki/"private/partial.key").read_bytes()==partial_key
    print("NODE_CLIENT_PROFILE_PASS existing and new profiles, new endpoint, partial CSR recovery")
    # Execute the actual staged restore port normalization in isolation.
    restore_code=source.split("<<'NODE_RESTORE_HELPER_EOF'\n",1)[1].split("\nNODE_RESTORE_HELPER_EOF\n",1)[0]
    scope={"__name__":"restore_test"};exec(compile(restore_code,"restore","exec"),scope)
    staged=work/"staged";conf=staged/"payload/etc/openvpn/server/server.conf";conf.parent.mkdir(parents=True)
    conf.write_text("port 1194\nproto udp\n")
    from unittest.mock import patch
    with patch.dict(os.environ,{"NODE_OPENVPN_LISTEN_PORT":"2443"}):
        scope["align_destination_listener"](staged)
    assert conf.read_text()=="port 2443\nproto udp\n"
    print("NODE_RESTORE_DESTINATION_LISTENER_PASS")
    # Real encrypted Backup V1 archive, produced using the exact node backup
    # helper. Only paths are isolated; the old incompatible config is included.
    backup_code=source.split("<<'NODE_BACKUP_HELPER_EOF'\n",1)[1].split("\nNODE_BACKUP_HELPER_EOF\n",1)[0]
    backup={"__name__":"backup_test"};exec(compile(backup_code,"backup","exec"),backup)
    old_pki=work/"archive-source-pki";shutil.copytree(pki,old_pki)
    (old_pki/compat.CONFIG).write_bytes(original)
    (old_pki/compat.SAFE).unlink(missing_ok=True)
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
    assert (incoming/compat.CONFIG).read_bytes()==original
    with patch.dict(os.environ,{"NODE_OPENVPN_LISTEN_PORT":"2443"}):
        scope["align_destination_listener"](unpacked)
    compat.repair(root,incoming,work/"backups",full=True,require_ca=True)
    scope["replace_path"](incoming,pki,True)
    assert hashes(pki)==hashes(old_pki)
    assert hashlib.sha256(archive.read_bytes()).hexdigest()==archive_hash
    create("archive-restored")
    assert (pki/"private/existing.key").read_bytes()==(old_pki/"private/existing.key").read_bytes()
    print("NODE_ENCRYPTED_BACKUP_RESTORE_PASS real archive, checksum, normalization, preserved PKI and new profile")
    try:
        compat.validate_probe_config(b"[ CA_default ]\ndir = /etc/openvpn/easy-rsa/pki\n")
        raise AssertionError("unsafe CA directory accepted")
    except RuntimeError: pass
    assert "PRIVATE KEY" not in compat.diagnostic("-----BEGIN PRIVATE KEY-----\nsecret")
