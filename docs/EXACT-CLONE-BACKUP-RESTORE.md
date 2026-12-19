# Exact-clone backup and restore

Manual panel backups, scheduled backups and Telegram backups are the same
encrypted Backup V2 archive. Reassemble Telegram parts first if the bot sent
the archive in parts, verify the whole-archive SHA256 from the bot's
reassembly message (`sha256sum <archive>`), then import that archive on the
new server with the backup passphrase. Each Telegram part caption also
carries that part's SHA256, so a missing/duplicated/corrupt part can be
identified before import.

## The backup passphrase (read this first)

The passphrase is **not inside the archive** and is never sent to Telegram;
putting it inside would make every archive self-decrypting. It lives only in
the root-only file `/etc/irangate/backup-encryption.passphrase` (mode 0600)
on the source server. The root admin can reveal it from the panel backend
(`POST /api/backup/passphrase`, root-only) to save it **separately and
offline** — never in the same Telegram chat as the archive. Without the
passphrase, an encrypted backup cannot be restored, even with all parts.

When you import with `backup_password`, that passphrase is installed on the
destination (0600, previous one kept once as
`backup-encryption.passphrase.previous`), so later scheduled/Telegram
backups keep using the same passphrase instead of silently diverging.

Restore is an exact clone. It does not ask for a replacement IP address or
domain. Users and their configs, traffic quota and usage/baselines, admins
and the users owned by each admin, nodes and their endpoints/tokens,
OpenVPN/WireGuard/IKEv2 keys and certificates, subscription tokens, the
original IP/domain/host settings, routing, Telegram settings and schedules
are restored from the archive. Node snapshots include the node accounting
spool (`/var/lib/surena-node-accounting`: installation-id, session starts,
unacknowledged finals and ack receipts), so a replaced node keeps its
identity and pending finals are not lost.

The exporter fingerprints client/admin/node/PKI state before and after the
export; if the panel is mutated mid-backup it fails loudly instead of
producing a torn archive — retry the backup.

After import the panel schedules a restart so restored settings and schedules
are reloaded. If a node snapshot was not captured in the backup, failed to
restore, or cannot be applied yet, the result is partial
(`restore_success: false`, `partial_success: true`, `incomplete_nodes`
listed) and requires a node retry; it is never reported as a complete
success.

> Shut down the old server before using the restored clone. Running both
> copies creates duplicate panel, node and Telegram identities and can split
> traffic accounting.
