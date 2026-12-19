#!/usr/bin/env python3
"""Reset billed total, not the durable session ledgers or access policy."""
import sys
import re
import json
import fcntl
import subprocess
from pathlib import Path
import psycopg2

ENV=Path("/etc/irangate-db.env")
CLIENTS=Path("/opt/irangate/database/clients")

def load_env():
    return {k.strip():v.strip().strip("'\"") for line in ENV.read_text().splitlines()
            if "=" in line and not line.startswith("#") for k,v in [line.split("=",1)]}

def reset_total(cur,name):
    cur.execute("""SELECT c.client_name,c.is_enabled,c.block_reason,COALESCE(t.total_bytes,0)
                   FROM clients c LEFT JOIN traffic_totals t USING(client_name)
                   WHERE c.client_name=%s FOR UPDATE OF c""",(name,))
    before=cur.fetchone()
    if not before or before[2]=="deleted" or not (CLIENTS/(name+".json")).is_file():
        raise RuntimeError("Deleted or unknown client; reset refused")
    cur.execute("""INSERT INTO traffic_totals(client_name,rx_bytes,tx_bytes,total_bytes,updated_at)
                   VALUES(%s,0,0,0,now())
                   ON CONFLICT(client_name) DO UPDATE SET rx_bytes=0,tx_bytes=0,total_bytes=0,updated_at=now()""",(name,))
    # Preserve the block record. Enforcer validates expiry, current quota,
    # admin suspension and manual blocks before unblocking ANY protocol.
    cur.execute("""INSERT INTO enforcement_events(client_name,event_type,reason,details)
                   VALUES(%s,'manual_reset','traffic_reset',%s::jsonb)""",(name,json.dumps({"previous_total":before[3],"previous_block_reason":before[2]})))
    return before[3]

def main():
    if len(sys.argv)!=2 or not re.fullmatch(r"[A-Za-z0-9_.@+-]{1,128}",sys.argv[1]) or sys.argv[1] in (".",".."):
        raise SystemExit("usage: irangate-pg-reset-client.py CLIENT_NAME")
    name=sys.argv[1]
    if not (CLIENTS/(name+".json")).is_file():
        raise SystemExit("Client does not exist; reset refused")
    # Start the actual service, which serializes local status collection and
    # the usage commit. A failed checkpoint must not silently reset billing.
    subprocess.run(["systemctl","start","irangate-pg-usage-tick.service"],check=True,timeout=90)
    with Path("/run/lock/irangate-pg-usage-tick.lock").open("a") as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        with psycopg2.connect(load_env()["IRANGATE_DB_DSN"],connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL lock_timeout='15s'")
                cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
                before=reset_total(cur,name)
    print("RESET COMMITTED",name,"previous_bytes",before)
    # A committed reset must not be repeated just because a later refresh
    # failed. Leave block/unblock reconciliation to the guarded enforcer.
    for unit in ("irangate-pg-usage-tick.service","irangate-pg-enforcer.service"):
        try:
            subprocess.run(["systemctl","start",unit],check=True,timeout=90)
        except (OSError,subprocess.SubprocessError):
            print("RESET RECONCILIATION PENDING",unit)
    print("RESET DONE",name)

if __name__=="__main__":
    main()
