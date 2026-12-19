#!/usr/bin/env python3
from pathlib import Path
import argparse
import json
import time
import subprocess
import socket
import urllib.request
import urllib.parse
import urllib.error
import base64
import hashlib
import hmac
import re
import csv
import ipaddress
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

ENV = Path("/etc/irangate-db.env")
NODES_FILE = Path("/opt/irangate/webpanel/nodes.json")
BLOCK_DIR = Path("/etc/openvpn/blocked-clients")
WEBPANEL_ENV = Path("/etc/irangate/webpanel.env")

def load_env():
    d = {}
    for line in ENV.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d

def gb(n):
    try:
        return f"{int(n) / 1024 / 1024 / 1024:.2f} GB"
    except Exception:
        return "0 GB"

def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default

def get_nodes():
    try:
        data = json.loads(NODES_FILE.read_text())
    except FileNotFoundError:
        return []
    if isinstance(data, dict):
        data = data.get("nodes")
    if not isinstance(data, list) or not all(isinstance(node, dict) for node in data):
        raise ValueError("Invalid node inventory")
    return data

def node_url(node, path, name):
    agent = node.get("agent_url", "")
    try:
        parsed = urllib.parse.urlparse(agent)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return ""
        host = parsed.hostname
    except (ValueError, TypeError):
        return ""
    if ":" in host:
        host = "[" + host + "]"
    return f"{parsed.scheme}://{host}:5024{path}?name={urllib.parse.quote(name, safe='')}"


class NoNodeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def node_acknowledges(payload, name):
    return (isinstance(payload, dict) and payload.get("success") is True
            and payload.get("name") == name)

def node_control_payload(node, path, name, instance=None, timeout=5):
    url = node_url(node, path, name)
    if not url:
        raise ValueError("empty_url")
    token = node.get("token", "")
    if not token:
        raise ValueError("missing_token")
    if instance is not None:
        url += "&" + urllib.parse.urlencode({"node_instance": instance})
    req = urllib.request.Request(url, data=b"", method="POST", headers={
        "Authorization": "Bearer " + token,
    })
    opener = urllib.request.build_opener(NoNodeRedirect(), urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as response:
        raw = response.read(8193)
    if len(raw) > 8192:
        raise RuntimeError("oversized node acknowledgement")
    return json.loads(raw)


def call_node(node, path, name):
    node_name = node.get("id") or node.get("name") or "node"

    try:
        payload = node_control_payload(node, path, name)
        if not node_acknowledges(payload, name):
            raise RuntimeError("node did not acknowledge exact client action")
        print(f"NODE OK {node_name}: {path} {name}")
        return True, "ok"
    except Exception as e:
        print(f"NODE FAIL {node_name}: {path} {name}: {e}")
        return False, str(e)

def local_management_ports():
    ports = [7505]
    path = Path("/opt/irangate/routing/openvpn-port-locations.json")
    if path.exists():
        for item in json.loads(path.read_text())["locations"]:
            port = item.get("management_port")
            if item.get("enabled", True) and type(port) is int and 7511 <= port <= 7710:
                ports.append(port)
    return sorted(set(ports))


def management_response(port, command):
    # The management interface is asynchronous. Sending "quit" together
    # with a request (or closing stdin immediately) can discard its reply.
    # Wait for the complete status terminator or command acknowledgement.
    if type(port) is not int or not 1 <= port <= 65535:
        return False, ""
    if not isinstance(command, str) or "\n" in command or "\r" in command:
        return False, ""
    status = command == "status 3"
    if not status and not command.startswith("kill "):
        return False, ""
    deadline = time.monotonic() + 6
    received = bytearray()
    pending = bytearray()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            sock.sendall((command + "\n").encode("utf-8"))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                received.extend(chunk)
                if len(received) > 8 * 1024 * 1024:
                    return False, ""
                pending.extend(chunk)
                while b"\n" in pending:
                    line, _, rest = pending.partition(b"\n")
                    pending = bytearray(rest)
                    line = line.rstrip(b"\r")
                    if status and line == b"END":
                        return True, received.decode("utf-8", "replace")
                    if line.startswith(b"ERROR:"):
                        return not status, received.decode("utf-8", "replace")
                    if not status and line.startswith(b"SUCCESS:"):
                        return True, received.decode("utf-8", "replace")
    except OSError:
        pass
    return False, ""


def local_block(name):
    if name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name):
        raise ValueError("Invalid client name")
    BLOCK_DIR.mkdir(parents=True, exist_ok=True)
    (BLOCK_DIR / name).write_text("blocked\n")
    ok = True
    for port in local_management_ports():
        try:
            management_response(port, "kill " + name)
            complete, output = management_response(port, "status 3")
            rows = list(csv.reader(output.splitlines(), delimiter="\t"))
            header = any(row[:3] == ["HEADER", "CLIENT_LIST", "Common Name"] for row in rows)
            absent = all(len(row) >= 3 and row[1] and row[1] != name
                         for row in rows if row[:1] == ["CLIENT_LIST"])
            ok = ok and complete and header and absent
        except (OSError,subprocess.SubprocessError):
            ok = False
    print(f"LOCAL BLOCK {name}")
    return ok


_NODE_INSTALLATION_CACHE = {}


def node_usage_installation_id(node):
    """Authenticated /usage probe returning the node's installation id.

    Production presence rows use source_id "node-uuid:<installation_id>",
    which never appears in nodes.json, so the connection-limit enforcer
    must resolve it from the node itself. Fail safe: any error, redirect,
    oversized or malformed reply yields "" (no node, no kick).
    """
    agent = str(node.get("agent_url") or "").strip()
    token = node.get("token", "")
    try:
        parsed = urllib.parse.urlparse(agent)
    except (ValueError, TypeError):
        return ""
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query
            or parsed.fragment or parsed.path not in ("", "/") or not token):
        return ""
    url = agent.rstrip("/") + "/usage"
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": "Bearer " + token,
    })
    try:
        opener = urllib.request.build_opener(NoNodeRedirect(), urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=3) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            return ""
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, TypeError):
        return ""
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return ""
    installation = str(payload.get("installation_id") or "").strip().lower()
    return installation if re.fullmatch(r"[0-9a-f]{32}", installation) else ""


def _declared_installation_id(node):
    for key in ("installation_id", "node_installation_id",
                "accounting_installation_id", "install_id"):
        value = str(node.get(key) or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{32}", value):
            return value
    return ""


def _node_installation_id(node):
    declared = _declared_installation_id(node)
    if declared:
        return declared
    cache_key = (str(node.get("id") or node.get("name") or ""),
                 str(node.get("agent_url") or ""))
    if cache_key not in _NODE_INSTALLATION_CACHE:
        _NODE_INSTALLATION_CACHE[cache_key] = node_usage_installation_id(node)
    return _NODE_INSTALLATION_CACHE[cache_key]


def find_node_for_source(source_id):
    sid = str(source_id or "").strip().lower()
    if not sid:
        return None

    nodes = get_nodes()
    for node in nodes:
        vals = [
            node.get("id"),
            node.get("name"),
            node.get("node_id"),
            node.get("node_name"),
        ]

        for v in vals:
            if str(v or "").strip().lower() == sid:
                return node

    # Production node sessions are keyed by accounting installation id:
    # source_id = "node-uuid:<32-hex installation_id>".
    match = re.fullmatch(r"node-uuid:([0-9a-f]{32})", sid)
    if not match:
        return None
    wanted = match.group(1)
    remote = [node for node in nodes if is_remote_node(node)]
    # Field matches first; only probe /usage when no node declares it.
    matches = [node for node in remote
               if _declared_installation_id(node) == wanted]
    if not matches:
        matches = [node for node in remote
                   if _node_installation_id(node) == wanted]
    # Ambiguous identity must never kick a session on the wrong node.
    return matches[0] if len(matches) == 1 else None

def node_temp_kick_session(source_id, name):
    node = find_node_for_source(source_id)
    if not node:
        msg = f"NODE NOT FOUND source={source_id}"
        print(msg)
        return False, msg

    node_name = node.get("id") or node.get("name") or source_id

    ok1, msg1 = call_node(node, "/block-client", name)
    time.sleep(2)
    ok2, msg2 = call_node(node, "/unblock-client", name)

    ok = bool(ok1 and ok2)
    msg = f"node={node_name} block=({ok1},{msg1}) unblock=({ok2},{msg2})"
    print(f"NODE TEMP KICK {name}: {msg}")

    return ok, msg

def valid_remote_endpoint(value):
    if not isinstance(value,str) or any(c.isspace() for c in value):
        return False
    host,sep,port = value.rpartition(":")
    if not sep or not port.isdigit() or not 1 <= int(port) <= 65535:
        return False
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def live_openvpn_match(output,name,remote,vip):
    return any(len(row)>3 and row[0]=="CLIENT_LIST" and row[1]==name
               and row[2]==remote and row[3]==vip
               for row in csv.reader(output.splitlines(),delimiter="\t"))


def local_kill_session(real_address, name, fingerprint, virtual_ip):
    from irangate_local_snapshot import read_snapshot, session_key
    if not valid_remote_endpoint(real_address) or not virtual_ip:
        return False
    valid, rows, _ = read_snapshot(Path("/opt/irangate/traffic/openvpn_session_stats.json"))
    if not valid:
        return False
    if not any(row["client_name"]==name and session_key(row)==fingerprint
               and row["real_address"]==real_address and row.get("virtual_ip")==virtual_ip for row in rows):
        return False
    for port in local_management_ports():
        try:
            success, output = management_response(port,"status 3")
            if success and live_openvpn_match(output,name,real_address,virtual_ip):
                success, output = management_response(port,"kill "+real_address)
                return success and "SUCCESS:" in output
        except (OSError,subprocess.SubprocessError):
            continue
    return False


def ikev2_kick_session(name, fingerprint):
    # Reuse the collector's authenticated identity parser. strongSwan omits
    # EAP when remote-id equals remote-eap-id; an EAP-only check misses it.
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", name):
        return False, "invalid IKE account identity"
    match = re.search(r"(?:^|\|)session_id=ike:([0-9]+)(?::([a-f0-9]{24}))?(?:\||$)", str(fingerprint))
    if not match:
        return False, "missing IKE session identity"
    wanted, epoch = match.groups()
    recorded = re.search(r"(?:^|\|)ike_epoch=([a-f0-9]{24})(?:\||$)", str(fingerprint))
    if recorded:
        if epoch and epoch != recorded[1]:
            return False, "conflicting IKE session identity"
        epoch = recorded[1]
    query = ["/usr/local/sbin/irangate-ikev2-stats-snapshot", "--session-ids", name]
    if epoch:
        query.append(epoch)
    try:
        listing = subprocess.run(
            query,
            capture_output=True, text=True, timeout=12, check=True,
        ).stdout
        ids = listing.splitlines()
        if any(not re.fullmatch(r"[0-9]+", ident) for ident in ids) or len(ids) != len(set(ids)):
            return False, "invalid IKE session verification response"
        if wanted not in ids:
            return False, "IKE session no longer present"
        proc = subprocess.run(
            ["swanctl", "--terminate", "--ike-id", wanted],
            capture_output=True, text=True, timeout=12,
        )
        if proc.returncode != 0:
            return False, "IKE SA termination failed"
        remaining = subprocess.run(query, capture_output=True, text=True, timeout=12, check=True).stdout.splitlines()
        if any(not re.fullmatch(r"[0-9]+", ident) for ident in remaining) or wanted in remaining:
            return False, "IKE SA termination remains unverified"
        return True, "IKE SA termination confirmed"
    except (OSError, subprocess.SubprocessError):
        return False, "IKE session verification or termination failed"


def node_kick_exact(source_id,name,remote,vip):
    node = find_node_for_source(source_id)
    if not node or not valid_remote_endpoint(remote) or not isinstance(vip,str) or not vip:
        return False,"invalid node/session"
    # Never use a broad block/unblock fallback: only the exact live session
    # may be terminated. Bypass ambient HTTP(S)_PROXY settings for node APIs.
    url = node_url(node,"/kick-session",name)
    token = node.get("token","")
    if not url or not token:
        return False,"node control URL/token unavailable"
    url += "&real_address="+urllib.parse.quote(remote,safe="")+"&virtual_ip="+urllib.parse.quote(vip,safe="")
    req = urllib.request.Request(url,data=b"",method="POST",headers={"Authorization":"Bearer "+token})
    try:
        opener = urllib.request.build_opener(NoNodeRedirect(),urllib.request.ProxyHandler({}))
        with opener.open(req,timeout=10) as response:
            raw=response.read(8193)
        if len(raw)>8192:
            return False,"node control response too large"
        body=json.loads(raw.decode("utf-8"))
        if not isinstance(body,dict):
            return False,"invalid node control response"
        if body.get("success") is not True:
            return False,"node rejected targeted session termination"
        if (body.get("kick_session_api") != 2 or body.get("name") != name
                or body.get("real_address") != remote or body.get("virtual_ip") != vip):
            return False,"node_session_ack_mismatch; update node control agent"
        return True,"node targeted session termination acknowledged"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False,"node_control_endpoint_missing; update node control agent"
        if exc.code in (401,403):
            return False,"node_control_auth_failed; verify node token"
        if exc.code == 409:
            return False,"node_session_not_verified; session identity did not match live OpenVPN state"
        return False,"node_control_http_error_"+str(exc.code)
    except (OSError,ValueError,UnicodeDecodeError,TypeError):
        return False,"node_control_unreachable_or_invalid_response"


def ikev2_cmd(*args):
    cmd = ["/usr/local/sbin/irangate-ikev2"] + list(args)
    if len(args) == 2 and not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", args[1]):
        return True, "not an IKEv2 account identity"
    if not Path(cmd[0]).exists() and not Path("/opt/irangate/ikev2/users.tsv").exists():
        return True, "not installed"

    try:
        r = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=12,
        )
    except Exception as e:
        msg = f"IKEV2 CMD EXCEPTION {' '.join(cmd)}: {e}"
        print(msg)
        return False, msg

    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if out:
        print(out[:1000])

    return r.returncode == 0, out[:1000]


def ikev2_block(name):
    ok, msg = ikev2_cmd("block", name)
    print(f"IKEV2 BLOCK {name}: {ok}")
    return ok, msg


def ikev2_unblock(name):
    ok, msg = ikev2_cmd("unblock", name)
    print(f"IKEV2 UNBLOCK {name}: {ok}")
    return ok, msg


def ikev2_terminate(name):
    ok, msg = ikev2_cmd("terminate", name)
    print(f"IKEV2 TERMINATE {name}: {ok}")
    return ok, msg


def wireguard_cmd(action, name, *extra):
    tool = Path("/usr/local/sbin/irangate-wireguard")
    if not tool.is_file():
        return True, "not installed"
    try:
        proc = subprocess.run([str(tool), action, name, *extra], capture_output=True,
                              text=True, timeout=30)
        return proc.returncode == 0, "ok" if proc.returncode == 0 else "runtime failure"
    except (OSError, subprocess.SubprocessError):
        return False, "runtime unavailable"


def local_unblock(name):
    try:
        (BLOCK_DIR / name).unlink()
    except FileNotFoundError:
        pass

    print(f"LOCAL UNBLOCK {name}")
    return True

def is_remote_node(node):
    return (not node.get("is_local") and node.get("agent_url") != "local"
            and str(node.get("id") or "").lower() != "local")


def node_transport_identity(node):
    # No token or credentials in persisted enforcement results. Detect a
    # replacement under the same logical node ID if its control URL changed.
    return hashlib.sha256(node_url(node, "/block-client", "").encode()).hexdigest()


def valid_node_block_identity(payload):
    return all(isinstance(payload.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", payload[key])
               for key in ("node_instance", "client_inventory"))


def get_block_nodes():
    def probe(node):
        runtime = None
        try:
            payload = node_control_payload(node, "/health", "", timeout=2)
            if isinstance(payload, dict) and payload.get("success") is True and payload.get("status") == "ok":
                if payload.get("block_client_api") == 2 and valid_node_block_identity(payload):
                    runtime = payload
                elif "block_client_api" not in payload:
                    runtime = False  # Authenticated legacy reply, distinct from an unavailable node.
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
        return dict(node, block_runtime=runtime)

    nodes = [node for node in get_nodes() if is_remote_node(node)]
    if not nodes:
        return []
    with ThreadPoolExecutor(max_workers=min(32, len(nodes))) as pool:
        return list(pool.map(probe, nodes))


def block_node_client(node, name, previous=None):
    transport = node_transport_identity(node)
    runtime = node.get("block_runtime", False)
    receipt = {"node": node.get("id") or node.get("name"), "transport": transport, "ok": False}
    protected_retry = previous is not None and (
        not previous or previous.get("requires_verified_block") is True
        or previous.get("transport") != transport)
    if isinstance(runtime, dict):
        receipt["requires_verified_block"] = True
        instance = runtime["node_instance"]
        try:
            payload = node_control_payload(node, "/block-client-if-present", name, instance)
            if (not node_acknowledges(payload, name) or payload.get("block_client_api") != 2
                    or not valid_node_block_identity(payload) or payload["node_instance"] != instance
                    or payload.get("block_state") not in ("blocked", "absent")):
                raise RuntimeError("Node did not verify the block or account absence")
            return dict(receipt, ok=True, message=payload["block_state"], block_state=payload["block_state"],
                        node_instance=instance, client_inventory=payload["client_inventory"])
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            return dict(receipt, message=f"verified_block_pending: {type(exc).__name__}")
    if runtime is False and not protected_retry:
        ok, message = call_node(node, "/block-client", name)
        return dict(receipt, ok=ok, message=message)
    return dict(receipt, requires_verified_block=protected_retry, message="verified_node_control_unavailable")


def remote_actions(name, action, nodes=None):
    if nodes is None:
        nodes = get_block_nodes() if action == "/block-client" else get_nodes()
    nodes = [node for node in nodes if is_remote_node(node)]

    def invoke(node):
        if action == "/block-client":
            return block_node_client(node, name)
        ok,msg = call_node(node, action, name)
        receipt = {"node":node.get("id") or node.get("name"),"ok":ok,"message":msg,
                "transport":node_transport_identity(node)}
        runtime = node.get("block_runtime")
        if isinstance(runtime, dict):
            receipt["node_instance"] = runtime["node_instance"]
        return receipt
    if not nodes:
        return []
    with ThreadPoolExecutor(max_workers=min(32,len(nodes))) as pool:
        return list(pool.map(invoke,nodes))


def guarded_budget(value, default=128):
    """Actions per enforcer cycle.

    The old 12-action ceiling made a mass quota crossing take minutes.
    Actions remain individually guarded/acknowledged; the larger bounded
    budget only removes artificial serialization. Operators can lower it
    with SURENA_ENFORCER_ACTION_BUDGET on small hosts.
    """
    try:
        return min(1024,max(3,int(value)))
    except (TypeError,ValueError):
        return default


# Oldest observed sessions are evicted, regardless of protocol. Recompute
# the current excess count in this same query to avoid stale over-eviction.
OLDEST_EXCESS_SESSIONS_SQL = """
    SELECT source_id,client_name,session_fingerprint,real_address,virtual_ip,connected_since,last_seen
    FROM (
        SELECT s.*, row_number() OVER (
            ORDER BY s.connected_since ASC NULLS FIRST,s.last_seen,s.source_id,s.session_fingerprint
        ) AS age_rank, count(*) OVER () AS live_count
        FROM active_sessions s JOIN clients c USING(client_name)
        WHERE s.client_name=%s AND s.last_seen>now()-interval '45 seconds'
          AND c.is_enabled AND NOT c.is_blocked
    ) ranked
    WHERE age_rank <= live_count-%s
    ORDER BY age_rank
    LIMIT %s
"""


def lock_current_account(cur,name,limit=None,expiry=None,max_conn=None):
    # Recheck a candidate immediately before changing runtime state. Deletion
    # and renewal cannot overwrite an account concurrently during this action.
    cur.execute("""SELECT is_enabled,block_reason,traffic_limit_bytes,expire_at,max_connections
                   FROM clients WHERE client_name=%s FOR UPDATE SKIP LOCKED""",(name,))
    row=cur.fetchone()
    return bool(row and row[0] and row[1]!="deleted"
                and (limit is None or int(row[2])==int(limit))
                and (expiry is None or safe_date(row[3])==safe_date(expiry))
                and (max_conn is None or int(row[4])==int(max_conn)))


def current_quota_reason(cur,name):
    cur.execute("""
        SELECT CASE
            WHEN c.expire_at IS NOT NULL AND c.expire_at<=now() THEN 'expired'
            WHEN c.traffic_limit_bytes>0 AND COALESCE(t.total_bytes,0)>=c.traffic_limit_bytes THEN 'traffic_limit'
            ELSE NULL END
        FROM clients c LEFT JOIN traffic_totals t USING(client_name)
        WHERE c.client_name=%s
    """,(name,))
    row=cur.fetchone()
    return row[0] if row else "missing"


def canonical_unblock_allowed(name):
    try:
        data=json.loads((Path("/opt/irangate/database/clients")/(name+".json")).read_text())
        return not (data.get("admin_suspended") is True or data.get("wireguard_manual_disabled") is True)
    except (OSError,ValueError,TypeError,AttributeError):
        return False


def unblock_everywhere(name):
    results = {"local": None, "ikev2": None, "wireguard": None, "nodes": []}

    try:
        results["local"] = local_unblock(name)
    except Exception as e:
        print(f"LOCAL UNBLOCK FAIL {name}: {e}")
        results["local"] = False

    try:
        ok, msg = ikev2_unblock(name)
        results["ikev2"] = {"ok": ok, "message": msg}
    except Exception as e:
        print(f"IKEV2 UNBLOCK FAIL {name}: {e}")
        results["ikev2"] = {"ok": False, "message": str(e)}

    ok, msg = wireguard_cmd("unblock", name)
    results["wireguard"] = {"ok": ok, "message": msg}

    # Probe node health like the block path so receipts carry the node
    # instance; retry can then spot a replaced node under the same id.
    results["nodes"] = remote_actions(name, "/unblock-client", get_block_nodes())

    return results

def block_everywhere(name, nodes=None):
    results = {"local": None, "ikev2": None, "wireguard": None, "nodes": []}

    try:
        results["local"] = local_block(name)
    except Exception as e:
        print(f"LOCAL BLOCK FAIL {name}: {e}")
        results["local"] = False

    try:
        ok, msg = ikev2_block(name)
        results["ikev2"] = {"ok": ok, "message": msg}
    except Exception as e:
        print(f"IKEV2 BLOCK FAIL {name}: {e}")
        results["ikev2"] = {"ok": False, "message": str(e)}

    ok, msg = wireguard_cmd("block", name)
    results["wireguard"] = {"ok": ok, "message": msg}

    results["nodes"] = remote_actions(name, "/block-client", nodes)

    return results

def configured_access_reason(client, enabled, current_reason, quota_reason, used, now):
    current_reason = current_reason or None
    if not enabled:
        return current_reason or "disabled"
    if client.get("access_retirement_pending") is True:
        return "retirement_pending"
    if current_reason not in (None, "manual", "admin_suspended", "expired", "traffic_limit"):
        return current_reason
    if client.get("admin_suspended") is True:
        return "admin_suspended"
    if client.get("wireguard_manual_disabled") is True:
        return "manual"
    expires = safe_date(client.get("expires_at"))
    limit = safe_int(client.get("traffic_limit_bytes", 0))
    if expires == "invalid" or limit is None or limit < 0:
        raise ValueError("Invalid canonical client policy")
    if expires is not None and expires <= now:
        return "expired"
    if limit and used >= limit:
        return "traffic_limit"
    # Canonical client JSON was just edited (quota/expiry extended) while
    # the PG policy row may not have synced yet. Trust the canonical
    # values when they are present and no longer exceeded, so reactivation
    # is immediate instead of waiting for the next policy sync.
    if quota_reason == "traffic_limit" and "traffic_limit_bytes" in client:
        return None
    if quota_reason == "expired" and expires is not None:
        return None
    return quota_reason


def access_acknowledged(results):
    return (results["local"] is True and results["wireguard"].get("ok") is True
            and results["ikev2"].get("ok") is True
            and all(node.get("ok") is True for node in results["nodes"]))


def reconcile_client_access(name):
    if not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name) or name in (".", ".."):
        raise ValueError("Invalid client name")
    clients = Path(os.environ.get("IRANGATE_DATA_DIR", "/opt/irangate")) / "database/clients"
    client = json.loads((clients / (name + ".json")).read_text())
    if client.get("access_reconcile_pending") is not True:
        return 1
    denied = (client.get("wireguard_manual_disabled") is True
              or client.get("admin_suspended") is True
              or client.get("access_retirement_pending") is True)
    try:
        import psycopg2
        db = psycopg2.connect(load_env()["IRANGATE_DB_DSN"], connect_timeout=3)
    except (ImportError, OSError, KeyError) as exc:
        print("CLIENT_ACCESS_DATABASE_UNAVAILABLE", type(exc).__name__)
        if denied:
            block_everywhere(name)
        return 1
    except psycopg2.Error as exc:
        print("CLIENT_ACCESS_DATABASE_UNAVAILABLE", type(exc).__name__)
        if denied:
            block_everywhere(name)
        return 1
    try:
        with db, db.cursor() as cur:
            cur.execute("""
                SELECT c.is_enabled, c.is_blocked, c.block_reason, COALESCE(t.total_bytes, 0), now(),
                       CASE WHEN c.expire_at <= now() THEN 'expired'
                            WHEN c.traffic_limit_bytes > 0 AND
                                 COALESCE(t.total_bytes, 0) >= c.traffic_limit_bytes
                            THEN 'traffic_limit' END
                FROM clients c LEFT JOIN traffic_totals t USING (client_name)
                WHERE c.client_name = %s
                FOR UPDATE OF c
            """, (name,))
            row = cur.fetchone()
            if row is None:
                if denied:
                    block_everywhere(name)
                return 1
            enabled, is_blocked, current_reason, used, now, quota_reason = row
            # A request queued before deletion must never restore access.
            if current_reason == "deleted":
                return 1
            if is_blocked and not current_reason:
                current_reason = "unclassified_block"
            reason = configured_access_reason(client, enabled, current_reason, quota_reason, used, now)
            results = block_everywhere(name) if reason else unblock_everywhere(name)
            acknowledged = access_acknowledged(results)
            if reason or acknowledged:
                cur.execute("""
                    UPDATE clients SET is_blocked = %s, block_reason = %s, updated_at = now()
                    WHERE client_name = %s
                """, (bool(reason), reason, name))
                details = {
                    "block_results" if reason else "unblock_results": results,
                }
                if not reason:
                    # Record why the client was blocked so the unblock
                    # retry guard can distinguish a quota/manual-reactivation
                    # unblock from an unknown one.
                    details["previous_block_reason"] = current_reason
                    details["previous_quota_reason"] = quota_reason
                cur.execute("""
                    INSERT INTO quota_blocks (client_name, blocked, reason, details, updated_at)
                    VALUES (%s, %s, %s, %s::jsonb, now())
                    ON CONFLICT (client_name) DO UPDATE SET blocked=EXCLUDED.blocked,
                        reason=EXCLUDED.reason, details=EXCLUDED.details, updated_at=now()
                """, (name, bool(reason), reason, json.dumps(details)))
            if not acknowledged:
                return 1
            return 10 if reason else 0
    finally:
        db.close()


def backend_retry_targets(prior_results, nodes, action=None):
    """Pure plan: redo only failed backends; successful ones are untouched."""
    if not isinstance(prior_results, dict):
        return []
    targets = []
    if prior_results.get("local") is False:
        targets.append(("local", None))
    ike = prior_results.get("ikev2")
    if isinstance(ike, dict) and ike.get("ok") is False:
        targets.append(("ikev2", None))
    wg = prior_results.get("wireguard")
    if isinstance(wg, dict) and wg.get("ok") is False:
        targets.append(("wireguard", None))
    old_nodes = {
        str(item.get("node") or ""): item
        for item in (prior_results.get("nodes") or [])
        if isinstance(item, dict)
    }
    for node in nodes:
        if not is_remote_node(node):
            continue
        name = str(node.get("id") or node.get("name") or "")
        old = old_nodes.get(name)
        if old is not None and old.get("ok") is False:
            targets.append(("node", node))
        elif action in ("block", "unblock") and name:
            # A node added or replaced after the original action never
            # received it. Mirror the block-side detection for unblock so
            # a stale marker on a replacement node is cleared too.
            runtime = node.get("block_runtime")
            if (old is None or (old.get("transport") and old["transport"] != node_transport_identity(node))
                    or (runtime is False and old.get("node_instance"))
                    or (isinstance(runtime, dict) and (
                        old.get("node_instance") != runtime["node_instance"]
                        or (action == "block" and old.get("block_state") == "absent"
                            and old.get("client_inventory") != runtime["client_inventory"])))):
                targets.append(("node", node))
    return targets


def redo_failed_backends(name, action, prior, nodes):
    """Keep successful backend acknowledgments and repair failed ones."""
    if action not in ("block", "unblock"):
        raise ValueError("invalid backend action")
    updated = json.loads(json.dumps(prior))
    targets = backend_retry_targets(updated, nodes, action)
    for kind, node in targets:
        if kind == "local":
            try:
                updated["local"] = (
                    local_block(name) if action == "block" else local_unblock(name)
                )
            except Exception as exc:
                print("RETRY_LOCAL_FAIL", name, type(exc).__name__, str(exc))
                updated["local"] = False
        elif kind == "wireguard":
            ok, msg = wireguard_cmd(action, name)
            updated["wireguard"] = {"ok": ok, "message": msg}
        elif kind == "ikev2":
            try:
                ok, msg = (
                    ikev2_block(name) if action == "block" else ikev2_unblock(name)
                )
            except Exception as exc:
                ok, msg = False, str(exc)
            updated["ikev2"] = {"ok": bool(ok), "message": str(msg)[:500]}
        else:
            node_name = str(node.get("id") or node.get("name") or "")
            entries = updated.get("nodes")
            if not isinstance(entries, list):
                entries = []
                updated["nodes"] = entries
            index = next((i for i, item in enumerate(entries)
                          if isinstance(item, dict) and str(item.get("node") or "") == node_name), None)
            if action == "block":
                item_update = block_node_client(node, name, entries[index] if index is not None else {})
            else:
                ok, msg = call_node(node, "/unblock-client", name)
                item_update = {"node": node_name, "ok": bool(ok),
                               "message": str(msg)[:500], "transport": node_transport_identity(node)}
                runtime = node.get("block_runtime")
                if isinstance(runtime, dict):
                    item_update["node_instance"] = runtime["node_instance"]
            if index is None:
                entries.append(item_update)
            else:
                entries[index] = item_update
    return updated, len(targets)


def load_db_details(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def safe_web_env():
    data = {}
    for raw in WEBPANEL_ENV.read_text().splitlines():
        if "=" not in raw or raw.lstrip().startswith("#"):
            continue
        k, v = raw.split("=", 1)
        data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def safe_b64(data):
    return base64.urlsafe_b64encode(
        json.dumps(data, separators=(",", ":")).encode()
    ).rstrip(b"=").decode()


def min_api_client_count(existing_count):
    return max(1, (existing_count * 3) // 4) if existing_count else 0


def load_live_panel_clients():
    """Fail closed unless the canonical local API returns a usable full list."""
    env = safe_web_env()
    secret = env.get("JWT_SECRET") or ""
    if not secret:
        raise RuntimeError("guarded enforcer: missing JWT_SECRET")
    root_dir = Path(env.get("IRANGATE_DATA_DIR") or "/opt/irangate")
    admin = json.loads((root_dir / "webpanel/admin.json").read_text())
    username = str(admin.get("username") or "").strip()
    if not username:
        raise RuntimeError("guarded enforcer: missing canonical admin")
    now = int(time.time())
    message = safe_b64({"alg": "HS256", "typ": "JWT"}) + "." + safe_b64({
        "username": username, "iat": now, "exp": now + 300
    })
    signature = base64.urlsafe_b64encode(
        hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    port = int(env.get("WEBPANEL_PORT") or 8080)
    req = urllib.request.Request(
        "http://127.0.0.1:" + str(port) + "/api/clients",
        headers={"Authorization": "Bearer " + message + "." + signature,
                 "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        result = json.load(response)
    if isinstance(result, list):
        rows = result
    elif isinstance(result, dict):
        rows = result.get("clients")
        if rows is None:
            rows = result.get("data")
    else:
        rows = None
    if not isinstance(rows, list):
        raise RuntimeError("guarded enforcer: missing or invalid API clients")
    clients = {}
    for row in rows:
        if not isinstance(row, dict):
            raise RuntimeError("guarded enforcer: invalid API client row")
        name = str(row.get("name") or row.get("client_name") or row.get("common_name") or "").strip()
        if name:
            if name in clients:
                raise RuntimeError("guarded enforcer: duplicate API client " + name)
            clients[name] = row
    # Empty/new installs have fewer than 50 users. Tie completeness to
    # existing PostgreSQL state instead of a hardcoded minimum.
    with psycopg2.connect(load_env()["IRANGATE_DB_DSN"]) as read_conn:
        with read_conn.cursor() as read_cur:
            read_cur.execute("SELECT COUNT(*) FROM clients WHERE block_reason IS DISTINCT FROM 'deleted'")
            existing_count = int(read_cur.fetchone()[0])
    required = min_api_client_count(existing_count)
    if len(clients) < required:
        raise RuntimeError(
            "guarded enforcer: incomplete API response "
            + str(len(clients)) + " < " + str(required)
        )
    print("guarded_panel_client_count =", len(clients))
    return clients


def safe_int(value):
    # Do not round integer byte counts through IEEE-754 floating point.
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        return int(value)
    if isinstance(value, float) and value.is_integer() and abs(value) <= 2**53:
        return int(value)
    return None


def safe_date(value):
    if not value or str(value).startswith("0001-01-01"):
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return "invalid"


def guard_usage(name, limit_bytes, live_clients):
    """Validate against the cross-location total, not a local session counter.

    SURENA /api/clients publishes traffic_used_bytes from the global
    PostgreSQL-backed usage mirror. total_bytes and used_bytes may be
    local or session-only, so they cannot independently justify a
    global-quota block or veto one by being below the quota.
    """
    row = live_clients.get(name) or {}
    raw = None
    for field in ("traffic_used_bytes", "global_total_bytes"):
        if row.get(field) is not None:
            raw = row.get(field)
            break
    if raw is None:
        return False, "API_GLOBAL_USAGE_NOT_AVAILABLE"
    api_total = safe_int(raw)
    if api_total is None or api_total < int(limit_bytes or 0):
        return False, "API_GLOBAL_USAGE_BELOW_QUOTA"
    return True, "OK"


def guard_quota_unblock(block_reason, quota_reason):
    """Fail closed: an administrative/manual block is never auto-cleared."""
    allowed = {"expired", "traffic_limit", "traffic_limit_exceeded"}
    reasons = [str(r).strip().lower() for r in (block_reason, quota_reason) if r]
    if not reasons:
        return False, "BLOCK_REASON_UNKNOWN"
    if any(reason not in allowed for reason in reasons):
        return False, "NON_QUOTA_BLOCK_REASON"
    return True, "OK"


def guard_metadata(name, db_limit, db_expiry, live_clients):
    # Client names feed an OpenVPN management command. Reject unsafe names.
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name):
        return False, "UNSAFE_CLIENT_IDENTIFIER"
    row = live_clients.get(name)
    if row is None:
        return False, "ABSENT_FROM_CANONICAL_API"
    api_limit = safe_int(row.get("traffic_limit_bytes"))
    if api_limit is None or api_limit != int(db_limit or 0):
        return False, "QUOTA_MISMATCH"
    panel_exp = safe_date(row.get("expires_at"))
    db_exp = safe_date(db_expiry)
    if panel_exp == "invalid" or db_exp == "invalid":
        return False, "INVALID_EXPIRY"
    if (panel_exp is None) != (db_exp is None):
        return False, "EXPIRY_MISMATCH"
    if panel_exp is not None and abs((panel_exp - db_exp).total_seconds()) > 60:
        return False, "EXPIRY_MISMATCH"
    return True, "OK"


class LazyPanelClients:
    """One validated canonical API snapshot, only if a guard needs it.

    A failed load propagates before a guarded runtime action; never substitute
    an empty inventory or a stale snapshot. A new process starts a new cache.
    """
    def __init__(self, loader):
        self._loader = loader
        self._clients = None
        self._error = None

    @property
    def loaded(self):
        return self._clients is not None

    def snapshot(self):
        if self._clients is None:
            # Cache the failure for this one-shot run: callers that skip
            # on an unavailable inventory must not re-attempt a timed-out
            # load for every candidate. The next process retries afresh.
            if self._error is not None:
                raise self._error
            try:
                self._clients = self._loader()
            except Exception as exc:
                self._error = exc
                raise
        return self._clients

    def get(self, name, default=None):
        return self.snapshot().get(name, default)


def confirmed_orphan(name, api_clients, directory):
    """Require two inventories before a quota block of a PG-only account.

    Missing, empty, incomplete or ambiguous inventories never authorize
    deletion, unblocking, or blocking a current canonical account.
    """
    if not isinstance(name, str) or name in (".", "..", "ca", "server") or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name):
        return False
    try:
        if directory.is_symlink() or not directory.is_dir():
            return False
        names = set()
        for entry in directory.iterdir():
            if entry.suffix.lower() != ".json":
                continue
            if not stat.S_ISREG(entry.lstat().st_mode):
                return False
            names.add(entry.stem)
        if not names or not names.issubset(api_clients):
            return False
        key = name.casefold()
        return not any(x.casefold() == key for x in names.union(api_clients))
    except (OSError, ValueError, TypeError):
        return False


def guard_quota_block(name, limit_bytes, expiry, reason, panel_clients, directory=None):
    allowed, why = guard_metadata(name, limit_bytes, expiry, panel_clients)
    if allowed:
        return guard_usage(name, limit_bytes, panel_clients) if reason == "traffic_limit" else (True, "OK")
    if why != "ABSENT_FROM_CANONICAL_API" or reason not in ("expired", "traffic_limit"):
        return False, why
    api = panel_clients.snapshot() if isinstance(panel_clients, LazyPanelClients) else panel_clients
    if directory is None:
        directory = Path(safe_web_env().get("IRANGATE_DATA_DIR") or "/opt/irangate") / "database/clients"
    if confirmed_orphan(name, api, directory):
        return True, "CONFIRMED_PG_ONLY_QUOTA_BLOCK"
    return False, "ORPHAN_INVENTORY_UNVERIFIED"


def orphan_retirement_decision(name, reason, panel_clients, directory=None):
    """Decide retire/skip/normal-block for an expired/over-quota candidate.

    Retire immediately on verified absence, not after N skipped runs:
    this enforcer is a stateless one-shot, so a skip counter would need
    new durable state and would only re-observe the same authoritative
    inventory. load_live_panel_clients() already fail-closes on a
    failed/partial load (fresh no-cache API list, duplicate rejection,
    completeness floor against non-deleted PG rows), so a successfully
    loaded inventory plus case-insensitive absence from both it and the
    canonical client directory means the account is DB-only: no panel
    user exists to renew or extend it, and the candidate reason already
    proves it is expired/over quota. Leaving it enabled only re-logs
    GUARDED_SKIP_BLOCK every cycle forever. Unrelated stray canonical
    files do not veto retirement (unlike confirmed_orphan()'s subset
    rule): they say nothing about this candidate, whose own absence is
    checked directly. Anything unverifiable -- inventory load failure,
    unreadable canonical directory, or the candidate's own canonical
    file still present -- skips and never retires; a panel-present
    client always takes the normal guarded block path.
    """
    if reason not in ("expired", "traffic_limit"):
        return "normal", "NOT_QUOTA_REASON"
    if (not isinstance(name, str) or name in (".", "..", "ca", "server")
            or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name)):
        return "skip", "UNSAFE_CLIENT_IDENTIFIER"
    try:
        api = (panel_clients.snapshot()
               if isinstance(panel_clients, LazyPanelClients) else panel_clients)
    except Exception:
        return "skip", "PANEL_INVENTORY_UNAVAILABLE"
    if not isinstance(api, dict):
        return "skip", "PANEL_INVENTORY_UNAVAILABLE"
    key = name.casefold()
    if name in api:
        return "normal", "PANEL_PRESENT"
    # Case-variant duplicate: DB row "Meeee" vs panel client "meeee".
    # Exact-name guard can never match, so it would skip forever. When
    # the panel twin is inactive, retiring the DB duplicate cannot
    # break a live config; an active twin still skips fail-safe.
    twins = [row for x, row in api.items()
             if isinstance(x, str) and x.casefold() == key]
    if twins:
        if len(twins) == 1 and isinstance(twins[0], dict) and twins[0].get("active") is False:
            return "retire", "CASE_VARIANT_INACTIVE_PANEL_TWIN"
        return "skip", "CASE_VARIANT_PANEL_TWIN"
    if directory is None:
        try:
            directory = (Path(safe_web_env().get("IRANGATE_DATA_DIR") or "/opt/irangate")
                         / "database/clients")
        except Exception:
            return "skip", "ORPHAN_INVENTORY_UNVERIFIED"
    try:
        directory = Path(directory)
        if directory.is_symlink() or not directory.is_dir():
            return "skip", "ORPHAN_INVENTORY_UNVERIFIED"
        for entry in directory.iterdir():
            if entry.suffix.lower() == ".json" and entry.stem.casefold() == key:
                return "skip", "CANONICAL_CLIENT_PRESENT"
    except (OSError, ValueError, TypeError):
        return "skip", "ORPHAN_INVENTORY_UNVERIFIED"
    return "retire", "ORPHAN_ABSENT_FROM_PANEL_INVENTORY"


def apply_orphan_retirement(cur, name, candidate_reason, details):
    """DB tombstone with the sync retirement ('deleted') semantics.

    Mirrors irangate-pg-sync-clients retirement_command: disabled +
    blocked + block_reason/status 'deleted' + subscription cleared, so
    the row leaves enforcement_candidates (is_enabled), metadata sync
    and last_seen updates (block_reason='deleted'), and can never be
    reactivated by an unblock path. Lifetime counters are preserved.
    Caller holds the row lock, rechecked quota and verified absence,
    and already attempted block_everywhere().
    """
    payload = json.dumps(details)
    cur.execute("""
        UPDATE clients SET is_enabled=false,is_blocked=true,
            block_reason='deleted',status='deleted',
            subscription_token=NULL,subscription_url=NULL,updated_at=now()
        WHERE client_name=%s
    """, (name,))
    cur.execute("DELETE FROM active_sessions WHERE client_name=%s", (name,))
    cur.execute("UPDATE traffic_sources SET connected=false "
                "WHERE client_name=%s AND connected", (name,))
    cur.execute("""
        INSERT INTO quota_blocks (client_name, blocked, reason, details, updated_at)
        VALUES (%s,true,'deleted',%s::jsonb,now())
        ON CONFLICT (client_name) DO UPDATE SET
            blocked=true, reason='deleted',
            details=EXCLUDED.details, updated_at=now()
    """, (name, payload))
    cur.execute("""
        INSERT INTO enforcement_events (client_name, event_type, reason, details)
        VALUES (%s,'client_deleted','deleted',%s::jsonb)
    """, (name, payload))


def retire_orphan_everywhere(cur, name, candidate_reason, details, nodes):
    """Deny-marker/kill every surface, then retire in DB regardless.

    A DB-only account may still hold a cert/config on Master or a node,
    so block_everywhere() runs first. If some surface fails to
    acknowledge, still retire: leaving the row enabled loops forever,
    while the tombstone stops it being a candidate and blocks
    reactivation. The incomplete result is logged and recorded in the
    retirement details for the operator; deleted rows are excluded
    from the block-retry queue, so this attempt is the enforcement.
    """
    try:
        results = block_everywhere(name, nodes)
    except Exception as exc:
        print("ORPHAN_RETIRE_BLOCK_EXCEPTION", name, type(exc).__name__, str(exc)[:500])
        results = {"local": False,
                   "ikev2": {"ok": False, "message": type(exc).__name__},
                   "wireguard": {"ok": False, "message": type(exc).__name__},
                   "nodes": []}
    acknowledged = access_acknowledged(results)
    details = dict(details, orphan_retirement=True,
                   candidate_reason=candidate_reason,
                   block_results=results, block_acknowledged=acknowledged)
    if not acknowledged:
        print("ORPHAN_RETIRE_BLOCK_INCOMPLETE", name,
              json.dumps(results, default=str)[:1000])
    apply_orphan_retirement(cur, name, candidate_reason, details)
    return results, acknowledged


def guard_block_retry(name, limit_bytes, expiry, block_reason, recorded_reason, quota_reason, panel_clients):
    access_flags = {
        "manual": "wireguard_manual_disabled",
        "admin_suspended": "admin_suspended",
        "retirement_pending": "access_retirement_pending",
    }
    if block_reason in access_flags and block_reason == recorded_reason:
        if name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}", name):
            return False, "INVALID_CLIENT"
        directory = Path(os.environ.get("IRANGATE_DATA_DIR", "/opt/irangate")) / "database/clients"
        try:
            data = json.loads((directory / f"{name}.json").read_text())
            if data.get(access_flags[block_reason]) is True:
                return True, "CANONICAL_ACCESS_BLOCK_PRESENT"
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return False, "CANONICAL_ACCESS_BLOCK_UNVERIFIED"
    if quota_reason not in ("traffic_limit", "expired"):
        return False, "NOT_OVER_LIMIT_NOW"
    allowed, why = guard_quota_unblock(block_reason, recorded_reason)
    if not allowed:
        return False, why
    return guard_quota_block(name, limit_bytes, expiry, quota_reason, panel_clients)


def guard_enforcer_self_test():
    now = datetime.now(timezone.utc)
    reason = configured_access_reason
    assert reason({"wireguard_manual_disabled": True}, True, None, None, 0, now) == "manual"
    assert reason({"admin_suspended": True}, True, "manual", None, 0, now) == "admin_suspended"
    assert reason({}, False, "deleted", None, 0, now) == "deleted"
    assert reason({"traffic_limit_bytes": 10}, True, "manual", None, 10, now) == "traffic_limit"
    assert reason({}, True, "manual", "expired", 0, now) == "expired"
    assert reason({"traffic_limit_bytes": 10}, True, "manual", None, 9, now) is None
    # Quota just extended in canonical JSON; stale PG quota reason must not
    # keep the client blocked, but missing canonical fields stay fail-closed.
    assert reason({"traffic_limit_bytes": 100}, True, "traffic_limit", "traffic_limit", 50, now) is None
    assert reason({}, True, "traffic_limit", "traffic_limit", 50, now) == "traffic_limit"
    assert reason({}, True, "external_hold", None, 0, now) == "external_hold"
    assert reason({"wireguard_manual_disabled": True}, True, "", None, 0, now) == "manual"
    acks = {"local": True, "wireguard": {"ok": True}, "ikev2": {"ok": True}, "nodes": []}
    assert access_acknowledged(acks)
    assert not access_acknowledged(dict(acks, nodes=[{"ok": True}, {"ok": False}]))
    print("CLIENT_ACCESS_POLICY_AND_ACK_SELF_TEST=PASS")
    now = datetime.now(timezone.utc)
    live = {"a": {"traffic_limit_bytes": 100, "expires_at": now.isoformat()}}
    calls = []
    lazy = LazyPanelClients(lambda: (calls.append(True), live)[1])
    assert not lazy.loaded and not calls
    assert guard_metadata("a", 100, now, lazy) == (True, "OK")
    assert guard_metadata("missing", 100, now, lazy)[0] is False
    assert lazy.loaded and len(calls) == 1
    def unavailable():
        raise RuntimeError("canonical API unavailable")
    failed = LazyPanelClients(unavailable)
    try:
        guard_metadata("a", 100, now, failed)
    except RuntimeError:
        assert not failed.loaded
    else:
        raise AssertionError("guard accepted a failed canonical API load")
    assert guard_metadata("a", 100, now, live) == (True, "OK")
    assert guard_metadata("a", 99, now, live)[0] is False
    assert guard_metadata("missing", 100, now, live)[0] is False
    assert guard_metadata("a;touch/tmp/x", 100, now, live)[0] is False
    assert guard_metadata("a", 100, None, live)[0] is False
    assert guard_usage("a", 100, live)[0] is False
    live["a"]["total_bytes"] = 200
    assert guard_usage("a", 100, live)[0] is False
    live["a"]["traffic_used_bytes"] = 150
    live["a"]["total_bytes"] = 1
    assert guard_usage("a", 100, live)[0] is True
    assert guard_usage("a", 151, live)[0] is False
    del live["a"]["traffic_used_bytes"]
    live["a"]["global_total_bytes"] = 150
    assert guard_usage("a", 100, live)[0] is True
    assert guard_quota_unblock("expired", "expired")[0] is True
    assert guard_quota_unblock(None, "traffic_limit")[0] is True
    assert guard_quota_unblock("manual", "traffic_limit")[0] is False
    assert guard_quota_unblock(None, None)[0] is False
    assert min_api_client_count(0) == 0
    assert min_api_client_count(1) == 1
    assert min_api_client_count(475) == 356
    assert guarded_budget('10000') == 1024 and guarded_budget('0') == 3 and guarded_budget('bad') == 128
    previous = {"local": True, "ikev2": {"ok": False},
                "nodes": [{"node": "finland", "ok": True},
                          {"node": "azerbaijan", "ok": False}]}
    catalog = [{"id": "finland"}, {"id": "azerbaijan"}]
    plan = backend_retry_targets(previous, catalog)
    assert [(k, None if n is None else n["id"]) for k, n in plan] == [
        ("ikev2", None), ("node", "azerbaijan")
    ]
    assert backend_retry_targets({"local": True, "ikev2": {"ok": True},
                                  "nodes": [{"node": "finland", "ok": True}]},
                                 catalog) == []
    assert backend_retry_targets({}, catalog) == []
    old_node = {"id":"same", "agent_url":"http://192.0.2.1:8091"}
    replacement = {"id":"same", "agent_url":"http://192.0.2.2:8091"}
    added = {"id":"new", "agent_url":"http://192.0.2.3:8091"}
    old_ack = {"nodes":[{"node":"same","ok":True,"transport":node_transport_identity(old_node)}]}
    assert backend_retry_targets(old_ack, [old_node], "block") == []
    assert backend_retry_targets(old_ack, [replacement, added], "block") == [("node", replacement), ("node", added)]
    assert backend_retry_targets(old_ack, [replacement, added], "unblock") == [("node", replacement), ("node", added)]
    assert node_acknowledges({"success":True,"name":"Alice"}, "Alice")
    assert not node_acknowledges({"success":True,"name":"alice"}, "Alice")
    assert not node_acknowledges({"success":True}, "Alice")
    assert safe_int(9007199254740993) == 9007199254740993
    assert safe_int(None) is None and safe_int("1.5") is None
    from unittest.mock import patch
    with patch(__name__ + ".call_node", return_value=(True, "ok")) as legacy:
        pending, attempts = redo_failed_backends("Alice", "block", old_ack, [replacement, added])
        assert attempts == 2 and len(backend_retry_targets(pending, [replacement, added], "block")) == 2
        legacy.assert_not_called()
    runtime = {"node_instance": "a" * 64, "client_inventory": "b" * 64}
    upgraded = dict(old_node, block_runtime=runtime)
    with patch(__name__ + ".node_control_payload", return_value={
            "success": True, "name": "Alice", "block_client_api": 2, "block_state": "absent", **runtime,
            }) as request:
        repaired, attempts = redo_failed_backends("Alice", "block", old_ack, [upgraded])
        assert attempts == 1 and backend_retry_targets(repaired, [upgraded], "block") == []
        request.assert_called_once_with(upgraded, "/block-client-if-present", "Alice", runtime["node_instance"])
    changed = dict(upgraded, block_runtime=dict(runtime, client_inventory="c" * 64))
    rebooted = dict(upgraded, block_runtime=dict(runtime, node_instance="d" * 64))
    assert backend_retry_targets(repaired, [changed], "block") == [("node", changed)]
    assert backend_retry_targets(repaired, [rebooted], "block") == [("node", rebooted)]
    assert backend_retry_targets(repaired, [rebooted], "unblock") == [("node", rebooted)]
    with patch(__name__ + ".node_control_payload", return_value={
            "success": True, "name": "Alice", "block_client_api": 2, "block_state": "blocked", **runtime,
            }):
        mismatched, attempts = redo_failed_backends("Alice", "block", repaired, [rebooted])
        assert attempts == 1 and backend_retry_targets(mismatched, [rebooted], "block")
    print("NODE_BLOCK_REPLACEMENT_RETRY=PASS")
    assert backend_retry_targets({"wireguard": {"ok": False}}, catalog) == [("wireguard", None)]
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        inventory = {"active": {"traffic_limit_bytes": 100, "expires_at": now.isoformat()}}
        assert not confirmed_orphan("old", inventory, directory)
        (directory/"active.json").write_text("{}")
        assert guard_quota_block("old", 100, now, "expired", inventory, directory) == (True, "CONFIRMED_PG_ONLY_QUOTA_BLOCK")
        assert guard_quota_block("old", 100, now, "traffic_limit", inventory, directory)[0]
        assert not guard_quota_block("old", 100, now, "manual", inventory, directory)[0]
        assert not guard_metadata("old", 100, now, inventory)[0]  # never auto-unblock
        assert not confirmed_orphan("ACTIVE", inventory, directory)
        assert not confirmed_orphan(".", inventory, directory)
        (directory/"restored.json").write_text("{}")
        assert not confirmed_orphan("old", inventory, directory)  # partial API
        (directory/"restored.json").unlink()
        (directory/"old.json").write_text("{}")
        assert not guard_quota_block("old", 100, now, "expired", inventory, directory)[0]
        (directory/"old.json").unlink()
        (directory/"linked.json").symlink_to(directory/"active.json")
        assert not confirmed_orphan("old", inventory, directory)
    print("CONFIRMED_PG_ONLY_QUOTA_GUARD=PASS")
    # Orphan termination: a DB-only expired/over-quota candidate absent
    # from a successfully loaded panel inventory retires immediately;
    # a failed inventory load skips; a panel-present client blocks
    # normally and never retires.
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory/"active.json").write_text("{}")
        inventory = {"active": {"traffic_limit_bytes": 100,
                                 "expires_at": now.isoformat(),
                                 "traffic_used_bytes": 150}}
        assert orphan_retirement_decision("old", "expired", inventory, directory) == (
            "retire", "ORPHAN_ABSENT_FROM_PANEL_INVENTORY")
        assert orphan_retirement_decision("old", "traffic_limit", inventory, directory)[0] == "retire"
        assert orphan_retirement_decision("active", "expired", inventory, directory) == (
            "normal", "PANEL_PRESENT")
        assert guard_quota_block("active", 100, now, "expired", inventory, directory) == (True, "OK")
        assert orphan_retirement_decision("ACTIVE", "expired", inventory, directory)[0] == "skip"
        inactive_twin = {"meeee": {"active": False}}
        assert orphan_retirement_decision("Meeee", "expired", inactive_twin, directory) == (
            "retire", "CASE_VARIANT_INACTIVE_PANEL_TWIN")
        active_twin = {"meeee": {"active": True}}
        assert orphan_retirement_decision("Meeee", "expired", active_twin, directory)[0] == "skip"
        assert orphan_retirement_decision("old", "manual", inventory, directory)[0] == "normal"
        # A stray canonical file vetoes confirmed_orphan() forever, but
        # says nothing about this candidate, absent from both inventories.
        (directory/"stray.json").write_text("{}")
        assert not confirmed_orphan("old", inventory, directory)
        assert orphan_retirement_decision("old", "expired", inventory, directory)[0] == "retire"
        # The candidate's own canonical file means a live panel user.
        (directory/"old.json").write_text("{}")
        assert orphan_retirement_decision("old", "expired", inventory, directory) == (
            "skip", "CANONICAL_CLIENT_PRESENT")
        (directory/"old.json").unlink()
        # Failed/partial inventory load: skip, never retire, and the
        # loader is attempted only once per run.
        attempts = []
        def unavailable_inventory():
            attempts.append(True)
            raise RuntimeError("canonical API unavailable")
        failed_inventory = LazyPanelClients(unavailable_inventory)
        assert orphan_retirement_decision("old", "expired", failed_inventory, directory) == (
            "skip", "PANEL_INVENTORY_UNAVAILABLE")
        assert orphan_retirement_decision("old", "expired", failed_inventory, directory)[0] == "skip"
        assert len(attempts) == 1 and not failed_inventory.loaded
        assert orphan_retirement_decision("old", "expired", None, directory)[0] == "skip"
        assert orphan_retirement_decision(
            "old", "expired", inventory, directory/"missing") == (
            "skip", "ORPHAN_INVENTORY_UNVERIFIED")
    class _FakeCursor:
        def __init__(self): self.statements = []
        def execute(self, sql, params=None): self.statements.append((sql, params))
    incomplete = {"local": False, "ikev2": {"ok": True},
                  "wireguard": {"ok": True},
                  "nodes": [{"node": "finland", "ok": False}]}
    fake = _FakeCursor()
    with patch(__name__ + ".block_everywhere", return_value=incomplete) as block:
        results, acknowledged = retire_orphan_everywhere(
            fake, "old", "expired", {"used_bytes": 23}, [])
        block.assert_called_once_with("old", [])
    # Block failure is logged/recorded but the DB tombstone still lands.
    assert acknowledged is False and results is incomplete
    sql = " ".join(statement for statement, _ in fake.statements)
    for fragment in ("is_enabled=false", "is_blocked=true",
                     "block_reason='deleted'", "status='deleted'",
                     "subscription_token=NULL", "subscription_url=NULL",
                     "DELETE FROM active_sessions", "UPDATE traffic_sources",
                     "INSERT INTO quota_blocks", "client_deleted"):
        assert fragment in sql, fragment
    recorded = json.loads(fake.statements[-1][1][1])
    assert recorded["orphan_retirement"] is True
    assert recorded["candidate_reason"] == "expired"
    assert recorded["block_acknowledged"] is False
    assert recorded["block_results"] == incomplete
    fake = _FakeCursor()
    with patch(__name__ + ".block_everywhere", side_effect=RuntimeError("node down")):
        _, acknowledged = retire_orphan_everywhere(
            fake, "old", "traffic_limit", {}, [])
    assert acknowledged is False and len(fake.statements) == 5
    print("ORPHAN_RETIREMENT_SELF_TEST=PASS")
    assert valid_remote_endpoint("192.0.2.1:443")
    assert valid_remote_endpoint("[2001:db8::1]:443")
    assert not valid_remote_endpoint("192.0.2.1:443\nquit")
    assert not valid_remote_endpoint("192.0.2.1:99999")
    assert live_openvpn_match("CLIENT_LIST\talice\t192.0.2.1:443\t10.8.0.2","alice","192.0.2.1:443","10.8.0.2")
    # Remote node control calls must bypass proxies and distinguish a stale
    # node API from a live-session identity mismatch; never use broad fallback.
    from unittest.mock import MagicMock
    class _NodeResponse:
        def __enter__(self): return self
        def __exit__(self,*args): return False
        def read(self,n=-1): return b'{"success":true,"kick_session_api":2,"name":"alice","real_address":"192.0.2.1:443","virtual_ip":"10.8.0.2"}'
    node={"id":"finland","agent_url":"http://192.0.2.10:8091","token":"test-token"}
    opener=MagicMock()
    opener.open.return_value=_NodeResponse()
    with patch(__name__+".find_node_for_source",return_value=node), \
         patch(__name__+".urllib.request.build_opener",return_value=opener) as build:
        assert node_kick_exact("finland","alice","192.0.2.1:443","10.8.0.2")==(
            True,"node targeted session termination acknowledged")
        handlers=build.call_args.args
        assert any(isinstance(h,urllib.request.ProxyHandler) and h.proxies=={} for h in handlers)
        called_url=opener.open.call_args.args[0].full_url
        assert "/kick-session?name=alice" in called_url
        assert "real_address=192.0.2.1%3A443" in called_url
        assert "virtual_ip=10.8.0.2" in called_url
    for invalid_ack in (
        {"success":True},
        {"success":True,"kick_session_api":2,"name":"bob","real_address":"192.0.2.1:443","virtual_ip":"10.8.0.2"},
        {"success":True,"kick_session_api":2,"name":"alice","real_address":"192.0.2.1:444","virtual_ip":"10.8.0.2"},
        {"success":True,"kick_session_api":2,"name":"alice","real_address":"192.0.2.1:443","virtual_ip":"10.8.0.3"},
    ):
        bad=MagicMock()
        bad.open.return_value.__enter__.return_value.read.return_value=json.dumps(invalid_ack).encode()
        with patch(__name__+".find_node_for_source",return_value=node), patch(__name__+".urllib.request.build_opener",return_value=bad):
            assert node_kick_exact("finland","alice","192.0.2.1:443","10.8.0.2")[0] is False
    missing_api=MagicMock()
    missing_api.open.side_effect=urllib.error.HTTPError(
        "http://192.0.2.10:5024/kick-session",404,"Not Found",{},None)
    with patch(__name__+".find_node_for_source",return_value=node), \
         patch(__name__+".urllib.request.build_opener",return_value=missing_api):
        assert node_kick_exact("finland","alice","192.0.2.1:443","10.8.0.2")==(
            False,"node_control_endpoint_missing; update node control agent")
    stale_session=MagicMock()
    stale_session.open.side_effect=urllib.error.HTTPError(
        "http://192.0.2.10:5024/kick-session",409,"Conflict",{},None)
    with patch(__name__+".find_node_for_source",return_value=node), \
         patch(__name__+".urllib.request.build_opener",return_value=stale_session):
        assert node_kick_exact("finland","alice","192.0.2.1:443","10.8.0.2")==(
            False,"node_session_not_verified; session identity did not match live OpenVPN state")
    print("NODE_TARGETED_SESSION_KICK_API_SELF_TEST=PASS")
    # Production presence rows key node sessions by installation id.
    fin_id, tur_id = "f" * 32, "e" * 32
    catalog = [
        {"id": "local", "agent_url": "local"},
        {"id": "finland", "agent_url": "http://192.0.2.10:8091", "token": "t" * 32,
         "installation_id": fin_id},
        {"id": "azerbaijan", "name": "Turkey",
         "agent_url": "http://192.0.2.11:8091", "token": "t" * 32},
    ]
    _NODE_INSTALLATION_CACHE.clear()
    with patch(__name__ + ".get_nodes", return_value=catalog), \
         patch(__name__ + ".node_usage_installation_id", return_value=tur_id) as probe:
        assert find_node_for_source("node-uuid:" + fin_id)["id"] == "finland"
        probe.assert_not_called()  # nodes.json field wins, no probe needed
        assert find_node_for_source("node-uuid:" + tur_id)["id"] == "azerbaijan"
        assert find_node_for_source("node-uuid:" + tur_id)["id"] == "azerbaijan"
        assert probe.call_count == 1  # cached per run
        assert find_node_for_source("node-uuid:" + "d" * 32) is None
        assert find_node_for_source("node-uuid:not-hex") is None
        assert find_node_for_source("finland")["id"] == "finland"
    _NODE_INSTALLATION_CACHE.clear()
    ambiguous = [dict(catalog[1]), dict(catalog[1], id="clone")]
    with patch(__name__ + ".get_nodes", return_value=ambiguous):
        assert find_node_for_source("node-uuid:" + fin_id) is None
    _NODE_INSTALLATION_CACHE.clear()
    print("NODE_UUID_SOURCE_RESOLUTION_SELF_TEST=PASS")
    assert not live_openvpn_match("CLIENT_LIST\tbob\t192.0.2.1:443\t10.8.0.2","alice","192.0.2.1:443","10.8.0.2")
    # Session termination must share the collector's identity resolution and
    # never fall back to killing a different SA of the same (or another) user.
    from unittest.mock import patch
    fp = "session_id=ike:9"
    query = ["/usr/local/sbin/irangate-ikev2-stats-snapshot", "--session-ids", "alice"]
    terminate = ["swanctl", "--terminate", "--ike-id", "9"]
    def result(stdout="", code=0):
        return subprocess.CompletedProcess([], code, stdout, "")
    with patch.object(subprocess, "run", side_effect=[result("9\n12\n"), result(), result("12\n")]) as run:
        assert ikev2_kick_session("alice", fp)[0]
        assert [c.args[0] for c in run.call_args_list] == [query, terminate, query]
    epoch = "a" * 24
    with patch.object(subprocess, "run", side_effect=[result("9\n"), result(), result("9\n")]) as run:
        assert not ikev2_kick_session("alice", fp + ":" + epoch)[0]
        assert [c.args[0] for c in run.call_args_list] == [query + [epoch], terminate, query + [epoch]]
    for output in ("", "12\n", "9\n9\n", "9\nunexpected\n"):
        with patch.object(subprocess, "run", return_value=result(output)) as run:
            assert not ikev2_kick_session("alice", fp)[0]
            assert run.call_count == 1
    with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, query)) as run:
        assert not ikev2_kick_session("alice", fp)[0]
        assert run.call_count == 1
    with patch.object(subprocess, "run", side_effect=[result("9\n"), result(code=1)]) as run:
        assert not ikev2_kick_session("alice", fp)[0]
        assert run.call_count == 2
    with patch.object(subprocess, "run") as run:
        assert not ikev2_kick_session("alice", "unrecognized")[0]
        assert not ikev2_kick_session("alice\n", fp)[0]
        run.assert_not_called()
    print("IKEV2_TARGETED_SESSION_KICK_SELF_TEST=PASS")
    # Fragmented status and kill responses must be fully consumed without
    # issuing quit before the daemon has acknowledged the command.
    with patch.object(socket, "create_connection") as connect:
        sock = connect.return_value.__enter__.return_value
        sock.recv.side_effect = [
            b">INFO:OpenVPN Management Interface\r\n",
            b"CLIENT_LIST\talice\t192.0.2.1:443\t10.8.0.2\r\nE",
            b"ND\r\n",
        ]
        ok, output = management_response(7505, "status 3")
        assert ok and live_openvpn_match(output, "alice", "192.0.2.1:443", "10.8.0.2")
        sock.sendall.assert_called_once_with(b"status 3\n")
    with patch.object(socket, "create_connection") as connect:
        sock = connect.return_value.__enter__.return_value
        sock.recv.side_effect = [b">INFO:hello\n", b"SUCCESS: client killed\r\n"]
        ok, output = management_response(7505, "kill 192.0.2.1:443")
        assert ok and "SUCCESS:" in output
        sock.sendall.assert_called_once_with(b"kill 192.0.2.1:443\n")
    for fragments in ([b"CLIENT_LIST\talice\t192.0.2.1:443\t10.8.0.2\n", b""],
                      [b"ERROR: bad command\n"], [socket.timeout("timeout")]):
        with patch.object(socket, "create_connection") as connect:
            sock = connect.return_value.__enter__.return_value
            sock.recv.side_effect = fragments
            assert not management_response(7505, "status 3")[0]
    print("OPENVPN_MANAGEMENT_RESPONSE_SELF_TEST=PASS")
    print("guarded_enforcer_self_test = PASS")


ap = argparse.ArgumentParser()
ap.add_argument("--apply", action="store_true")
ap.add_argument("--guarded-apply", action="store_true")
ap.add_argument("--guarded-dry-run", action="store_true")
ap.add_argument("--self-test", action="store_true")
ap.add_argument("--reconcile-client-access")
args = ap.parse_args()
if args.self_test:
    guard_enforcer_self_test()
    raise SystemExit(0)
if args.reconcile_client_access:
    if args.apply or args.guarded_apply or args.guarded_dry_run:
        raise SystemExit("Choose only one mode")
    try:
        raise SystemExit(reconcile_client_access(args.reconcile_client_access))
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        print("CLIENT_ACCESS_RECONCILIATION_PENDING", type(exc).__name__)
        raise SystemExit(1)
import psycopg2  # production-only dependency; regression tests need no DB
if int(bool(args.apply)) + int(bool(args.guarded_apply)) + int(bool(args.guarded_dry_run)) > 1:
    raise SystemExit("Choose only one mode")
guarded = bool(args.guarded_apply or args.guarded_dry_run)
apply_changes = bool(args.apply or args.guarded_apply)
mode = ("GUARDED-APPLY" if args.guarded_apply else
        "GUARDED-DRY-RUN" if args.guarded_dry_run else
        "APPLY" if args.apply else "DRY-RUN")
print("mode =", mode)
panel_clients = LazyPanelClients(load_live_panel_clients) if guarded else {}
max_guarded_actions = guarded_budget(os.environ.get('SURENA_ENFORCER_ACTION_BUDGET','128'))
applied_guarded_actions = 0
guarded_eligible_blocks = 0
guarded_eligible_orphan_retires = 0
guarded_eligible_unblocks = 0
guarded_skipped = 0
retry_attempts = 0
retry_backends = 0
retry_outstanding = 0

env = load_env()
conn = psycopg2.connect(env["IRANGATE_DB_DSN"], connect_timeout=5)
conn.autocommit = False

blocked_now = 0
orphan_retired_now = 0
unblocked_now = 0
events_now = 0

with conn.cursor() as cur:
    # A recorded block can still be pending on a node. Reserve part of the
    # existing action budget for those retries before processing new actions.
    configured_nodes = get_block_nodes()
    cur.execute("""
        SELECT c.client_name, c.traffic_limit_bytes, c.expire_at,
               c.block_reason, qb.reason, qb.details, e.reason
        FROM clients c
        JOIN quota_blocks qb ON qb.client_name = c.client_name
        LEFT JOIN enforcement_candidates e ON e.client_name = c.client_name
        WHERE c.is_enabled = true AND c.is_blocked = true AND qb.blocked = true
          AND qb.details ? 'block_results'
        ORDER BY qb.updated_at ASC, c.client_name
    """)
    pending_block_retries = []
    for name, limitb, expiry, block_reason, qb_reason, details_raw, current_reason in cur.fetchall():
        details = load_db_details(details_raw)
        if not backend_retry_targets(details.get("block_results"), configured_nodes, "block"):
            continue
        if guarded:
            ok, why = guard_block_retry(name, limitb, expiry, block_reason, qb_reason, current_reason, panel_clients)
            if not ok:
                print("RETRY_BLOCK_SKIP", name, why)
                continue
        elif current_reason is None:
            continue
        pending_block_retries.append((name, limitb, expiry, details))
    reserved_block_retries = min(len(pending_block_retries), max_guarded_actions // 3)
    new_action_limit = max_guarded_actions - reserved_block_retries

    print()
    print("===== traffic / expiry candidates =====")

    cur.execute("""
        SELECT client_name, used_bytes, traffic_limit_bytes, expire_at, is_blocked, reason
        FROM enforcement_candidates
        WHERE reason IS NOT NULL AND NOT is_blocked
        ORDER BY EXISTS (SELECT 1 FROM active_sessions s WHERE s.client_name=enforcement_candidates.client_name AND s.last_seen>now()-interval '45 seconds') DESC, used_bytes DESC, client_name
    """)

    rows = cur.fetchall()
    print("count =", len(rows))

    for name, used, limitb, expire_at, is_blocked, reason in rows:
        action = "SKIP_ALREADY_BLOCKED" if is_blocked else "WOULD_BLOCK"
        # IRANGATE_SKIP_ALREADY_BLOCKED_RUNTIME_V1
        # Already-blocked clients must not be killed or reconciled repeatedly.
        print(f"{action} name={name} reason={reason} used={gb(used)} limit={gb(limitb)} overshoot_bytes={max(0,int(used or 0)-int(limitb or 0)) if limitb else 0} expire_at={expire_at}")

        if guarded and not is_blocked:
            if applied_guarded_actions >= new_action_limit:
                print("GUARDED_DEFER_BLOCK", name, "PER_RUN_LIMIT")
                guarded_skipped += 1
                continue
            cur.execute("SELECT is_enabled FROM clients WHERE client_name=%s", (name,))
            enabled_row = cur.fetchone()
            if not enabled_row or not enabled_row[0]:
                print("GUARDED_SKIP_BLOCK", name, "MASTER_DISABLED")
                guarded_skipped += 1
                continue
            # A DB-only expired/over-quota account absent from the
            # successfully loaded panel inventory (and canonical disk)
            # is retired as 'deleted' instead of being skipped every
            # cycle; unverifiable absence still skips, panel-present
            # clients fall through to the normal guarded block below.
            decision, decision_why = orphan_retirement_decision(
                name, reason, panel_clients)
            if decision == "skip":
                print("GUARDED_SKIP_BLOCK", name, decision_why)
                guarded_skipped += 1
                continue
            if decision == "retire":
                guarded_eligible_orphan_retires += 1
                print("GUARDED_ELIGIBLE_ORPHAN_RETIRE", name, reason, decision_why)
                if args.guarded_apply:
                    if (not lock_current_account(cur, name, limitb, expire_at)
                            or current_quota_reason(cur, name) != reason):
                        conn.rollback()
                        continue
                    # Recheck absence after acquiring the PG row lock, so
                    # a panel account recreated in the meantime (canonical
                    # file present again) is never retired.
                    if orphan_retirement_decision(
                            name, reason, panel_clients) != ("retire", decision_why):
                        print("GUARDED_SKIP_BLOCK", name, "ORPHAN_RETIRE_RECHECK_FAILED")
                        conn.rollback()
                        continue
                    details = {
                        "used_bytes": int(used or 0),
                        "traffic_limit_bytes": int(limitb or 0),
                        "expire_at": str(expire_at) if expire_at else None,
                        "guard": decision_why,
                    }
                    _, acknowledged = retire_orphan_everywhere(
                        cur, name, reason, details, configured_nodes)
                    conn.commit()
                    applied_guarded_actions += 1
                    blocked_now += 1
                    orphan_retired_now += 1
                    events_now += 1
                    print("ORPHAN_RETIRED", name, reason,
                          "block_acknowledged =", acknowledged)
                continue
            allowed, why = guard_quota_block(name, limitb, expire_at, reason, panel_clients)
            # Quota and expiry are hard limits even for clients online now.
            # Guard against stale metadata/API disagreements above instead
            # of allowing connected clients to use expired/over-quota plans.
            if not allowed:
                print("GUARDED_SKIP_BLOCK", name, why)
                guarded_skipped += 1
                continue
            guarded_eligible_blocks += 1
            print("GUARDED_ELIGIBLE_BLOCK", name, reason, why)

        if apply_changes and not is_blocked:
            if not lock_current_account(cur,name,limitb,expire_at) or current_quota_reason(cur,name)!=reason:
                conn.rollback()
                continue
            if guarded and why == "CONFIRMED_PG_ONLY_QUOTA_BLOCK":
                # Recheck disk absence after acquiring the current PG row lock.
                if guard_quota_block(name, limitb, expire_at, reason, panel_clients) != (True, why):
                    conn.rollback()
                    continue
            details = {
                "used_bytes": int(used or 0),
                "traffic_limit_bytes": int(limitb or 0),
                "expire_at": str(expire_at) if expire_at else None,
                "reason": reason,
                "guard": why if guarded else "unguarded",
            }

            results = block_everywhere(name, configured_nodes)
            details["block_results"] = results

            cur.execute("""
                UPDATE clients
                SET is_blocked = true,
                    block_reason = %s,
                    updated_at = now()
                WHERE client_name = %s
            """, (reason, name))

            cur.execute("""
                INSERT INTO quota_blocks (client_name, blocked, reason, details, updated_at)
                VALUES (%s,true,%s,%s::jsonb,now())
                ON CONFLICT (client_name) DO UPDATE SET
                    blocked = true,
                    reason = EXCLUDED.reason,
                    details = EXCLUDED.details,
                    updated_at = now()
            """, (name, reason, json.dumps(details)))

            cur.execute("""
                INSERT INTO enforcement_events (client_name, event_type, reason, details)
                VALUES (%s,'db_block',%s,%s::jsonb)
            """, (name, reason, json.dumps(details)))

            blocked_now += 1
            events_now += 1
            if args.guarded_apply:
                applied_guarded_actions += 1
            conn.commit()
            if args.guarded_apply and backend_retry_targets(results, configured_nodes, "block"):
                pending_block_retries.append((name, limitb, expire_at, details))

    print()
    print("===== unblock candidates =====")

    cur.execute("""
        SELECT
            c.client_name,
            COALESCE(t.total_bytes,0) AS used_bytes,
            c.traffic_limit_bytes,
            c.expire_at,
            c.block_reason,
            qb.reason AS quota_reason
        FROM clients c
        LEFT JOIN traffic_totals t ON t.client_name = c.client_name
        LEFT JOIN quota_blocks qb ON qb.client_name = c.client_name
        WHERE c.is_enabled = true
          AND (c.is_blocked = true OR qb.blocked = true)
          AND NOT (
              (c.expire_at IS NOT NULL AND c.expire_at <= now())
              OR
              (c.traffic_limit_bytes > 0 AND COALESCE(t.total_bytes,0) >= c.traffic_limit_bytes)
          )
        ORDER BY c.client_name
    """)

    unblock_rows = cur.fetchall()
    print("count =", len(unblock_rows))

    for name, used, limitb, expire_at, block_reason, quota_reason in unblock_rows:
        print(f"WOULD_UNBLOCK name={name} used={gb(used)} limit={gb(limitb)} expire_at={expire_at}")

        if guarded:
            if applied_guarded_actions >= new_action_limit:
                print("GUARDED_DEFER_UNBLOCK", name, "PER_RUN_LIMIT")
                guarded_skipped += 1
                continue
            # A manual/non-quota block can be rejected without an API call.
            allowed, why = guard_quota_unblock(block_reason, quota_reason)
            if allowed:
                allowed, why = guard_metadata(name, limitb, expire_at, panel_clients)
            if not allowed:
                print("GUARDED_SKIP_UNBLOCK", name, why)
                guarded_skipped += 1
                continue
            guarded_eligible_unblocks += 1
            print("GUARDED_ELIGIBLE_UNBLOCK", name)

        if apply_changes:
            if (not lock_current_account(cur,name,limitb,expire_at)
                    or current_quota_reason(cur,name) is not None
                    or not canonical_unblock_allowed(name)):
                conn.rollback()
                continue
            details = {
                "used_bytes": int(used or 0),
                "traffic_limit_bytes": int(limitb or 0),
                "expire_at": str(expire_at) if expire_at else None,
                "previous_block_reason": block_reason,
                "previous_quota_reason": quota_reason,
            }

            details["unblock_results"] = unblock_everywhere(name)

            cur.execute("""
                UPDATE clients
                SET is_blocked = false,
                    block_reason = NULL,
                    status = 'inactive',
                    updated_at = now()
                WHERE client_name = %s
            """, (name,))

            cur.execute("""
                INSERT INTO quota_blocks (client_name, blocked, reason, details, updated_at)
                VALUES (%s,false,NULL,%s::jsonb,now())
                ON CONFLICT (client_name) DO UPDATE SET
                    blocked = false,
                    reason = NULL,
                    details = EXCLUDED.details,
                    updated_at = now()
            """, (name, json.dumps(details)))

            cur.execute("""
                INSERT INTO enforcement_events (client_name, event_type, reason, details)
                VALUES (%s,'db_unblock','quota_cleared',%s::jsonb)
            """, (name, json.dumps(details)))

            unblocked_now += 1
            events_now += 1
            if args.guarded_apply:
                applied_guarded_actions += 1
            conn.commit()

    print()
    print("===== retry failed quota backends =====")
    # A previous run might have changed the PG blocked flag while a remote
    # node API failed. Do not repeat successful actions or kill sessions twice.
    for name, limitb, expiry, details in pending_block_retries:
        if guarded and applied_guarded_actions >= max_guarded_actions:
            print("RETRY_BLOCK_DEFER", name, "PER_RUN_LIMIT")
            continue
        prior = details["block_results"]
        targets = backend_retry_targets(prior, configured_nodes, "block")
        print("RETRY_BLOCK_ELIGIBLE", name, "targets=", len(targets))
        if args.guarded_apply:
            if not lock_current_account(cur,name,limitb,expiry):
                conn.rollback()
                continue
            cur.execute("""
                SELECT c.block_reason, qb.reason, qb.details
                FROM clients c JOIN quota_blocks qb USING(client_name)
                WHERE c.client_name=%s AND c.is_blocked AND qb.blocked
            """, (name,))
            current = cur.fetchone()
            if not current:
                conn.rollback()
                continue
            current_block, qb_reason, current_details = current
            current_reason = current_quota_reason(cur, name)
            if not guard_block_retry(name, limitb, expiry, current_block, qb_reason, current_reason, panel_clients)[0]:
                conn.rollback()
                continue
            details = load_db_details(current_details)
            prior = details.get("block_results")
            if not backend_retry_targets(prior, configured_nodes, "block"):
                conn.rollback()
                continue
            new_results, attempts = redo_failed_backends(name, "block", prior, configured_nodes)
            details["block_results"] = new_results
            cur.execute("""
                UPDATE quota_blocks SET details=%s::jsonb, updated_at=now()
                WHERE client_name=%s AND blocked=true
            """, (json.dumps(details), name))
            cur.execute("""
                INSERT INTO enforcement_events(client_name,event_type,reason,details)
                VALUES (%s,'db_block_retry',%s,%s::jsonb)
            """, (name, qb_reason, json.dumps({
                "retried_targets": attempts,
                "pending_after": len(backend_retry_targets(new_results, configured_nodes, "block")),
            })))
            applied_guarded_actions += 1
            retry_attempts += 1
            retry_backends += attempts
            retry_outstanding += int(bool(backend_retry_targets(new_results, configured_nodes, "block")))
            conn.commit()

    print()
    print("===== retry failed quota unblocks =====")
    cur.execute("""
        SELECT c.client_name, c.traffic_limit_bytes, c.expire_at,
               c.block_reason, qb.details, e.reason
        FROM clients c
        JOIN quota_blocks qb ON qb.client_name = c.client_name
        LEFT JOIN enforcement_candidates e ON e.client_name = c.client_name
        WHERE c.is_enabled = true AND c.is_blocked = false
          AND qb.blocked = false AND qb.details ? 'unblock_results'
        ORDER BY qb.updated_at ASC
    """)
    retry_unblock_rows = cur.fetchall()
    for name, limitb, expiry, current_block_reason, details_raw, current_reason in retry_unblock_rows:
        details = load_db_details(details_raw)
        prior = details.get("unblock_results")
        targets = backend_retry_targets(prior, configured_nodes, "unblock")
        if not targets:
            continue
        if current_block_reason is not None or current_reason is not None:
            print("RETRY_UNBLOCK_SKIP", name, "CURRENT_BLOCK_OR_LIMIT")
            continue
        ok, why = guard_quota_unblock(
            details.get("previous_block_reason"),
            details.get("previous_quota_reason"),
        )
        if not ok and not details.get("previous_block_reason") \
                and not details.get("previous_quota_reason"):
            # Reconcile-path unblocks (manual reactivation / quota extend)
            # historically recorded no previous reason. Current policy is
            # rechecked below (block reason, quota, canonical admin/manual
            # flags, row lock), so retrying the failed backend is safe.
            ok, why = True, "RECONCILE_UNBLOCK_RETRY"
        if guarded and ok:
            ok, why = guard_metadata(name, limitb, expiry, panel_clients)
        if guarded and not ok:
            print("RETRY_UNBLOCK_SKIP", name, why)
            continue
        if guarded and applied_guarded_actions >= max_guarded_actions:
            print("RETRY_UNBLOCK_DEFER", name, "PER_RUN_LIMIT")
            continue
        print("RETRY_UNBLOCK_ELIGIBLE", name, "targets=", len(targets))
        if args.guarded_apply:
            if (not lock_current_account(cur,name,limitb,expiry)
                    or current_quota_reason(cur,name) is not None
                    or not canonical_unblock_allowed(name)):
                conn.rollback()
                continue
            new_results, attempts = redo_failed_backends(name, "unblock", prior, configured_nodes)
            details["unblock_results"] = new_results
            cur.execute("""
                UPDATE quota_blocks SET details=%s::jsonb, updated_at=now()
                WHERE client_name=%s AND blocked=false
            """, (json.dumps(details), name))
            cur.execute("""
                INSERT INTO enforcement_events(client_name,event_type,reason,details)
                VALUES (%s,'db_unblock_retry','quota_cleared',%s::jsonb)
            """, (name, json.dumps({
                "retried_targets": attempts,
                "pending_after": len(backend_retry_targets(new_results, configured_nodes, "unblock")),
            })))
            applied_guarded_actions += 1
            retry_attempts += 1
            retry_backends += attempts
            retry_outstanding += int(bool(backend_retry_targets(new_results, configured_nodes, "unblock")))
            conn.commit()

    print()
    print("===== connection limit violations =====")

    cur.execute("""
        SELECT
            c.client_name,
            c.max_connections,
            count(s.*) AS active_connections,
            string_agg(
                s.source_id || ':' || COALESCE(s.real_address,''),
                ' | '
                ORDER BY s.connected_since NULLS LAST, s.last_seen
            ) AS sessions
        FROM clients c
        JOIN active_sessions s ON s.client_name = c.client_name
        WHERE c.is_enabled = true AND NOT c.is_blocked
          AND s.last_seen > now()-interval '45 seconds'
        GROUP BY c.client_name, c.max_connections
        HAVING count(s.*) > c.max_connections
        ORDER BY active_connections DESC, c.client_name
    """)

    conn_rows = cur.fetchall()
    print("count =", len(conn_rows))
    # Do not starve connection enforcement behind a mass-expiry backlog.
    applied_connection_actions = 0

    for name, max_conn, active_conn, sessions in conn_rows:
        extra = int(active_conn) - int(max_conn)
        print(f"WOULD_KILL_OLD_SESSIONS name={name} active={active_conn} limit={max_conn} extra={extra}")

        if guarded:
            if applied_connection_actions >= max_guarded_actions:
                print("GUARDED_SKIP_CONNECTION_KILL", name, "ACTION_LIMIT")
                continue
            cur.execute("SELECT traffic_limit_bytes, expire_at FROM clients WHERE client_name=%s",(name,))
            limits = cur.fetchone()
            verified = limits and guard_metadata(name,limits[0],limits[1],panel_clients)[0]
            api_limit = safe_int(panel_clients.get(name,{}).get("connection_limit"))
            if not verified or api_limit != int(max_conn) or applied_connection_actions >= max_guarded_actions:
                print("GUARDED_SKIP_CONNECTION_KILL", name, "METADATA_MISMATCH_OR_ACTION_LIMIT")
                continue

        if apply_changes:
            if not lock_current_account(cur,name,max_conn=max_conn):
                conn.rollback()
                continue
            cur.execute(OLDEST_EXCESS_SESSIONS_SQL,(name,max_conn,1 if guarded else extra))

            old_sessions = cur.fetchall()

            killed = []

            for source_id, client_name, session_fp, real_address, virtual_ip, connected_since, last_seen in old_sessions:
                result = {
                    "source_id": source_id,
                    "real_address": real_address,
                    "virtual_ip": virtual_ip,
                    "session_fingerprint": session_fp,
                    "connected_since": str(connected_since) if connected_since else None,
                    "last_seen": str(last_seen) if last_seen else None,
                    "action": None,
                    "ok": False,
                }

                if source_id == "local":
                    ok = local_kill_session(real_address, client_name, session_fp, virtual_ip)
                    result["action"] = "local_kill_session"
                    result["ok"] = bool(ok)

                    if ok:
                        cur.execute("""
                            DELETE FROM active_sessions
                            WHERE source_id = %s
                              AND client_name = %s
                              AND session_fingerprint = %s
                        """, (source_id, client_name, session_fp))

                elif str(source_id) == "wireguard":
                    if connected_since is None:
                        ok,msg = False,"missing observed session start"
                    else:
                        ok, msg = wireguard_cmd("kick-session", client_name, session_fp,connected_since.isoformat())
                    result.update(action="wireguard_kick", ok=bool(ok), message=msg)
                    if ok:
                        cur.execute("DELETE FROM active_sessions WHERE source_id=%s AND client_name=%s AND session_fingerprint=%s", (source_id, client_name, session_fp))

                elif str(source_id) == "ikev2":
                    ok, msg = ikev2_kick_session(client_name,session_fp)
                    result["action"] = "ikev2_kick_session"
                    result["ok"] = bool(ok)
                    result["message"] = msg

                    if ok:
                        cur.execute("""
                            DELETE FROM active_sessions
                            WHERE source_id = %s
                              AND client_name = %s
                              AND session_fingerprint = %s
                        """, (source_id, client_name, session_fp))

                else:
                    ok, msg = node_kick_exact(source_id,name,real_address,virtual_ip)
                    result["action"] = "node_kick_session"
                    result["ok"] = bool(ok)
                    result["message"] = msg

                    if ok:
                        cur.execute("""
                            DELETE FROM active_sessions
                            WHERE source_id = %s
                              AND client_name = %s
                              AND session_fingerprint = %s
                        """, (source_id, client_name, session_fp))

                killed.append(result)
            if guarded:
                applied_connection_actions += 1

            details = {
                "active_connections": int(active_conn),
                "max_connections": int(max_conn),
                "extra": extra,
                "sessions": sessions,
                "killed": killed,
            }

            cur.execute("""
                INSERT INTO enforcement_events (client_name, event_type, reason, details)
                VALUES (%s,'connection_kill','connection_limit',%s::jsonb)
            """, (name, json.dumps(details)))

            events_now += 1
            conn.commit()

if apply_changes:
    conn.commit()
else:
    conn.rollback()

conn.close()

print()
print("blocked_now =", blocked_now)
print("orphan_retired_now =", orphan_retired_now)
print("unblocked_now =", unblocked_now)
print("events_now =", events_now)
if guarded:
    print("guarded_panel_inventory =", "LOADED" if panel_clients.loaded else "NOT_REQUIRED")
    print("guarded_eligible_blocks =", guarded_eligible_blocks)
    print("guarded_eligible_orphan_retires =", guarded_eligible_orphan_retires)
    print("guarded_eligible_unblocks =", guarded_eligible_unblocks)
    print("guarded_skipped =", guarded_skipped)
    print("backend_block_retry_slots_reserved =", reserved_block_retries)
    print("backend_retry_attempts =", retry_attempts)
    print("backend_retry_targets =", retry_backends)
    print("backend_retry_outstanding =", retry_outstanding)
