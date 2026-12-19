#!/usr/bin/env python3
"""Local regression tests for Node security and production final accounting.

No installed service, VPN, database or real secret is touched.  Embedded
Agent/Control payloads are executed with temporary paths and loopback HTTP.
"""
import hashlib
import importlib.util
import json
import os
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
INSTALLER = (ROOT / "install-node.sh").read_text()
TOKEN = "t" * 64


def payload(tag, env):
    code = INSTALLER.split(f"<<'{tag}'\n", 1)[1].split(f"\n{tag}\n", 1)[0]
    namespace = {"__name__": "payload_test"}
    with patch.dict(os.environ, env, clear=False):
        exec(compile(code, tag, "exec"), namespace)
    return namespace


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def http_request(url, method="GET", token=TOKEN, body=None, context=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json"})
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context) if context else urllib.request.HTTPHandler())
    try:
        with opener.open(request, timeout=3) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.load(exc)


class FakeHandler:
    def __init__(self, address, authorization=""):
        self.client_address = (address, 12345)
        self.headers = {"Authorization": authorization}
        self.sent = None


def main():
    # Static fail-closed guards: the old open-token branches must not return.
    assert "if not TOKEN:\n        return True" not in INSTALLER
    assert "(not TOKEN) or" not in INSTALLER
    assert "head -c 32 /dev/urandom" in INSTALLER
    assert 'client-disconnect "$ACCOUNTING_HOOK disconnect"' in INSTALLER

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        spool = root / "spool"
        for name in ("starts", "finals", "done", "quarantine"):
            (spool / name).mkdir(parents=True)
        installation_id = "1" * 32
        (spool / "installation-id").write_text(installation_id + "\n")
        blocked = root / "blocked"; denied = root / "denied"
        blocked.mkdir(); denied.mkdir()
        clients = root / "clients"; clients.mkdir()
        server_conf = root / "server.conf"
        server_conf.write_text(
            'client-connect "/usr/local/sbin/irangate-node-accounting-hook.py connect"\n'
            'client-disconnect "/usr/local/sbin/irangate-node-accounting-hook.py disconnect"\n')
        status = root / "status.log"
        env = {
            "NODE_TOKEN": TOKEN,
            "NODE_MASTER_ALLOWLIST": "192.0.2.0/24",
            "NODE_BIND_HOST": "127.0.0.1",
            "NODE_TLS_MODE": "off",
            "NODE_TLS_CERT_FILE": "", "NODE_TLS_KEY_FILE": "",
            "NODE_TLS_CLIENT_CA_FILE": "",
            "NODE_ACCOUNTING_SPOOL": str(spool),
            "NODE_BLOCK_DIR": str(blocked), "NODE_DENY_DIR": str(denied),
            "NODE_CLIENT_DIR": str(clients), "NODE_SERVER_CONF": str(server_conf),
            "OPENVPN_STATUS_LOG_PATH": str(status),
        }
        os.environ.update(env)
        agent = payload("AGENT_PY_EOF", env)
        control = payload("CONTROL_PY_EOF", env)

        # Empty/short/wrong tokens and non-allowlisted sources fail closed.
        for namespace in (agent, control):
            assert namespace["valid_node_token"](TOKEN)
            assert not namespace["valid_node_token"]("")
            assert not namespace["valid_node_token"]("short")
            for bad in ("", "short", "x" * 64):
                handler = FakeHandler("192.0.2.10", "Bearer " + bad)
                assert not namespace["bearer_auth_ok"](handler)
            assert namespace["client_ip_allowed"](FakeHandler("192.0.2.10"))
            assert namespace["client_ip_allowed"](FakeHandler("127.0.0.1"))
            assert not namespace["client_ip_allowed"](FakeHandler("198.51.100.10"))
            with patch.dict(namespace, TOKEN="short"):
                try:
                    namespace["validate_runtime_config"]()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("short token accepted at startup")
            with patch.dict(namespace, TOKEN=""):
                try:
                    namespace["validate_runtime_config"]()
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("empty token accepted at startup")

        # Production hook: a short session is durably spooled even if no sync
        # ever observed it live.
        hook = load_module("node_accounting_hook", ROOT / "accounting-hook.py")
        hook.SPOOL = spool
        hook.BLOCK_DIR = blocked
        hook.DENY_DIR = denied
        hook.STATUS_FILE = "/etc/openvpn/openvpn-status.log"
        epoch = int(time.time()) - 5
        connect_env = {
            "common_name": "alice", "time_unix": str(epoch),
            "ifconfig_pool_remote_ip": "10.88.0.2",
            "trusted_ip": "192.0.2.1", "trusted_port": "1234",
        }
        start = hook.record_connect(connect_env, spool)
        session_uuid = start["session_uuid"]
        assert len(session_uuid) == 32
        # Agent live usage maps the status row to the same stable UUID.
        status.write_text(
            "CLIENT_LIST\talice\t192.0.2.1:1234\t10.88.0.2\t\t100\t200\t"
            f"2026-01-01 00:00:00\t{epoch}\talice\t1\t1\n")
        live = agent["irangate_parse_status_file"]()
        assert live[0]["session_uuid"] == session_uuid
        assert agent["security_status"]()["accounting_version"] == 1

        # OpenVPN passes a temp file path after "connect"; main must accept it
        # (regression: rejecting it AUTH_FAILED every node connection).
        carol_env = dict(connect_env, common_name="carol",
                         ifconfig_pool_remote_ip="10.88.0.4")
        with patch.dict(os.environ, carol_env):
            assert hook.main(["connect", "/tmp/client-connect.txt"]) == 0

        disconnect_env = dict(connect_env, bytes_received="150", bytes_sent="250")
        final = hook.record_disconnect(disconnect_env, spool)
        assert final["total_bytes"] == 400
        final_path = spool / "finals" / (session_uuid + ".json")
        assert final_path.is_file()
        # Duplicate disconnect does not create a second event or lose counters.
        assert hook.record_disconnect(disconnect_env, spool)["total_bytes"] == 400
        assert len(list((spool / "finals").glob("*.json"))) == 1

        page = control["production_final_page"](spool)
        assert page["production"] is True and page["installation_id"] == installation_id
        event = page["events"][0]
        assert event["session_uuid"] == session_uuid and event["total_bytes"] == 400
        # Wrong ack is refused and the spool file remains.
        refused = control["production_ack_batch"](spool, [dict(event, total_bytes=401)])
        assert refused["refused"] == [session_uuid] and final_path.exists()
        accepted = control["production_ack_batch"](spool, [event])
        assert accepted["accepted"][0]["already_acknowledged"] is False
        assert not final_path.exists() and (spool / "done" / session_uuid).is_file()
        replay = control["production_ack_batch"](spool, [event])
        assert replay["accepted"][0]["already_acknowledged"] is True

        # Ambiguous/missing-start disconnect evidence is quarantined, not billed.
        missing = dict(connect_env, common_name="bob",
                       ifconfig_pool_remote_ip="10.88.0.3",
                       bytes_received="10", bytes_sent="20")
        assert hook.record_disconnect(missing, spool) is None
        assert len(list((spool / "quarantine").glob("*.event"))) == 1

        # Control HTTP: GET mutations are 405 and do not mutate; POST works.
        control["BLOCK_DIR"] = blocked
        control["DENY_DIR"] = denied
        control["ACCOUNTING_ROOT"] = spool
        server = control["make_http_server"](control["H"], 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            assert http_request(base + "/health", token="wrong")[0] == 401
            status_code, health = http_request(base + "/health")
            assert status_code == 200 and health["control_mutations_post_only"] is True
            assert http_request(base + "/deny-node-client?name=alice")[0] == 405
            assert not (denied / "alice").exists()
            with patch.dict(control, kill_client=Mock(return_value=True)):
                status_code, reply = http_request(
                    base + "/deny-node-client", method="POST", body={"name": "alice"})
                assert status_code == 200 and reply["denied"] is True
                assert (denied / "alice").is_file()
            assert http_request(base + "/allow-node-client?name=alice")[0] == 405
            assert (denied / "alice").exists()
            status_code, _ = http_request(
                base + "/allow-node-client", method="POST", body={"name": "alice"})
            assert status_code == 200 and not (denied / "alice").exists()
            assert http_request(base + "/block-client?name=alice")[0] == 405
            assert http_request(base + "/kick-session?name=alice")[0] == 405
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=3)

        # Agent HTTP auth + complete usage inventory.
        agent_server = agent["make_http_server"](agent["Handler"], 0)
        thread = threading.Thread(target=agent_server.serve_forever, daemon=True)
        thread.start()
        agent_base = f"http://127.0.0.1:{agent_server.server_address[1]}"
        try:
            assert http_request(agent_base + "/usage", token="wrong")[0] == 401
            status_code, usage = http_request(agent_base + "/usage")
            assert status_code == 200 and usage["complete"] is True
            assert usage["installation_id"] == installation_id
        finally:
            agent_server.shutdown(); agent_server.server_close(); thread.join(timeout=3)

        # TLS required: missing files fail startup; a generated self-signed
        # certificate works through Master-side CA/pin verification.
        with patch.dict(control, TLS_MODE_RAW="required", TLS_CERT_FILE="", TLS_KEY_FILE=""):
            try:
                control["validate_runtime_config"]()
            except RuntimeError:
                pass
            else:
                raise AssertionError("TLS required without certificate accepted")
        cert = root / "server.crt"; key = root / "server.key"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256",
            "-days", "2", "-nodes", "-keyout", str(key), "-out", str(cert),
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        key.chmod(0o600)
        tls_env = dict(env, NODE_TLS_MODE="required",
                       NODE_TLS_CERT_FILE=str(cert), NODE_TLS_KEY_FILE=str(key))
        tls_control = payload("CONTROL_PY_EOF", tls_env)
        tls_server = tls_control["make_http_server"](tls_control["H"], 0)
        thread = threading.Thread(target=tls_server.serve_forever, daemon=True)
        thread.start()
        try:
            sync = load_module(
                "node_usage_sync",
                REPO / "deploy/master/scripts/irangate-node-usage-sync.py")
            node = {"agent_url": f"https://localhost:{tls_server.server_address[1]}",
                    "control_url": f"https://localhost:{tls_server.server_address[1]}",
                    "token": TOKEN, "tls_ca_file": str(cert)}
            health = sync.http_json(node, node["control_url"] + "/health")
            assert health["tls_enabled"] is True
            der = ssl.PEM_cert_to_DER_cert(cert.read_text())
            pin = hashlib.sha256(der).hexdigest()
            pinned = dict(node, tls_ca_file="", tls_pin_sha256=pin)
            assert sync.http_json(pinned, node["control_url"] + "/health")["success"]
            wrong_pin = dict(pinned, tls_pin_sha256="0" * 64)
            try:
                sync.http_json(wrong_pin, node["control_url"] + "/health")
            except ssl.SSLError:
                pass
            else:
                raise AssertionError("wrong TLS pin accepted")
        finally:
            tls_server.shutdown(); tls_server.server_close(); thread.join(timeout=3)

        # Sync ack receipts: accepted receipts clear the Master spool session;
        # refused receipts are retained for replay.
        sync = load_module(
            "node_usage_sync_ack",
            REPO / "deploy/master/scripts/irangate-node-usage-sync.py")
        state = {"uuid_sessions": {
            installation_id + ":" + session_uuid: {
                "installation_id": installation_id, "session_uuid": session_uuid,
                "client_name": "alice", "acked": False, "connected": False,
            }}}
        receipt = {"installation_id": installation_id, "event": event}
        node = {"agent_url": "http://127.0.0.1:8091", "token": TOKEN}
        with patch.object(sync, "http_json", return_value={
                "success": True, "production": True,
                "accepted": [{"event_id": session_uuid, "success": True}],
                "refused": []}):
            assert sync.process_ack_receipts(
                state, {installation_id: node}, [receipt]) == []
        assert state["uuid_sessions"][installation_id + ":" + session_uuid]["acked"]
        state["uuid_sessions"][installation_id + ":" + session_uuid]["acked"] = False
        with patch.object(sync, "http_json", return_value={
                "success": True, "production": True,
                "accepted": [], "refused": [session_uuid]}):
            assert sync.process_ack_receipts(
                state, {installation_id: node}, [receipt]) == [receipt]

        # Upgrade pure functions: weak token/allowlist and custom hooks refuse.
        upgrade = load_module("node_upgrade", ROOT / "upgrade-pki-safe.py")
        assert Path("/usr/local/sbin/irangate-node-pki-compat") in upgrade.OPTIONAL_EXISTING
        assert Path("/opt/irangate-node-agent/agent.py") not in upgrade.OPTIONAL_EXISTING
        assert upgrade.valid_token(TOKEN) and not upgrade.valid_token("short")
        assert upgrade.validate_allowlist("192.0.2.10,2001:db8::/32")
        for bad in ("", "0.0.0.0/0", "not-an-ip"):
            try:
                upgrade.validate_allowlist(bad)
            except RuntimeError:
                pass
            else:
                raise AssertionError("bad allowlist accepted: " + bad)
        conf = upgrade.accounting_server_conf(
            "port 1194\nstatus /etc/openvpn/openvpn-status.log\n"
            "client-connect /etc/openvpn/irangate-client-connect.sh\n")
        assert upgrade.accounting_is_active(conf)
        assert conf.count("status /etc/openvpn/openvpn-status.log 10") == 1
        # Capacity widening: /24 node pool -> /16 topology subnet, NAT /16,
        # idempotent, custom networks untouched, ipp entries preserved.
        legacy = ("port 1194\ntopology subnet\n"
                  "server 10.88.0.0 255.255.255.0\n"
                  "ifconfig-pool-persist /etc/openvpn/server/ipp.txt\n"
                  "status /etc/openvpn/openvpn-status.log\n")
        widened_conf = upgrade.accounting_server_conf(legacy)
        assert "server 10.88.0.0 255.255.0.0" in widened_conf
        assert "max-clients 4096" in widened_conf
        assert widened_conf.count("topology subnet") == 1
        assert upgrade.accounting_server_conf(widened_conf) == widened_conf
        assert upgrade.capacity_is_widened(widened_conf)
        assert not upgrade.capacity_is_widened(legacy)
        assert upgrade.widen_node_server_conf(
            "server 10.99.0.0 255.255.255.0\n") == "server 10.99.0.0 255.255.255.0\n"
        assert upgrade.widen_nat_script('VPN_NET="10.88.0.0/24"\n') == 'VPN_NET="10.88.0.0/16"\n'
        assert upgrade.sanitize_ipp(
            "alice,10.88.0.2\nbob,10.88.0.1\ncarol,10.88.1.9\ndave,10.8.0.2\n"
        ) == "alice,10.88.0.2\ncarol,10.88.1.9\n"
        try:
            upgrade.widen_node_server_conf(
                "server 10.88.0.0 255.255.255.0\nserver 10.88.0.0 255.255.0.0\n")
        except RuntimeError:
            pass
        else:
            raise AssertionError("duplicate node server directive accepted")
        try:
            upgrade.accounting_server_conf("client-connect /opt/custom-hook.sh\n")
        except RuntimeError:
            pass
        else:
            raise AssertionError("custom OpenVPN hook silently replaced")

    print("NODE_SECURITY_ACCOUNTING_REGRESSION=PASS")


if __name__ == "__main__":
    main()
