#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


BACKUP_ROOT = Path("/opt/irangate/backups/v2")
DB_ENV_FILE = Path("/etc/irangate-db.env")
REPO_ROOT = Path("/root/IranGate-OV-Reza-sub-final")

NODE_EXPORT_PATH = "/backup/export"
NODE_EXPORT_TIMEOUT = 240
NODE_EXPORT_MAX_BYTES = 2 * 1024 * 1024 * 1024
NODE_EXPORT_RESPONSE_SKEW = 600
NODE_INDEX_FORMAT = "irangate-master-node-index-v1"
NODE_METADATA_FORMAT = "irangate-master-node-snapshot-v1"

# Historical append-only records are not required to restore clients,
# quotas, administrator limits, traffic baselines or node settings.
# Their *schemas* are still exported so the existing v2 restore continues
# to work. Operational counters remain in traffic_totals/traffic_sources.
COMPACT_EXCLUDED_TABLE_DATA = (
    "public.traffic_totals_audit",
    "public.enforcement_events",
    "public.active_sessions",
)


# State copied live outside the DB checkpoint. If any of it changes while
# the export runs, the archive could mix two panel generations (DB row
# without cert, token mismatch, node set drift). Fingerprint before the
# checkpoint and again after all copies; fail loudly so the operator
# retries instead of receiving a torn "exact clone".
MUTATION_SENSITIVE_PATHS = (
    Path("/opt/irangate/database/clients"),
    Path("/opt/irangate/database/settings.json"),
    Path("/opt/irangate/webpanel/nodes.json"),
    Path("/opt/irangate/webpanel/delegated_admins.json"),
    Path("/opt/irangate/webpanel/admin.json"),
    Path("/opt/irangate/webpanel/server.json"),
    Path("/opt/irangate/webpanel/subscriptions.json"),
    Path("/etc/openvpn/easy-rsa/pki/index.txt"),
    Path("/etc/openvpn/easy-rsa/pki/serial"),
    Path("/etc/openvpn/server/crl.pem"),
    Path("/etc/irangate/webpanel.env"),
)


# Volatile accounting/presence fields rewritten continuously by the usage
# tick, node sync and admin monitor on a live panel. They carry no identity
# or credential state: the authoritative usage totals live in the
# checkpointed PostgreSQL dump, so a change here cannot tear the clone.
# Everything else (quota, token, owner, nodes, active/status, PKI, ...)
# still fingerprints exactly.
VOLATILE_JSON_KEYS = frozenset({
    "bytes_received",
    "bytes_sent",
    "data_used_mb",
    "download",
    "upload",
    "traffic_used_bytes",
    "last_connection",
    "last_login",
    "last_update",
    "updated_at",
    "usage_snapshots",
    "enforcement_retry_at",
    "traffic_exceeded_at",
})


def _canonical_state(value):
    if isinstance(value, dict):
        return {
            key: _canonical_state(item)
            for key, item in value.items()
            if key not in VOLATILE_JSON_KEYS
        }
    if isinstance(value, list):
        return [_canonical_state(item) for item in value]
    return value


def _fingerprint_file(digest, item: Path) -> None:
    if item.suffix == ".json":
        try:
            state = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        if state is not None:
            digest.update(
                json.dumps(
                    _canonical_state(state),
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            )
            digest.update(b"\0")
            return
    with item.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    digest.update(b"\0")


def mutation_fingerprint(paths=MUTATION_SENSITIVE_PATHS) -> str:
    digest = hashlib.sha256()
    for base in paths:
        digest.update(str(base).encode() + b"\0")
        if base.is_dir() and not base.is_symlink():
            entries = sorted(
                (item for item in base.rglob("*") if item.is_file() and not item.is_symlink()),
                key=lambda item: item.relative_to(base).as_posix(),
            )
        elif base.is_file() and not base.is_symlink():
            entries = [base]
        else:
            digest.update(b"absent\0")
            continue
        for item in entries:
            digest.update(item.relative_to(base).as_posix().encode() if base.is_dir() else b"file")
            digest.update(b"\0")
            _fingerprint_file(digest, item)
    return digest.hexdigest()


def require_no_mutation(before: str, after: str) -> None:
    if before != after:
        raise RuntimeError(
            "panel state changed during backup export (client/admin/node/PKI "
            "mutation); archive would be torn, retry the backup"
        )


def backup_profile() -> str:
    profile = os.environ.get(
        "IRANGATE_BACKUP_PROFILE", "compact"
    ).strip().lower()

    if profile not in ("compact", "full"):
        raise RuntimeError(
            "IRANGATE_BACKUP_PROFILE must be compact or full"
        )

    return profile


TIMER_UNITS = [
    "irangate-node-usage-sync.timer",
    "irangate-pg-usage-tick.timer",
    "irangate-pg-enforcer.timer",
    "irangate-pg-sync-clients.timer",
]


SERVICE_UNITS = [
    "irangate-node-usage-sync.service",
    "irangate-pg-usage-tick.service",
    "irangate-pg-enforcer.service",
    "irangate-pg-sync-clients.service",
]


def log(message: str) -> None:
    print(
        f"[backup-v2] {message}",
        file=sys.stderr,
        flush=True,
    )


def read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)

        data[key.strip()] = (
            value.strip()
            .strip('"')
            .strip("'")
        )

    return data


def systemctl_is_active(unit: str) -> bool:
    result = subprocess.run(
        [
            "systemctl",
            "is-active",
            "--quiet",
            unit,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    return result.returncode == 0


def isolated_lab_identity(name):
    import stat

    path = Path("/etc/surena-lab-" + name)
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise RuntimeError("Invalid root-only lab identity file")
    value = path.read_text().strip()
    if not value:
        raise RuntimeError("Empty lab identity file")
    return value


def capture_uuid_lab_checkpoint(stage,cur):
    """Save both DB activation and node evidence in the same backup boundary."""
    marker=Path("/etc/surena-node-uuid-persistent-lab.json")
    cur.execute("SELECT to_regclass('public.surena_node_uuid_mode')")
    if cur.fetchone()[0] is None:
        if os.path.lexists(marker):
            raise RuntimeError("UUID marker without database mode")
        return False
    cur.execute("SELECT node_id,not_before,machine_id FROM public.surena_node_uuid_mode")
    modes=cur.fetchall()
    if not modes and not os.path.lexists(marker):return False
    if len(modes)!=1 or not marker.is_file() or marker.is_symlink() or marker.stat().st_uid!=0 or marker.stat().st_mode & 0o077:
        raise RuntimeError("Invalid UUID backup mode")
    node_id,epoch,machine=modes[0]
    mode=dict(node_id=node_id,not_before=epoch,machine_id=machine)
    if (node_id!="sweden-qa" or socket.gethostname()!=isolated_lab_identity("hostname") or
            Path("/etc/surena-isolated-test").read_text().strip()!=machine or
            Path("/etc/machine-id").read_text().strip()!=machine or
            json.loads(marker.read_text())!=mode):
        raise RuntimeError("UUID backup host or mode mismatch")
    nodes=load_node_records(Path("/opt/irangate/webpanel/nodes.json"))
    matches=[n for n in nodes if n.get("id")==node_id]
    if len(matches)!=1:raise RuntimeError("Missing UUID node")
    n=matches[0]
    if (n.get("agent_url")!="http://127.0.0.1:8091" or n.get("public_ip")!=isolated_lab_identity("node-ip")
            or not n.get("enabled") or n.get("is_local") or not n.get("token")):
        raise RuntimeError("UUID node identity changed")
    req=urllib.request.Request("http://127.0.0.1:5024/accounting/lab-journal-checkpoint",
            headers={"Authorization":"Bearer "+n["token"],"Cache-Control":"no-cache"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5) as response:
        raw=response.read(12*1024*1024+1)
    if len(raw)>12*1024*1024:raise RuntimeError("UUID journal response too large")
    obj=json.loads(raw)
    if (obj.get("success") is not True or obj.get("capture_only") is not True
            or obj.get("version")!=1 or obj.get("complete") is not True or not isinstance(obj.get("records"),list)
            or len(obj["records"])>4096):
        raise RuntimeError("Invalid UUID journal checkpoint")
    records=obj["records"]
    seen=set()
    # Independently match each main DB ACK in the activated generation
    # to the exported transaction's committed counter watermark.
    receipts={}
    for rec in records:
        token=rec.get("event_id")
        if not isinstance(token,str) or not re.fullmatch(r"[0-9a-f]{32}",token) or token in seen:
            raise RuntimeError("Invalid or duplicate UUID archive record")
        seen.add(token)
        for key in ("pending","receipt"):
            if key not in rec:continue
            data=rec[key];event=data["event"];start=data["start"];final=data["raw_final"]
            if (event["event_id"]!=token or start["token"]!=token or final["final_accounting_id"]!=token
                    or start.get("closed") is not True or final.get("connected") is not False
                    or final["client_name"]!=event["client_name"]
                    or (event["bytes_received"],event["bytes_sent"],event["total_bytes"]) !=
                       (final["current_received"],final["current_sent"],final["current_total"])
                    or any(type(event[k]) is not int or event[k]<0 for k in ("bytes_received","bytes_sent","total_bytes"))
                    or event["bytes_received"]+event["bytes_sent"]!=event["total_bytes"]):
                raise RuntimeError("UUID archive evidence mismatch")
            if key=="receipt" and data.get("kind")=="main-lab-ack-v1" and event["connected_since_time_t"]>=epoch:
                identity=[event["client_name"],event["connected_since_time_t"],event["real_address"],event["virtual_ip"]]
                fp="node-uuid-final:"+hashlib.sha256(json.dumps(identity,separators=(",",":")).encode()).hexdigest()
                receipts[node_id+"@v7-"+token]=(event["client_name"],fp,event["bytes_received"],event["bytes_sent"],event["total_bytes"],False)
        if "pending" not in rec and "receipt" not in rec:raise RuntimeError("Empty UUID evidence")
    if receipts:
        cur.execute("""SELECT source_id,client_name,session_fingerprint,rx_bytes,tx_bytes,total_bytes,connected
            FROM public.traffic_sources WHERE source_id=ANY(%s)""",(sorted(receipts),))
        found={r[0]:r[1:] for r in cur.fetchall()}
        if found!=receipts:raise RuntimeError("UUID ACK missing from exported database snapshot")
    target=stage/"config/node-uuid-lab"
    target.mkdir(parents=True,mode=0o700)
    for name,value in (("mode.json",mode),("journal.json",obj)):
        path=target/name;path.write_text(json.dumps(value,separators=(",",":")))
        path.chmod(0o600)
    log("UUID_NODE_JOURNAL_CHECKPOINT records="+str(len(records))+" committed_receipts="+str(len(receipts)))
    return True


@contextmanager
def live_accounting_checkpoint(stage,
        tick_lock_path=Path("/run/lock/irangate-pg-usage-tick.lock"),
        wg_state=Path("/etc/irangate/wireguard-master.json"),
        wg_lock_path=Path("/run/lock/irangate-wireguard.lock")):
    """Export a stable DB view and durable counters without stopping services.

    The usage tick's filesystem lock excludes concurrent counter commits
    only during the small checkpoint. PostgreSQL MVCC keeps the exported
    snapshot stable while normal ticks/enforcement continue during pg_dump,
    remote downloads and compression.
    """
    import psycopg2
    db=read_env_file(DB_ENV_FILE)
    # No systemctl stop/restart: the WG unit BindsTo the accounting timer.
    if systemctl_is_active("irangate-wireguard.service") or Path("/var/lib/surena-openvpn-accounting/enabled").is_file():
        subprocess.run(["systemctl","start","irangate-pg-usage-tick.service"],check=True,timeout=60)
    with psycopg2.connect(db["IRANGATE_DB_DSN"],connect_timeout=5) as conn:
        conn.set_session(isolation_level="REPEATABLE READ",readonly=True)
        with tick_lock_path.open("a") as lock:
            deadline=time.monotonic()+15
            while True:
                try:
                    fcntl.flock(lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic()>=deadline:
                        raise RuntimeError("Accounting checkpoint busy; retry backup")
                    time.sleep(.1)
            try:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout='5s'")
                    cur.execute("SELECT pg_export_snapshot()")
                    snapshot=cur.fetchone()[0]
                    capture_uuid_lab_checkpoint(stage,cur)
                if wg_state.is_file():
                    with wg_lock_path.open("a") as wg_lock:
                        # Refuse contention rather than holding the tick lock
                        # while waiting on a long configuration operation.
                        fcntl.flock(wg_lock.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                        dst=stage/"config/wireguard-master.json"
                        copy_optional(wg_state,dst)
                        dst.chmod(0o600)
                # The final journal is copied before acknowledging any more
                # events; the snapshot may include an event already committed
                # but not yet removed. Its stable token makes replay safe.
                final_present=copy_final_accounting_spool(stage)
                copy_ikev2_final_spool(stage)
                traffic_present=copy_traffic_state(stage)
            finally:
                fcntl.flock(lock.fileno(),fcntl.LOCK_UN)
        yield snapshot,final_present,traffic_present


def copy_optional(
    src: Path,
    dst: Path,
) -> bool:

    if not src.exists() and not src.is_symlink():
        return False

    dst.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    if src.is_dir() and not src.is_symlink():
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            dirs_exist_ok=True,
        )

    else:
        if dst.exists() or dst.is_symlink():
            dst.unlink()

        if src.is_symlink():
            os.symlink(
                os.readlink(src),
                dst,
            )
        else:
            shutil.copy2(
                src,
                dst,
            )

    return True


# IRANGATE_BACKUP_SINGLE_PASS_V1
# IRANGATE_BACKUP_EXCLUDE_OPENVPN_LOGS_V2
def copy_openvpn_state(stage: Path) -> bool:
    src = Path("/etc/openvpn")
    dst = stage / "openvpn"

    if not src.is_dir():
        return False

    def ignore_transient(
        directory,
        names,
    ):
        directory_path = Path(directory)
        ignored = set()

        for name in names:
            candidate = directory_path / name

            try:
                relative = candidate.relative_to(src)
            except ValueError:
                continue

            parts = relative.parts
            lowered = name.lower()

            # Runtime logs/status are not required for restore.
            if parts and parts[0] == "logs":
                ignored.add(name)
                continue

            if (
                lowered == "openvpn-status.log"
                or lowered.endswith(".log")
                or ".log." in lowered
                or lowered.endswith(".pid")
                or lowered.endswith(".tmp")
            ):
                ignored.add(name)

        return ignored

    shutil.copytree(
        src,
        dst,
        symlinks=True,
        dirs_exist_ok=True,
        ignore=ignore_transient,
    )

    log(
        "excluded OpenVPN logs/status files from backup"
    )

    return True


def copy_traffic_state(stage: Path) -> bool:
    src = Path("/opt/irangate/traffic")
    dst = stage / "runtime" / "traffic"
    dst.mkdir(parents=True, exist_ok=True)

    # Sufficient state to resume accounting/enforcement.
    # Daily, minute and monthly history/cache trees are excluded.
    state_defaults = {
        "cumulative_totals.json": "{}",
        "current_stats.json": "[]",
        "node_usage_state.json": "{}",
        "node_current_stats.json": "{}",
        "global_usage_totals.json": "{}",
        "usage_state.json": "{}",
        "sessions_state.json": "{}",
        # IRANGATE_OPENVPN_PORT_LOCATION_BACKUP_STAGE6B
        "openvpn_multiport_state.json": "{}",
        "ikev2_current_stats.json": "[]",
        "ikev2_last_seen.json": "{}",
    }
    # These files describe completed accounting migrations, not live counters.
    # Preserve only markers that genuinely exist in the source installation.
    (dst/"accounting-markers-present.json").write_text("{}")
    for version in range(2,7):
        name = f"pg_usage_accounting_v{version}.marker"
        if (src/name).is_file() and not (src/name).is_symlink():
            shutil.copy2(src/name,dst/name)

    copied = False

    for name, default in state_defaults.items():
        source = src / name
        target = dst / name

        if source.is_file() and not source.is_symlink():
            shutil.copy2(source, target)
            copied = True
        else:
            target.write_text(
                default,
                encoding="utf-8",
            )
            copied = True

    if src.is_dir():
        excluded_entries = sum(
            1
            for path in src.iterdir()
            if path.name not in state_defaults
        )

        if excluded_entries:
            log(
                "excluded nonessential traffic history/cache "
                f"entries: {excluded_entries}"
            )

    return copied


def write_extras_checksums(root: Path) -> None:
    checksum_file = root / "SHA256SUMS"

    files = sorted(
        (
            path
            for path in root.rglob("*")
            if (
                path != checksum_file
                and path.is_file()
                and not path.is_symlink()
            )
        ),
        key=lambda path: (
            path.relative_to(root).as_posix()
        ),
    )

    with checksum_file.open(
        "w",
        encoding="utf-8",
    ) as handle:
        for path in files:
            relative = (
                "./"
                + path.relative_to(root).as_posix()
            )

            handle.write(
                f"{sha256_file(path)}  {relative}\n"
            )

    checksum_file.chmod(0o600)


def copy_final_accounting_spool(stage):
    # Only unacknowledged finals are needed on a restored server. All live
    # OpenVPN sessions are terminated during restore and get new start IDs.
    import irangate_local_snapshot as journal
    source = journal.FINAL_SPOOL
    if not (source/"enabled").is_file():
        return False
    target = stage/"config/openvpn-final-accounting"
    target.mkdir(parents=True,mode=0o700)
    for name in ("starts","finals"):
        (target/name).mkdir(mode=0o700)
    shutil.copy2(source/"enabled",target/"enabled")
    shutil.copy2(source/"listener-map.json",target/"listener-map.json")
    with journal.journal_lock(blocking=False):
        deadline=time.monotonic()+4
        pending=sorted((source/"finals").glob("*.json"))
        if len(pending)>2048:
            raise RuntimeError("OpenVPN final journal backlog too large for online backup")
        events=journal.final_events(paths=pending)
        if len(events)!=len(pending):
            raise RuntimeError("Pending OpenVPN accounting events could not be validated")
        for path,row in events:
            if time.monotonic()>deadline:
                raise RuntimeError("OpenVPN journal checkpoint exceeded 4 seconds; retry backup")
            start=journal.tracked_start_path(row)
            if start is None:
                raise RuntimeError("OpenVPN final event has no matching start")
            shutil.copy2(start,target/"starts"/start.name)
            shutil.copy2(path,target/"finals"/path.name)
    return True


def copy_ikev2_final_spool(stage, runtime=Path("/opt/irangate/ikev2")):
    source = runtime / "finals"
    if not source.is_dir():
        return
    with (runtime / "stats_state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        paths = sorted(source.glob("*.json"))
        if len(paths) > 2048:
            raise RuntimeError("IKEv2 final journal backlog too large for online backup")
        target = stage / "config/ikev2-final-accounting"
        target.mkdir(parents=True, mode=0o700)
        for path in paths:
            if (path.is_symlink() or not path.is_file() or path.stat().st_size > 8192
                    or not re.fullmatch(r"[a-f0-9]{64}\.json", path.name)
                    or sha256_file(path) != path.stem):
                raise RuntimeError("Invalid pending IKEv2 accounting event")
            shutil.copy2(path, target / path.name)


def copy_quarantine_evidence(stage, source=None):
    """Copy immutable, non-billable evidence outside the live tick lock."""
    import irangate_local_snapshot as journal
    source=(source or journal.FINAL_SPOOL)/"starts"
    target=stage/"config/openvpn-final-accounting/starts"
    if not source.is_dir() or not target.is_dir():
        return
    for path in source.iterdir():
        if path.name!="unmatched-overflow.state" and not re.fullmatch(r"unmatched-[0-9a-f]{32}\.event",path.name):
            continue
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Unsafe OpenVPN quarantine evidence entry")
        if path.stat().st_size>65536:
            raise RuntimeError("Oversized OpenVPN quarantine evidence entry")
        # Atomic publication makes each source complete, even while new
        # events are added. Manual removal must be coordinated with backup.
        shutil.copy2(path,target/path.name)
        (target/path.name).chmod(0o600)


def copy_runtime_extras(stage: Path) -> int:
    root = stage / "extras" / "runtime"
    root.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    sources = (
        "/etc/swanctl/conf.d/irangate-ikev2-mschapv2.conf",
        # Derived EAP credentials are regenerated from canonical users.tsv.
        "/etc/swanctl/private/irangate-ca-key.pem",
        "/etc/swanctl/private/irangate-server-key.pem",
        "/etc/swanctl/x509ca/irangate-ca-cert.pem",
        "/etc/swanctl/x509/irangate-server-cert.pem",
        "/etc/sysctl.d/99-irangate-ikev2.conf",
        # Canonical IKEv2 store is snapshotted under its mutation lock below.
        "/opt/irangate/traffic/ikev2_current_stats.json",
        "/opt/irangate/traffic/ikev2_last_seen.json",
        "/opt/irangate/traffic/global_usage_totals.json",
        "/opt/irangate/webpanel/server.json",
        "/usr/local/sbin/irangate-ikev2",
        "/usr/local/sbin/irangate-ikev2-stats-snapshot",
        "/usr/local/sbin/irangate-ikev2-firewall.sh",
        "/etc/systemd/system/irangate-ikev2-firewall.service",
        "/etc/systemd/system/irangate-ikev2-stats.service",
        "/etc/systemd/system/irangate-ikev2-stats.timer",
        "/opt/irangate/routing",
        "/etc/sing-box/irangate-routing.json",
        "/usr/local/bin/irangate-routing",
        "/usr/local/sbin/irangate-openvpn-port-locations",
        "/etc/systemd/system/irangate-routing.service",
        "/etc/systemd/system/irangate-routing-rules.service",
        "/etc/systemd/system/irangate-openvpn-port-locations.service",
        "/opt/irangate/panel-proxy.env",
        "/etc/systemd/system/irangate-webpanel.service.d/proxy.conf",
    )

    copied = 0

    # Use the SAME flock as irangate-ikev2 mutations to ensure that the
    # canonical credential store cannot rotate while it is copied.
    canonical = Path("/opt/irangate/ikev2/users.tsv")
    conn = Path("/etc/swanctl/conf.d/irangate-ikev2-mschapv2.conf")
    runtime_guard = Path("/usr/local/sbin/irangate-ikev2-backup-guard")
    if conn.is_file() or canonical.is_file():
        if not runtime_guard.is_file():
            raise RuntimeError("IKEv2 backup guard not installed; refusing unsafe export")
        lock = canonical.parent / ".credentials.lock"
        with lock.open("a") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            checked = subprocess.run(
                [sys.executable, str(runtime_guard), "--live"],
                capture_output=True, text=True, check=False,
            )
            if checked.returncode != 0:
                raise RuntimeError("IKEv2 live credential parity check failed; backup aborted")
            shutil.copytree(canonical.parent, root / "opt/irangate/ikev2", symlinks=True,
                            dirs_exist_ok=True, ignore=shutil.ignore_patterns("finals", "stats_state.json.tmp"))
            copied += 1
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    for raw_source in sources:
        source = Path(raw_source)
        destination = (
            root
            / raw_source.lstrip("/")
        )

        if copy_optional(source, destination):
            copied += 1

    if conn.is_file() or canonical.is_file():
        checked = subprocess.run(
            [sys.executable, str(runtime_guard), "--snapshot", str(root)],
            capture_output=True, text=True, check=False,
        )
        if checked.returncode != 0:
            raise RuntimeError("IKEv2 archived credential consistency check failed")

    manifest = root / "MANIFEST.txt"
    manifest.write_text(
        "created_at="
        + datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        + "\n"
        + "hostname="
        + socket.gethostname()
        + "\n"
        + "contains=ikev2\n"
        + "contains=outbound-routing\n"
        + "contains=openvpn-port-locations\n"
        + "contains=panel-proxy\n"
        + "integrity=sha256\n",
        encoding="utf-8",
    )
    manifest.chmod(0o600)

    sensitive_files = (
        root / "opt/irangate/ikev2/users.tsv",
        root / "etc/swanctl/private/irangate-ca-key.pem",
        root / "etc/swanctl/private/irangate-server-key.pem",
    )

    for path in sensitive_files:
        if path.is_file():
            path.chmod(0o600)

    write_extras_checksums(root)

    log(
        "integrated runtime extras into single-pass archive "
        f"({copied} source items)"
    )

    return copied



def load_node_records(path: Path) -> list[dict]:
    data = json.loads(
        path.read_text(encoding="utf-8")
    )

    if isinstance(data, dict):
        nodes = data.get("nodes", [])
    elif isinstance(data, list):
        nodes = data
    else:
        raise RuntimeError(
            "invalid nodes JSON structure"
        )

    if not isinstance(nodes, list):
        raise RuntimeError(
            "invalid nodes list"
        )

    result: list[dict] = []

    for item in nodes:
        if isinstance(item, dict):
            result.append(item)

    return result


def safe_node_directory(node_id: str) -> str:
    value = re.sub(
        r"[^A-Za-z0-9_.-]+",
        "_",
        str(node_id or "").strip(),
    ).strip("._-")

    if not value:
        raise RuntimeError(
            "node id cannot be converted to a safe directory"
        )

    return value


def node_hmac(
    token: str,
    message: str,
) -> str:
    return hmac.new(
        token.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def normalized_agent_url(value: str) -> str:
    raw = str(value or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(raw)

    if parsed.scheme not in {"http", "https"}:
        raise RuntimeError(
            "node agent URL must use http or https"
        )

    if not parsed.hostname:
        raise RuntimeError(
            "node agent URL is missing a hostname"
        )

    if parsed.query or parsed.fragment:
        raise RuntimeError(
            "node agent URL cannot contain query or fragment"
        )

    base_path = parsed.path.rstrip("/")

    return urllib.parse.urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            base_path,
            "",
            "",
        )
    )


def download_node_snapshot(
    node: dict,
    destination: Path,
) -> dict:
    node_id = str(node.get("id") or "").strip()
    token = str(node.get("token") or "").strip()
    agent_url = normalized_agent_url(
        str(node.get("agent_url") or "")
    )

    if not node_id:
        raise RuntimeError("node id is missing")

    if len(token) < 16:
        raise RuntimeError(
            f"node {node_id} token is missing or too short"
        )

    request_timestamp = int(time.time())
    request_signature = node_hmac(
        token,
        f"GET\n{NODE_EXPORT_PATH}\n"
        f"{request_timestamp}\n",
    )

    request = urllib.request.Request(
        agent_url + NODE_EXPORT_PATH,
        method="GET",
        headers={
            "X-IranGate-Timestamp": str(
                request_timestamp
            ),
            "X-IranGate-Signature": (
                request_signature
            ),
            "User-Agent": (
                "IranGate-Master-Backup-v2"
            ),
        },
    )

    temp_path = destination.with_name(
        destination.name + ".part"
    )

    temp_path.parent.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    digest = hashlib.sha256()
    total = 0

    try:
        with urllib.request.urlopen(
            request,
            timeout=NODE_EXPORT_TIMEOUT,
        ) as response:
            if response.status != 200:
                raise RuntimeError(
                    "node export returned HTTP "
                    + str(response.status)
                )

            expected_sha = str(
                response.headers.get(
                    "X-IranGate-Content-SHA256",
                    "",
                )
            ).strip().lower()

            response_timestamp_raw = str(
                response.headers.get(
                    "X-IranGate-Response-Timestamp",
                    "",
                )
            ).strip()

            response_signature = str(
                response.headers.get(
                    "X-IranGate-Response-Signature",
                    "",
                )
            ).strip().lower()

            try:
                response_timestamp = int(
                    response_timestamp_raw
                )
            except Exception as exc:
                raise RuntimeError(
                    "node export response timestamp is invalid"
                ) from exc

            if (
                abs(int(time.time()) - response_timestamp)
                > NODE_EXPORT_RESPONSE_SKEW
            ):
                raise RuntimeError(
                    "node export response timestamp is stale"
                )

            with temp_path.open("wb") as handle:
                while True:
                    chunk = response.read(
                        1024 * 1024
                    )

                    if not chunk:
                        break

                    total += len(chunk)

                    if total > NODE_EXPORT_MAX_BYTES:
                        raise RuntimeError(
                            "node snapshot exceeds maximum size"
                        )

                    digest.update(chunk)
                    handle.write(chunk)

        actual_sha = digest.hexdigest()

        if not expected_sha:
            raise RuntimeError(
                "node export response checksum is missing"
            )

        if not hmac.compare_digest(
            actual_sha,
            expected_sha,
        ):
            raise RuntimeError(
                "node export response checksum mismatch"
            )

        expected_response_signature = node_hmac(
            token,
            f"RESPONSE\n{NODE_EXPORT_PATH}\n"
            f"{response_timestamp}\n{actual_sha}",
        )

        if not hmac.compare_digest(
            response_signature,
            expected_response_signature,
        ):
            raise RuntimeError(
                "node export response HMAC mismatch"
            )

        if total == 0:
            raise RuntimeError(
                "node export returned an empty snapshot"
            )

        temp_path.chmod(0o600)
        temp_path.replace(destination)
        destination.chmod(0o600)

        return {
            "snapshot_sha256": actual_sha,
            "snapshot_size": total,
            "response_timestamp": (
                response_timestamp
            ),
        }

    except urllib.error.HTTPError as exc:
        body = exc.read(2048).decode(
            "utf-8",
            errors="replace",
        ).strip()

        raise RuntimeError(
            f"node export HTTP {exc.code}: {body}"
        ) from exc

    except urllib.error.URLError as exc:
        raise RuntimeError(
            "node export network failure: "
            + str(exc.reason)
        ) from exc

    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def export_remote_node_snapshots(
    stage: Path,
) -> dict:
    nodes_path = Path(
        "/opt/irangate/webpanel/nodes.json"
    )
    nodes = load_node_records(nodes_path)
    nodes_root = stage / "nodes"
    nodes_root.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    allow_partial = (
        os.environ.get(
            "IRANGATE_NODE_BACKUP_ALLOW_PARTIAL",
            "0",
        ).strip()
        == "1"
    )

    index: dict = {
        "format": NODE_INDEX_FORMAT,
        "index_version": 1,
        "created_at": (
            datetime.now(timezone.utc).isoformat()
        ),
        "strict": not allow_partial,
        "nodes": [],
    }

    failures: list[str] = []
    captured = 0
    remote_enabled = 0
    seen_directories: set[str] = set()

    for node in nodes:
        node_id = str(node.get("id") or "").strip()
        entry = {
            "id": node_id,
            "name": str(node.get("name") or ""),
            "location": str(
                node.get("location") or ""
            ),
            "enabled": bool(
                node.get("enabled", True)
            ),
            "is_local": bool(
                node.get("is_local", False)
            ),
            "public_ip": str(
                node.get("public_ip") or ""
            ),
            "agent_url": str(
                node.get("agent_url") or ""
            ),
        }

        if not node_id:
            entry["status"] = "failed"
            entry["error"] = "node id is missing"
            failures.append("unnamed node: node id missing")
            index["nodes"].append(entry)
            continue

        if not entry["enabled"]:
            entry["status"] = "skipped-disabled"
            index["nodes"].append(entry)
            continue

        if (
            entry["is_local"]
            or entry["agent_url"] == "local"
        ):
            entry["status"] = (
                "local-covered-by-master"
            )
            index["nodes"].append(entry)
            continue

        remote_enabled += 1

        try:
            directory = safe_node_directory(node_id)

            if directory in seen_directories:
                raise RuntimeError(
                    "duplicate safe node directory: "
                    + directory
                )

            seen_directories.add(directory)
            node_root = nodes_root / directory
            node_root.mkdir(
                parents=True,
                exist_ok=False,
                mode=0o700,
            )

            snapshot_path = (
                node_root
                / "snapshot.tar.gz.enc"
            )

            transfer = download_node_snapshot(
                node,
                snapshot_path,
            )

            metadata = {
                "format": NODE_METADATA_FORMAT,
                "metadata_version": 1,
                "node_id": node_id,
                "node_directory": directory,
                "node_name": entry["name"],
                "node_location": entry["location"],
                "source_agent_url": (
                    entry["agent_url"]
                ),
                "source_public_ip": (
                    entry["public_ip"]
                ),
                "captured_at": (
                    datetime.now(timezone.utc)
                    .isoformat()
                ),
                **transfer,
                "token_included": False,
                "snapshot_encrypted": True,
            }

            metadata_path = (
                node_root / "metadata.json"
            )
            metadata_path.write_text(
                json.dumps(
                    metadata,
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            metadata_path.chmod(0o600)

            entry.update(
                {
                    "status": "captured",
                    "directory": directory,
                    **transfer,
                }
            )
            captured += 1

            log(
                "captured node snapshot: "
                + node_id
                + " ("
                + str(transfer["snapshot_size"])
                + " bytes)"
            )

        except Exception as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            failures.append(
                node_id + ": " + str(exc)
            )

        index["nodes"].append(entry)

    index["summary"] = {
        "configured": len(nodes),
        "remote_enabled": remote_enabled,
        "captured": captured,
        "failed": len(failures),
    }

    index_path = nodes_root / "index.json"
    index_path.write_text(
        json.dumps(
            index,
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    index_path.chmod(0o600)

    if failures and not allow_partial:
        raise RuntimeError(
            "remote node snapshot backup failed: "
            + " | ".join(failures)
        )

    if failures:
        log(
            "warning: partial node snapshot backup: "
            + " | ".join(failures)
        )

    return index["summary"]

def run_pg_dump(stage: Path, snapshot: str | None = None) -> None:
    db = read_env_file(DB_ENV_FILE)

    required = [
        "IRANGATE_DB_HOST",
        "IRANGATE_DB_PORT",
        "IRANGATE_DB_NAME",
        "IRANGATE_DB_USER",
        "IRANGATE_DB_PASSWORD",
    ]

    missing = [
        key
        for key in required
        if not db.get(key)
    ]

    if missing:
        raise RuntimeError(
            "missing database settings: "
            + ", ".join(missing)
        )

    dump_path = (
        stage
        / "postgres"
        / "irangate.dump"
    )

    dump_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    env = os.environ.copy()

    env["PGPASSWORD"] = (
        db["IRANGATE_DB_PASSWORD"]
    )

    command = [
        "pg_dump",
        "-Fc",
        "--no-owner",
        "--no-acl",
        "-h",
        db["IRANGATE_DB_HOST"],
        "-p",
        db["IRANGATE_DB_PORT"],
        "-U",
        db["IRANGATE_DB_USER"],
        "-d",
        db["IRANGATE_DB_NAME"],
        "-f",
        str(dump_path),
    ]

    if snapshot:
        command.extend(["--snapshot",snapshot])
    # Keep all essential PostgreSQL client/accounting state. Omit only
    # historical audit/events and ephemeral sessions in compact mode.
    # --exclude-table-data retains the table definitions for v2 restore.
    if backup_profile() == "compact":
        command.extend(
            "--exclude-table-data=" + table
            for table in COMPACT_EXCLUDED_TABLE_DATA
        )
        log(
            "creating compact PostgreSQL dump "
            "(clients, quotas, usage totals and baselines retained; "
            "audit/event/session history omitted)"
        )
    else:
        log("creating full PostgreSQL dump with history")


    result = subprocess.run(
        command,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "pg_dump failed: "
            + result.stderr.strip()
        )

    if (
        not dump_path.is_file()
        or dump_path.stat().st_size == 0
    ):
        raise RuntimeError(
            "pg_dump produced an empty dump"
        )


def current_git_commit() -> str:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(REPO_ROOT),
            "rev-parse",
            "HEAD",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )

    value = result.stdout.strip()

    if result.returncode == 0 and value:
        return value

    return "unknown"


def write_manifest(
    stage: Path,
    components: list[str],
    node_snapshot_summary: dict | None = None,
) -> None:

    manifest = {
        "format": "irangate-backup-v2",
        "backup_version": 2,
        "schema_version": "postgres-v1",
        "created_at": (
            datetime.now(timezone.utc)
            .isoformat()
        ),
        "source_hostname": socket.gethostname(),
        "source_commit": current_git_commit(),
        "backup_profile": backup_profile(),
        "components": sorted(set(components) | {"exact-clone-state"}),
        "exact_clone": True,
        "exact_clone_identity_preserved": True,
        "migration_notes": {
            "postgres_dump_format": "custom",
            "database_credentials_included": False,
            "traffic_daily_history_included": False,
            "subscription_tokens_preserved": True,
            "ikev2_password_source": "extras/runtime/opt/irangate/ikev2/users.tsv",
            "ikev2_eap_secrets_generated_on_restore": True,
            "openvpn_private_key_material_included": True,
            "remote_node_snapshots_included": (
                "node-snapshots" in components
            ),
            "database_history_included": (
                backup_profile() == "full"
            ),
        },
        "node_snapshot_summary": (
            node_snapshot_summary or {}
        ),
    }

    path = stage / "manifest.json"

    path.write_text(
        json.dumps(
            manifest,
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )

    path.chmod(0o600)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as handle:
        for chunk in iter(
            lambda: handle.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def write_checksums(stage: Path) -> None:
    checksum_file = stage / "SHA256SUMS"

    files: list[Path] = []

    for path in stage.rglob("*"):
        if path == checksum_file:
            continue

        if (
            path.is_file()
            and not path.is_symlink()
        ):
            files.append(path)

    files.sort(
        key=lambda path: (
            path.relative_to(stage).as_posix()
        )
    )

    with checksum_file.open("w") as handle:
        for path in files:
            rel = (
                path.relative_to(stage)
                .as_posix()
            )

            handle.write(
                f"{sha256_file(path)}  {rel}\n"
            )

    checksum_file.chmod(0o600)


def create_archive(
    stage: Path,
    archive_path: Path,
) -> None:

    archive_path.parent.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    with tarfile.open(
        archive_path,
        "w:gz",
        format=tarfile.PAX_FORMAT,
        compresslevel=3,
    ) as archive:

        for child in sorted(
            stage.iterdir(),
            key=lambda path: path.name,
        ):
            archive.add(
                child,
                arcname=child.name,
                recursive=True,
            )

    archive_path.chmod(0o600)



def ensure_runtime_state_files() -> None:
    defaults = [
        (
            Path(
                "/opt/irangate/webpanel/nodes.json"
            ),
            {
                "nodes": [],
            },
            0o600,
        ),
        (
            Path(
                "/opt/irangate/traffic/"
                "cumulative_totals.json"
            ),
            [],
            0o644,
        ),
    ]

    for path, default_value, mode in defaults:
        path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        if (
            not path.is_file()
            or path.stat().st_size == 0
        ):
            path.write_text(
                json.dumps(
                    default_value,
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            path.chmod(mode)

        try:
            with path.open(
                "r",
                encoding="utf-8",
            ) as handle:
                json.load(handle)

        except Exception as exc:
            raise RuntimeError(
                "invalid runtime JSON state: "
                + str(path)
                + ": "
                + str(exc)
            ) from exc



def main() -> int:
    ensure_runtime_state_files()
    BACKUP_ROOT.mkdir(
        parents=True,
        exist_ok=True,
        mode=0o700,
    )

    os.chmod(
        BACKUP_ROOT,
        0o700,
    )

    timestamp = (
        datetime.now(timezone.utc)
        .strftime("%Y%m%dT%H%M%S%fZ")
    )

    # Only the encrypted coordinator may request a raw export. Its unique
    # root-only temporary directory is removed on every normal exit/error.
    raw_dir = Path(os.environ.get("SURENA_RAW_EXPORT_DIR", ""))
    if (raw_dir.parent != BACKUP_ROOT or not raw_dir.name.startswith(".raw-export-")
            or raw_dir.is_symlink() or not raw_dir.is_dir()
            or raw_dir.stat().st_uid != 0 or raw_dir.stat().st_mode & 0o077):
        raise RuntimeError("Use the encrypted irangate-backup-v2-export command")
    archive_path = raw_dir / f"irangate-backup-v2-{timestamp}.tar.gz"

    components: list[str] = []

    with tempfile.TemporaryDirectory(
        prefix="payload-", dir=raw_dir,
    ) as temp_dir:

        stage = (
            Path(temp_dir)
            / "payload"
        )

        stage.mkdir(
            parents=True,
            exist_ok=True,
        )

        mutation_before = mutation_fingerprint()
        with live_accounting_checkpoint(stage) as (snapshot,final_present,traffic_present):
            run_pg_dump(stage,snapshot)
        components.append("postgres")
        if (stage/"config/node-uuid-lab").is_dir():
            components.append("node-uuid-lab-checkpoint")
        if final_present:
            copy_quarantine_evidence(stage)
            components.append("openvpn-final-accounting")
        if (stage/"config/ikev2-final-accounting").is_dir():
            components.append("ikev2-final-accounting")
        if traffic_present:
            components.append("traffic-state")

        # All subsequent work is outside the database snapshot and tick lock.

        if copy_optional(
            Path(
                "/opt/irangate/database/clients"
            ),
            (
                stage
                / "runtime"
                / "database"
                / "clients"
            ),
        ):
            components.append(
                "client-json"
            )

        for name in (
            "settings.json",
            "cron.json",
        ):
            copy_optional(
                (
                    Path(
                        "/opt/irangate/database"
                    )
                    / name
                ),
                (
                    stage
                    / "runtime"
                    / "database"
                    / name
                ),
            )

        webpanel_dst = (
            stage
            / "runtime"
            / "webpanel"
        )

        for name in (
            "nodes.json",
            "admin.json",
            "delegated_admins.json",
            "telegram.json",
            # Keep the Telegram notification credentials and backup
            # schedule together with the rest of the panel state.
            "telegram_config.json",
            "telegram_backup_schedule.json",
            "notification_settings.json",
            "data_limits.json",
            "backup_schedule.json",
            "server.json",
            "subscriptions.json",
            "users.json",
            "roles.json",
        ):
            copy_optional(
                (
                    Path(
                        "/opt/irangate/webpanel"
                    )
                    / name
                ),
                webpanel_dst / name,
            )

        copy_optional(
            Path(
                "/opt/irangate/webpanel/templates"
            ),
            webpanel_dst / "templates",
        )
        # Exact-clone state that used to be omitted: device inventory,
        # analytics history and automation rules are part of the panel the
        # operator expects to see after moving servers.
        for name in ("analytics", "autoactions", "devices"):
            copy_optional(
                Path("/opt/irangate/webpanel") / name,
                webpanel_dst / name,
            )

        components.append(
            "webpanel-runtime"
        )

        copy_optional(
            Path(
                "/opt/irangate/server_config.json"
            ),
            (
                stage
                / "runtime"
                / "server_config.json"
            ),
        )

        copy_optional(
            Path(
                "/opt/irangate/logs/revocations.json"
            ),
            (
                stage
                / "runtime"
                / "logs"
                / "revocations.json"
            ),
        )

        copy_optional(
            Path(
                "/opt/irangate/clients"
            ),
            (
                stage
                / "runtime"
                / "generated-clients"
            ),
        )

        copy_optional(
            Path(
                "/etc/irangate/traffic_config.json"
            ),
            (
                stage
                / "config"
                / "traffic_config.json"
            ),
        )

        copy_optional(
            Path(
                "/etc/irangate/webpanel.env"
            ),
            (
                stage
                / "config"
                / "webpanel.env"
            ),
        )

        components.append(
            "panel-config"
        )

        if copy_openvpn_state(stage):
            components.append(
                "openvpn-runtime-pki"
            )

        node_snapshot_summary = (
            export_remote_node_snapshots(stage)
        )
        if (stage/"config/node-uuid-lab").is_dir():
            index=json.loads((stage/"nodes/index.json").read_text())
            if not any(n.get("id")=="sweden-qa" and n.get("status")=="captured" for n in index["nodes"]):
                raise RuntimeError("UUID node configuration snapshot missing")
        components.append(
            "node-snapshots"
        )

        # Validate the checkpointed credentials against copied metadata.
        # A concurrent credential change fails export instead of producing
        # an archive that cannot safely be restored.
        dst = stage / "config/wireguard-master.json"
        selected_wg = any(json.loads(path.read_text()).get("wireguard_enabled") is True for path in (stage / "runtime/database/clients").glob("*.json"))
        if selected_wg and not dst.is_file():
            raise RuntimeError("WireGuard users exist but the credential store is missing")
        if dst.is_file():
            wg=json.loads(dst.read_text())
            for client_path in (stage / "runtime/database/clients").glob("*.json"):
                client=json.loads(client_path.read_text())
                if client.get("wireguard_enabled") is True:
                    stores=[wg] if client.get("wireguard_primary",True) else []
                    stores.extend(wg.get("locations",{}).get(ident,{}) for ident in client.get("wireguard_locations") or [])
                    if not stores or any(store.get("peers",{}).get(client_path.stem,{}).get("id")!=client.get("wireguard_credential_id") for store in stores):
                        raise RuntimeError("WireGuard credential/metadata mismatch; retry backup")
            components.append("master-wireguard")
        copy_runtime_extras(stage)
        components.append(
            "runtime-extras"
        )
        require_no_mutation(mutation_before, mutation_fingerprint())

        write_manifest(
            stage,
            components,
            node_snapshot_summary,
        )

        write_checksums(stage)

        create_archive(
            stage,
            archive_path,
        )

    print(str(archive_path))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
