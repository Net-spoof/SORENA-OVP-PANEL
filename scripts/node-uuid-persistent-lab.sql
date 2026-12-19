-- Isolated lab only. Installed under the accounting lock in one transaction.
CREATE TABLE IF NOT EXISTS public.surena_node_uuid_mode (
    node_id text PRIMARY KEY CHECK (node_id = 'sweden-qa'),
    not_before bigint NOT NULL CHECK (not_before >= 946684800),
    machine_id text NOT NULL CHECK (length(machine_id)=32)
);

CREATE TABLE IF NOT EXISTS public.surena_node_uuid_legacy_seal (
    node_id text NOT NULL,
    client_name text NOT NULL,
    rx_bytes bigint NOT NULL CHECK (rx_bytes >= 0),
    tx_bytes bigint NOT NULL CHECK (tx_bytes >= 0),
    total_bytes bigint NOT NULL CHECK (total_bytes = rx_bytes + tx_bytes),
    plan_sha256 text NOT NULL CHECK (plan_sha256 ~ '^[0-9a-f]{64}$'),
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
           (OLD.source_id,OLD.client_name,OLD.session_fingerprint,OLD.rx_bytes,OLD.tx_bytes,OLD.total_bytes)
           OR NEW.connected THEN
            RAISE EXCEPTION 'legacy writer forbidden for UUID accounting source';
        END IF;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS surena_reject_legacy_uuid_writer ON public.traffic_sources;
CREATE TRIGGER surena_reject_legacy_uuid_writer BEFORE INSERT OR UPDATE ON public.traffic_sources
FOR EACH ROW WHEN (NEW.source_id = 'sweden-qa')
EXECUTE FUNCTION public.surena_reject_legacy_uuid_writer();

CREATE OR REPLACE FUNCTION public.surena_reject_legacy_uuid_removal()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.surena_node_uuid_mode WHERE node_id=OLD.source_id) THEN
        IF TG_OP='DELETE' THEN
            RAISE EXCEPTION 'legacy writer forbidden to remove UUID accounting source';
        END IF;
        IF NEW.source_id IS DISTINCT FROM OLD.source_id THEN
            RAISE EXCEPTION 'legacy writer forbidden to rename UUID accounting source';
        END IF;
    END IF;
    IF TG_OP='DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS surena_reject_legacy_uuid_delete ON public.traffic_sources;
CREATE TRIGGER surena_reject_legacy_uuid_delete BEFORE DELETE ON public.traffic_sources
FOR EACH ROW WHEN (OLD.source_id = 'sweden-qa')
EXECUTE FUNCTION public.surena_reject_legacy_uuid_removal();

DROP TRIGGER IF EXISTS surena_reject_legacy_uuid_rename ON public.traffic_sources;
CREATE TRIGGER surena_reject_legacy_uuid_rename BEFORE UPDATE OF source_id ON public.traffic_sources
FOR EACH ROW WHEN (OLD.source_id = 'sweden-qa')
EXECUTE FUNCTION public.surena_reject_legacy_uuid_removal();
