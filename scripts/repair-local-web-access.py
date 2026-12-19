#!/usr/bin/env python3
"""Explicit repair for a dedicated local-only Master; never rewrite arbitrary sites."""
import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("web_gate", Path(__file__).with_name("check-master-web-access.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
NGINX = Path("/etc/nginx")
MANAGED = ("irangate-panel-domain.conf", "irangate-subscription.conf", "irangate-acme-temp.conf")


def run(*cmd):
    subprocess.run(cmd, check=True, timeout=30, stdout=subprocess.DEVNULL)


def safe_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("unsafe nginx directory " + str(path))


def repair():
    cfg = gate.settings()
    if cfg.get("PANEL_DOMAIN"):
        raise ValueError("refusing local-only repair on a TLS/domain master")
    panel = gate.port(cfg.get("WEBPANEL_PORT", ""))
    sub = gate.port(cfg.get("SUBSCRIPTION_PORT", ""))
    if panel == sub:
        raise ValueError("panel and subscription ports conflict")
    for p in (NGINX, NGINX / "conf.d", NGINX / "sites-enabled"):
        safe_directory(p)
    files = [NGINX / "conf.d" / name for name in MANAGED]
    default = NGINX / "sites-enabled/default"
    if default.is_symlink() and default.resolve() == NGINX / "sites-available/default":
        files.append(default)
    # Existing managed configuration is held in process memory only.
    previous = {}
    for p in files:
        if p.is_symlink():
            if p != default:
                raise ValueError("managed nginx file is a symlink; review manually")
            previous[p] = ("link", os.readlink(p), None)
        elif p.exists():
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
                raise ValueError("unsafe managed nginx file " + str(p))
            previous[p] = ("file", p.read_bytes(), stat.S_IMODE(st.st_mode))
        else:
            previous[p] = ("absent", None, None)

    def write(path, content, mode=0o644):
        fd, tmp = tempfile.mkstemp(prefix=".surena-local-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as out:
                os.fchmod(out.fileno(), mode)
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # Only the subscription listener is needed; the panel is accessed
    # directly over SSH forwarding to its already-loopback backend.
    text = f"""server {{
    listen 127.0.0.1:{sub};
    server_name _;
    location ^~ /sub/ {{
        proxy_pass http://127.0.0.1:{panel}/sub/;
        proxy_set_header Host 127.0.0.1:{sub};
        proxy_set_header X-Forwarded-Host 127.0.0.1:{sub};
        proxy_set_header X-Forwarded-Proto http;
    }}
    location / {{ return 404; }}
}}
""".encode()
    try:
        for p in files:
            if p.exists() or p.is_symlink():
                p.unlink()
        write(NGINX / "conf.d/irangate-subscription.conf", text)
        run("nginx", "-t")
        run("systemctl", "reload", "nginx")
    except BaseException:
        for p, (kind, value, mode) in previous.items():
            if p.exists() or p.is_symlink():
                p.unlink()
            if kind == "link":
                p.symlink_to(value)
            elif kind == "file":
                write(p, value, mode)
        run("nginx", "-t")
        run("systemctl", "reload", "nginx")
        raise
    # The strict gate is still mandatory. If an unrelated public web
    # listener remains, leave our sites private and ask the owner to fix it.
    subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("check-master-web-access.py"))], check=True, timeout=120)
    print("LOCAL_WEB_REPAIR_PASS (VPN services and panel database unchanged)")


if __name__ == "__main__":
    if os.geteuid() != 0 or sys.argv[1:] != ["--apply-local"]:
        raise SystemExit("Root only; explicitly select --apply-local on a dedicated test master")
    try:
        repair()
    except Exception:
        raise SystemExit("LOCAL_WEB_REPAIR_FAILED: inspect nginx config/listeners; do not bypass access gate")
