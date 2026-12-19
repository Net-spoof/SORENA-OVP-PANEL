#!/usr/bin/env python3
"""Exercise the shared connection selection and row lock on disposable PostgreSQL."""

import ast
import itertools
import io
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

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


def test_access_reconciliation(connection, schema_name):
    helpers = {"safe_int", "safe_date", "configured_access_reason", "access_acknowledged",
               "reconcile_client_access"}
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in helpers]
    calls = []
    failures = {"block": True, "unblock": True}

    def report(action, name):
        calls.append((action, name))
        return {"local": True, "wireguard": {"ok": True}, "ikev2": {"ok": True},
                "nodes": [{"node": "test-node", "ok": not failures[action]}]}

    dsn = psycopg2.extensions.make_dsn(DSN, options="-c search_path=" + schema_name)
    namespace = dict(Path=Path, os=os, re=re, json=json, datetime=datetime, timezone=timezone,
                     load_env=lambda: {"IRANGATE_DB_DSN": dsn},
                     block_everywhere=lambda name: report("block", name),
                     unblock_everywhere=lambda name: report("unblock", name))
    exec(compile(ast.Module(body=functions, type_ignores=[]), "<client-access>", "exec"), namespace)
    reconcile = namespace["reconcile_client_access"]

    def policy_state():
        with connection.cursor() as cur:
            cur.execute("SELECT is_blocked, block_reason FROM clients WHERE client_name='qa'")
            return cur.fetchone()

    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, IRANGATE_DATA_DIR=directory):
        clients = Path(directory) / "database/clients"
        clients.mkdir(parents=True)
        account = clients / "qa.json"

        def intent(disabled, **policy):
            account.write_text(json.dumps({"wireguard_manual_disabled": disabled,
                                          "access_reconcile_pending": True, **policy}))

        intent(True)
        assert reconcile("qa") == 1 and policy_state() == (True, "manual")
        failures["block"] = False
        assert reconcile("qa") == 10 and policy_state() == (True, "manual")
        intent(False)
        assert reconcile("qa") == 1 and policy_state() == (True, "manual")
        failures["unblock"] = False
        assert reconcile("qa") == 0 and policy_state() == (False, None)
        intent(False, traffic_limit_bytes=1)
        with connection.cursor() as cur:
            cur.execute("INSERT INTO traffic_totals VALUES ('qa',1)")
        connection.commit()
        assert reconcile("qa") == 10 and policy_state() == (True, "traffic_limit")
        assert calls == [("block", "qa"), ("block", "qa"), ("unblock", "qa"),
                         ("unblock", "qa"), ("block", "qa")]
        with connection.cursor() as cur:
            cur.execute("UPDATE clients SET is_enabled=false, block_reason='deleted'")
        connection.commit()
        assert reconcile("qa") == 1 and policy_state() == (True, "deleted")
        assert len(calls) == 5
    print("CLIENT_ACCESS_POSTGRES_FAILED_ACK_RETRY_AND_RETIREMENT=PASS")


def test_quota_block_retry_under_load(connection, schema_name):
    """Run the actual worker and PG transactions with disposable backend replies."""
    split = next(i for i, node in enumerate(tree.body) if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "ap" for target in node.targets))

    def compile_section(nodes):
        return compile(ast.Module(body=nodes, type_ignores=[]), "<quota-enforcer>", "exec")

    namespace = {"__name__": "quota_retry_fixture"}
    exec(compile_section(tree.body[:split]), namespace)
    worker = compile_section(tree.body[split:])
    dsn = psycopg2.extensions.make_dsn(DSN, options="-c search_path=" + schema_name)
    nodes = [{"id": "test-a", "agent_url": "http://192.0.2.10"},
             {"id": "test-b", "agent_url": "http://192.0.2.11"}]
    fresh_calls, node_calls = [], []
    inventory = {}

    def acknowledgements(failed=None):
        return {
            "local": True, "ikev2": {"ok": True}, "wireguard": {"ok": True},
            "nodes": [{"node": node["id"], "ok": node["id"] != failed,
                       "transport": namespace["node_transport_identity"](node)} for node in nodes],
        }

    def block_fresh(name, configured_nodes):
        assert configured_nodes == nodes
        fresh_calls.append(name)
        return acknowledgements()

    def call_node(node, endpoint, name):
        node_calls.append((node["id"], endpoint, name))
        return True, "ok"

    namespace.update(load_env=lambda: {"IRANGATE_DB_DSN": dsn}, get_block_nodes=lambda: nodes,
                     load_live_panel_clients=lambda: inventory, block_everywhere=block_fresh,
                     call_node=call_node)
    schema_source = (ROOT / "deploy/master/postgres/schema.sql").read_text()
    view_start = schema_source.index("CREATE VIEW public.enforcement_candidates ")
    view = schema_source[view_start:].split(";", 1)[0].replace("public.", "")
    with connection.cursor() as cur:
        cur.execute("TRUNCATE active_sessions, quota_blocks, traffic_totals, clients")
        cur.execute(view)
        cur.execute("""CREATE TABLE enforcement_events(client_name text, event_type text, reason text,
                      details jsonb)""")
        accounts = [("pending", 100, True, "test-a"), ("renewed", 50, True, "test-a"),
                    ("acknowledged", 100, True, None)]
        accounts += [(f"fresh-{i}", 100, False, None) for i in range(6)]
        for name, used, blocked, failed in accounts:
            inventory[name] = {"traffic_limit_bytes": 100, "traffic_used_bytes": used}
            reason = "traffic_limit" if blocked else None
            cur.execute("INSERT INTO clients VALUES (%s,true,%s,%s,100,NULL,0,now())",
                        (name, blocked, reason))
            cur.execute("INSERT INTO traffic_totals VALUES (%s,%s)", (name, used))
            if blocked:
                details = json.dumps({"block_results": acknowledgements(failed)})
                cur.execute("INSERT INTO quota_blocks VALUES (%s,true,%s,%s,now()-interval '1 minute')",
                            (name, reason, details))
    connection.commit()

    def run_worker(mode):
        output = io.StringIO()
        with patch.object(sys, "argv", ["quota-enforcer", mode]), patch.dict(
                os.environ, SURENA_ENFORCER_ACTION_BUDGET="3"), redirect_stdout(output):
            exec(worker, namespace)
        return output.getvalue()

    dry_run = run_worker("--guarded-dry-run")
    assert fresh_calls == [] and node_calls == []

    first = run_worker("--guarded-apply")
    assert fresh_calls == ["fresh-0", "fresh-1"], fresh_calls
    assert node_calls == [("test-a", "/block-client", "pending")], node_calls
    assert "backend_block_retry_slots_reserved = 1" in dry_run, dry_run
    assert "backend_block_retry_slots_reserved = 1" in first, first
    with connection.cursor() as cur:
        cur.execute("SELECT details->'block_results'->'nodes' FROM quota_blocks WHERE client_name='pending'")
        assert all(node["ok"] is True for node in cur.fetchone()[0])
        cur.execute("SELECT client_name,event_type FROM enforcement_events ORDER BY client_name")
        assert cur.fetchall() == [("fresh-0", "db_block"), ("fresh-1", "db_block"),
                                 ("pending", "db_block_retry")]
    connection.commit()

    second = run_worker("--guarded-apply")
    assert "backend_block_retry_slots_reserved = 0" in second, second
    assert fresh_calls == [f"fresh-{i}" for i in range(5)]
    assert node_calls == [("test-a", "/block-client", "pending")]
    print("QUOTA_BLOCK_RETRY_POSTGRES_PROGRESS_UNDER_LOAD=PASS")

    # A replacement at the same endpoint must invalidate a persisted success.
    # An absent account is a completed check until the node inventory changes.
    old_runtime = {"node_instance": "a" * 64, "client_inventory": "b" * 64}
    new_runtime = {"node_instance": "c" * 64, "client_inventory": "d" * 64}
    replies = []
    outcome = "absent"

    def verified_reply(node, path, name, instance):
        assert node["id"] == "test-a" and path == "/block-client-if-present"
        assert instance == new_runtime["node_instance"]
        replies.append((name, outcome))
        return {"success": True, "name": name, "block_client_api": 2, "block_state": outcome, **new_runtime}

    namespace["node_control_payload"] = verified_reply
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, IRANGATE_DATA_DIR=tmp):
        clients = Path(tmp) / "database/clients"
        clients.mkdir(parents=True)
        canonical = clients / "manual-qa.json"
        canonical.write_text('{"wireguard_manual_disabled":true}')
        prior = acknowledgements()
        prior["nodes"][0].update(old_runtime, block_state="blocked", requires_verified_block=True)
        with connection.cursor() as cur:
            cur.execute("TRUNCATE active_sessions, quota_blocks, traffic_totals, clients, enforcement_events")
            cur.execute("INSERT INTO clients VALUES ('manual-qa',true,true,'manual',0,NULL,1,now())")
            cur.execute("INSERT INTO quota_blocks VALUES ('manual-qa',true,'manual',%s,now())",
                        (json.dumps({"block_results": prior}),))
        connection.commit()
        nodes[0]["block_runtime"] = new_runtime
        run_worker("--guarded-apply")
        assert replies == [("manual-qa", "absent")]
        run_worker("--guarded-apply")
        assert replies == [("manual-qa", "absent")]

        outcome = "blocked"
        new_runtime["client_inventory"] = "e" * 64
        run_worker("--guarded-apply")
        assert replies == [("manual-qa", "absent"), ("manual-qa", "blocked")]
        with connection.cursor() as cur:
            cur.execute("SELECT details->'block_results'->'nodes' FROM quota_blocks WHERE client_name='manual-qa'")
            result = cur.fetchone()[0]
            assert result[0]["node_instance"] == new_runtime["node_instance"] and result[0]["block_state"] == "blocked"
            assert result[1] == prior["nodes"][1]
        connection.commit()

        canonical.write_text('{"wireguard_manual_disabled":false}')
        new_runtime["node_instance"] = "f" * 64
        run_worker("--guarded-apply")
        assert replies == [("manual-qa", "absent"), ("manual-qa", "blocked")]
    print("NODE_REPLACEMENT_POSTGRES_ABSENCE_RESYNC_AND_CANONICAL_POLICY=PASS")


schema_name = "surena_connection_qa_" + secrets.token_hex(8)
schema = sql.Identifier(schema_name)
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
                expire_at timestamptz, max_connections integer, updated_at timestamptz);
            CREATE TABLE active_sessions(source_id text, client_name text,
                session_fingerprint text, real_address text, virtual_ip text,
                connected_since timestamptz, last_seen timestamptz);
            CREATE TABLE traffic_totals(client_name text PRIMARY KEY, total_bytes bigint);
            CREATE TABLE quota_blocks(client_name text PRIMARY KEY, blocked boolean,
                reason text, details jsonb, updated_at timestamptz);
            INSERT INTO clients VALUES ('qa', true, false, NULL, 0, NULL, 1, now());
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
        test_access_reconciliation(admin, schema_name)
        test_quota_block_retry_under_load(admin, schema_name)
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        admin.commit()
