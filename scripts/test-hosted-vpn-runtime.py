#!/usr/bin/env python3
"""Real OpenVPN and WireGuard traffic, using only disposable CI namespaces.

Run in an isolated hosted runner, under unshare --mount --net --propagation
private. Only selected production control functions are loaded, not installers,
database initialization, host firewall scripts or production credentials.
"""
import ast
import csv
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

if (not __debug__ or os.geteuid() != 0
        or os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.stat("/proc/self/ns/net").st_ino == os.stat("/proc/1/ns/net").st_ino
        or os.stat("/proc/self/ns/mnt").st_ino == os.stat("/proc/1/ns/mnt").st_ino):
    raise SystemExit("Requires a GitHub-hosted disposable network/mount namespace")

repo = Path(__file__).resolve().parents[1]
os.umask(0o077)

def run(*args, check=True, input=None, timeout=20):
    return subprocess.run(args, text=True, input=input, capture_output=True,
                          check=check, timeout=timeout)

def cmd(*args, **kwargs):
    return run(*args, **kwargs).stdout.strip()

def wait(label, predicate, seconds=45):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            print(label + "=PASS", flush=True)
            return
        time.sleep(0.5)
    raise AssertionError(label + " timed out")

def select_defs(source, functions, classes, namespace):
    selected = [n for n in ast.parse(source).body
                if (isinstance(n, ast.FunctionDef) and n.name in functions)
                or (isinstance(n, ast.ClassDef) and n.name in classes)]
    assert {n.name for n in selected} == functions | classes
    exec(compile(ast.Module(body=selected, type_ignores=[]),
                 "<production-definitions>", "exec"), namespace)

source = (repo / "node/install-node.sh").read_text()
control = source.split("<<'CONTROL_PY_EOF'\n", 1)[1].split("\nCONTROL_PY_EOF\n", 1)[0]
node = dict(csv=csv, hashlib=hashlib, ipaddress=ipaddress, os=os, re=re, socket=socket, stat=stat, time=time,
            json=json, urlparse=urlparse, parse_qs=parse_qs,
            TOKEN="isolated-ci-token", BaseHTTPRequestHandler=BaseHTTPRequestHandler,
            MANAGEMENT_LOCK=threading.Lock())
select_defs(control, {"send_json", "auth_ok", "clean_name", "management_command",
                      "kill_exact_session", "client_is_connected", "disconnect_client",
                      "node_block_runtime", "node_has_client_files", "store_client_block",
                      "block_client_and_verify"}, {"H"}, node)
master = dict(urllib=urllib, json=json, ipaddress=ipaddress, hashlib=hashlib, re=re,
              ThreadPoolExecutor=ThreadPoolExecutor,
              get_nodes=lambda: [{"id": "ci-node", "agent_url": "http://127.0.0.1:8091",
                                  "token": "isolated-ci-token"}])
select_defs((repo / "deploy/master/scripts/irangate-pg-enforcer.py").read_text(),
            {"node_url", "find_node_for_source", "valid_remote_endpoint", "node_kick_exact",
             "node_control_payload", "node_acknowledges", "valid_node_block_identity", "get_block_nodes",
             "is_remote_node", "node_transport_identity", "block_node_client", "backend_retry_targets"},
            {"NoNodeRedirect"}, master)

def status():
    try:
        with socket.create_connection(("127.0.0.1", 7505), timeout=1) as sock:
            ok, data = node["management_command"](sock, "status 3", time.monotonic() + 3)
        if ok:
            return [r for r in csv.reader(data.splitlines(), delimiter="\t")
                    if len(r) > 3 and r[0] == "CLIENT_LIST"]
    except OSError:
        pass
    return []

def ping(ns, address, interface):
    return run("ip", "netns", "exec", ns, "ping", "-I", interface,
               "-c", "1", "-W", "1", address, check=False, timeout=4).returncode == 0

def keypair(work, name):
    key = cmd("wg", "genkey")
    path = work / (name + ".key")
    path.write_text(key + "\n")
    return str(path), cmd("wg", "pubkey", input=key + "\n")

processes = []
namespaces = []
http = None
thread = None
with tempfile.TemporaryDirectory(prefix="surena-hosted-vpn-") as tmp:
    work = Path(tmp)
    def start(name, args):
        with (work / (name + ".log")).open("wb") as log:
            proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT)
        processes.append(proc)
        return proc

    try:
        cmd("ip", "link", "set", "lo", "up")
        for idx, ns in enumerate(("qa-old", "qa-new"), start=1):
            cmd("ip", "netns", "add", ns)
            namespaces.append(ns)
            host, peer = "qa-h" + str(idx), "qa-c" + str(idx)
            cmd("ip", "link", "add", host, "type", "veth", "peer", "name", peer)
            cmd("ip", "link", "set", peer, "netns", ns)
            cmd("ip", "addr", "add", f"10.221.{idx}.1/24", "dev", host)
            cmd("ip", "link", "set", host, "up")
            cmd("ip", "-n", ns, "link", "set", "lo", "up")
            cmd("ip", "-n", ns, "addr", "add", f"10.221.{idx}.2/24", "dev", peer)
            cmd("ip", "-n", ns, "link", "set", peer, "up")

        # Synthetic, short-lived test CA and certificates. Both OpenVPN
        # clients deliberately use the same common name but distinct sessions.
        ca, cakey = str(work / "ca.crt"), str(work / "ca.key")
        cmd("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=Surena CI CA", "-keyout", cakey, "-out", ca,
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        def cert(name, eku):
            key, csr, crt, ext = (str(work / (name + x)) for x in (".key", ".csr", ".crt", ".ext"))
            Path(ext).write_text("basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=" + eku + "\n")
            cmd("openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
                "-subj", "/CN=" + name, "-keyout", key, "-out", csr)
            cmd("openssl", "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", cakey,
                "-CAcreateserial", "-out", crt, "-days", "1", "-extfile", ext)
            return ["--ca", ca, "--cert", crt, "--key", key]
        server_cert = cert("ci-server", "serverAuth")
        client_cert = cert("ci-shared", "clientAuth")
        for folder in ("blocked", "denied", "issued", "profiles"):
            (work / folder).mkdir()
        (work / "issued/ci-shared.crt").write_bytes((work / "ci-shared.crt").read_bytes())
        boot = work / "boot-id"
        boot.write_text("3b7349b3-8764-431f-9f2d-cd9043d47fe3")
        node.update(BLOCK_DIR=work / "blocked", BOOT_ID=boot, QUOTA_CERT_DIR=work / "issued",
                    QUOTA_PROFILE_DIR=work / "profiles")
        guard = work / "client-connect"
        guard_source = source.split("<<'CONNECT_GUARD_EOF'\n", 1)[1].split("\nCONNECT_GUARD_EOF\n", 1)[0]
        guard.write_text(guard_source.replace("/etc/openvpn/blocked-clients", str(work / "blocked"))
                                     .replace("/etc/openvpn/node-denied-clients", str(work / "denied")) + "\n")
        guard.chmod(0o700)
        server = start("server", ["openvpn", "--dev", "qa-server", "--dev-type", "tun",
                       "--proto", "udp4", "--port", "1194", "--topology", "subnet",
                       "--server", "10.222.0.0", "255.255.255.0",
                       "--duplicate-cn", "--dh", "none", "--management", "127.0.0.1", "7505",
                       "--script-security", "2", "--client-connect", str(guard),
                       "--keepalive", "2", "12", "--verb", "3"] + server_cert)
        def ready():
            if server.poll() is not None:
                raise RuntimeError("OpenVPN server exited")
            try:
                with socket.create_connection(("127.0.0.1", 7505), timeout=1):
                    return True
            except OSError:
                return False
        wait("REAL_OPENVPN_SERVER", ready)

        def client(ns, idx):
            return start(ns, ["ip", "netns", "exec", ns, "openvpn", "--client",
                              "--dev", "qa-tun", "--dev-type", "tun", "--proto", "udp4",
                              "--remote", f"10.221.{idx}.1", "1194", "--nobind",
                              "--route-nopull", "--remote-cert-tls", "server",
                              "--connect-retry-max", "1", "--remap-usr1", "SIGTERM",
                              "--verb", "3"] + client_cert)
        old = client("qa-old", 1)
        wait("OLD_OPENVPN_TRAFFIC", lambda: ping("qa-old", "10.222.0.1", "qa-tun"))
        new = client("qa-new", 2)
        wait("NEW_OPENVPN_TRAFFIC", lambda: ping("qa-new", "10.222.0.1", "qa-tun"))
        wait("TWO_REAL_OPENVPN_SESSIONS", lambda: len(status()) == 2)
        rows = status()
        old_row = next(r for r in rows if r[2].startswith("10.221.1.2:"))
        new_row = next(r for r in rows if r[2].startswith("10.221.2.2:"))
        assert old_row[1] == new_row[1] == "ci-shared"
        assert old_row[3] != new_row[3]

        # A separate, real kernel WireGuard tunnel must keep passing traffic
        # while the OpenVPN session is evicted through the real HTTP handler.
        sk, sp = keypair(work, "wg-server")
        ck, cp = keypair(work, "wg-client")
        cmd("ip", "link", "add", "qa-wg", "type", "wireguard")
        cmd("ip", "addr", "add", "10.223.0.1/24", "dev", "qa-wg")
        cmd("wg", "set", "qa-wg", "private-key", sk, "listen-port", "51820",
            "peer", cp, "allowed-ips", "10.223.0.2/32")
        cmd("ip", "link", "set", "qa-wg", "up")
        cmd("ip", "-n", "qa-new", "link", "add", "qa-wg", "type", "wireguard")
        cmd("ip", "-n", "qa-new", "addr", "add", "10.223.0.2/24", "dev", "qa-wg")
        cmd("ip", "netns", "exec", "qa-new", "wg", "set", "qa-wg",
            "private-key", ck, "peer", sp, "allowed-ips", "10.223.0.1/32",
            "endpoint", "10.221.2.1:51820", "persistent-keepalive", "2")
        cmd("ip", "-n", "qa-new", "link", "set", "qa-wg", "up")
        wait("REAL_WIREGUARD_TRAFFIC", lambda: ping("qa-new", "10.223.0.1", "qa-wg"))
        def transfer():
            row = cmd("wg", "show", "qa-wg", "transfer").split()
            assert row[0] == cp
            return tuple(map(int, row[1:]))
        before = transfer()

        http = ThreadingHTTPServer(("127.0.0.1", 5024), node["H"])
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        kick = master["node_kick_exact"]
        assert not kick("ci-node", "wrong-user", old_row[2], old_row[3])[0]
        assert not kick("ci-node", "ci-shared", old_row[2], new_row[3])[0]
        assert ping("qa-old", "10.222.0.1", "qa-tun")
        assert ping("qa-new", "10.222.0.1", "qa-tun")
        print("WRONG_SESSION_REJECTED_WITH_REAL_TRAFFIC=PASS", flush=True)
        ok, message = kick("ci-node", "ci-shared", old_row[2], old_row[3])
        assert ok, message
        wait("EXACT_OLD_SESSION_REMOVED", lambda: len(status()) == 1 and status()[0][2] == new_row[2])
        assert not ping("qa-old", "10.222.0.1", "qa-tun")
        for _ in range(3):
            assert ping("qa-new", "10.222.0.1", "qa-tun")
            assert ping("qa-new", "10.223.0.1", "qa-wg")
        after = transfer()
        assert all(a > b for a, b in zip(after, before))
        assert not kick("ci-node", "ci-shared", old_row[2], old_row[3])[0]
        assert ping("qa-new", "10.222.0.1", "qa-tun")
        print("REAL_NODE_KICK_NEWEST_SESSION_AND_WG_CONTINUITY=PASS", flush=True)

        old_node = master["get_block_nodes"]()[0]
        absent = master["block_node_client"](old_node, "ci-unknown")
        assert absent["ok"] and absent["block_state"] == "absent", absent
        assert not (work / "blocked/ci-unknown").exists()
        assert ping("qa-new", "10.222.0.1", "qa-tun")

        boot.write_text("8f74fdb4-3c28-4bd0-9d6f-4fa9aa1f55f1")
        replacement = master["get_block_nodes"]()[0]
        assert master["backend_retry_targets"]({"nodes": [absent]}, [replacement], "block")
        verified_absence = master["block_node_client"](replacement, "ci-unknown", absent)
        assert verified_absence["ok"] and verified_absence["block_state"] == "absent", verified_absence
        assert not (work / "blocked/ci-unknown").exists()
        print("REAL_NODE_REPLACEMENT_ABSENT_CLIENT_UNTOUCHED=PASS", flush=True)

        blocked = master["block_node_client"](replacement, "ci-shared")
        assert blocked["ok"] and blocked["block_state"] == "blocked", blocked
        assert (work / "blocked/ci-shared").is_file() and not status()
        assert ping("qa-new", "10.223.0.1", "qa-wg")
        if new.poll() is None:
            new.terminate()
            new.wait(timeout=5)
        client("qa-new", 2)
        wait("REAL_NODE_BLOCK_REJECTS_RECONNECT", lambda:
             "AUTH_FAILED" in (work / "qa-new.log").read_text() and not status())
    except Exception:
        for log in sorted(work.glob("*.log")):
            print("=== " + log.name + " ===", flush=True)
            print(log.read_text(errors="replace")[-5000:], flush=True)
        raise
    finally:
        if http is not None:
            http.shutdown()
            http.server_close()
            thread.join(timeout=3)
        for proc in reversed(processes):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        for ns in reversed(namespaces):
            cmd("ip", "netns", "delete", ns)
print("HOSTED_REAL_VPN_RUNTIME_QA=PASS", flush=True)
