# Production integration, supported protocols and capacity

## Supported protocol locations

WireGuard is supported on Master locations. OpenVPN is supported on Master,
Master multi-port locations and Nodes. IKEv2 is supported on Master.
WireGuard on Node, IKEv2 on Node and L2TP/IPsec are **unsupported**; do not
enable them manually on a managed installation because their traffic would be
outside panel quota and enforcement.

## Capacity truth

OpenVPN/IKEv2 pools are widened to /16 (Master main `max-clients 8192`,
per Node `max-clients 4096`, IKEv2 pool 10.10.0.10–10.10.255.250; extra
Master port locations remain /24, ~63 each), so addressing no longer caps
below 5,000. That is not a 5,000-simultaneous-connection claim: CPU, NAT,
conntrack and accounting at that concurrency are untested and need a real
load test before it can be sold as supported. 5,000 registered users is a
different claim from 5,000 simultaneous tunnels.

## Integration rehearsal

Do not merge the production-readiness chain directly into `l2tp-dev`.
Create an integration branch from `l2tp-dev`, bring the chain in order,
resolve conflicts, run every workflow on the merge commit, then rehearse on
isolated staging: fresh install, upgrade from a real `l2tp-dev` install,
failed upgrade and rollback, exact-clone backup restore, node replacement,
PostgreSQL recovery and logrotate. Only then merge and release.
