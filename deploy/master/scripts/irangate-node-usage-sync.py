#!/usr/bin/env python3
"""Cumulative node accounting per OpenVPN session, published per node/client.

The legacy state['totals'] is preserved to avoid resetting existing quotas.
A node fetch failure does not advance a counter or erase existing totals.
"""
import fcntl
import http.client
import ipaddress
import json
import hashlib
import os
import re
import ssl
import sys
import time
import urllib.parse
from collections import defaultdict
from pathlib import Path

NODES_FILE = Path("/opt/irangate/webpanel/nodes.json")
TRAFFIC_DIR = Path("/opt/irangate/traffic")
OUT_FILE = TRAFFIC_DIR / "node_current_stats.json"
STATE_FILE = TRAFFIC_DIR / "node_usage_state.json"
NODE_CUTOVER_MARKER = TRAFFIC_DIR / "node_usage_session_v2.marker"
ACK_RECEIPTS_FILE = TRAFFIC_DIR / "node_final_ack_receipts.json"
STATE_LOCK_FILE = TRAFFIC_DIR / "node_usage_sync.lock"
TOKEN_RE = re.compile(r"[A-Za-z0-9._~:+/=-]{32,512}\Z")
UUID_RE = re.compile(r"[0-9a-f]{32}\Z")
NAME_RE = re.compile(r"[A-Za-z0-9_.@+-]{1,128}\Z")


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def save_json(path, data):
    """Atomically publish JSON with fsync; state is an accounting spool."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def nodes_list(data):
    if isinstance(data, list):
        return data
    return data.get("nodes", []) if isinstance(data, dict) else []


def valid_node_token(token):
    return isinstance(token, str) and len(token.encode()) >= 32 and bool(TOKEN_RE.fullmatch(token))


def validated_node_url(value, label="agent_url"):
    parsed = urllib.parse.urlparse(str(value or "").strip())
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        raise ValueError("invalid node " + label)
    return parsed


def control_base_url(node):
    explicit = str(node.get("control_url") or "").strip()
    if explicit:
        parsed = validated_node_url(explicit, "control_url")
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))
    agent = validated_node_url(node.get("agent_url"))
    host = agent.hostname
    # Match the panel/enforcer convention for plain HTTP: a hostname Agent
    # URL is paired with the node's public IP for Control.  For HTTPS keep
    # the hostname so certificate verification remains meaningful; operators
    # with a different Control host must set control_url explicitly.
    if agent.scheme == "http" and node.get("public_ip"):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if host not in ("localhost",):
                host = str(node["public_ip"])
    port = int(node.get("control_port") or 5024)
    if not 1 <= port <= 65535:
        raise ValueError("invalid node control_port")
    netloc_host = "[" + host + "]" if ":" in host and not host.startswith("[") else host
    return urllib.parse.urlunparse((agent.scheme, f"{netloc_host}:{port}", "", "", "", ""))


def _tls_context(node, parsed):
    if parsed.scheme != "https":
        return None
    pin = re.sub(r"[^0-9a-fA-F]", "", str(node.get("tls_pin_sha256") or "")).lower()
    if pin and not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError("invalid tls_pin_sha256")
    ca_file = str(node.get("tls_ca_file") or "").strip()
    cert_file = str(node.get("tls_client_cert_file") or "").strip()
    key_file = str(node.get("tls_client_key_file") or "").strip()
    if bool(cert_file) != bool(key_file):
        raise ValueError("TLS client certificate and key must be configured together")
    context = ssl.create_default_context(cafile=ca_file or None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if pin and not ca_file:
        # Certificate pinning for the installer's self-signed certificate:
        # chain/hostname checks are replaced by an exact DER fingerprint
        # check below.  This is never an insecure/no-verify mode.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if cert_file:
        context.load_cert_chain(cert_file, key_file)
    return context, pin


def http_json(node, url, method="GET", payload=None, timeout=8, max_bytes=16 * 1024 * 1024):
    token = str(node.get("token") or "")
    if not valid_node_token(token):
        raise ValueError("node token is empty/short/invalid; refusing to send it")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("invalid node URL")
    body = None
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "Cache-Control": "no-cache",
    }
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    if parsed.scheme == "https":
        context, pin = _tls_context(node, parsed)
        connection = http.client.HTTPSConnection(
            parsed.hostname, parsed.port or 443, timeout=timeout, context=context)
    else:
        pin = ""
        connection = http.client.HTTPConnection(
            parsed.hostname, parsed.port or 80, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers)
        if pin:
            certificate = connection.sock.getpeercert(binary_form=True)
            actual = hashlib.sha256(certificate).hexdigest()
            if not __import__("hmac").compare_digest(actual, pin):
                raise ssl.SSLError("node TLS certificate pin mismatch")
        response = connection.getresponse()
        raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("node response too large")
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"node HTTP {response.status}")
        result = json.loads(raw.decode("utf-8", "replace"))
        if not isinstance(result, dict):
            raise ValueError("node response is not an object")
        return result
    finally:
        connection.close()


def fetch_usage(node):
    url = str(node.get("agent_url") or "").rstrip("/") + "/usage"
    validated_node_url(node.get("agent_url"))
    payload = http_json(node, url, timeout=8)
    if payload.get("success") is not True:
        raise RuntimeError("node did not confirm success")
    clients = payload.get("clients")
    if clients is None:
        clients = payload.get("data")
    if not isinstance(clients, list):
        raise ValueError("node clients is not a list")
    payload["clients"] = clients
    return payload


def fetch_finals(node):
    """Pull every pending production final page; never acknowledge here."""
    base = control_base_url(node)
    events = []
    after = ""
    installation_id = ""
    for _ in range(100):
        query = urllib.parse.urlencode({"after": after, "limit": 128})
        payload = http_json(node, base + "/accounting/finals?" + query,
                            timeout=8, max_bytes=1024 * 1024)
        if payload.get("success") is not True or payload.get("production") is not True:
            raise ValueError("node did not return production finals")
        page_installation = str(payload.get("installation_id") or "")
        if not UUID_RE.fullmatch(page_installation):
            raise ValueError("node finals installation identity invalid")
        if installation_id and page_installation != installation_id:
            raise ValueError("node finals installation changed during pagination")
        installation_id = page_installation
        page = payload.get("events")
        if not isinstance(page, list) or len(page) > 128:
            raise ValueError("node finals page invalid")
        events.extend(page)
        cursor = payload.get("next_after")
        if cursor is None:
            return installation_id, events, payload
        if not isinstance(cursor, str) or not UUID_RE.fullmatch(cursor) or cursor <= after:
            raise ValueError("node finals cursor invalid")
        after = cursor
    raise ValueError("node finals page budget exceeded")


def nonnegative(v):
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def peer_ip(address):
    from ipaddress import ip_address
    raw = str(address or "").strip()
    if raw.startswith("[") and "]" in raw:
        return raw[1:raw.index("]")]
    try:
        return str(ip_address(raw))
    except ValueError:
        head, sep, port = raw.rpartition(":")
        return head if sep and port.isdigit() else raw


def stable_session_id(row):
    # A proper OpenVPN status-v2 epoch is a strong reconnect discriminator.
    since = str(row.get("connected_since_time_t") or row.get("connected_since") or "").strip()
    remote = str(row.get("real_address") or "").strip()
    vpn = str(row.get("virtual_ip") or row.get("virtual_address") or "").strip()
    if not since or since == "0":
        # Without an epoch, a NAT port change is not a new session.
        seed = "unknown-epoch|" + peer_ip(remote) + "|" + vpn
    else:
        seed = since + "|" + peer_ip(remote) + "|" + vpn
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def likely_replayed_counter(current, previous):
    return (current >= 1_000_000_000 and previous >= 1_000_000_000
            and previous * 75 <= current * 100
            and current * 100 <= previous * 150)


def process_node_clients(state, node_id, node_name, clients, now_iso, now_ts):
    """Mutates only passed in-memory state; caller publishes after successful fetch."""
    last = state.setdefault("last", {})
    totals = state.setdefault("totals", {})
    sessions = state.setdefault("sessions", {})
    grouped = defaultdict(list)
    for c in clients:
        if not isinstance(c, dict):
            continue
        name = str(c.get("client_name") or c.get("common_name") or "").strip()
        if not name or name.upper() == "UNDEF":
            continue
        grouped[name].append(c)

    # Build the index once instead of scanning the entire retained ledger
    # separately for each active account. Preserve the legacy delta rules.
    by_account = defaultdict(dict)
    prefix = node_id + ":"
    for k, v in sessions.items():
        if isinstance(k,str) and k.startswith(prefix) and isinstance(v,dict):
            account, separator, session_id = k[len(prefix):].rpartition(":")
            if separator and account in grouped:
                by_account[account][k] = v
    output = []
    for name, rows in grouped.items():
        key = f"{node_id}:{name}"
        aggregate = dict(totals.get(key) or {"rx": 0, "tx": 0})
        legacy_last = last.get(key)
        prior_sessions = by_account.get(name, {})
        fresh_legacy_cutover = legacy_last is not None and not prior_sessions
        active_rx = active_tx = 0
        delta_rx = delta_tx = 0
        for row in rows:
            rx = nonnegative(row.get("bytes_received"))
            tx = nonnegative(row.get("bytes_sent"))
            active_rx += rx
            active_tx += tx
            session_key = key + ":" + stable_session_id(row)
            previous = sessions.get(session_key)
            if isinstance(previous, dict):
                old_rx = nonnegative(previous.get("rx"))
                old_tx = nonnegative(previous.get("tx"))
                # For an unchanged session, reset means a new counter epoch.
                drx = rx - old_rx if rx >= old_rx else rx
                dtx = tx - old_tx if tx >= old_tx else tx
            elif fresh_legacy_cutover:
                # Legacy tracking used one snapshot per node/client; for a
                # single active session recover its delta. For concurrent
                # sessions there is no reliable mapping: baseline once.
                if len(rows) == 1:
                    old_rx = nonnegative(legacy_last.get("rx"))
                    old_tx = nonnegative(legacy_last.get("tx"))
                    drx = rx - old_rx if rx >= old_rx else rx
                    dtx = tx - old_tx if tx >= old_tx else tx
                else:
                    drx = dtx = 0
                    print("NODE_ACCOUNTING_WARNING concurrent_legacy_cutover", key)
            else:
                # Reconnect with changed NAT port and a suspiciously similar
                # large value: charge only the incremental bytes, not the
                # cumulative reading again.
                peer = peer_ip(row.get("real_address"))
                prior = [
                    v for v in prior_sessions.values()
                    if peer_ip(v.get("real_address")) == peer and peer
                    and likely_replayed_counter(
                        rx + tx,
                        nonnegative(v.get("rx")) + nonnegative(v.get("tx"))
                    )
                ]
                if prior:
                    prev = max(prior, key=lambda v: nonnegative(v.get("rx")) + nonnegative(v.get("tx")))
                    total_delta = max(0, rx + tx - nonnegative(prev.get("rx")) - nonnegative(prev.get("tx")))
                    drx = (rx * total_delta // (rx + tx)) if rx + tx else 0
                    dtx = total_delta - drx
                    print("NODE_ACCOUNTING_WARNING possible_replay", key,
                          "charged=", total_delta)
                else:
                    drx, dtx = rx, tx
            delta_rx += max(0, drx)
            delta_tx += max(0, dtx)
            sessions[session_key] = {
                "rx": rx, "tx": tx, "real_address": row.get("real_address") or "",
                "last_seen": now_ts,
            }

        aggregate["rx"] = nonnegative(aggregate.get("rx")) + delta_rx
        aggregate["tx"] = nonnegative(aggregate.get("tx")) + delta_tx
        last[key] = {"rx": active_rx, "tx": active_tx}
        totals[key] = aggregate
        rx_sum, tx_sum = nonnegative(aggregate["rx"]), nonnegative(aggregate["tx"])
        combined = rx_sum + tx_sum
        first = rows[0]
        output.append({
            "name": name, "client_name": name, "common_name": name,
            "node_id": node_id, "node_name": node_name,
            "bytes_received": rx_sum, "bytes_sent": tx_sum,
            "total_bytes": combined,
            "current_received": rx_sum, "current_sent": tx_sum,
            "current_total": combined,
            "daily_usage": combined, "monthly_usage": combined,
            "data_used_mb": round(combined / 1_000_000, 2),
            "upload": rx_sum, "download": tx_sum, "used_bytes": combined,
            "used": combined, "usage": combined, "traffic": combined,
            "used_traffic": combined, "connected": True,
            "is_connected": True, "active": True, "status": "active",
            "real_address": first.get("real_address", ""),
            "virtual_ip": first.get("virtual_ip") or first.get("virtual_address", ""),
            "virtual_address": first.get("virtual_address", ""),
            "connected_since": first.get("connected_since", ""),
            "last_seen": now_iso, "last_connection": now_iso,
            "last_updated": now_iso, "last_updated_ts": now_ts,
            # Preserve individual live sessions separately from the one
            # cumulative accounting row per node/account.
            "node_sessions": list({stable_session_id(row): {
                "session_id": "node@" + stable_session_id(row),
                "real_address": row.get("real_address") or "",
                "virtual_ip": row.get("virtual_ip") or row.get("virtual_address") or "",
                "connected_since": row.get("connected_since") or "",
            } for row in rows}.values()),
        })
        print(node_id, name, "+", delta_rx + delta_tx, "total=", combined)
    return output



def validate_final_event(event, installation_id):
    if not isinstance(event, dict):
        raise ValueError("final event is not an object")
    token = event.get("event_id") or event.get("session_uuid")
    name = event.get("client_name")
    epoch = event.get("connected_since_time_t")
    disconnected = event.get("disconnected_at_time_t")
    rx, tx = event.get("bytes_received"), event.get("bytes_sent")
    remote = str(event.get("real_address") or "")
    vip = str(event.get("virtual_ip") or "")
    host, sep, port = remote.rpartition(":")
    try:
        address = str(ipaddress.ip_address(host.strip("[]")))
        canonical_vip = str(ipaddress.IPv4Address(vip))
    except ValueError as exc:
        raise ValueError("final event address invalid") from exc
    endpoint = ("[" + address + "]" if ":" in address else address) + ":" + str(int(port)) if sep and port.isdigit() else ""
    if (not isinstance(token, str) or not UUID_RE.fullmatch(token)
            or event.get("session_uuid") != token
            or event.get("installation_id") != installation_id
            or not isinstance(name, str) or not NAME_RE.fullmatch(name)
            or name in (".", "..", "ca", "server")
            or type(epoch) is not int or not 946684800 <= epoch <= time.time() + 60
            or type(disconnected) is not int or disconnected < epoch - 60
            or disconnected > time.time() + 300
            or type(rx) is not int or type(tx) is not int or min(rx, tx) < 0
            or rx + tx > 2**63 - 1 or event.get("total_bytes") != rx + tx
            or event.get("final") is not True or remote != endpoint
            or vip != canonical_vip):
        raise ValueError("final event identity/counters invalid")
    return {
        "event_id": token, "session_uuid": token,
        "installation_id": installation_id, "client_name": name,
        "connected_since_time_t": epoch,
        "disconnected_at_time_t": disconnected,
        "real_address": endpoint, "virtual_ip": vip,
        "bytes_received": rx, "bytes_sent": tx, "total_bytes": rx + tx,
        "final": True,
    }


def uuid_row(session, node_id, node_name, now_iso):
    rx, tx = nonnegative(session.get("rx")), nonnegative(session.get("tx"))
    connected = bool(session.get("connected"))
    return {
        "name": session["client_name"],
        "client_name": session["client_name"],
        "common_name": session["client_name"],
        "node_id": node_id,
        "node_name": node_name,
        "source_id": "node-uuid:" + session["installation_id"],
        "accounting_kind": "node_session_uuid_v1",
        "node_installation_id": session["installation_id"],
        "session_uuid": session["session_uuid"],
        "session_id": session["session_uuid"],
        "bytes_received": rx, "bytes_sent": tx, "total_bytes": rx + tx,
        "current_received": rx, "current_sent": tx, "current_total": rx + tx,
        "connected": connected, "is_connected": connected,
        "active": connected, "status": "active" if connected else "final",
        "final": not connected,
        "provisional_final": bool(session.get("provisional")) and not connected,
        "final_event": session.get("final_event"),
        "real_address": session.get("real_address") or "",
        "virtual_ip": session.get("virtual_ip") or "",
        "virtual_address": session.get("virtual_ip") or "",
        "connected_since": session.get("connected_since") or "",
        "connected_since_time_t": session.get("connected_since_time_t") or 0,
        "last_seen": now_iso, "last_updated": now_iso,
    }


def retained_uuid_rows(state, node_id, node_name, now_iso, installation_id=""):
    rows = []
    for session in state.get("uuid_sessions", {}).values():
        if not isinstance(session, dict) or session.get("acked"):
            continue
        if installation_id and session.get("installation_id") != installation_id:
            continue
        if not installation_id and session.get("node_id") != node_id:
            continue
        if session.get("connected") and not session.get("final_event"):
            continue
        rows.append(uuid_row(session, node_id, node_name, now_iso))
    return rows


def process_uuid_observations(state, node_id, node_name, installation_id,
                              live_rows, final_events, now_iso, now_ts,
                              complete=True):
    """Merge live/final UUID observations into the durable Master spool.

    Counters are monotone watermarks.  A final lower than an already-seen
    live sample cannot erase billed bytes; a later exact final higher than a
    provisional disappearance adds only the difference in the DB tick.
    """
    if not UUID_RE.fullmatch(str(installation_id or "")):
        raise ValueError("invalid node installation identity")
    sessions = state.setdefault("uuid_sessions", {})
    seen_live = set()
    warnings = []
    for row in live_rows:
        if not isinstance(row, dict):
            continue
        token = str(row.get("session_uuid") or row.get("event_id") or "")
        name = str(row.get("client_name") or row.get("common_name") or "").strip()
        if not UUID_RE.fullmatch(token) or not NAME_RE.fullmatch(name):
            continue
        epoch = nonnegative(row.get("connected_since_time_t"))
        vip = str(row.get("virtual_ip") or row.get("virtual_address") or "")
        remote = str(row.get("real_address") or "")
        key = installation_id + ":" + token
        session = sessions.get(key)
        if session and (session.get("client_name") != name
                        or (session.get("connected_since_time_t") and epoch
                            and session["connected_since_time_t"] != epoch)
                        or (session.get("virtual_ip") and vip
                            and session["virtual_ip"] != vip)):
            warnings.append("uuid_identity_conflict " + key)
            continue
        if session and session.get("acked"):
            warnings.append("acked_uuid_live_replay " + key)
            continue
        if not session:
            session = {
                "installation_id": installation_id, "session_uuid": token,
                "client_name": name, "rx": 0, "tx": 0, "connected": True,
                "final_event": None, "provisional": False, "acked": False,
                "misses": 0, "first_seen": now_ts,
            }
            sessions[key] = session
        session["rx"] = max(nonnegative(session.get("rx")), nonnegative(row.get("bytes_received")))
        session["tx"] = max(nonnegative(session.get("tx")), nonnegative(row.get("bytes_sent")))
        session.update({
            "node_id": node_id, "real_address": remote, "virtual_ip": vip,
            "connected_since": row.get("connected_since") or session.get("connected_since") or "",
            "connected_since_time_t": epoch or session.get("connected_since_time_t") or 0,
            "last_seen": now_ts, "misses": 0,
        })
        if session.get("final_event"):
            # Status can lag a disconnect; never resurrect a final session.
            session["connected"] = False
        else:
            session["connected"] = True
            session["provisional"] = False
        seen_live.add(key)
    for raw_event in final_events:
        try:
            event = validate_final_event(raw_event, installation_id)
        except ValueError as exc:
            warnings.append("invalid_final " + str(exc))
            continue
        token = event["session_uuid"]
        key = installation_id + ":" + token
        session = sessions.get(key)
        if session and (session.get("client_name") != event["client_name"]
                        or (session.get("connected_since_time_t")
                            and session["connected_since_time_t"] != event["connected_since_time_t"])
                        or (session.get("virtual_ip")
                            and session["virtual_ip"] != event["virtual_ip"])):
            warnings.append("final_identity_conflict " + key)
            continue
        if not session:
            session = {
                "installation_id": installation_id, "session_uuid": token,
                "client_name": event["client_name"], "rx": 0, "tx": 0,
                "acked": False, "misses": 0, "first_seen": now_ts,
            }
            sessions[key] = session
        if session.get("acked") and session.get("final_event") == event:
            continue
        session["rx"] = max(nonnegative(session.get("rx")), event["bytes_received"])
        session["tx"] = max(nonnegative(session.get("tx")), event["bytes_sent"])
        session.update({
            "node_id": node_id, "connected": False, "provisional": False,
            "final_event": event, "real_address": event["real_address"],
            "virtual_ip": event["virtual_ip"],
            "connected_since_time_t": event["connected_since_time_t"],
            "connected_since": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(event["connected_since_time_t"])),
            "last_seen": now_ts, "misses": 0,
        })
        if session.get("acked"):
            # A greater duplicate final after an earlier ack must be billed
            # and acknowledged again; the DB watermark prevents double count.
            session["acked"] = False
            session.pop("acked_at", None)
    if complete:
        for key, session in sessions.items():
            if (not isinstance(session, dict)
                    or session.get("installation_id") != installation_id
                    or session.get("acked") or not session.get("connected")
                    or key in seen_live):
                continue
            session["misses"] = nonnegative(session.get("misses")) + 1
            if session["misses"] >= 2:
                # Abrupt OpenVPN/host loss may prevent a disconnect hook.
                # Publish the last observed watermark as a provisional final;
                # an exact final arriving later can only increase it.
                session["connected"] = False
                session["provisional"] = not bool(session.get("final_event"))
    rows = []
    for session in sessions.values():
        if (isinstance(session, dict)
                and session.get("installation_id") == installation_id
                and not session.get("acked")):
            rows.append(uuid_row(session, node_id, node_name, now_iso))
    return rows, warnings


def load_ack_receipts(path=ACK_RECEIPTS_FILE):
    data = load_json(path, [])
    if isinstance(data, dict):
        data = data.get("receipts", [])
    return data if isinstance(data, list) else []


def process_ack_receipts(state, nodes_by_installation, receipts):
    """Send DB-commit receipts to nodes; retain every unaccepted receipt."""
    remaining = []
    grouped = defaultdict(list)
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        event = receipt.get("event") if isinstance(receipt.get("event"), dict) else receipt
        installation_id = str(event.get("installation_id") or receipt.get("installation_id") or "")
        if installation_id in nodes_by_installation:
            grouped[installation_id].append((receipt, event))
        else:
            remaining.append(receipt)
    sessions = state.setdefault("uuid_sessions", {})
    for installation_id, items in grouped.items():
        node = nodes_by_installation[installation_id]
        for offset in range(0, len(items), 128):
            batch = items[offset:offset + 128]
            try:
                events = [validate_final_event(event, installation_id) for _, event in batch]
                payload = http_json(
                    node, control_base_url(node) + "/accounting/finals/ack",
                    method="POST", payload={"events": events},
                    timeout=8, max_bytes=256 * 1024)
                if payload.get("success") is not True or payload.get("production") is not True:
                    raise ValueError("node did not confirm production ack")
                accepted = {str(item.get("event_id")) for item in payload.get("accepted", [])
                            if isinstance(item, dict) and item.get("success") is True}
                refused = {str(item) for item in payload.get("refused", [])}
                if accepted | refused != {event["event_id"] for event in events} or accepted & refused:
                    raise ValueError("node ack response incomplete")
            except Exception as exc:
                print("NODE_FINAL_ACK_DEFERRED", installation_id, type(exc).__name__, exc)
                remaining.extend(receipt for receipt, _ in batch)
                continue
            for (receipt, _), event in zip(batch, events):
                if event["event_id"] in accepted:
                    key = installation_id + ":" + event["session_uuid"]
                    session = sessions.get(key)
                    if session:
                        session["acked"] = True
                        session["acked_at"] = int(time.time())
                        session["connected"] = False
                        session["provisional"] = False
                else:
                    remaining.append(receipt)
    return remaining


def baseline_node_clients(state, node_id, clients, now_ts):
    """Baseline ALL active node sessions without charging historical counters.

    Never mutate state['totals'] here; it is a durable running aggregate
    and must be kept byte-for-byte across the cutover.
    """
    last = state.setdefault("last", {})
    sessions = state.setdefault("sessions", {})
    # Preserve historical session ledgers for disconnected peers. Dropping
    # them would make a later reconnect look new and could replay old traffic.
    # Only refresh baselines for sessions observed in this cutover snapshot.
    grouped = defaultdict(list)
    for row in clients:
        if not isinstance(row, dict):
            continue
        name = str(row.get("client_name") or row.get("common_name") or "").strip()
        if name and name.upper() != "UNDEF":
            grouped[name].append(row)
    for name, rows in grouped.items():
        key = node_id + ":" + name
        rx_sum = tx_sum = 0
        for row in rows:
            rx, tx = nonnegative(row.get("bytes_received")), nonnegative(row.get("bytes_sent"))
            rx_sum += rx
            tx_sum += tx
            sessions[key + ":" + stable_session_id(row)] = {
                "rx": rx, "tx": tx,
                "real_address": row.get("real_address") or "",
                "last_seen": now_ts,
            }
        last[key] = {"rx": rx_sum, "tx": tx_sum}


def self_test():
    now = "2026-10-15T10:00:00Z"
    state = {"last": {}, "totals": {}, "sessions": {}}
    def row(sent, port, since="1000", ip="1.2.3.4", vip="10.8.0.2"):
        return {"common_name": "alice", "bytes_received": 0,
                "bytes_sent": sent, "connected_since_time_t": since,
                "real_address": ip + ":" + str(port), "virtual_ip": vip}
    a = process_node_clients(state, "tr", "Turkey", [row(11_100_000_000, 10)], now, 1)
    assert a[0]["total_bytes"] == 11_100_000_000
    b = process_node_clients(state, "tr", "Turkey", [row(11_120_000_000, 11)], now, 2)
    assert b[0]["total_bytes"] == 11_120_000_000  # same-peer large replay
    c = process_node_clients(state, "tr", "Turkey", [row(30, 12, since="1001")], now, 3)
    assert c[0]["total_bytes"] == 11_120_000_030
    d = process_node_clients(state, "tr", "Turkey", [row(30, 12, since="1001"), row(40, 13, since="1002", vip="10.8.0.3")], now, 4)
    assert d[0]["total_bytes"] == 11_120_000_070
    assert len(d[0]["node_sessions"]) == 2
    assert len({x["session_id"] for x in d[0]["node_sessions"]}) == 2
    assert process_node_clients(state, "tr", "Turkey", [row(30, 12, since="1001"), row(40, 13, since="1002", vip="10.8.0.3")], now, 5)[0]["total_bytes"] == 11_120_000_070
    legacy = {"last": {"fi:alice": {"rx": 0, "tx": 11_000_000_000}},
              "totals": {"fi:alice": {"rx": 0, "tx": 15_000_000_000}}}
    z = process_node_clients(legacy, "fi", "Finland", [row(11_100_000_000, 22)], now, 6)
    assert z[0]["total_bytes"] == 15_100_000_000
    assert stable_session_id(row(5, 22, since="")) == stable_session_id(row(5, 99, since=""))
    assert stable_session_id(row(5, 22, since="1000")) == stable_session_id(row(5, 99, since="1000"))
    cutover_state = {"last": {"fi:alice": {"rx": 0, "tx": 300}},
                     "totals": {"fi:alice": {"rx": 500, "tx": 900}},
                     "sessions": {}}
    original_total = dict(cutover_state["totals"]["fi:alice"])
    baseline_node_clients(cutover_state, "fi", [row(700, 12)], 100)
    assert cutover_state["totals"]["fi:alice"] == original_total
    out = process_node_clients(cutover_state, "fi", "Finland",
                               [row(710, 13)], now, 101)
    assert out[0]["total_bytes"] == 1410
    assert cutover_state["totals"]["fi:alice"] == {"rx": 500, "tx": 910}
    # Production UUID live/final: short session, replay, regression and a
    # configured node_id change must all retain one installation-scoped stream.
    install_id = "1" * 32
    session_uuid = "2" * 32
    epoch = int(time.time()) - 10
    ustate = {"last": {}, "totals": {}, "sessions": {}, "uuid_sessions": {}}
    live = [{
        "client_name": "alice", "session_uuid": session_uuid,
        "bytes_received": 100, "bytes_sent": 200,
        "connected_since_time_t": epoch, "real_address": "192.0.2.1:1234",
        "virtual_ip": "10.88.0.2",
    }]
    rows, warnings = process_uuid_observations(
        ustate, "tr", "Turkey", install_id, live, [], now, 1000)
    assert not warnings and rows[0]["current_total"] == 300 and rows[0]["connected"]
    rows, _ = process_uuid_observations(
        ustate, "tr-renamed", "Turkey", install_id,
        [dict(live[0], bytes_received=50, bytes_sent=200)], [], now, 1001)
    assert rows[0]["current_total"] == 300  # counter regression cannot erase bytes
    final = {
        "event_id": session_uuid, "session_uuid": session_uuid,
        "installation_id": install_id, "client_name": "alice",
        "connected_since_time_t": epoch, "disconnected_at_time_t": epoch + 5,
        "real_address": "192.0.2.1:1234", "virtual_ip": "10.88.0.2",
        "bytes_received": 150, "bytes_sent": 250, "total_bytes": 400,
        "final": True,
    }
    rows, _ = process_uuid_observations(
        ustate, "tr-renamed", "Turkey", install_id, [], [final], now, 1002)
    assert rows[0]["current_total"] == 400 and not rows[0]["connected"]
    rows2, _ = process_uuid_observations(
        ustate, "tr-renamed", "Turkey", install_id, [], [final], now, 1003)
    assert rows2 == rows  # replay is byte-for-byte idempotent at this layer
    # A session never seen live (shorter than the sync interval) is retained.
    short_uuid = "3" * 32
    short_final = dict(final, event_id=short_uuid, session_uuid=short_uuid,
                       bytes_received=10, bytes_sent=20, total_bytes=30)
    rows, _ = process_uuid_observations(
        ustate, "tr", "Turkey", install_id, [], [short_final], now, 1004)
    assert {row["session_uuid"] for row in rows} == {session_uuid, short_uuid}
    # Abrupt disappearance becomes a provisional final after two complete
    # inventories; the exact final can later increase the watermark.
    live_uuid = "4" * 32
    process_uuid_observations(
        ustate, "tr", "Turkey", install_id,
        [dict(live[0], session_uuid=live_uuid)], [], now, 1005)
    process_uuid_observations(ustate, "tr", "Turkey", install_id, [], [], now, 1006)
    rows, _ = process_uuid_observations(
        ustate, "tr", "Turkey", install_id, [], [], now, 1007)
    provisional = [row for row in rows if row["session_uuid"] == live_uuid][0]
    assert provisional["provisional_final"] and not provisional["connected"]
    assert valid_node_token("a" * 32) and not valid_node_token("short")
    assert control_base_url({"agent_url": "https://node.example:8091"}) == "https://node.example:5024"
    assert control_base_url({"agent_url": "http://node.example:8091", "public_ip": "192.0.2.10"}) == "http://192.0.2.10:5024"
    print("node_usage_sync_self_test = PASS")


def _node_binding(state, node, node_id, installation_id, accounting_version, now_ts):
    """Bind configured node_id to a physical installation without merging IDs."""
    bindings = state.setdefault("node_bindings", {})
    aliases = state.setdefault("installation_aliases", {})
    binding = bindings.get(node_id)
    if installation_id:
        if binding and binding.get("installation_id") not in ("", installation_id):
            explicit = (
                str(node.get("installation_id") or "") == installation_id
                or node.get("allow_installation_change") is True
            )
            if not explicit:
                raise RuntimeError(
                    "node installation changed for " + node_id
                    + "; set installation_id in nodes.json after verifying replacement"
                )
        alias = aliases.get(installation_id)
        if not alias:
            legacy_source = node_id
            # A replacement installation reusing a node_id gets a distinct
            # legacy aggregate stream; UUID streams are already distinct.
            if binding and binding.get("installation_id") not in ("", installation_id):
                legacy_source = node_id + "@" + installation_id[:8]
            alias = {"legacy_source_id": legacy_source, "node_id": node_id,
                     "first_seen": now_ts}
            aliases[installation_id] = alias
        if accounting_version >= 1 and not alias.get("uuid_enabled_at"):
            alias["uuid_enabled_at"] = now_ts
        bindings[node_id] = {
            "installation_id": installation_id,
            "legacy_source_id": alias["legacy_source_id"],
            "accounting_version": accounting_version,
            "last_seen": now_ts,
        }
        return alias
    if binding:
        binding["last_seen"] = now_ts
        return aliases.get(binding.get("installation_id"), {
            "legacy_source_id": binding.get("legacy_source_id") or node_id})
    return {"legacy_source_id": node_id}


def main(baseline=False):
    if baseline and NODE_CUTOVER_MARKER.exists():
        raise RuntimeError("Node session baseline already initialized; refusing second cutover")
    TRAFFIC_DIR.mkdir(parents=True, exist_ok=True)
    lock_handle = STATE_LOCK_FILE.open("a+")
    try:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("NODE_USAGE_SYNC_SKIPPED already_running")
        return
    try:
        _main_locked(baseline)
    finally:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        lock_handle.close()


def _main_locked(baseline=False):
    nodes = nodes_list(load_json(NODES_FILE, []))
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text())
        except (OSError, ValueError) as exc:
            # A corrupt/regressed state must not silently reset legacy totals
            # and replay cumulative counters.  UUID finals remain on the Node
            # and in PostgreSQL until an operator restores/repairs state.
            raise RuntimeError("node usage state is corrupt; refusing to reset accounting") from exc
    else:
        state = {"last": {}, "totals": {}, "sessions": {}}
    if not isinstance(state, dict):
        raise ValueError("invalid node state")
    for field in ("last", "totals", "sessions", "uuid_sessions",
                  "node_bindings", "installation_aliases"):
        if not isinstance(state.get(field, {}), dict):
            raise ValueError("invalid node state field " + field)
        state.setdefault(field, {})
    state["version"] = 3
    out = []
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    now_ts = int(time.time())
    results = []
    candidates = 0
    configured_nodes = {}
    for node in nodes:
        if not isinstance(node, dict) or node.get("is_local") or not node.get("enabled", True):
            continue
        if not node.get("agent_url") or not node.get("token"):
            continue
        node_id = str(node.get("id") or node.get("name") or node.get("agent_url"))
        configured_nodes[node_id] = node
        candidates += 1
        if node_id == "sweden-qa" and os.path.lexists("/etc/surena-node-uuid-persistent-lab.json"):
            if baseline:
                raise RuntimeError("legacy baseline forbidden for UUID node")
            print("NODE_UUID_LEGACY_SYNC_EXCLUDED", node_id)
            continue
        try:
            payload = fetch_usage(node)
            clients = payload["clients"]
            accounting_version = int(payload.get("accounting_version") or 0)
            installation_id = str(payload.get("installation_id") or "")
            expected_installation = str(node.get("installation_id") or "")
            if expected_installation and installation_id != expected_installation:
                raise RuntimeError("node installation_id mismatch")
            if accounting_version >= 1 and not UUID_RE.fullmatch(installation_id):
                raise RuntimeError("accounting node did not report installation_id")
            final_events = []
            finals_error = None
            if accounting_version >= 1:
                try:
                    finals_installation, final_events, finals_payload = fetch_finals(node)
                    if finals_installation != installation_id:
                        raise RuntimeError("usage/finals installation mismatch")
                    if finals_payload.get("quarantined_disconnects"):
                        print("NODE_ACCOUNTING_WARNING quarantined_disconnects",
                              node_id, finals_payload["quarantined_disconnects"])
                except Exception as exc:
                    finals_error = exc
                    print(node_id, "final fetch deferred:", type(exc).__name__, exc)
            alias = _node_binding(
                state, node, node_id, installation_id, accounting_version, now_ts)
            results.append({
                "node": node, "node_id": node_id,
                "node_name": node.get("name", node_id), "clients": clients,
                "payload": payload, "accounting_version": accounting_version,
                "installation_id": installation_id, "final_events": final_events,
                "finals_error": finals_error, "alias": alias,
            })
        except Exception as e:
            if baseline:
                raise RuntimeError("Baseline refused because node " + node_id
                                   + " did not provide a valid usage response") from e
            print(node_id, "fetch failed:", type(e).__name__, e)
            # Pending finals already pulled into the Master spool must still
            # reach the DB tick during a Node/network outage.
            out.extend(retained_uuid_rows(
                state, node_id, node.get("name", node_id), now_iso,
                str(node.get("installation_id") or "")))
            continue
    if baseline and (candidates == 0 or len(results) != candidates):
        raise RuntimeError("Baseline refused: incomplete node inventory")
    if baseline and any(result["accounting_version"] >= 1 or result["final_events"]
                        for result in results):
        raise RuntimeError(
            "Legacy baseline is forbidden after production UUID accounting is enabled")

    if baseline:
        for result in results:
            baseline_node_clients(
                state, result["alias"]["legacy_source_id"],
                result["clients"], now_ts)

    # DB-commit receipts are acknowledged before publishing a new snapshot.
    # If the Node is unreachable the receipt and Master spool row remain.
    nodes_by_installation = {}
    for result in results:
        if result["installation_id"]:
            nodes_by_installation[result["installation_id"]] = result["node"]
    for node_id, node in configured_nodes.items():
        installation_id = str(node.get("installation_id") or "")
        binding = state.get("node_bindings", {}).get(node_id, {})
        installation_id = installation_id or str(binding.get("installation_id") or "")
        if installation_id:
            nodes_by_installation.setdefault(installation_id, node)
    receipts = load_ack_receipts()
    if receipts:
        remaining = process_ack_receipts(state, nodes_by_installation, receipts)
        save_json(ACK_RECEIPTS_FILE, remaining)

    for result in results:
        node_id = result["node_id"]
        node_name = result["node_name"]
        clients = result["clients"]
        installation_id = result["installation_id"]
        alias = result["alias"]
        legacy_source = alias["legacy_source_id"]
        uuid_live = []
        legacy_clients = []
        uuid_enabled_at = nonnegative(alias.get("uuid_enabled_at"))
        for row in clients:
            if not isinstance(row, dict):
                continue
            session_uuid = str(row.get("session_uuid") or "")
            if result["accounting_version"] >= 1 and UUID_RE.fullmatch(session_uuid):
                uuid_live.append(row)
                continue
            epoch = nonnegative(row.get("connected_since_time_t"))
            if (result["accounting_version"] >= 1 and uuid_enabled_at
                    and epoch >= uuid_enabled_at - 300):
                # A new session without a UUID after accounting activation is
                # a mapping/hook regression.  Baseline/exclude it rather than
                # charging its full counter through the legacy aggregate and
                # again through a later final.  This is visible in logs.
                print("NODE_ACCOUNTING_WARNING uuid_missing_for_new_session",
                      node_id, row.get("client_name") or row.get("common_name"))
                continue
            legacy_clients.append(row)
        if legacy_clients:
            legacy_rows = process_node_clients(
                state, legacy_source, node_name, legacy_clients, now_iso, now_ts)
            for row in legacy_rows:
                row["configured_node_id"] = node_id
                row["node_installation_id"] = installation_id
            out.extend(legacy_rows)
        if installation_id and result["accounting_version"] >= 1:
            uuid_rows, warnings = process_uuid_observations(
                state, node_id, node_name, installation_id, uuid_live,
                result["final_events"], now_iso, now_ts,
                complete=result["payload"].get("complete") is True)
            for warning in warnings:
                print("NODE_ACCOUNTING_WARNING", node_id, warning)
            out.extend(uuid_rows)
        elif installation_id:
            # Hook installed but not activated: retain any previously pulled
            # finals while legacy live accounting continues.
            out.extend(retained_uuid_rows(state, node_id, node_name, now_iso, installation_id))
        # Inventory markers let the tick distinguish a complete empty/live
        # inventory from a retained-final-only snapshot during an outage.
        out.append({
            "accounting_kind": "node_inventory_v1",
            "client_name": "", "name": "", "node_id": legacy_source,
            "configured_node_id": node_id, "node_name": node_name,
            "source_id": legacy_source, "inventory_complete": True,
            "node_installation_id": installation_id, "connected": False,
            "current_received": 0, "current_sent": 0, "current_total": 0,
            "last_seen": now_iso,
        })
        if installation_id:
            out.append({
                "accounting_kind": "node_inventory_v1",
                "client_name": "", "name": "", "node_id": node_id,
                "configured_node_id": node_id, "node_name": node_name,
                "source_id": "node-uuid:" + installation_id,
                "inventory_complete": True,
                "node_installation_id": installation_id, "connected": False,
                "current_received": 0, "current_sent": 0, "current_total": 0,
                "last_seen": now_iso,
            })
    # Retain inactive legacy session ledgers only 30 days, never wipe totals.
    sessions = state.get("sessions", {})
    for key, value in list(sessions.items()):
        if isinstance(value, dict) and now_ts - nonnegative(value.get("last_seen")) > 30 * 86400:
            del sessions[key]
    # Acked UUID tombstones bound state growth; the PostgreSQL watermark is
    # the long-term replay guard after this retention window.
    uuid_sessions = state.get("uuid_sessions", {})
    for key, value in list(uuid_sessions.items()):
        if (isinstance(value, dict) and value.get("acked")
                and now_ts - nonnegative(value.get("acked_at")) > 30 * 86400):
            del uuid_sessions[key]
    save_json(STATE_FILE, state)
    save_json(OUT_FILE, out)
    if baseline:
        NODE_CUTOVER_MARKER.write_text(
            json.dumps({"version": 2, "timestamp": now_iso,
                        "nodes": [result["node_id"] for result in results],
                        "policy": "live session counters baseline; preserve prior totals"},
                       ensure_ascii=False, indent=2) + "\n"
        )
        print("NODE_BASELINE_COMPLETE", "nodes=", len(results),
              "live_sessions=", sum(len(result["clients"]) for result in results),
              "retained_totals=", len(state.get("totals", {})))

if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        main(baseline="--baseline" in sys.argv)
