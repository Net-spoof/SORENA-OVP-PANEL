#!/usr/bin/env python3
"""Repair configuration only. All certificate issuance probes use a disposable CA."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE=Path("/etc/openvpn/easy-rsa")
SAFETY=Path("/opt/irangate-node-agent/easyrsa-config-safety")
SERIAL_DEFAULT=re.compile(r"^\s*serialNumber_default\s*=\s*\$(?:ENV::EASYRSA_REQ_SERIAL|\{ENV::EASYRSA_REQ_SERIAL\})\s*(?:#.*)?$")
SERIAL_FIELD=re.compile(r"^\s*serialNumber\s*=")

def diagnose(stage, output, rc):
    lower=output.lower()
    flags=[label for needle,label in (
        ("variable has no value","OPENSSL_UNDEFINED_VARIABLE"),
        ("easyrsa_req_serial","EASYRSA_REQ_SERIAL"),
        ("safessl-easyrsa.cnf","SAFESSL_CONFIG"),
        ("no such file or directory","MISSING_FILE"),
        ("permission denied","PERMISSION_DENIED"),
        ("failed to generate request","GEN_REQ_FAILED"),
        ("failed to sign","SIGN_REQ_FAILED"),
        ("already exists","ALREADY_EXISTS"),
        ("already revoked","ALREADY_REVOKED"),
        ("database","CERT_DATABASE"),
        ("unable to load","LOAD_FAILED"),
        ("error","OPENSSL_OR_EASYRSA_ERROR"),
    ) if needle in lower]
    return f"PKI stage={stage} exit={rc} diagnostics={','.join(flags) or 'NO_KNOWN_DIAGNOSTIC'}"

def run(argv,stage,env=None,cwd=None,allow_initial_warning=False):
    try:
        proc=subprocess.run([str(x) for x in argv],cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,errors="replace",timeout=90)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"PKI stage={stage} timed out") from None
    if proc.returncode or (not allow_initial_warning and "safessl-easyrsa.cnf" in proc.stdout.lower() and "no such file" in proc.stdout.lower()):
        raise RuntimeError(diagnose(stage,proc.stdout,proc.returncode))
    return proc.stdout

def compatible_config(text,script,remove_serial=False):
    # Inspect installed implementation rather than guessing a version cutoff.
    supports=any(re.search(r"\bEASYRSA_REQ_SERIAL\b",line) for line in script.splitlines() if not line.lstrip().startswith("#"))
    if supports and not remove_serial: return text
    lines=text.splitlines(keepends=True)
    bad_sections=set()
    section=""
    for line in lines:
        m=re.match(r"^\s*\[\s*([^]]+?)\s*\]",line)
        if m: section=m.group(1)
        if SERIAL_DEFAULT.match(line.rstrip("\r\n")): bad_sections.add(section)
    if not bad_sections: return text
    out=[];section=""
    for line in lines:
        m=re.match(r"^\s*\[\s*([^]]+?)\s*\]",line)
        if m: section=m.group(1)
        if section in bad_sections and (SERIAL_DEFAULT.match(line.rstrip("\r\n")) or SERIAL_FIELD.match(line)):
            continue
        out.append(line)
    return "".join(out)

def safe_probe_config(text):
    # Refuse nonstandard external CA paths rather than executing them.
    expected={"dir":("$ENV::EASYRSA_PKI","$EASYRSA_PKI","$"+"{ENV::EASYRSA_PKI}"),
              "database":("$dir/index.txt",),"new_certs_dir":("$dir/certs_by_serial",),
              "certificate":("$dir/ca.crt",),"private_key":("$dir/private/ca.key",),
              "serial":("$dir/serial",),"crl":("$dir/crl.pem",),"RANDFILE":("$dir/.rand",),
              "certs":("$dir",),"crl_dir":("$dir",)}
    for line in text.splitlines():
        stripped=line.strip()
        if not stripped or stripped.startswith(("#",";")): continue
        if stripped.startswith(".include"): raise RuntimeError("PKI custom include requires manual compatibility review")
        if "=" not in stripped: continue
        key,value=(x.strip() for x in stripped.split("=",1))
        value=value.split("#",1)[0].strip()
        if key in expected and value not in expected[key]:
            raise RuntimeError("PKI nonstandard CA path requires manual compatibility review: "+key)
        if key=="default_keyfile" and ("/" in value or "\\" in value):
            raise RuntimeError("PKI nonstandard request key path requires manual review")

def read_file(path):
    if not path.is_file(): raise RuntimeError("PKI required file missing: "+path.name)
    return path.read_bytes()

def probe(base,config,script):
    safe_probe_config(config)
    with tempfile.TemporaryDirectory(prefix="surena-pki-probe-") as d:
        root=Path(d); pki=root/"pki"
        shutil.copy2(base/"easyrsa",root/"easyrsa",follow_symlinks=True)
        shutil.copytree(base/"x509-types",root/"x509-types",symlinks=False)
        (root/"openssl-easyrsa.cnf").write_text(config)
        env={k:v for k,v in os.environ.items() if not k.startswith("EASYRSA_") and k not in ("EASYRSA","OPENSSL_CONF","IRANGATE_BACKUP_PASSPHRASE","NODE_TOKEN")}
        env.update(EASYRSA=str(root),EASYRSA_PKI=str(pki),EASYRSA_NO_VARS="1",EASYRSA_BATCH="1",EASYRSA_KEY_SIZE="2048",EASYRSA_REQ_CN="SURENA isolated CA")
        cmd=[root/"easyrsa","--batch"]
        run(cmd+["init-pki"],"probe-init",env,root,allow_initial_warning=True)
        (pki/"openssl-easyrsa.cnf").write_text(config)
        env["EASYRSA_SSL_CONF"]=str(pki/"openssl-easyrsa.cnf")
        run(cmd+["build-ca","nopass"],"probe-ca",env,root)
        env["EASYRSA_REQ_CN"]="surena-probe"
        run(cmd+["gen-req","surena-probe","nopass"],"probe-gen-req",env,root)
        run(cmd+["sign-req","client","surena-probe"],"probe-sign-req",env,root)
        run(["openssl","verify","-purpose","sslclient","-CAfile",pki/"ca.crt",pki/"issued/surena-probe.crt"],"probe-verify",env,root)
        safe=pki/"safessl-easyrsa.cnf"
        # EasyRSA 3.1.x uses transient config per invocation and exposes a
        # dedicated command for the optional persistent SafeSSL artifact.
        if not safe.is_file() and "make-safe-ssl" in script:
            run(cmd+["make-safe-ssl"],"probe-safe-ssl",env,root)
        if safe.is_file():
            return safe.read_text(),str(pki)
        if "safessl-easyrsa.cnf" in script and "EASYRSA_SAFE_CONF" in script:
            raise RuntimeError("PKI runtime did not generate its SafeSSL configuration")
        return None,None

def probe_candidate(base, candidate, script):
    try:
        safe_text, probe_pki = probe(base, candidate, script)
    except RuntimeError as exc:
        # Some EasyRSA builds reference the serial variable while omitting it
        # for particular invocations. Only a disposable issuance failure for
        # this exact variable permits removal of the imported field.
        diagnostics = str(exc)
        fallback = compatible_config(candidate, script, remove_serial=True)
        if (fallback == candidate or "OPENSSL_UNDEFINED_VARIABLE" not in diagnostics
                or "EASYRSA_REQ_SERIAL" not in diagnostics):
            raise
        candidate = fallback
        safe_text, probe_pki = probe(base, candidate, script)
    return candidate, safe_text, probe_pki

def atomic(path,data):
    fd,tmp=tempfile.mkstemp(prefix=".surena-cnf-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as out:
            os.fchmod(out.fileno(),0o600);out.write(data);out.flush();os.fsync(out.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)

def prepare(base,pki,validate_only=False,force=False,safety=SAFETY):
    if not pki.is_dir() or pki.is_symlink(): raise RuntimeError("PKI directory missing or unsafe")
    script=read_file(base/"easyrsa").decode()
    conf=pki/"openssl-easyrsa.cnf";safe=pki/"safessl-easyrsa.cnf";stamp=pki/".surena-easyrsa-compat-v1"
    for path in (conf,safe,stamp):
        if path.is_symlink(): raise RuntimeError("PKI configuration symlink refused: "+path.name)
    source=conf if conf.is_file() else base/"openssl-easyrsa.cnf"
    text=read_file(source).decode()
    candidate=compatible_config(text,script)
    def fingerprint():
        sha=hashlib.sha256()
        for path in (base/"easyrsa",conf,safe):
            sha.update(path.read_bytes() if path.is_file() else b"missing")
        for path in sorted((base/"x509-types").glob("*")):
            if path.is_file(): sha.update(path.name.encode()+path.read_bytes())
        sha.update(str(pki).encode())
        sha.update(run(["openssl","version"],"version").encode())
        return sha.hexdigest()
    if not force and not validate_only and candidate==text and conf.is_file() and stamp.is_file() and stamp.read_text()==fingerprint():
        return False
    # Verify the real/restored CA pair without signing or modifying its index.
    ca=pki/"ca.crt";ca_key=pki/"private/ca.key"
    if ca.exists() or ca_key.exists():
        if not ca.is_file() or not ca_key.is_file() or not (pki/"index.txt").is_file() or not (pki/"serial").is_file():
            raise RuntimeError("PKI existing CA incomplete; refusing repair")
        cert_pub=run(["openssl","x509","-in",ca,"-noout","-pubkey"],"existing-ca-cert")
        key_pub=run(["openssl","pkey","-in",ca_key,"-passin","pass:","-pubout"],"existing-ca-key")
        if not cert_pub.strip() or cert_pub.strip()!=key_pub.strip():
            raise RuntimeError("PKI existing CA certificate/key mismatch")
        server=pki/"issued/server.crt";server_key=pki/"private/server.key"
        if server.exists() or server_key.exists():
            if not server.is_file() or not server_key.is_file(): raise RuntimeError("PKI existing server certificate/key incomplete")
            server_pub=run(["openssl","x509","-in",server,"-noout","-pubkey"],"existing-server-cert")
            private_pub=run(["openssl","pkey","-in",server_key,"-passin","pass:","-pubout"],"existing-server-key")
            if not server_pub.strip() or server_pub.strip()!=private_pub.strip(): raise RuntimeError("PKI existing server certificate/key mismatch")
            run(["openssl","verify","-no_check_time","-CAfile",ca,server],"existing-server-verify")
    candidate,safe_text,probe_pki=probe_candidate(base,candidate,script)
    updates={}
    if not conf.is_file() or conf.read_text()!=candidate: updates[conf]=candidate.encode()
    if safe_text is not None:
        derived=safe_text.replace(probe_pki,str(pki)).encode()
        if not safe.is_file() or safe.read_bytes()!=derived: updates[safe]=derived
    if validate_only: return bool(updates)
    if updates:
        safety.mkdir(mode=0o700,parents=True,exist_ok=True)
        backup=Path(tempfile.mkdtemp(prefix="config-",dir=safety))
        for path in updates:
            if path.exists():
                shutil.copy2(path,backup/path.name)
                (backup/path.name).chmod(0o600)
        (backup/"changed.json").write_text(json.dumps([path.name for path in updates]))
        try:
            for path,data in updates.items(): atomic(path,data)
        except BaseException:
            for path in updates:
                original=backup/path.name
                if original.is_file(): atomic(path,original.read_bytes())
                else: path.unlink(missing_ok=True)
            raise
    digest=fingerprint().encode()
    if not stamp.is_file() or stamp.read_bytes()!=digest: atomic(stamp,digest)
    return bool(updates)

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--base",type=Path,default=BASE)
    ap.add_argument("--pki",type=Path)
    ap.add_argument("--validate-only",action="store_true")
    ap.add_argument("--force",action="store_true")
    ap.add_argument("--diagnose",nargs=2,metavar=("STAGE","EXIT"))
    args=ap.parse_args()
    if args.diagnose:
        stage,rc=args.diagnose
        if not re.fullmatch(r"[a-zA-Z0-9_-]+",stage): stage="unknown"
        print(diagnose(stage,sys.stdin.read(65536),int(rc)),file=sys.stderr)
        return
    changed=prepare(args.base,args.pki or args.base/"pki",args.validate_only,args.force)
    print("PKI_COMPATIBILITY_OK changed="+str(changed).lower(),file=sys.stderr)

if __name__=="__main__":
    try: main()
    except (RuntimeError,OSError,ValueError,UnicodeError) as exc:
        message=str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
        print("PKI_COMPATIBILITY_FAILED "+message,file=sys.stderr)
        sys.exit(1)
