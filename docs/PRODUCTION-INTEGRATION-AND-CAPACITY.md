# Production integration, supported protocols and capacity

## Supported protocol locations

WireGuard is supported on Master locations. OpenVPN is supported on Master,
Master multi-port locations and Nodes. IKEv2 is supported on Master.
WireGuard on Node, IKEv2 on Node and L2TP/IPsec are **unsupported**; do not
enable them manually on a managed installation because their traffic would be
outside panel quota and enforcement.

## Capacity truth

The default OpenVPN/IKEv2 subnets do not support 5,000 simultaneous
connections on one Master/Node. Approximate address ceilings are 62/63 per
Master OpenVPN listener, 241 for IKEv2 and 252 per Node. A 5,000-connection
deployment needs roughly 20 perfectly balanced Nodes, about 25 with practical
headroom, or a redesigned subnet/topology, followed by a real load test.
5,000 registered users is a different claim from 5,000 simultaneous tunnels.

## Integration rehearsal

Do not merge the production-readiness chain directly into `l2tp-dev`.
Create an integration branch from `l2tp-dev`, bring the chain in order,
resolve conflicts, run every workflow on the merge commit, then rehearse on
isolated staging: fresh install, upgrade from a real `l2tp-dev` install,
failed upgrade and rollback, exact-clone backup restore, node replacement,
PostgreSQL recovery and logrotate. Only then merge and release.
