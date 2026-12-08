#!/usr/bin/env python3
"""Repair only EasyRSA configuration, never initialize or modify the live CA.

All issuance probes use an independent temporary CA. Caller holds node PKI lock.
"""
import argparse
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

ROOT=Path("/etc/openvpn/easy-rsa")
BACKUPS=Path("/opt/irangate-node-agent/pki-config-safety")
LOCK=Path("/run/irangate-node-pki.lock")
CONFIG="openssl-easyrsa.cnf"
SAFE="safessl-easyrsa.cnf"
SERIAL_DEFAULT=re.compile(r"^\s*serialNumber_default\s*=\s*\$ENV::EASYRSA_REQ_SERIAL\s*(?:#.*)?$")
SERIAL_PROMPT=re.compile(r"^\s*serialNumber\s*=\s*[^#\r\n]+$")
# Return only known diagnostics, not arbitrary OpenSSL output, DN values,
# environment variables, key material, or config contents.
def diagnostic(raw):
    lower=raw.lower()
    if "variable has no value" in lower or "str_copy" in lower:
        return "OpenSSL configuration: variable has no value"
    if "safessl-easyrsa.cnf" in lower and ("no such file" in lower or "can't open" in lower):
        return "OpenSSL SafeSSL configuration missing"
    if "already exists" in lower or "already a certificate" in lower:
        return "existing request, key or certificate conflicts"
    if "database" in lower and ("error" in lower or "failed" in lower):
        return "OpenSSL CA database error"
    if "permission denied" in lower:
        return "permission denied"
    if "unable to load" in lower or "could not read" in lower or "could not open" in lower:
        return "unable to read required PKI file"
    if "expired" in lower:
        return "certificate expired"
    if "failed to generate request" in lower:
        return "EasyRSA failed to generate request"
    if "failed to sign" in lower or "signing failed" in lower:
        return "EasyRSA failed to sign request"
    return "EasyRSA/OpenSSL command failed (inspect root-only PKI diagnostics)"

def invoke(cmd,cwd=None,env=None,timeout=90):
    try:
        result=subprocess.run([str(x) for x in cmd],cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("PKI command timed out") from exc
    return result

def checked(cmd,cwd=None,env=None):
    result=invoke(cmd,cwd,env)
    if result.returncode:
        raise RuntimeError(str(cmd[0])+" "+diagnostic((result.stdout+result.stderr).decode(errors="replace"))+" (exit "+str(result.returncode)+")")
    return result.stdout

def read_regular(path):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("Missing or unsafe PKI configuration: "+path.name)
    if path.stat().st_size>1024*1024:
        raise RuntimeError("PKI configuration too large")
    return path.read_bytes()

def write_atomic(path,data):
    fd,tmp=tempfile.mkstemp(prefix=".surena-pki-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as out:
            os.fchmod(out.fileno(),0o600)
            out.write(data);out.flush();os.fsync(out.fileno())
        os.replace(tmp,path)
        d=os.open(path.parent,os.O_DIRECTORY)
        try: os.fsync(d)
        finally: os.close(d)
    finally:
        Path(tmp).unlink(missing_ok=True)

def legacy_serial_repair(data):
    lines=data.decode("utf-8").splitlines(keepends=True)
    # The exact optional DN pair, not the CA serial-number database or
    # unrelated serialNumber attributes. Only remove in the same section.
    sections=[];start=0
    for i,line in enumerate(lines):
        if re.match(r"^\s*\[",line) and i:
            sections.append((start,i));start=i
    sections.append((start,len(lines)))
    drop=set()
    for a,b in sections:
        defaults=[i for i in range(a,b) if SERIAL_DEFAULT.fullmatch(lines[i].strip())]
        if defaults:
            prompts=[i for i in range(a,b) if SERIAL_PROMPT.fullmatch(lines[i].strip())]
            if len(defaults)!=1 or len(prompts)!=1:
                raise RuntimeError("Ambiguous serialNumber configuration; manual review required")
            drop.update(defaults+prompts)
    return "".join(line for i,line in enumerate(lines) if i not in drop).encode()

def validate_probe_config(config):
    if config is None:
        return
    # Prevent a foreign configuration from directing scratch CA writes to live data.
    paths={"dir","certs","crl_dir","database","new_certs_dir","certificate","serial","crl","private_key","randfile","crlnumber"}
    for line in config.decode("utf-8").splitlines():
        line=line.strip()
        if not line or line.startswith(("#",";","[")):
            continue
        if line.startswith(".include") or line.endswith("\\"):
            raise RuntimeError("Custom OpenSSL include/continuation requires manual compatibility review")
        key,sep,value=line.partition("=")
        if not sep or key.strip().lower() not in paths:
            continue
        value=value.split("#",1)[0].strip()
        if key.strip().lower()=="dir":
            if value not in ("$ENV::EASYRSA_PKI","$EASYRSA_PKI"):
                raise RuntimeError("Custom OpenSSL CA directory requires manual review")
        elif not re.fullmatch(r"(?:\$dir|\$\{dir\})(?:/[A-Za-z0-9_.-]+)*",value) or ".." in value.split("/"):
            raise RuntimeError("Custom OpenSSL PKI path requires manual review: "+key.strip())


def probe(root,config,full=True,live_pki=None):
    validate_probe_config(config)
    # Runtime executable and extensions are from the destination, NOT backup.
    # Never source archived vars or set the scratch PKI to a live directory.
    with tempfile.TemporaryDirectory(prefix="surena-easyrsa-probe-") as tmp:
        work=Path(tmp);pki=work/"pki"
        executable=work/"easyrsa"
        shutil.copy2((root/"easyrsa").resolve(),executable)
        extensions=root/"x509-types"
        if extensions.is_dir(): shutil.copytree(extensions,work/"x509-types")
        if config is not None: (work/CONFIG).write_bytes(config)
        env={k:v for k,v in os.environ.items() if not k.startswith("EASYRSA") and k not in ("OPENSSL_CONF","RANDFILE")}
        env.update(EASYRSA=str(work),EASYRSA_PKI=str(pki),EASYRSA_BATCH="1",EASYRSA_REQ_CN="surena-probe",EASYRSA_KEY_SIZE="2048")
        cmd=[str(executable),"--batch"]
        result=invoke(cmd+["init-pki"],work,env)
        if result.returncode:
            return False,diagnostic((result.stdout+result.stderr).decode(errors="replace")),None
        # Older runtime uses this specific generated file for non-req/ca
        # commands. Do not fabricate an empty placeholder or copy stale paths.
        safe=None
        if (pki/SAFE).is_file():
            safe=(pki/SAFE).read_bytes().replace(str(pki).encode(),str(live_pki or root/"pki").encode())
        if full:
            for args in (["build-ca","nopass"],["gen-req","surena-probe-client","nopass"],["sign-req","client","surena-probe-client"]):
                env["EASYRSA_REQ_CN"]="surena-probe-ca" if args[0]=="build-ca" else "surena-probe-client"
                result=invoke(cmd+args,work,env)
                if result.returncode:
                    return False,diagnostic((result.stdout+result.stderr).decode(errors="replace")),None
            cert=pki/"issued/surena-probe-client.crt";key=pki/"private/surena-probe-client.key"
            checked(["openssl","verify","-purpose","sslclient","-CAfile",pki/"ca.crt",cert])
            if checked(["openssl","x509","-in",cert,"-pubkey","-noout"])!=checked(["openssl","pkey","-in",key,"-pubout"]):
                raise RuntimeError("isolated certificate/key mismatch")
        return True,"ok",safe

def verify_ca(pki):
    cert=pki/"ca.crt";key=pki/"private/ca.key"
    if not cert.is_file() or not key.is_file() or not (pki/"index.txt").is_file() or not (pki/"serial").is_file():
        raise RuntimeError("Existing CA/PKI incomplete; refusing to initialize or replace it")
    if checked(["openssl","x509","-in",cert,"-pubkey","-noout"])!=checked(["openssl","pkey","-in",key,"-passin","pass:","-pubout"]):
        raise RuntimeError("Existing CA certificate/private key mismatch")
    server_cert=pki/"issued/server.crt";server_key=pki/"private/server.key"
    if server_cert.exists() or server_key.exists():
        if not server_cert.is_file() or not server_key.is_file():
            raise RuntimeError("Incomplete existing server certificate/key")
        if checked(["openssl","x509","-in",server_cert,"-pubkey","-noout"])!=checked(["openssl","pkey","-in",server_key,"-passin","pass:","-pubout"]):
            raise RuntimeError("Existing server certificate/private key mismatch")
        checked(["openssl","verify","-no_check_time","-CAfile",cert,server_cert])

def runtime_version(root):
    with tempfile.TemporaryDirectory(prefix="surena-easyrsa-version-") as tmp:
        env={k:v for k,v in os.environ.items() if not k.startswith("EASYRSA") and k not in ("OPENSSL_CONF","RANDFILE")}
        env.update(EASYRSA=str(root),EASYRSA_PKI=str(Path(tmp)/"pki"))
        result=invoke([root/"easyrsa","--version"],Path(tmp),env)
        match=re.search(rb"(?m)^\s*Version:\s*(\d+)\.(\d+)\.(\d+)",result.stdout+result.stderr)
        if result.returncode or not match:
            raise RuntimeError("Unable to identify destination EasyRSA version")
        return tuple(map(int,match.groups()))


def repair(root,pki,backups,full=False,require_ca=False):
    if not (root/"easyrsa").is_file() or not pki.is_dir() or pki.is_symlink():
        raise RuntimeError("Destination EasyRSA runtime or PKI directory missing/unsafe")
    script=(root/"easyrsa").read_bytes()
    conf=pki/CONFIG; safe=pki/SAFE
    if conf.exists() or conf.is_symlink():
        original=read_regular(conf)
    else:
        original=None
    candidate=original
    if candidate is None and (root/CONFIG).is_file():
        candidate=read_regular(root/CONFIG) if not (root/CONFIG).is_symlink() else (root/CONFIG).read_bytes()
    # Newer EasyRSA versions may manage their own generated config.
    # Legacy versions must have a destination runtime template.
    version=runtime_version(root)
    # 3.1.x retains legacy helper names but no longer requires a persistent SafeSSL file.
    legacy_safe=version < (3,1,0) and b"EASYRSA_SAFE_CONF" in script and b"makesafeconf" in script
    if candidate is None and legacy_safe:
        raise RuntimeError("Destination EasyRSA configuration template missing")
    unsupported=bool(candidate and b"$ENV::EASYRSA_REQ_SERIAL" in candidate and b"EASYRSA_REQ_SERIAL" not in script)
    changed_serial=False
    if unsupported:
        edited=legacy_serial_repair(candidate)
        if edited==candidate: raise RuntimeError("Unsupported serial variable outside recognized optional DN pair")
        candidate=edited;changed_serial=True
    safe_missing=legacy_safe and not safe.is_file()
    if safe.is_symlink(): raise RuntimeError("Unsafe SafeSSL config symlink")
    safe_incompatible=legacy_safe and safe.is_file() and unsupported and b"EASYRSA_REQ_SERIAL" in read_regular(safe)
    need_probe=full or changed_serial or candidate!=original or safe_missing or safe_incompatible
    generated=None
    if need_probe:
        ok,why,generated=probe(root,candidate,full=True,live_pki=root/"pki")
        if not ok:
            if not changed_serial and candidate and b"$ENV::EASYRSA_REQ_SERIAL" in candidate and "variable has no value" in why:
                edited=legacy_serial_repair(candidate)
                if edited!=candidate:
                    ok,why,generated=probe(root,edited,full=True,live_pki=root/"pki")
                    if ok:
                        candidate=edited;changed_serial=True
            if not ok:
                raise RuntimeError("Destination EasyRSA issuance probe failed: "+why)
    if require_ca: verify_ca(pki)
    changes={}
    if candidate is not None and candidate!=original: changes[conf]=candidate
    if legacy_safe and (safe_missing or safe_incompatible or changed_serial):
        if generated is None: raise RuntimeError("Destination EasyRSA did not generate required SafeSSL configuration")
        if not safe.exists() or read_regular(safe)!=generated: changes[safe]=generated
    if changes:
        backups.mkdir(mode=0o700,parents=True,exist_ok=True)
        safety=Path(tempfile.mkdtemp(prefix="config-",dir=backups))
        for path in changes:
            if path.exists(): write_atomic(safety/path.name,read_regular(path))
        applied=[]
        try:
            for path,data in changes.items():
                write_atomic(path,data);applied.append(path)
        except BaseException:
            for path in reversed(applied):
                old=safety/path.name
                if old.exists(): write_atomic(path,old.read_bytes())
                else: path.unlink(missing_ok=True)
            raise
        print("EasyRSA configuration repaired; original configuration saved in "+str(safety))
    if full: print("EasyRSA "+".".join(map(str,version))+" isolated request/sign/verify PASS; live CA unchanged")
    return len(changes)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--root",type=Path,default=ROOT)
    ap.add_argument("--pki",type=Path)
    ap.add_argument("--backup-dir",type=Path,default=BACKUPS)
    ap.add_argument("--check",action="store_true")
    ap.add_argument("--require-ca",action="store_true")
    ap.add_argument("--locked",action="store_true",help="caller already holds node PKI lock")
    args=ap.parse_args()
    if args.locked:
        repair(args.root,args.pki or args.root/"pki",args.backup_dir,args.check,args.require_ca)
    else:
        with LOCK.open("a") as handle:
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX)
            repair(args.root,args.pki or args.root/"pki",args.backup_dir,args.check,args.require_ca)

if __name__=="__main__":
    import sys
    try: main()
    except (OSError,ValueError,RuntimeError) as exc:
        print("NODE_PKI_COMPAT: "+str(exc),file=sys.stderr)
        sys.exit(1)
