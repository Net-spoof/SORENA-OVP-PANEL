#!/usr/bin/env python3
"""Crash and restart a disposable PostgreSQL cluster on a private Unix socket."""

import os
import subprocess
import tempfile
from pathlib import Path

import psycopg2


ROOT = Path(__file__).resolve().parents[1]
if os.geteuid() == 0:
    raise SystemExit("Run as a non-root user with the PostgreSQL server tools on PATH")


with tempfile.TemporaryDirectory(prefix="surena-pg-recovery-") as temp:
    directory = Path(temp)
    data = directory / "data"
    socket = directory / "socket"
    socket.mkdir(mode=0o700)

    def control(action, *args, check=True):
        return subprocess.run(["pg_ctl", "-D", str(data), action, *args], check=check,
                              stdout=subprocess.DEVNULL, timeout=30)

    def start():
        control("start", "-w", "-l", str(directory / "postgres.log"),
                "-o", f"-c listen_addresses='' -c unix_socket_directories={socket}")

    def connect():
        return psycopg2.connect(dbname="postgres", host=str(socket), user="surena_fixture",
                                connect_timeout=3)

    subprocess.run(["initdb", "-D", str(data), "--username=surena_fixture", "--auth=trust",
                    "--no-locale"], check=True, stdout=subprocess.DEVNULL, timeout=30)
    try:
        start()
        schema = (ROOT / "deploy/master/postgres/schema.sql").read_text()
        with connect() as db, db.cursor() as cur:
            cur.execute("\n".join(line for line in schema.splitlines() if not line.startswith("\\")))
            cur.execute("SET search_path TO public")
            cur.execute("""
                INSERT INTO clients (client_name, is_enabled, is_blocked, block_reason)
                    VALUES ('manual', true, true, 'manual'), ('disabled', false, false, NULL);
                INSERT INTO traffic_totals (client_name, rx_bytes, tx_bytes, total_bytes)
                    VALUES ('manual', 70, 30, 100), ('disabled', 0, 0, 0);
                INSERT INTO quota_blocks (client_name, blocked, reason)
                    VALUES ('manual', true, 'manual');
            """)
        lost = connect()
        with lost.cursor() as cur:
            cur.execute("UPDATE traffic_totals SET total_bytes=500 WHERE client_name='manual'")
            cur.execute("UPDATE clients SET is_blocked=false WHERE client_name='manual'")
        control("stop", "-m", "immediate", "-w")
        try:
            lost.commit()
        except psycopg2.Error:
            pass
        else:
            raise AssertionError("Interrupted transaction unexpectedly committed")
        finally:
            lost.close()
        start()
        with connect() as db, db.cursor() as cur:
            cur.execute("""
                SELECT c.client_name, c.is_enabled, c.is_blocked, c.block_reason,
                       t.total_bytes, COALESCE(q.blocked, false)
                FROM clients c JOIN traffic_totals t USING (client_name)
                LEFT JOIN quota_blocks q USING (client_name) ORDER BY c.client_name
            """)
            assert cur.fetchall() == [("disabled", False, False, None, 0, False),
                                      ("manual", True, True, "manual", 100, True)]
            cur.execute("UPDATE traffic_totals SET rx_bytes=90, total_bytes=120 WHERE client_name='manual'")
        print("POSTGRES_CRASH_RECOVERY_COMMITTED_USAGE_AND_ACCESS_FENCE=PASS")
    finally:
        control("stop", "-m", "fast", "-w", check=False)
