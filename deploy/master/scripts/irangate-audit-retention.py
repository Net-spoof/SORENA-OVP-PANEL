#!/usr/bin/env python3
"""Retention for public.traffic_totals_audit only.

Deletes audit rows whose changed_at is older than the retention window
(SURENA_AUDIT_RETENTION_DAYS, default 30, clamped to at least 7) in small
committed batches. This never touches traffic_totals, clients, or any other
table: current usage/quota state is unaffected, only old audit history
(hourly rollups and detailed administrative rows alike) is pruned. An hourly
rollup row's changed_at advances on every upsert, so the active hour is
never eligible.

Plain VACUUM (ANALYZE) after a large delete returns space to PostgreSQL's
free-space map for reuse by new audit rows; it does not reliably return
space to the OS (that needs VACUUM FULL / pg_repack, deliberately not done
here because they rewrite/lock the table).
"""
import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

DB_ENV = Path("/etc/irangate-db.env")
# Distinct from the accounting writers' xact lock (740015, 1405): retention
# must not serialize against usage ticks, only against itself.
LOCK_KEY = (740015, 1406)
INDEX_NAME = "idx_traffic_totals_audit_changed_at"

DEFAULT_DAYS = 30
MIN_DAYS = 7
MAX_DAYS = 3650
DEFAULT_BATCH = 10000
DEFAULT_MAX_BATCHES = 1000
DEFAULT_MAX_SECONDS = 1800
BATCH_STATEMENT_TIMEOUT = "120s"

DELETE_SQL = (
    "DELETE FROM public.traffic_totals_audit WHERE ctid IN ("
    "SELECT ctid FROM public.traffic_totals_audit "
    "WHERE changed_at < %s ORDER BY changed_at LIMIT %s)"
)
COUNT_SQL = (
    "SELECT count(*) FROM public.traffic_totals_audit WHERE changed_at < %s"
)
CREATE_INDEX_SQL = (
    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX_NAME} "
    "ON public.traffic_totals_audit (changed_at)"
)
DROP_INDEX_SQL = f"DROP INDEX CONCURRENTLY IF EXISTS public.{INDEX_NAME}"
VACUUM_SQL = "VACUUM (ANALYZE) public.traffic_totals_audit"


def clamp_int(value, default, minimum, maximum, name, warnings):
    if value is None or str(value).strip() == "":
        return default
    try:
        parsed = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {value!r}")
    clamped = max(minimum, min(maximum, parsed))
    if clamped != parsed:
        warnings.append(f"{name}={parsed} clamped to {clamped}")
    return clamped


def parse_config(env, overrides=None):
    """Pure config resolution (env + CLI overrides) for --self-test."""
    overrides = overrides or {}
    warnings = []

    def pick(key, override_key):
        value = overrides.get(override_key)
        return env.get(key) if value is None else value

    days = clamp_int(pick("SURENA_AUDIT_RETENTION_DAYS", "days"),
                     DEFAULT_DAYS, MIN_DAYS, MAX_DAYS,
                     "SURENA_AUDIT_RETENTION_DAYS", warnings)
    batch = clamp_int(pick("SURENA_AUDIT_RETENTION_BATCH", "batch"),
                      DEFAULT_BATCH, 100, 100000,
                      "SURENA_AUDIT_RETENTION_BATCH", warnings)
    max_batches = clamp_int(
        pick("SURENA_AUDIT_RETENTION_MAX_BATCHES", "max_batches"),
        DEFAULT_MAX_BATCHES, 1, 100000,
        "SURENA_AUDIT_RETENTION_MAX_BATCHES", warnings)
    max_seconds = clamp_int(
        pick("SURENA_AUDIT_RETENTION_MAX_SECONDS", "max_seconds"),
        DEFAULT_MAX_SECONDS, 10, 86400,
        "SURENA_AUDIT_RETENTION_MAX_SECONDS", warnings)
    vacuum_raw = pick("SURENA_AUDIT_RETENTION_VACUUM", "vacuum")
    if vacuum_raw is None or str(vacuum_raw).strip() == "":
        vacuum = True
    elif str(vacuum_raw).strip().lower() in ("1", "true", "yes", "on"):
        vacuum = True
    elif str(vacuum_raw).strip().lower() in ("0", "false", "no", "off"):
        vacuum = False
    else:
        raise ValueError(
            f"SURENA_AUDIT_RETENTION_VACUUM must be boolean, got {vacuum_raw!r}")
    return {
        "days": days,
        "batch": batch,
        "max_batches": max_batches,
        "max_seconds": max_seconds,
        "vacuum": vacuum,
        "warnings": warnings,
    }


def cutoff_for(now, days):
    return now - timedelta(days=days)


def load_dsn(env):
    if env.get("IRANGATE_DB_DSN"):
        return env["IRANGATE_DB_DSN"]
    for line in DB_ENV.read_text().splitlines():
        if line.startswith("IRANGATE_DB_DSN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise RuntimeError(f"IRANGATE_DB_DSN missing from {DB_ENV}")


def ensure_index(conn):
    """Create the changed_at index CONCURRENTLY (outside any transaction).

    Returns 'existing', 'created', or 'recreated' (a leftover invalid index
    from an interrupted concurrent build is dropped first, since
    CREATE INDEX IF NOT EXISTS would otherwise keep the unusable index).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT i.indisvalid FROM pg_index i "
            "WHERE i.indexrelid = to_regclass(%s)",
            (f"public.{INDEX_NAME}",))
        row = cur.fetchone()
    conn.commit()
    if row is not None and row[0]:
        return "existing"
    # CONCURRENTLY cannot run inside a transaction block.
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = 0")
            cur.execute("SET lock_timeout = '10s'")
            status = "created"
            if row is not None:  # present but invalid
                cur.execute(DROP_INDEX_SQL)
                status = "recreated"
            cur.execute(CREATE_INDEX_SQL)
            cur.execute(
                "SELECT i.indisvalid FROM pg_index i "
                "WHERE i.indexrelid = to_regclass(%s)",
                (f"public.{INDEX_NAME}",))
            check = cur.fetchone()
            if check is None or not check[0]:
                raise RuntimeError(f"{INDEX_NAME} missing/invalid after build")
            return status
    finally:
        conn.autocommit = False


def delete_batches(conn, cutoff, cfg, clock=time.monotonic):
    """Delete in committed batches. Returns (deleted, batches, capped)."""
    started = clock()
    deleted = 0
    batches = 0
    capped = False
    while batches < cfg["max_batches"]:
        if batches and clock() - started >= cfg["max_seconds"]:
            capped = True
            break
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = %s",
                        (BATCH_STATEMENT_TIMEOUT,))
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(DELETE_SQL, (cutoff, cfg["batch"]))
            removed = cur.rowcount
        conn.commit()
        batches += 1
        deleted += removed
        if removed < cfg["batch"]:
            break
    else:
        capped = True
    return deleted, batches, capped


def run(conn, cfg, apply):
    """Execute one retention pass on an open connection. Returns summary."""
    started = time.monotonic()
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s, %s)", LOCK_KEY)
        locked = cur.fetchone()[0]
        if not locked:
            conn.rollback()
            return {"status": "SKIPPED_LOCKED"}
        cur.execute(
            "SELECT to_regclass('public.traffic_totals_audit') IS NOT NULL")
        if not cur.fetchone()[0]:
            raise RuntimeError("public.traffic_totals_audit does not exist")
        # Cutoff from the DB clock, fixed for the whole run.
        cur.execute("SELECT now() - (%s * interval '1 day')", (cfg["days"],))
        cutoff = cur.fetchone()[0]
    conn.commit()
    try:
        if not apply:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '300s'")
                cur.execute(COUNT_SQL, (cutoff,))
                eligible = cur.fetchone()[0]
            conn.commit()
            return {"status": "DRY_RUN", "cutoff": cutoff,
                    "eligible": eligible, "days": cfg["days"]}
        index_status = ensure_index(conn)
        deleted, batches, capped = delete_batches(conn, cutoff, cfg)
        remaining = None
        if capped:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '300s'")
                cur.execute(COUNT_SQL, (cutoff,))
                remaining = cur.fetchone()[0]
            conn.commit()
        vacuum_status = "skipped"
        if cfg["vacuum"] and deleted >= cfg["batch"]:
            # VACUUM cannot run inside a transaction block.
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute("SET statement_timeout = '1800s'")
                    cur.execute(VACUUM_SQL)
                vacuum_status = "done"
            finally:
                conn.autocommit = False
        return {"status": "OK", "cutoff": cutoff, "days": cfg["days"],
                "deleted": deleted, "batches": batches, "capped": capped,
                "remaining_eligible": remaining, "index": index_status,
                "vacuum": vacuum_status,
                "elapsed_s": round(time.monotonic() - started, 1)}
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s, %s)", LOCK_KEY)
        conn.commit()


def format_summary(summary):
    parts = [f"AUDIT_RETENTION_{summary['status']}"]
    for key in ("days", "cutoff", "eligible", "deleted", "batches",
                "remaining_eligible", "index", "vacuum", "elapsed_s"):
        if summary.get(key) is not None:
            parts.append(f"{key}={summary[key]}")
    if "capped" in summary:
        parts.append(f"capped={1 if summary['capped'] else 0}")
    return " ".join(parts)


# --------------------------------------------------------------------------
# Self-test: pure logic + fake-connection batch/lock/vacuum behaviour.
# --------------------------------------------------------------------------
class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = -1
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))
        self.rowcount = -1
        if "pg_try_advisory_lock" in sql:
            self._row = (self.conn.lock_ok,)
        elif "to_regclass('public.traffic_totals_audit')" in sql:
            self._row = (True,)
        elif "now() -" in sql:
            self._row = (self.conn.cutoff,)
        elif "pg_index" in sql:
            if self.conn.index_valid == "invalid":
                self._row = (False,)
            else:
                self._row = (True,) if self.conn.index_valid else None
        elif sql.startswith("CREATE INDEX"):
            self.conn.index_valid = True
        elif sql.startswith("DELETE"):
            self.rowcount = (self.conn.delete_plan.pop(0)
                             if self.conn.delete_plan else 0)
        elif "count(*)" in sql:
            self._row = (self.conn.remaining,)
        else:
            self._row = None

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, delete_plan=(), lock_ok=True, index_valid=True,
                 remaining=0):
        self.delete_plan = list(delete_plan)
        self.lock_ok = lock_ok
        self.index_valid = index_valid
        self.remaining = remaining
        self.cutoff = datetime(2026, 11, 19, tzinfo=timezone.utc)
        self.executed = []
        self.commits = 0
        self.autocommit = False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def self_test():
    # Config defaults, clamping, and rejection.
    cfg = parse_config({})
    assert cfg["days"] == 30 and cfg["batch"] == 10000 and cfg["vacuum"]
    assert parse_config({"SURENA_AUDIT_RETENTION_DAYS": "90"})["days"] == 90
    clamped = parse_config({"SURENA_AUDIT_RETENTION_DAYS": "1"})
    assert clamped["days"] == MIN_DAYS and clamped["warnings"]
    assert parse_config({"SURENA_AUDIT_RETENTION_DAYS": "0"})["days"] == 7
    assert parse_config({}, {"days": 14})["days"] == 14
    assert parse_config({"SURENA_AUDIT_RETENTION_VACUUM": "0"})["vacuum"] is False
    for bad in ({"SURENA_AUDIT_RETENTION_DAYS": "abc"},
                {"SURENA_AUDIT_RETENTION_VACUUM": "maybe"}):
        try:
            parse_config(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"bad config accepted: {bad}")

    # Cutoff math.
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    assert cutoff_for(now, 30) == datetime(2026, 11, 19, 12, 0,
                                           tzinfo=timezone.utc)

    # SQL safety: only the audit table is ever deleted/vacuumed/indexed.
    for sql in (DELETE_SQL, COUNT_SQL, CREATE_INDEX_SQL, VACUUM_SQL):
        assert "traffic_totals_audit" in sql
        assert "clients" not in sql
        assert "DELETE FROM public.traffic_totals " not in sql
        assert "UPDATE" not in sql
    assert "ctid IN" in DELETE_SQL and "LIMIT %s" in DELETE_SQL
    assert "changed_at < %s" in DELETE_SQL
    assert "CONCURRENTLY" in CREATE_INDEX_SQL
    assert "FULL" not in VACUUM_SQL

    base = parse_config({"SURENA_AUDIT_RETENTION_BATCH": "100"})

    # Batch loop: full, full, partial -> stops; commit per batch; vacuum runs.
    conn = _FakeConn(delete_plan=[100, 100, 37])
    summary = run(conn, base, apply=True)
    assert summary["status"] == "OK" and summary["deleted"] == 237
    assert summary["batches"] == 3 and summary["capped"] is False
    assert summary["index"] == "existing" and summary["vacuum"] == "done"
    deletes = [s for s, _ in conn.executed if s.startswith("DELETE")]
    assert len(deletes) == 3
    assert any(s.startswith("VACUUM") for s, _ in conn.executed)
    assert any("pg_advisory_unlock" in s for s, _ in conn.executed)

    # Batch cap: stops at max_batches, reports capped + remaining, no vacuum
    # when disabled.
    capped_cfg = dict(base, max_batches=2, vacuum=False)
    conn = _FakeConn(delete_plan=[100, 100, 100], remaining=55)
    summary = run(conn, capped_cfg, apply=True)
    assert summary["deleted"] == 200 and summary["capped"] is True
    assert summary["remaining_eligible"] == 55
    assert summary["vacuum"] == "skipped"
    assert not any(s.startswith("VACUUM") for s, _ in conn.executed)

    # Small delete (< one batch) skips VACUUM.
    conn = _FakeConn(delete_plan=[12])
    summary = run(conn, base, apply=True)
    assert summary["deleted"] == 12 and summary["vacuum"] == "skipped"

    # Missing index is created concurrently; dry-run never deletes/creates.
    conn = _FakeConn(delete_plan=[0], index_valid=False)
    summary = run(conn, base, apply=True)
    assert summary["index"] == "created"
    assert any("CREATE INDEX CONCURRENTLY" in s for s, _ in conn.executed)
    # Leftover invalid index from an interrupted build is dropped/recreated.
    conn = _FakeConn(delete_plan=[0], index_valid="invalid")
    summary = run(conn, base, apply=True)
    assert summary["index"] == "recreated"
    assert any(s.startswith("DROP INDEX CONCURRENTLY")
               for s, _ in conn.executed)
    conn = _FakeConn(remaining=1234)
    summary = run(conn, base, apply=False)
    assert summary["status"] == "DRY_RUN" and summary["eligible"] == 1234
    assert not any(s.startswith(("DELETE", "CREATE", "VACUUM"))
                   for s, _ in conn.executed)

    # Overlap: advisory lock held elsewhere -> clean skip, no delete.
    conn = _FakeConn(lock_ok=False)
    summary = run(conn, base, apply=True)
    assert summary["status"] == "SKIPPED_LOCKED"
    assert not any(s.startswith("DELETE") for s, _ in conn.executed)

    print("AUDIT_RETENTION_SELF_TEST=PASS")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="actually delete (default: dry-run count only)")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--retention-days", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--max-batches", type=int, default=None)
    parser.add_argument("--no-vacuum", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    try:
        cfg = parse_config(os.environ, {
            "days": args.retention_days,
            "batch": args.batch_size,
            "max_batches": args.max_batches,
            "vacuum": False if args.no_vacuum else None,
        })
    except ValueError as exc:
        print(f"AUDIT_RETENTION_CONFIG_ERROR {exc}", file=sys.stderr)
        return 2
    for warning in cfg["warnings"]:
        print(f"AUDIT_RETENTION_WARNING {warning}", file=sys.stderr)
    import psycopg2
    with psycopg2.connect(load_dsn(os.environ), connect_timeout=10,
                          application_name="surena-audit-retention") as conn:
        summary = run(conn, cfg, apply=args.apply)
    print(format_summary(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
