# Security release and staging acceptance

## Upgrade prerequisite

The web panel listens on IPv4 loopback only. Public access must pass a trusted
HTTPS reverse proxy. The safe upgrader checks the configured domain over TLS
before and after installation (without ignoring certificate errors). A server
without a domain must explicitly opt into local-only administration using
`SURENA_CONFIRM_LOCAL_ONLY=1` and SSH port forwarding; do not publish the raw
backend port. Existing public HTTP subscription URLs must be migrated with
operator planning before release, not silently rewritten on a production host.

Set a unique random `JWT_SECRET` in the existing root-only webpanel.env. Do not
rotate a working secure key unnecessarily. New installations create a backup
passphrase file at `/etc/irangate/backup-encryption.passphrase`; preserve it
offline in a separate secure store. For an existing installation with no file,
create one once as root:

```sh
(umask 077; set -o noclobber; openssl rand -hex 32 > /etc/irangate/backup-encryption.passphrase)
```

Never overwrite an existing key. All new panel, CLI and restore-safety exports
require this key. A complete read-back authenticates encrypted contents before
publication. Successful new exports use `.tar.gz.enc`. The temporary raw
workspace is private and deleted on normal success and failure; after an abrupt
power loss or SIGKILL, inspect orphaned `.raw-export-*` directories under
`/opt/irangate/backups/v2` before cleanup. Do not delete old retained archives
indiscriminately.

## Legacy archive migration

Select an individual old archive and run as root:

```sh
/usr/local/bin/irangate-webpanel --encrypt-legacy-backup /absolute/path/to/backup.tar.gz
```

The archive is validated and encrypted; a complete authenticated read-back must
succeed before the original is removed. A conflicting existing encrypted file
causes failure and leaves the original intact. Downloading a selected legacy
scheduled backup through the administrator panel also performs validated
migration. Automatic retention skips legacy raw files. The browser requires an
explicit legacy import checkbox; the CLI menu requires typing LEGACY.

A different master can validate an encrypted backup with its original password
stored temporarily in a root-owned mode-0600 file via
`SURENA_BACKUP_PASSWORD_FILE=/path/to/private-password-file` when invoking the
CLI importer. The UI asks for the backup password. The destination retains its
own JWT, TLS/access and listener settings during restore. For existing
subscription URLs, configure the correct destination domain and port before
restore. Do not re-point production DNS to a staging machine.

## OpenVPN accounting

The hooks persist a UUID and correlate listener, client, start time, tunnel
address and transport endpoint. A late disconnect matching an older known
endpoint cannot finalize the newer UUID. Exact endpoint reuse within the same
second or missing proof (including legacy starts) is not safely distinguishable
through the script interface: unmatched events are retained as
`/var/lib/surena-openvpn-accounting/starts/unmatched-*.event`, outside the
billable journal. Review these as root; do not manually replay against the
current session. Real OpenVPN versions and transport behavior must be tested.
The database regression suite checks durable final accounting, duplicate/replay,
mixed protocols and load. This is not evidence of a live tunnel test.

## Release gate (must be performed on isolated staging infrastructure)

1. Install the exact candidate commit on a separate Master with trusted TLS;
   verify external 8080/backend-port access fails and HTTPS login, WebSocket,
   subscription pages and every configured OpenVPN/IKEv2/WireGuard/node
   download path work. Use test accounts and a real external test node.
2. Keep continuous external probes through three independently connected
   clients: primary WireGuard, extra WireGuard port, OpenVPN. Run manual,
   scheduled and Telegram backup while probes are active. Record before,
   during and after results. Any failed probe blocks release. Compare raw
   archive inventories before/after; all new persisted backups must be
   encrypted. Validate all three with the right password, reject the wrong
   password, and restore one on a separate Master.
3. On the isolated replacement Master, verify original VPN credentials,
   certificates/keys, client and node IDs, and usage against the snapshot.
   Verify the existing test configs reconnect and the restored nodes work.
4. Enforce delegated-admin quotas using actual connected IKEv2 and OpenVPN
   clients; verify the intended session is kicked and other users remain
   connected. Verify the exact deployed remote agent supports /kick-session;
   do not assume older agents implement it. Reconnect in the same second,
   duplicate and reorder hook notifications and verify accounting.
5. Record exact commit, installed agent version, timestamps, probe results,
   restore results and CI run link. No release on missing or failed checks.

The staging-only workflow requires a deliberately configured isolated runner;
a green hosted CI run alone is not production approval.

## Master upgrade runtime gate

A configured WireGuard master must already have healthy kernel interfaces, its accounting timer, and a reachable PostgreSQL accounting database before code changes. A stopped configured tunnel is not an intentionally disabled tunnel: repair the accounting failure first. The updater checks again after staging, runs the actual usage tick before stopping the tunnel and after restoring it, and validates all enabled WireGuard interfaces, configured UDP ports, public keys and addresses before publishing CURRENT. Code rollback also checks runtime health; it is not a full restore. Do not remove the fail-closed accounting guard.

For a TLS-enabled master with WireGuard, supply `SURENA_WG_PROBE=/absolute/root-owned/executable` in preflight and apply. The executable must be root-owned, not group/other writable, and return zero only after an independent authorized client has successfully connected and passed traffic through the primary and every enabled extra WireGuard location. It receives one phase argument (preflight, before-apply, post-upgrade, rollback), has a 120-second timeout, and output is suppressed to protect credentials. Never pass secrets as command arguments. A nonzero return blocks progress or triggers code rollback. Explicit local-only staging without a probe reports NOT TESTED, not production approval. This hook is a contract with the operator, not independent proof that an arbitrary executable actually tests external traffic. Full Restore, actual rollback rehearsal, and external protocol tests remain release acceptance requirements.

## OpenVPN log rotation

Ubuntu's logrotate.service may use ProtectSystem=full, which makes /etc/openvpn/logs read-only inside the service even on a writable root filesystem. The shared maintenance installer, online/offline installation, panel-extras update and pinned master updater install and verify only /etc/systemd/system/logrotate.service.d/surena-openvpn.conf (ReadWritePaths=/etc/openvpn/logs). ProtectSystem remains unchanged. A conflicting administrator override or genuinely read-only filesystem is rejected, not overwritten. The helper is idempotent and reloads systemd but does not force rotation, restart VPNs or delete logs. On an existing failed service, run `systemctl start logrotate.service` and inspect `systemctl status logrotate.service --no-pager` (exit status 0; inactive after successful oneshot is normal). A verified repair remains in place if the pinned code upgrade later rolls back; the menu updater includes the drop-in in its own rollback target list. The actual next scheduled rotation and full installer runs still require live validation.

## Web access and data continuity gates

The pinned updater now checks actual listening sockets before mutation, after staging, after applying code and after code rollback. Local-only rejects public TCP panel/subscription/80/443 listeners (and known public reverse proxy listeners on other ports), including IPv6. It deliberately refuses rather than disabling unrelated services or firewall rules. An existing local-only master with legacy Nginx listeners must be repaired separately: inspect `ss -ltnp`, `nginx -T` and the configured panel/subscription ports; preserve configuration, bind only managed panel/subscription sites to loopback, and disable the default site only if confirmed unused. Fresh local-only installation removes the distribution default site link. TLS mode requires a trusted certificate, HTTP redirects on panel/API/subscription paths, a private backend listener and HTTPS subscription settings. No real subscription tokens are sent. These are local checks, not proof of cloud firewall/NAT or external reachability; independent external IPv4/IPv6 checks remain mandatory. A shared web/VPN host using the checked ports may require manual architecture review rather than bypassing the gate.

During code-only upgrade, freeze administrative user/quota edits and external provisioning. The updater captures a read-only repeatable-read PostgreSQL baseline after stopping panel and accounting tick, before code replacement. The private baseline hashes client names, records quota, expiry, connection limit, enabled/block state and per-client RX/TX/total. After runtime recovery and after code rollback it checks exact identities and stable policy, no lost existing blocks, and no missing/decreasing counter rows. Natural new blocks and new traffic are allowed. Never restore an old dump automatically over active accounting. A failed comparison requires operator reconciliation and is not a successful rollback. The baseline is streamed directly to the authenticated encrypted rollback archive data-continuity.json.dump.enc; no plaintext policy or counter file is retained. It contains no credentials. This is not full restore verification, does not prove exact byte attribution or prevent an authorized edit racing the maintenance window, and does not cover all non-PostgreSQL metadata. Test full restore and injected failure on a disposable VM separately.

On a dedicated existing **test** master without a PANEL_DOMAIN, the explicit `scripts/repair-local-web-access.py --apply-local` repair can replace only SURENA-managed Nginx files with a loopback subscription listener and remove the distribution default-site symlink. It requires a root-owned configuration directory, restores the previous managed config if Nginx validation/reload fails, and does not edit arbitrary custom sites, firewalls, database or VPN settings. The read-only gate rejects any remaining public web listeners. It does not rewrite stored subscription URLs; existing clients must use an intentionally configured TLS endpoint for production. Do not use this local-only repair on a production master with public subscription clients.
