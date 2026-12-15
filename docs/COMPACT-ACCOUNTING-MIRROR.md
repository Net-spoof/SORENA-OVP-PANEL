# Compact accounting read model

PostgreSQL remains authoritative for traffic totals, quota blocks, active sessions, counter epochs and recovery. The accounting tick still runs at the existing cadence; no accounting or enforcement interval is changed.

The runtime JSON at `traffic/global_usage_totals.json` is published atomically in the `postgres-display-v1` format. It includes the existing exact per-account `totals` and `blocked` maps, excluding retired accounts, but no historical `last` ledger. All counter epochs remain in `traffic_sources`. No new history deletion or schema migration is required. The read-model query uses a single PostgreSQL statement and does not scan historical counter epochs.

The legacy JSON-to-PostgreSQL importer must not consume this display format. Use a verified Backup v2 PostgreSQL dump for recovery. The upgraded importer refuses display-only or missing-ledger input before connecting to the database. Never use an older legacy importer with a compact display snapshot. Full PostgreSQL backup/restore retains the source ledger; the next normal tick regenerates the display file. A code rollback to the old tick regenerates its full JSON from PostgreSQL; do not reconstruct counters from the compact file.

The Go panel reuses a read-only parsed totals index for the same file identity, size and modification time, with no stale fallback on missing or invalid input. A full delegated-admin reconciliation reads the client ownership inventory once per pass. Ownership matching and charging remain per account.

The disposable PostgreSQL scale test includes 150,000 historical V7 epochs (configurable via SURENA_SCALE_HISTORY), verifies unchanged history and exact display totals, and checks that legacy import refuses the compact file. Existing multi-protocol accounting, replay, quota and backup tests remain required. These tests are not a substitute for live production client-path validation.
