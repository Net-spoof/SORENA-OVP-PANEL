#!/usr/bin/env python3
"""Production OpenVPN connect/disconnect accounting hook for SURENA nodes.

The hook is deliberately local-only: it never talks to the Master or a
database from inside OpenVPN.  A connect is admitted only after its stable
session UUID has been durably recorded; a disconnect publishes the final
counters with fsync + atomic rename.  The Master later pulls the final event
and acknowledges it only after its PostgreSQL transaction commits.
"""
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SPOOL = Path(os.environ.get("NODE_ACCOUNTING_SPOOL", "/var/lib/surena-node-accounting"))
BLOCK_DIR = Path(os.environ.get("NODE_BLOCK_DIR", "/etc/openvpn/blocked-clients"))
DENY_DIR = Path(os.environ.get("NODE_DENY_DIR", "/etc/openvpn/node-denied-clients"))
STATUS_FILE = os.environ.get("OPENVPN_STATUS_LOG_PATH", "/etc/openvpn/openvpn-status.log")
NAME_RE = re.compile(r"[A-Za-z0-9_.@+-]{1,128}\Z")
UUID_RE = re.compile(r"[0-9a-f]{32}\Z")
INSTALLATION_RE = re.compile(r"[0-9a-f]{32}\Z")


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_file(path, data, exclusive=False):
    """Publish one JSON record durably; never expose a partial file."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".event-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, separators=(",", ":"), sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        if exclusive:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise ValueError("invalid accounting record")
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("invalid accounting record")
    return data


def installation_id(root=SPOOL):
    path = Path(root) / "installation-id"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 128:
            raise ValueError("invalid node installation identity")
        value = handle.read().strip().lower()
    if not INSTALLATION_RE.fullmatch(value):
        raise ValueError("invalid node installation identity")
    return value


def ensure_spool(root=SPOOL):
    root = Path(root)
    for name in ("starts", "finals", "done", "quarantine"):
        path = root / name
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.is_symlink():
            raise ValueError("unsafe accounting spool")
        if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
            raise PermissionError("accounting spool unavailable")
    return installation_id(root)


@contextmanager
def journal_lock(root=SPOOL):
    fd = os.open(Path(root) / "starts", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def identity(env):
    name = str(env.get("common_name") or "")
    if not NAME_RE.fullmatch(name) or name in (".", "..", "ca", "server"):
        raise ValueError("invalid client")
    epoch = int(env["time_unix"])
    if not 946684800 <= epoch <= time.time() + 60:
        raise ValueError("invalid start time")
    vip = str(ipaddress.IPv4Address(env["ifconfig_pool_remote_ip"]))
    value = [STATUS_FILE, name, epoch, vip]
    alias = hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()
    return value, alias


def endpoint(env):
    address = str(ipaddress.ip_address(env.get("trusted_ip") or env["trusted_ip6"]))
    port = int(env["trusted_port"])
    if not 1 <= port <= 65535:
        raise ValueError("invalid remote port")
    return ("[" + address + "]" if ":" in address else address) + ":" + str(port)


def require_admission(env):
    name = str(env.get("common_name") or "")
    if not NAME_RE.fullmatch(name) or name in (".", "..", "ca", "server"):
        raise ValueError("invalid client")
    for directory in (DENY_DIR, BLOCK_DIR):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or not os.access(directory, os.X_OK):
            raise PermissionError("node ACL unavailable")
        try:
            marker = (directory / name).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(marker.st_mode):
            raise PermissionError("node ACL marker invalid")
        raise PermissionError("node access denied")


def quarantine(env, reason, root=SPOOL):
    """Retain ambiguous evidence outside the billable final spool."""
    event = {
        key: env.get(key)
        for key in (
            "common_name", "time_unix", "ifconfig_pool_remote_ip",
            "trusted_ip", "trusted_ip6", "trusted_port",
            "bytes_received", "bytes_sent",
        )
    }
    event.update(
        schema_version=1,
        reason=str(reason)[:200],
        received_ns=time.time_ns(),
        status_file=STATUS_FILE,
    )
    atomic_file(
        Path(root) / "quarantine" / ("unmatched-" + uuid.uuid4().hex + ".event"),
        event,
        exclusive=True,
    )
    print("SURENA_NODE_DISCONNECT_QUARANTINED", reason, file=sys.stderr)
    return None


def record_connect(env, root=SPOOL):
    root = Path(root)
    install_id = ensure_spool(root)
    require_admission(env)
    with journal_lock(root):
        # Re-check after taking the journal lock so a block racing connect
        # cannot be bypassed by the earlier check alone.
        require_admission(env)
        value, alias = identity(env)
        index = root / "starts" / (alias + ".json")
        previous = None
        try:
            previous = read_json(index)
        except FileNotFoundError:
            pass
        if previous:
            old_token = previous.get("token")
            if (
                previous.get("identity") != value
                or previous.get("alias") != alias
                or previous.get("installation_id") != install_id
                or not isinstance(old_token, str)
                or not UUID_RE.fullmatch(old_token)
            ):
                raise ValueError("invalid existing session index")
            closed = bool(
                previous.get("closed")
                or (root / "finals" / (old_token + ".json")).is_file()
                or (root / "done" / old_token).is_file()
            )
            if not closed:
                # Same name/epoch/VIP and no proof the old session ended:
                # assigning a new UUID could make the disconnect ambiguous.
                raise FileExistsError("indistinguishable active session")
            old_path = root / "starts" / ("token-" + old_token + ".json")
            if not old_path.exists():
                atomic_file(old_path, previous, exclusive=True)
        remote = endpoint(env)
        routes = dict(previous.get("routes", {})) if previous else {}
        unknown_previous = bool(
            previous and (previous.get("unknown_previous") or not previous.get("endpoint"))
        )
        if previous and previous.get("endpoint") and previous["endpoint"] not in routes:
            routes[previous["endpoint"]] = previous["token"]
        token = uuid.uuid4().hex
        # A reused transport endpoint in the same second cannot be routed
        # safely by the OpenVPN script interface; quarantine its disconnect
        # instead of guessing which session it belongs to.
        routes[remote] = None if remote in routes or unknown_previous else token
        record = {
            "schema_version": 1,
            "installation_id": install_id,
            "identity": value,
            "alias": alias,
            "token": token,
            "session_uuid": token,
            "opened_ns": time.time_ns(),
            "endpoint": remote,
            "routes": routes,
            "unknown_previous": unknown_previous,
            "closed": False,
        }
        atomic_file(root / "starts" / ("token-" + token + ".json"), record, exclusive=True)
        atomic_file(index, record)
        return record


def _final_row(value, remote, token, install_id, rx, tx):
    return {
        "schema_version": 1,
        "counter_kind": "node_openvpn_session",
        "event_id": token,
        "session_uuid": token,
        "final_accounting_id": token,
        "installation_id": install_id,
        "client_name": value[1],
        "status_file": value[0],
        "connected_since": datetime.fromtimestamp(value[2], timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "connected_since_time_t": value[2],
        "disconnected_at_time_t": int(time.time()),
        "virtual_ip": value[3],
        "real_address": remote,
        "bytes_received": rx,
        "bytes_sent": tx,
        "total_bytes": rx + tx,
        # Compatibility aliases used by the existing Master consumers.
        "current_received": rx,
        "current_sent": tx,
        "current_total": rx + tx,
        "connected": False,
        "final": True,
    }


def record_disconnect(env, root=SPOOL):
    root = Path(root)
    install_id = ensure_spool(root)
    with journal_lock(root):
        try:
            value, alias = identity(env)
            remote = endpoint(env)
            rx, tx = int(env["bytes_received"]), int(env["bytes_sent"])
            if min(rx, tx) < 0 or rx + tx > 2**63 - 1:
                raise ValueError("invalid final counter")
        except (KeyError, TypeError, ValueError) as exc:
            return quarantine(env, "invalid disconnect: " + type(exc).__name__, root)
        index = root / "starts" / (alias + ".json")
        try:
            current = read_json(index)
        except FileNotFoundError:
            return quarantine(env, "missing start", root)
        except (OSError, ValueError):
            return quarantine(env, "invalid start index", root)
        if (
            current.get("identity") != value
            or current.get("alias") != alias
            or current.get("installation_id") != install_id
        ):
            return quarantine(env, "unmatched identity", root)
        routes = current.get("routes")
        if not isinstance(routes, dict):
            return quarantine(env, "start without endpoint proof", root)
        token = routes.get(remote)
        if not isinstance(token, str) or not UUID_RE.fullmatch(token):
            return quarantine(env, "ambiguous or unknown endpoint", root)
        token_path = root / "starts" / ("token-" + token + ".json")
        try:
            record = read_json(token_path)
        except (OSError, ValueError):
            return quarantine(env, "missing immutable start", root)
        if (
            record.get("identity") != value
            or record.get("alias") != alias
            or record.get("endpoint") != remote
            or record.get("token") != token
            or record.get("session_uuid") != token
            or record.get("installation_id") != install_id
        ):
            return quarantine(env, "immutable start mismatch", root)

        target = root / "finals" / (token + ".json")
        prior_rx = prior_tx = 0
        try:
            prior = read_json(target)
            prior_rx = int(prior["bytes_received"])
            prior_tx = int(prior["bytes_sent"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            return quarantine(env, "invalid existing final", root)
        done = root / "done" / token
        if done.is_file():
            try:
                receipt = read_json(done)
                event = receipt["event"]
                prior_rx = max(prior_rx, int(event["bytes_received"]))
                prior_tx = max(prior_tx, int(event["bytes_sent"]))
            except (OSError, ValueError, KeyError, TypeError):
                return quarantine(env, "invalid acknowledgement receipt", root)
            if rx <= prior_rx and tx <= prior_tx:
                return None
        row = _final_row(
            value, remote, token, install_id,
            max(rx, prior_rx), max(tx, prior_tx),
        )
        # The final is durable before the live index is closed.  A reconnect
        # in the same second therefore gets a different UUID, while a sync
        # outage simply leaves this file for replay.
        atomic_file(target, row)
        record["closed"] = True
        atomic_file(token_path, record)
        if current.get("token") == token:
            current["closed"] = True
            atomic_file(index, current)
        return row


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # OpenVPN appends a temporary client-connect file path as an extra
    # argument; rejecting it would AUTH_FAILED every connection.
    if not 1 <= len(argv) <= 2 or argv[0] not in ("connect", "disconnect"):
        print("Usage: irangate-node-accounting-hook.py connect|disconnect", file=sys.stderr)
        return 2
    if argv[0] == "connect":
        record_connect(os.environ)
    else:
        record_disconnect(os.environ)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, PermissionError) as exc:
        print(
            "SURENA_NODE_ACCOUNTING_HOOK_FAILED",
            type(exc).__name__,
            str(exc)[:200],
            file=sys.stderr,
        )
        raise SystemExit(1)
