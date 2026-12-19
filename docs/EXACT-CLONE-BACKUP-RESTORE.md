# Exact-clone backup and restore

Manual panel backups, scheduled backups and Telegram backups are the same
encrypted Backup V2 archive. Reassemble Telegram parts first if the bot sent
the archive in parts, then import that archive on the new server with the
backup passphrase.

Restore is an exact clone. It does not ask for a replacement IP address or
domain. Users and their configs, traffic quota and usage/baselines, admins
and the users owned by each admin, nodes and their endpoints/tokens,
OpenVPN/WireGuard/IKEv2 keys and certificates, subscription tokens, the
original IP/domain/host settings, routing, Telegram settings and schedules
are restored from the archive.

After import the panel schedules a restart so restored settings and schedules
are reloaded. If a node snapshot cannot be applied yet, the result is partial
and requires a node retry; it is not reported as a complete success.

> Shut down the old server before using the restored clone. Running both
> copies creates duplicate panel, node and Telegram identities and can split
> traffic accounting.
