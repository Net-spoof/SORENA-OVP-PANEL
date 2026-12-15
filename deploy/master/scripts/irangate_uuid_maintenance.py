#!/usr/bin/env python3
"""Fail closed when legacy restore would bypass an active UUID generation."""
import os
from pathlib import Path
MARK=Path("/etc/surena-node-uuid-persistent-lab.json")
DBENV=Path("/etc/irangate-db.env")

def require_inactive(cur):
    cur.execute("SELECT to_regclass('public.surena_node_uuid_mode')")
    if cur.fetchone()[0] is not None:
        cur.execute("SELECT EXISTS(SELECT 1 FROM public.surena_node_uuid_mode)")
        if cur.fetchone()[0]:
            raise RuntimeError("Active UUID database requires journal-aware restore")

def require_legacy_restore_safe():
    if os.path.lexists(MARK):
        raise RuntimeError("Active UUID marker requires journal-aware restore")
    import psycopg2
    for line in DBENV.read_text().splitlines():
        if line.startswith("IRANGATE_DB_DSN="):
            dsn=line.split("=",1)[1].strip().strip('"').strip("'")
            break
    else:
        raise RuntimeError("Missing accounting DSN; legacy restore refused")
    with psycopg2.connect(dsn,connect_timeout=5,options="-c statement_timeout=5000") as db:
        with db.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            require_inactive(cur)
