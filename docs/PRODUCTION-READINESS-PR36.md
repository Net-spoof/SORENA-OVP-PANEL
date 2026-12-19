# PR 36 production readiness

Release status **NO-GO**. Candidate work starts at `cbf14ea` on `fix/production-readiness-20261216`.

## Baseline evidence

- The IKEv2 regression script syntax and Node HTTP transport panic were fixed in `6414c2b` and `cbf14ea`. The PR checks passed on that head.
- The existing isolated PostgreSQL 16 rehearsal passed with 10,000 accounts, 20,000 node sessions, six accounting cycles and full and compact restore. The hosted OpenVPN and WireGuard runtime job passed.
- The Cloud strongSwan lab verified credential deletion, removal of an established IKE SA and denial of reauthentication. IKEv2 data traffic was **NOT TESTED**. The kernel rejected installation of the IPsec CHILD_SA.
- Physical master and remote node traffic, full backup continuity, full upgrade and rollback, and the reported 10 MB overshoot remain release gates. The earlier observed 13,766,612 bytes is historical evidence.

## Findings in the baseline

- Manual deactivation revoked the OpenVPN certificate. Manual activation only edited client metadata, so it could neither restore the same profile nor confirm runtime access on all backends.
- The panel launched a local-only connection worker alongside the shared PostgreSQL worker. The workers used different session inventories. An edit also launched a connection guard executable that the repository did not install.
- The IKEv2 collector skipped simultaneous CHILD_SAs during rekey, and a session that lived entirely between snapshots never reached accounting.
- The repository already has a narrow systemd logrotate exception for the OpenVPN logs, a UUID-aware restore path, an EasyRSA compatibility helper and a WireGuard accounting-suspension recovery path. These need candidate-specific verification.

## Stage 1 — shared connection decisions

- PostgreSQL-backed deployments now have one connection-limit worker. The panel retains the local worker for legacy deployments without PostgreSQL accounting.
- Panel edits coalesce metadata synchronization and request a shared enforcement cycle after the sync succeeds. Traffic reset completes before that request. A stopped enforcer timer retains its stop state.
- The PostgreSQL fixture exercised all nine older/newer protocol pairings, limits 1, 2, 3, 5, 6 and 8, sorted multi-node sessions, stale-node exclusion, tie-breaking, blocked-account exclusion and two simultaneous transactions competing for the account lock.
- Local Go suite, Python enforcer self-test, and PostgreSQL selection tests passed. The nine scenarios verify database selection. Actual session eviction across all nine live pairs remains **NOT TESTED**.

## Stage 2 — manual access and retirement

- Manual deactivation preserves OpenVPN profiles and credentials. Its durable intent asks the common enforcer to confirm the OpenVPN, WireGuard, IKEv2 and remote-node actions. The panel reports a pending result after a missing acknowledgement and retries the stored intent from its existing client scan.
- Manual activation still checks expiry, traffic, suspension and retirement under the PostgreSQL account lock. A traffic reset is committed before combined activation. A failed runtime unblock leaves the account blocked in PostgreSQL.
- Deletion records a deny intent before runtime actions and requires confirmation of local OpenVPN disconnect and IKEv2 credential deletion. WireGuard final-counter checkpoint precedes credential removal. An interrupted deletion cannot be reactivated through the panel.
- Go, the enforcer self-test and a disposable PostgreSQL fixture exercised persisted block state, failed acknowledgements, retry, quota precedence and deletion fencing. Master and remote enforcement across all three live protocols remains **NOT TESTED** for this stage.

## Stage 3 — IKEv2 counter and session identity

- The collector persists separate directional watermarks for CHILD_SAs. Overlapping rekeys keep the retired CHILD's observed counters, and an inherited CHILD with the same inbound and outbound SPIs carries its prior watermark across an IKE rekey.
- Newly observed IKE SAs use an SPI-derived epoch. Already tracked sessions retain their billing keys. The enforcer verifies the exact epoch before termination and checks that the SA is absent afterward.
- PostgreSQL preserves directional high-water marks when an older or partial reading arrives. The isolated test replayed a lower IKEv2 sample and then the original sample without another charge.
- Collector and enforcer self-tests and the PostgreSQL 16 rehearsal passed. The rehearsal handled 10,000 accounts and 20,000 simulated node sessions, reached a 2.05 s initial tick and 1.54 s replay, and passed six cycles and both restore modes. In 53 Docker samples, median CPU was 95.20%, peak CPU 154.12%, and peak container memory about 1,635 MiB, including PostgreSQL and cache. Peak accounting child RSS was 95,360 KiB.
- Sessions that begin and end between snapshots, unsampled final bytes, abrupt power loss and IKEv2 tunnel traffic still require further changes or runtime evidence. Device-level quota overshoot is still an open release gate.

## Stage 4 — quota notification and delegated credit

- The accounting transaction detects the first crossing of a shared quota. After the database commit and publication of the new mirror it wakes the existing enforcer if its timer is active. The periodic worker still covers missed wakes. Client edit notifications also preserve an intentionally stopped metadata timer.
- PostgreSQL exercised one crossing and a replay with no second crossing. The Go suite checks that cumulative delegated usage saturates at the integer limit and that a credit top-up which would overflow is rejected atomically.
- Initial delegated ownership publishes only after the administrator and accounting baseline are saved. A repeated stamp preserves the baseline. Read-only refreshes save only when usage, its baseline or suspension changes.
- This change removes the wait for the next enforcement cycle after a charged threshold crossing. It does not impose a kernel or per-node traffic budget. The historical 13,766,612-byte observation is still the available measured overshoot and distributed near-limit throughput remains **NOT TESTED**.

## Stage 5 — node provisioning and PKI

- The panel requires a structured node acknowledgement for profile creation and rework. Node management calls use a direct transport and refuse redirects. An error response body is not exposed as application diagnostics.
- EasyRSA probes imported configuration against a disposable CA. An undefined serial variable permits a narrow fallback only when the isolated probe names that variable. Existing CA, keys and index remained unchanged in the restore test.
- The node prepares all required certificate, key and TLS material before publishing a profile. Downloads of managed single-remote profiles use the current node host and port without rewriting stored credentials. Existing multi-remote profiles retain their directives.
- The Go suite and a real isolated EasyRSA 3.1/OpenSSL 3/OpenVPN 2.6 rehearsal passed. It exercised an endpoint change, recovery of a partial CSR, failure with missing TLS material, and encrypted node archive restore. The GitHub workflow also runs on PRs touching these files. Replacing a separately deployed node and checking its live Master UUID association remains **NOT TESTED**.

## Stage 6 — recovery, backup workspace and upgrade gates

- PostgreSQL crash recovery in a disposable cluster preserved committed traffic and manual blocks, rolled back interrupted writes, and preserved the intentionally disabled account. WireGuard fixture tests preserve recovery intent after interfaces are safely removed despite a failed final capture and back off recovery when the kernel start fails.
- The encrypted exporter stages plaintext under the coordinator's locked private workspace. Go race tests and the encrypted rollback rehearsal passed, including wrong-password and tampered-archive rejection and verified historical plaintext cleanup.
- Upgrade preflight checks rollback disk capacity. The updater records active OpenVPN, strongSwan and accounting units and verifies control-plane health after application and rollback. Fault-injection fixtures exercised a missing worker and failed control probes. An actual deployment upgrade and code rollback with live traffic remains **NOT TESTED**.
- The narrow logrotate exception passed its file ownership, read-only filesystem and effective-unit tests. The scheduled rotation of an installed service remains **NOT TESTED**.
- CI exposed that the changed usage writer was outside the isolated UUID gate's exact blob allowlist. The usage writer and raw-workspace change were reviewed and pinned. Old rollback hashes and UUID receipt checks are retained.

## Stage 7 — IKEv2 final traffic journal

- The strongSwan VICI subscriber observes terminal CHILD counters on disconnect and rekey. Root-only, digest-addressed events share the collector's watermark lock and survive worker or database outages. The usage tick merges events with its snapshots and acknowledges them after successful commit.
- Online backup copies pending events inside the PostgreSQL MVCC checkpoint. Restore validates the digest, replaces the destination's pending events and clears the old collector state. The local fixture exercised checkpoint, restore and corruption rejection. Full remote restore with live VPN clients remains **NOT TESTED**.
- Two disposable strongSwan peers exchanged eight 1,000-byte UDP datagrams in each direction through a userspace CHILD_SA. An unsampled disconnected session recorded 8,224 bytes per direction. A second tunnel verified CHILD rekey capture, then removing credentials terminated the active connection and denied reauthentication.
- The PostgreSQL fixture recorded 16,448 bytes for an unsampled session, removed the acknowledged event, accepted its replay without another charge and returned the same total in the display mirror.
- The PostgreSQL 16 rehearsal passed with 10,000 accounts, 20,000 simulated node sessions, 150,000 historical epochs and six cycles. The first tick took 1.95 s, replay 1.34 s and median cycle duration 2.074 s. In 54 Docker samples, median CPU was 102.39% of one core, peak CPU 191.29% and peak container memory about 1,889 MiB, including PostgreSQL and cache.
- Run `scripts/ikev2-final-lab/run-tests.sh . child-sa userspace` on a disposable Linux Docker host with TUN. For the native backend use `child-sa xfrm`. The latter could not install an ESP SA in this Cloud kernel and remains **NOT TESTED**. Loss of bytes before a hard daemon or host crash can still occur if strongSwan emitted no final event.
- The hosted runner's elevated shell lacked ripgrep. The fixture now uses the standard grep available on the supported Linux hosts.

## Stage 8 — measured quota sampling and kernel filtering

The same isolated strongSwan userspace topology measured a one-second sampler followed by the shipped IKEv2 block command. A separate experiment on that topology used a named nftables quota to drop excess UDP input before delivery. The rate is the sender's target IP throughput. Counts include headers. Neither test runs the distributed quota policy.

| Target bytes/s | Quota bytes | Sampler final bytes | Sampler overshoot | Kernel accepted bytes | Kernel overshoot |
|---:|---:|---:|---:|---:|---:|
| 50,000 | 65,000 | 131,584 | 66,584 | 64,764 | 0 |
| 50,000 | 260,000 | 305,316 | 45,316 | 259,056 | 0 |
| 200,000 | 65,000 | 254,944 | 189,944 | 64,764 | 0 |
| 200,000 | 260,000 | 511,944 | 251,944 | 259,056 | 0 |

Use the `quota` and `quota-kernel` modes of `scripts/ikev2-final-lab/run-tests.sh` to repeat both experiments. The kernel result applies to accepted ingress on one tunnel. Shared enforcement needs an allocation and reconciliation mechanism spanning both directions, all protocol devices and all nodes, with protection against reuse of a lease after failures. The 10 MB distributed regression remains **NOT TESTED** on this candidate.

## Stage 9 — managed menu opt-in

- On a managed Master, `ovp-panel --update-readiness COMMIT_SHA` verifies that the exact commit belongs to the readiness branch and is eligible for a fast-forward from the installed reference. The same confirmation, encrypted backup, health and rollback path runs before the release ledger is updated.
- The menu writes the root-owned branch selection only after the installed menu and release ledger reflect the chosen commit. Option 13 then follows the candidate branch on that Master. Without an opt-in record, the menu follows the stable channel.
- The isolated menu regression covers the default channel, candidate pinning, a moved branch head, cancellation, failed apply, subsequent option 13 updates, repeated enrollment and invalid configuration. A live Master installation was **NOT TESTED**. See [existing-server operations](EXISTING-SERVER-OPERATIONS.md) for the bootstrap command.

## Stage 10 — quota block retries under load

- The quota worker could exhaust its per-run budget on new block and unblock decisions before retrying previously unacknowledged blocks. A busy cycle now reserves part of its existing budget for outstanding, still-valid block retries. Completed backends retain their acknowledgement and later retries recheck the account and stored result under the PostgreSQL row lock.
- The disposable PostgreSQL regression exercised the regular guarded worker with a budget of three actions. Six new quota candidates competed with a pending node block. The cycle processed two new blocks and retried the previously unacknowledged node. The already confirmed backend was left alone. The following cycle used all three slots for new blocks after the retry cleared. The node responses in this fixture were simulated.
- Delays while a node is unreachable and packet-level overshoot remain release gates. This change uses the existing node acknowledgement and enforcement paths.

## Stage 11 — verified node blocks and replacement

- The Master retries outstanding quota and explicitly persisted access blocks under its existing PostgreSQL policy and action budget. An OpenVPN listener or upgraded node must return a complete status snapshot without the target before the block is acknowledged. A node persists its deny marker before attempting to terminate a known client.
- The new authenticated node API verifies the instance and checks the issued certificate, profile and live session before writing a marker. A confirmed absence issues no kill or write. The Master records the current node instance with each acknowledgement and rechecks an absence after client inventory changes. A different boot or restored ACL directory invalidates previous acknowledgements even if the configured address is unchanged.
- Disconnected, upgraded and replacement nodes need the [existing node control upgrade](MASTER-WIREGUARD.md#existing-remote-openvpn-nodes) to provide verified responses. Existing legacy nodes on the same recorded endpoint retain their original contract. A detected replacement stays pending if it cannot verify presence. Delivery during a network partition and packet-level quota overshoot remain open release gates.

## Stage 12 — repeat upgrade on an enrolled Master

- The default-channel regression used temporary release and adoption records but read the host's actual `MENU_CHANNEL`. On an enrolled Master that selected the readiness branch while the fixture advertised the stable branch, stopping preflight before code installation.
- Both menu fixtures now use an isolated release directory and temporary runtime paths. With a readiness channel mounted at the production path in a disposable, offline container, the original test reproduced the failure and the corrected suite passed. No change to the Master or node runtime code is required for this fix.

## Stage 13 — pinned fresh installations

- Both online role installers support `--readiness COMMIT_SHA` on a fresh server. They require a clean checkout of that exact commit from the readiness channel and record the installed revision after local health checks. The Master initializes `CURRENT` and `MENU_CHANNEL` for option 13. The Node records `INSTALL_REVISION` after the authenticated node control health check.
- A candidate offline build embeds its update channel alongside the commit and checksums. The Master and Node install paths require matching bundle metadata when given a readiness pin. Offline resume retains the original commit. Candidate packages can be built as Actions artifacts without publishing the public Release.
- The isolated tests exercise both real installer entry functions with mocked service operations, revision mismatches, dirty source, health failure, and protection against rerunning over an installed candidate. Full fresh installs on separate VPS instances remain a separate runtime check.

## Stage 14 — public installation guide and offline candidates

The Master and Node guides use one candidate revision. The offline workflow builds and verifies the Ubuntu 22.04, 24.04 and 26.04 AMD64 installers and matching checksums on an exact `readiness-<short SHA>` tag. All three builds must pass before publishing the candidate. Each bundle is assembled from tracked files of the tagged commit. Stable releases retain their separate channel.

The tracked source excludes old instance exports, generated executables and fixed lab endpoints. Configure isolated test hosts with root-owned `0600` files under `/etc`: `surena-lab-hostname` contains the host's exact hostname, `surena-lab-node-ip` contains the isolated Node's IPv4 for Node tests, and `surena-lab-master-ip` contains the isolated Master's IPv4 for external probes. Existing Master lab tests keep `/etc/surena-isolated-test` bound to `/etc/machine-id`. External probe and Node capture test hosts use the separate `/etc/surena-isolated-client` file bound to their own machine ID. Provision these only in disposable test environments. Lab tests expecting earlier installed revisions still require their matching test state.

See the [installation guide](installation.md), [offline guide](OFFLINE-RELEASE.md) and [GitHub Releases](https://github.com/Net-spoof/SORENA-OVP-PANEL/releases) for built assets and their revisions. Offline dependency checks do not include a live test of a fresh installation on all target distributions.

## Release gates still open

- A hard quota shared across all tunnels and servers is not implemented. Measure distributed overshoot at multiple quota sizes and throughput rates before release.
- Verify real session replacement for all nine live pairs and simultaneous reconnects across independent Master and node instances.
- Exercise all delegated credit lifecycle operations concurrently, particularly ownership transfer and recovery with ledger history.
- Rehearse end-to-end backup, restore, failed upgrade, rollback, PostgreSQL service recovery, node replacement and scheduled log rotation on the intended service layout. Exercise native strongSwan XFRM independently of the userspace lab.
