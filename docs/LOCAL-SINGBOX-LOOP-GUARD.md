# Local sing-box redirect self-loop guard

A separately managed sing-box service may use a redirect inbound and an explicit direct fallback. A connection whose destination is the same local listener can then re-enter that inbound. The master panel's generated routing engine is separate: do not replace a site's local config, assume its IP address, or restart its service automatically.

After confirming the actual self-referencing destination, create a validated candidate with the opt-in helper:

```bash
python3 scripts/prepare-singbox-self-loop-guard.py \
  --config /etc/sing-box/config.json \
  --output /root/singbox-loop-guard.candidate.json \
  --inbound vpn-web-in --address 192.0.2.10 --port 15080
```

Replace the example address, tag and port with observed local values. The helper requires a matching redirect listener and direct final outbound, adds only the TCP/inbound/exact-address/port reject rule at the start of the routing list, is idempotent, validates using the installed sing-box, and writes a new 0600 candidate. It refuses to overwrite an existing file. It does not change the active configuration or restart any service.

Deployment is site-specific: securely back up the live config, check service pre/post hooks, use a maintenance window, replace atomically, restart only the affected service if required, test actual direct/WARP routes and VPN continuity, and revert on failure. Never assume that the repository upgrade changes this separately managed local service.
