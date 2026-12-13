-- Isolated lab only. Installed under the accounting lock in one transaction.
CREATE TABLE IF NOT EXISTS public.surena_node_uuid_mode (
    node_id text PRIMARY KEY CHECK (node_id = 'sweden-qa'),
    not_before bigint NOT NULL CHECK (not_before >= 946684800),
    machine_id text NOT NULL CHECK (length(machine_id)=32)
);

-- Preserve the exact old counter boundary for migrated nonretired clients.
CREATE TABLE IF NOT EXISTS public.surena_node_uuid_legacy_seal (
    node_id text NOT NULL,
    client_name text NOT NULL,
    rx_bytes bigint NOT NULL CHECK (rx_bytes >= 0),
    tx_bytes bigint NOT NULL CHECK (tx_bytes >= 0),
    total_bytes bigint NOT NULL CHECK (total_bytes = rx_bytes + tx_bytes),
    plan_sha256 text NOT NULL CHECK (plan_sha256 ~ '^[0-9a-f]{64}
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.surena_node_uuid_mode WHERE node_id=NEW.source_id) THEN
        IF TG_OP='INSERT' THEN
            RAISE EXCEPTION 'legacy writer forbidden for UUID accounting source';
        END IF;
        IF (NEW.source_id,NEW.client_name,NEW.session_fingerprint,NEW.rx_bytes,NEW.tx_bytes,NEW.total_bytes)
           IS DISTINCT FROM
           (OLD.source_id,OLD.client_name,OLD.session_fingerprint,OLD.rx_bytes,OLD.tx_bytes,OLD.total_bytes) THEN
            RAISE EXCEPTION 'legacy writer forbidden for UUID accounting source';
        END IF;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS surena_reject_legacy_uuid_writer ON public.traffic_sources;
CREATE TRIGGER surena_reject_legacy_uuid_writer BEFORE INSERT OR UPDATE ON public.traffic_sources
FOR EACH ROW WHEN (NEW.source_id = 'sweden-qa')
EXECUTE FUNCTION public.surena_reject_legacy_uuid_writer();
),
    PRIMARY KEY (node_id,client_name)
);

CREATE OR REPLACE FUNCTION public.surena_reject_legacy_uuid_writer()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.surena_node_uuid_mode WHERE node_id=NEW.source_id) THEN
        IF TG_OP='INSERT' THEN
            RAISE EXCEPTION 'legacy writer forbidden for UUID accounting source';
        END IF;
        IF (NEW.source_id,NEW.client_name,NEW.session_fingerprint,NEW.rx_bytes,NEW.tx_bytes,NEW.total_bytes)
           IS DISTINCT FROM
           (OLD.source_id,OLD.client_name,OLD.session_fingerprint,OLD.rx_bytes,OLD.tx_bytes,OLD.total_bytes) THEN
            RAISE EXCEPTION 'legacy writer forbidden for UUID accounting source';
        END IF;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS surena_reject_legacy_uuid_writer ON public.traffic_sources;
CREATE TRIGGER surena_reject_legacy_uuid_writer BEFORE INSERT OR UPDATE ON public.traffic_sources
FOR EACH ROW WHEN (NEW.source_id = 'sweden-qa')
EXECUTE FUNCTION public.surena_reject_legacy_uuid_writer();
