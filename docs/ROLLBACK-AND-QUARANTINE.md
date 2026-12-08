# Secure rollback and crash cleanup

New code-only upgrades retain rollback binaries and frontend separately from sensitive data. The database is streamed into `postgresql.dump.enc`, private configuration into `private-files.tar.gz.enc`; no new raw dump or user JSON copy is intentionally persisted by the pinned upgrader. The menu's live-file rollback uses the same authenticated stream format and verifies before deleting targets. On extraction failure it retains recovery data. The historical 4b928bcd8c51 post-restore repair script is audit-only: use a current pinned secure upgrader instead of downgrading.

Keep the root-owned passphrase offline. Do not reset it. A recovery binary is retained with code-only rollback snapshots. To inspect a snapshot without producing plaintext on disk:

    /root/surena-code-rollback.DIR/recovery-webpanel --verify-rollback /root/surena-code-rollback.DIR/private-files.tar.gz.enc
    /root/surena-code-rollback.DIR/recovery-webpanel --open-rollback-stream /root/surena-code-rollback.DIR/private-files.tar.gz.enc | tar -tzf -

Inspect a database dump using the same reader piped to `pg_restore --list`. Do not apply database restore to a live Master as a code rollback; restore testing requires an isolated destination.

## Existing raw rollback snapshots

List historical directories and select each separately. First run `sudo bash scripts/migrate-legacy-rollbacks.sh --seal /root/EXACT-DIRECTORY` to create an authenticated, read-back-verified archive and compare its content with the existing tree. The original remains intact. After testing recovery and safely storing the key, run the explicit second phase `--remove-verified-raw` with the same directory. It repeats authentication and comparison before deletion. Never migrate a live rollback in progress. Existing raw Backup V2 files use the separate `irangate-webpanel --encrypt-legacy-backup /absolute/path.tar.gz` command.

## Abandoned backup workspaces

New exports, streaming upload/import, and CLI import wrapper operations use private mode-0700 directories with a mode-0600 flock marker. Child processes inherit the lock. Startup and periodic cleanup remove only recognized marked workspaces older than ten minutes with no active lock. Unmarked old workspaces are intentionally left for administrator review. Legacy /tmp artifacts from earlier versions are not automatically removed. A hard crash during destructive restore may require recovery from the encrypted safety archive; cleanup is not automatic restoration of a partially mutated database.

## OpenVPN ambiguous final events

Run `sudo /usr/local/bin/irangate-openvpn-accounting-hook.py --quarantine-status` and monitor logs for SURENA_OPENVPN_DISCONNECT_QUARANTINED or SURENA_OPENVPN_QUARANTINE_REVIEW_REQUIRED. Every new ambiguous event retains its complete original counters in an immutable, private event file, including beyond the 4096-record warning threshold. The hook never scans the directory per event; monitoring scans independently outside the hook lock every five minutes. Low disk space or inode capacity triggers a warning; actual storage errors return an explicit hook failure. No finite disk can guarantee infinite retention, so alerting and secure review/archival are operational requirements. Legacy overflow counts remain visible and cannot reconstruct discarded details. Backup V2 copies evidence outside the accounting checkpoint and restore retains it. No ambiguous record is billed speculatively. Export and securely retain reviewed evidence before removing it manually while accounting is quiescent and no backup runs. A backlog or capacity alarm is a release blocker. Live endpoint reuse and ledger reconciliation still require staging verification.

## Dependency and WebSocket security

Both Go modules require Go 1.26.11; verified module checksums are committed. The security gate runs both Go modules and govulncheck in text mode (nonzero exit blocks a successful gate). Global WebSocket events require a valid, unexpired root-administrator HS256 token and same-origin browser requests. HTTP is allowed only for loopback access. The browser offers the credential in the subprotocol header, never in the URL, and the server negotiates only the public protocol name. Do not log authorization or WebSocket protocol headers. Delegated accounts continue to use scoped API polling. Slow WebSocket readers have bounded queues and write deadlines.
