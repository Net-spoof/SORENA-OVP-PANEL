#!/usr/bin/env python3
"""Fixture tests for narrow, idempotent logrotate systemd drop-in."""
import importlib.machinery
import importlib.util
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

source = Path(__file__).resolve().parents[1] / "deploy/master/scripts/irangate-install-logrotate-access"
loader = importlib.machinery.SourceFileLoader("logrotate_access", str(source))
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)


def fixture(root):
    (root / "etc/openvpn/logs").mkdir(parents=True)
    (root / "etc/systemd/system").mkdir(parents=True)
    return root / "etc/systemd/system/logrotate.service.d/surena-openvpn.conf"


def reject(callback):
    try:
        callback()
    except (RuntimeError, OSError):
        return
    raise AssertionError("unsafe state accepted")


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    target = fixture(root)
    calls = []
    effective = True
    def runner(*args):
        calls.append(args)
        if args[1:] == ("show", "-p", "LoadState", "--value", "logrotate.service"):
            return "loaded"
        if args[1:] == ("daemon-reload",):
            return ""
        if args[1:] == ("show", "-p", "ReadWritePaths", "--value", "logrotate.service"):
            return "/var/log /etc/openvpn/logs" if effective else "/var/log"
        raise AssertionError("unexpected command " + str(args))
    apply = lambda: mod.install_access(root, runner, os.getuid())
    apply()
    assert target.read_bytes() == b"[Service]\nReadWritePaths=/etc/openvpn/logs\n"
    assert target.stat().st_mode & 0o777 == 0o644
    inode = target.stat().st_ino
    apply()
    assert target.stat().st_ino == inode
    target.write_text("[Service]\nProtectSystem=false\n")
    reject(apply)
    assert target.read_text() == "[Service]\nProtectSystem=false\n"
    target.unlink()
    target.symlink_to(root / "missing")
    reject(apply)
    assert target.is_symlink()
    target.unlink()
    effective = False
    reject(apply)
    assert not target.exists()
    effective = True
    with patch.object(mod.os, "statvfs", return_value=type("FS", (), {"f_flag": os.ST_RDONLY})()):
        reject(apply)
    assert not target.exists()
    apply()
    assert target.exists()
    assert all(c[1] in ("show", "daemon-reload") for c in calls)
print("LOGROTATE_OPENVPN_ACCESS_REGRESSION=PASS")
