# Capacity and protocol support (panel backend)

## Registered clients vs concurrent connections

- **5,000 refers to registered clients only.** The panel admission guard
  (`SORENA_MAX_REGISTERED_CLIENTS`, default 5000, `0` disables it) stops new
  registrations at that ceiling; it says nothing about simultaneous tunnels.
- **5,000 simultaneous connections are NOT yet supported/load-tested**,
  even though the widened /16 address pools no longer cap below 5,000.
  Address/config ceilings:
  - OpenVPN Master main listener: 8,192 (`max-clients`; /16 pool)
  - OpenVPN Master per extra port location: ~63 (unchanged /24)
  - OpenVPN per Node: 4,096 (`max-clients`; /16 pool)
  - IKEv2 Master: 65,521 (pool 10.10.0.10–10.10.255.250)
  - WireGuard Master: /16 address space, but 5,000 concurrent peers are
    untested (snapshot cost, CPU, NAT, conntrack).
- Live numbers are exposed at `GET /api/capacity` and in the `capacity`
  field of `GET /api/clients`; the Clients/Nodes pages show the same notice.

## Unsupported protocols — do not enable manually

| Protocol | Status | Why manual enablement is forbidden |
|---|---|---|
| WireGuard on Node | **Unsupported** | Master-only. No Node accounting/enforcement; manual peers bypass quota. |
| IKEv2 on Node | **Unsupported** | Master-only. No Node accounting/enforcement; manual accounts bypass quota. |
| L2TP/IPsec (Master/Node) | **Unsupported** | Not implemented. Any manual service bypasses quota entirely. |

The create-client API rejects `wireguard_node_enabled`, `ikev2_node_enabled`
and `l2tp_enabled` with an explicit error instead of silently ignoring them.

## Panel security notes

- Login is rate-limited per (IP, username): 5 failures → 15-minute lockout
  (`Retry-After` returned). Set `WEBPANEL_TRUST_PROXY_HEADERS=1` only behind
  a trusted local reverse proxy so `X-Forwarded-For` is honoured.
- JWT lifetime is 8 hours and the frontend keeps it in `sessionStorage`
  (tab-scoped), not `localStorage`. An HttpOnly-cookie session with CSRF
  protection is the stronger design but requires a frontend/API auth rework;
  it is **not** implemented yet.
- **MFA is not implemented.** No partial MFA is enabled; adding TOTP enrolment,
  recovery codes and login-step enforcement is remaining work.
- Sensitive files written by the backend (client metadata incl. subscription
  tokens, delegated admins, devices, data limits, traffic state) are `0600`.
