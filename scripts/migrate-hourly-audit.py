#!/usr/bin/env python3
"""Explicit, additive hourly traffic-audit migration. No history is deleted.

Run after a verified full backup. Existing or restored legacy schemas keep
detailed accounting until this migration is applied. The accounting writer
uses a transaction-local opt-in; older writers continue to emit raw audit.
"""
import argparse
from pathlib import Path

LEGACY_BODY = "\nBEGIN\n    INSERT INTO traffic_totals_audit (\n        client_name,\n\n        old_rx,\n        new_rx,\n\n        old_tx,\n        new_tx,\n\n        old_total,\n        new_total,\n\n        delta_total,\n\n        application_name,\n        db_user,\n        client_addr,\n        query_text\n    )\n    VALUES (\n        NEW.client_name,\n\n        OLD.rx_bytes,\n        NEW.rx_bytes,\n\n        OLD.tx_bytes,\n        NEW.tx_bytes,\n\n        OLD.total_bytes,\n        NEW.total_bytes,\n\n        NEW.total_bytes - OLD.total_bytes,\n\n        current_setting('application_name', true),\n        current_user,\n        inet_client_addr(),\n        current_query()\n    );\n\n    RETURN NEW;\nEND;\n"
HOURLY_BODY = "\nBEGIN\n    -- SURENA_HOURLY_AUDIT_V1: only the normal accounting transaction opts in.\n    -- Reset, correction and all legacy writers retain one detailed audit row.\n    IF current_setting('surena.audit_mode', true) = 'hourly-v1'\n       AND NEW.rx_bytes >= OLD.rx_bytes\n       AND NEW.tx_bytes >= OLD.tx_bytes\n       AND NEW.total_bytes >= OLD.total_bytes THEN\n        INSERT INTO public.traffic_totals_audit (\n            client_name, changed_at, delta_total, application_name, db_user,\n            client_addr, query_text, hourly_bucket, hourly_event_count,\n            hourly_rx_delta, hourly_tx_delta\n        ) VALUES (\n            NEW.client_name, now(), NEW.total_bytes - OLD.total_bytes,\n            'surena-hourly-v1', current_user, inet_client_addr(),\n            'Hourly accounting rollup; individual administrative changes remain separate',\n            date_trunc('hour', now(), 'UTC'), 1,\n            NEW.rx_bytes - OLD.rx_bytes, NEW.tx_bytes - OLD.tx_bytes\n        )\n        ON CONFLICT (client_name, hourly_bucket) WHERE hourly_bucket IS NOT NULL\n        DO UPDATE SET\n            changed_at = EXCLUDED.changed_at,\n            delta_total = traffic_totals_audit.delta_total + EXCLUDED.delta_total,\n            hourly_event_count = traffic_totals_audit.hourly_event_count + 1,\n            hourly_rx_delta = traffic_totals_audit.hourly_rx_delta + EXCLUDED.hourly_rx_delta,\n            hourly_tx_delta = traffic_totals_audit.hourly_tx_delta + EXCLUDED.hourly_tx_delta;\n        RETURN NEW;\n    END IF;\n    INSERT INTO public.traffic_totals_audit (\n        client_name,\n\n        old_rx,\n        new_rx,\n\n        old_tx,\n        new_tx,\n\n        old_total,\n        new_total,\n\n        delta_total,\n\n        application_name,\n        db_user,\n        client_addr,\n        query_text\n    )\n    VALUES (\n        NEW.client_name,\n\n        OLD.rx_bytes,\n        NEW.rx_bytes,\n\n        OLD.tx_bytes,\n        NEW.tx_bytes,\n\n        OLD.total_bytes,\n        NEW.total_bytes,\n\n        NEW.total_bytes - OLD.total_bytes,\n\n        current_setting('application_name', true),\n        current_user,\n        inet_client_addr(),\n        current_query()\n    );\n\n    RETURN NEW;\nEND;\n"

def normalized(s):
    return " ".join(s.split())

def migrate(cur):
    cur.execute("SET LOCAL lock_timeout='3s'")
    cur.execute("SET LOCAL statement_timeout='120s'")
    cur.execute("SELECT pg_advisory_xact_lock(740015,1405)")
    cur.execute("SELECT prosrc FROM pg_proc WHERE oid='public.log_traffic_totals_change()'::regprocedure")
    current=cur.fetchone()[0]
    if normalized(current) == normalized(HOURLY_BODY):
        cur.execute("""SELECT count(*) FROM information_schema.columns
            WHERE table_schema='public' AND table_name='traffic_totals_audit'
              AND column_name IN ('hourly_bucket','hourly_event_count','hourly_rx_delta','hourly_tx_delta')""")
        if cur.fetchone()[0]!=4:
            raise RuntimeError("Hourly audit schema incomplete")
        cur.execute("""SELECT i.indisvalid AND i.indisunique FROM pg_index i
            WHERE i.indexrelid=to_regclass('public.surena_hourly_audit_uidx')""")
        if cur.fetchone()!=(True,):
            raise RuntimeError("Hourly audit index missing or invalid")
        return "ALREADY_ENABLED"
    if normalized(current) != normalized(LEGACY_BODY):
        raise RuntimeError("Unrecognized audit trigger function; inspect before migration")
    cur.execute("""ALTER TABLE public.traffic_totals_audit
        ADD COLUMN hourly_bucket timestamptz,
        ADD COLUMN hourly_event_count bigint,
        ADD COLUMN hourly_rx_delta bigint,
        ADD COLUMN hourly_tx_delta bigint""")
    cur.execute("""CREATE UNIQUE INDEX surena_hourly_audit_uidx
        ON public.traffic_totals_audit(client_name,hourly_bucket)
        WHERE hourly_bucket IS NOT NULL""")
    # Leave existing rows and their exact query text untouched. Space for
    # future HOT updates reduces churn of hourly aggregates without rewriting.
    cur.execute("ALTER TABLE public.traffic_totals_audit SET (fillfactor=75)")
    cur.execute("CREATE OR REPLACE FUNCTION public.log_traffic_totals_change() RETURNS trigger LANGUAGE plpgsql AS $$"+HOURLY_BODY+"$$")
    return "ENABLED"

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply",action="store_true",required=True)
    parser.parse_args()
    import psycopg2
    env={}
    for line in Path("/etc/irangate-db.env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key,value=line.split("=",1)
            env[key.strip()]=value.strip().strip("'\\\"")
    with psycopg2.connect(env["IRANGATE_DB_DSN"],connect_timeout=5) as conn:
        with conn.cursor() as cur:
            status=migrate(cur)
    print("HOURLY_AUDIT_MIGRATION_"+status)

if __name__=="__main__":
    main()
