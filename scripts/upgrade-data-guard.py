#!/usr/bin/env python3
"""Read-only per-client continuity guard for code-only upgrade/rollback."""
import hashlib
import json
import os
import stat
import sys
from pathlib import Path

DB_ENV = Path("/etc/irangate-db.env")


def identity(name):
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def capture(conn):
    conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT client_name, traffic_limit_bytes, expire_at,
            max_connections, is_enabled, is_blocked, block_reason
            FROM public.clients ORDER BY client_name""")
        clients = {}
        for name, limit, expiry, maximum, enabled, blocked, reason in cur:
            clients[identity(name)] = [limit, expiry.isoformat() if expiry else None,
                                       maximum, enabled, blocked, reason]
        cur.execute("SELECT client_name, rx_bytes, tx_bytes, total_bytes FROM public.traffic_totals")
        totals = {identity(name): [rx, tx, total] for name, rx, tx, total in cur}
        cur.execute("SELECT client_name FROM public.quota_blocks WHERE blocked IS TRUE")
        blocks = sorted(identity(name) for (name,) in cur)
    return {"version": 1, "clients": clients, "totals": totals, "blocked": blocks}


def compare(before, after):
    errors = []
    if before["version"] != 1 or after["version"] != 1:
        return ["unsupported baseline version"]
    old, new = before["clients"], after["clients"]
    if set(old) != set(new):
        errors.append("client identity set changed")
    for key in old.keys() & new.keys():
        a, b = old[key], new[key]
        if a[:4] != b[:4]:
            errors.append("quota/expiry/connection limit/enabled changed")
        # Natural expiry or quota exhaustion may add a block, but never
        # silently remove an existing block or its reason during maintenance.
        if a[4] and (not b[4] or a[5] != b[5]):
            errors.append("existing client block changed")
    for key, values in before["totals"].items():
        current = after["totals"].get(key)
        if current is None or any(b < a for a, b in zip(values, current)):
            errors.append("accounting row missing or counter decreased")
    if not set(before["blocked"]).issubset(after["blocked"]):
        errors.append("existing quota block missing")
    return sorted(set(errors))


def connect():
    import psycopg2
    for line in DB_ENV.read_text().splitlines():
        if line.startswith("IRANGATE_DB_DSN="):
            dsn = line.split("=", 1)[1].strip().strip('"').strip("'")
            return psycopg2.connect(dsn, connect_timeout=5,
                                    options="-c statement_timeout=15000 -c timezone=UTC")
    raise ValueError("database DSN missing")


def main():
    if os.geteuid() != 0 or len(sys.argv) != 3 or sys.argv[1] not in ("capture", "check"):
        raise ValueError("usage: root upgrade-data-guard.py capture|check BASELINE")
    action, path = sys.argv[1], Path(sys.argv[2])
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o077:
        raise ValueError("baseline directory must be root-private")
    conn = connect()
    try:
        current = capture(conn)
    finally:
        conn.close()
    if action == "capture":
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(current, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        print("UPGRADE_DATA_BASELINE_CAPTURED clients=" + str(len(current["clients"])))
    else:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError("baseline must be root-private regular file")
        old = json.loads(path.read_text())
        failures = compare(old, current)
        if failures:
            raise ValueError("; ".join(failures))
        print("UPGRADE_DATA_CONTINUITY_PASS clients=" + str(len(current["clients"])) +
              " (policy preserved; counters nondecreasing)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never output DSN, names, policy values or query data.
        print("UPGRADE_DATA_CONTINUITY_FAIL: " + (str(exc) if isinstance(exc, ValueError) else "database or baseline validation failed"), file=sys.stderr)
        sys.exit(1)
