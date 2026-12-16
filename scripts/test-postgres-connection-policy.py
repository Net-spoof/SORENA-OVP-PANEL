#!/usr/bin/env python3
"""Exercise the shared connection selection and row lock on disposable PostgreSQL."""

import ast
import itertools
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
from psycopg2 import sql


ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ["SURENA_TEST_DSN"]
URL = urlsplit(DSN)
if (URL.scheme not in {"postgresql", "postgres"} or URL.hostname not in {"127.0.0.1", "::1"}
        or URL.path != "/surena_test" or URL.query or URL.fragment):
    raise SystemExit("Use the disposable loopback surena_test database")

tree = ast.parse((ROOT / "deploy/master/scripts/irangate-pg-enforcer.py").read_text())
selected = [statement for statement in tree.body if (
    isinstance(statement, ast.FunctionDef) and statement.name == "lock_current_account"
) or (
    isinstance(statement, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "OLDEST_EXCESS_SESSIONS_SQL"
        for target in statement.targets
    )
)]
policy = {}
exec(compile(ast.Module(body=selected, type_ignores=[]), "<connection-policy>", "exec"), policy)
OLDEST = policy["OLDEST_EXCESS_SESSIONS_SQL"]
lock_account = policy["lock_current_account"]


def add_session(cur, source, identity, connected, seen=None):
    cur.execute("""
        INSERT INTO active_sessions VALUES (%s,'qa',%s,'192.0.2.1:1234',
            '192.0.2.2',%s,COALESCE(%s,now()))
    """, (source, identity, connected, seen))


def selected_sessions(cur, limit, batch=100):
    cur.execute(OLDEST, ("qa", limit, batch))
    return [(row[0], row[2]) for row in cur.fetchall()]


schema = sql.Identifier("surena_connection_qa_" + secrets.token_hex(8))
with psycopg2.connect(DSN, connect_timeout=5) as admin:
    with admin.cursor() as cur:
        cur.execute("SELECT to_regclass('public.clients') IS NULL")
        if not cur.fetchone()[0]:
            raise SystemExit("Test database must be empty")
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        cur.execute(sql.SQL("SET search_path TO {}").format(schema))
        cur.execute("""
            CREATE TABLE clients(client_name text PRIMARY KEY, is_enabled boolean,
                is_blocked boolean, block_reason text, traffic_limit_bytes bigint,
                expire_at timestamptz, max_connections integer);
            CREATE TABLE active_sessions(source_id text, client_name text,
                session_fingerprint text, real_address text, virtual_ip text,
                connected_since timestamptz, last_seen timestamptz);
            INSERT INTO clients VALUES ('qa', true, false, NULL, 0, NULL, 1);
        """)
    admin.commit()
    try:
        with admin.cursor() as cur:
            now = datetime.now(timezone.utc)
            for older, newer in itertools.product(("wireguard", "local", "ikev2"), repeat=2):
                cur.execute("TRUNCATE active_sessions")
                add_session(cur, older, "previous", now - timedelta(seconds=5))
                add_session(cur, newer, "newest", now)
                assert selected_sessions(cur, 1) == [(older, "previous")], (older, newer)
            print("CONNECTION_POLICY_SQL_PROTOCOL_PAIRS=PASS 9/9")

            cur.execute("TRUNCATE active_sessions")
            for i, source in enumerate(("wireguard", "node-a", "ikev2", "node-b", "local", "local")):
                add_session(cur, source, f"session-{i}", now + timedelta(milliseconds=i))
            add_session(cur, "offline-node", "stale", now, now - timedelta(minutes=2))
            for limit in (1, 2, 3, 5, 6, 8):
                expected = [f"session-{i}" for i in range(max(6 - limit, 0))]
                assert [identity for _, identity in selected_sessions(cur, limit)] == expected
            assert selected_sessions(cur, 1, 1) == [("wireguard", "session-0")]
            cur.execute("UPDATE clients SET is_blocked=true")
            assert selected_sessions(cur, 1) == []
            cur.execute("UPDATE clients SET is_blocked=false")
            print("CONNECTION_POLICY_SQL_LIMITS_AND_STALE_NODE=PASS")

            cur.execute("TRUNCATE active_sessions")
            add_session(cur, "local", "observed-later", now, now)
            add_session(cur, "ikev2", "observed-earlier", now, now - timedelta(milliseconds=1))
            assert selected_sessions(cur, 1) == [("ikev2", "observed-earlier")]
            assert lock_account(cur, "qa", max_conn=1)
            with psycopg2.connect(DSN, connect_timeout=5) as competitor:
                with competitor.cursor() as other:
                    other.execute(sql.SQL("SET search_path TO {}").format(schema))
                    assert not lock_account(other, "qa", max_conn=1)
                    admin.commit()
                    assert lock_account(other, "qa", max_conn=1)
                    assert not lock_account(other, "qa", max_conn=2)
            print("CONNECTION_POLICY_SQL_CONCURRENT_LOCK=PASS")
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        admin.commit()
