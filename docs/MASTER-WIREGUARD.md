# Master WireGuard (feature branch)

This adds an opt-in WireGuard listener on the Master only. Do not deploy directly to a production server without staging. The existing OpenVPN and IKEv2 transports remain independent.

- Fresh online and offline setup prompt for endpoint hostname and UDP port (default 51820).
- Server Settings contains WireGuard hostname, a list of 1–8 IPv4 DNS resolvers, client MTU (576–1500, default 1420) and server address/pool CIDR (private IPv4 /8 through /30). Host/DNS/MTU changes affect downloaded profiles without restarting the listener. Pool changes require confirmation, check capacity and route overlap, preserve valid peer addresses where possible, and restart only the WireGuard interface when running. Peer keys, credential IDs and accumulated counters are retained. Existing devices need refreshed profiles; a failed apply attempts rollback.
- Add Client has a Master WireGuard checkbox, enabled only when the listener is running. Each checked account receives one credential/peer. Unchecked accounts cannot obtain a WireGuard configuration.
- Subscription: /sub/{token}/wireguard.conf. Protect private subscription links and use HTTPS. The config routes IPv4 (0.0.0.0/0); IPv6 is not tunneled. Client DNS defaults to 1.1.1.1; default server address is 10.77.0.1/16. For example 10.0.0.1/16 allocates peer addresses beginning at 10.0.0.2. Clients use /32 addresses. Setup rejects detected overlapping routes, including other routing tables. Check for disconnected or remote subnet conflicts before applying.
- WireGuard RX+TX are charged into the existing PostgreSQL traffic_totals using a durable per-credential source ID. No second quota or second user row. The existing quota enforcer blocks local OpenVPN, IKEv2, remote nodes, and WireGuard. A WG peer uses one simultaneous connection when a recent handshake is observed; active non-WG connections reserve slots. Devices sharing one private key are indistinguishable and are NOT separately countable. Quota and connection checks are polling-based, so short overshoot is possible. Kernel bytes since the last successful sample can be lost on abrupt power loss.
- Credentials and persistent cumulative counters are in /etc/irangate/wireguard-master.json (0600); never commit this file. Backup v2 archives include it and validate selected user mappings. Export pauses the listener while making a consistent backup; an export may briefly disconnect WireGuard users. Restore the archive only to a WireGuard-capable installation. A restored hostname may require editing.
- Existing master: use the safe code upgrade with an exact tested commit, NOT the fresh installer. The code-only upgrade installs the inactive runtime. Then run scripts/install-wireguard-master.sh --host wg.example.com --port 51820 from the same source revision as root. The installer refuses inactive accounting timers. Open the corresponding UDP port at the hosting firewall too. Check systemctl status irangate-wireguard and the PostgreSQL usage/enforcer timers.
- Rollback: stop and disable irangate-wireguard.service FIRST. Preserve /etc/irangate/wireguard-master.json and a Backup v2 archive securely. Reinstall the previous code using its safe upgrader; do not reset PostgreSQL or delete existing traffic_sources. Previous branch: backup/pre-wireguard-2026-12-07; exact base cd91df9b5d644fb9769526ea58cc224167617cd9. Old code must never run with an active unmetered WG interface.

## Production staging checklist

1. Run automated tests on the exact head commit.
2. On a disposable Master, check the UDP listener, generate a checked and unchecked client, verify unselected and wrong-token requests cannot download credentials.
3. With four transports, use 2 GB remote node + 3 GB local OpenVPN + 2 GB IKEv2 + 3 GB WireGuard under a 10 GB quota. Verify the authoritative PostgreSQL total and all four disconnects after enforcement. Repeat after peer restart, server reboot and explicit quota reset, checking against double-billing.
4. With max_connections=1 and two different transports, confirm WireGuard cannot retain an extra slot. Verify endpoint roaming, expiration, manual deactivation/reactivation, deletion, credential rotation, backup/restore and rollback.
5. Confirm DNS, cloud firewall, existing outbounds/port-location routing and IPv4 forwarding work on the actual host.

Unit tests are not a live multi-protocol production test.

## WireGuard Outbounds

Routing → select WireGuard — UDP <configured port> → select outbound(s) → Activate. Independent TCP/UDP TPROXY port 12346, mark 100. Binding follows surena-wg across pool changes. Private-destination bypass and non-TCP/UDP forwarding retain existing behavior. Routing reset/failure can return traffic to direct; this is not a kill switch. Select Direct and Activate for server egress. Restart WireGuard after updating firewall code. Verify public egress, UDP/DNS, existing OpenVPN/IKEv2 and shared accounting on staging.

## Experimental local WireGuard port locations

Nodes → Local WireGuard Port Locations creates up to eight additional listeners on the same Master. Specify a unique ID, display name, UDP port, endpoint hostname (defaults to primary), and non-overlapping private IPv4 CIDR. Each has separate server/client keys, an interface swg-ID and independent Outbound selector. New client selection is explicit per port; existing clients retain the primary selection. The subscription only lists selected running ports. Disabled ports retain credentials and counters. Editing and deletion are available as described below. Each peer is a separately observed session; quota and connection enforcement are global, polling-based. Existing devices sharing one private key remain indistinguishable on each port. Additional locations initially inherit primary DNS/MTU; they are stored with their own settings. Backup v2 includes the nested state; restore only with multi-port-capable code. Do not downgrade the runtime until every extra interface is stopped. Live tests on a disposable Master remain required before production.

### Editing and deleting local WireGuard ports

Nodes → Edit changes name, endpoint, UDP port, subnet, DNS and MTU. The credential ID and cumulative usage remain unchanged. Port/subnet changes restart only the affected interface. Delete retires a location and reserves its ID permanently, keeping its counters and keys in the protected ledger for backup/accounting; its UDP port and subnet can be reused with a different ID. Retired routing rules are omitted the next time Routing is regenerated/applied. Download new profiles after changing endpoint/port/subnet/DNS/MTU. Stage-test all operations before production.
