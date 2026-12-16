#!/usr/bin/env python3
import json
import hashlib
import fcntl
import ipaddress
import sys
import os
import re
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta

OUT = Path("/opt/irangate/traffic/ikev2_current_stats.json")
STATE = Path("/opt/irangate/ikev2/stats_state.json")
HISTORY = Path("/opt/irangate/traffic/ikev2_last_seen.json")
USERS = Path("/opt/irangate/ikev2/users.tsv")
CONNECTION = "irangate-ikev2-mschapv2"
USERNAME = re.compile(r"[A-Za-z0-9._-]{3,64}")

def now():
    return datetime.now(timezone.utc)

def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")

def load_state():
    try:
        data = json.loads(STATE.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("sessions", {}), dict):
        raise ValueError("Invalid IKEv2 accounting state")
    return data

def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(state, handle, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, STATE)
    directory = os.open(STATE.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load_history():
    try:
        data = json.loads(HISTORY.read_text())
    except Exception:
        return {}

    result = {}

    if isinstance(data, dict):
        iterable = data.values()
    elif isinstance(data, list):
        iterable = data
    else:
        iterable = []

    for row in iterable:
        if not isinstance(row, dict):
            continue

        user = str(
            row.get("client_name")
            or row.get("name")
            or row.get("username")
            or ""
        ).strip()

        if user:
            result[user] = row

    return result


def save_history(history):
    HISTORY.parent.mkdir(parents=True, exist_ok=True)

    rows = [
        row
        for row in history.values()
        if isinstance(row, dict)
    ]

    rows.sort(
        key=lambda row: str(
            row.get("client_name") or ""
        ).lower()
    )

    tmp = HISTORY.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(
            rows,
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    )

    os.replace(tmp, HISTORY)
    os.chmod(HISTORY, 0o600)


def run_swanctl():
    # A failed VICI query is not evidence that no sessions are connected.
    r = subprocess.run(
        ["swanctl", "--list-sas"], stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, timeout=8, check=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    return r.stdout


def known_users(path=USERS):
    # No credentials are emitted. Keep blocked users in the inventory so their
    # established SAs remain attributable and can be terminated.
    return {line.split("\t", 1)[0] for line in path.read_text().splitlines()
            if "\t" in line and USERNAME.fullmatch(line.split("\t", 1)[0])}


def parse_sas(text, users):
    """Parse only this panel's EAP-MSCHAPv2 connection.

    strongSwan emits remote-eap-id only when it differs from remote-id
    (vici_query.c). Thus an absent EAP field is normal when the two are
    equal; never fall back to an arbitrary connection or unknown username.
    """
    header = re.compile(r"^(\S+):\s+#(\d+),\s+([^,]+),\s+IKEv2(?:,|$)")
    ike_spis = re.compile(r"\b([0-9a-f]{16})_i\*?\s+([0-9a-f]{16})_r\*?", re.IGNORECASE)
    remote = re.compile(r"^\s+remote '([^']*)'\s+@\s+([^\s\[]+)\[(\d+)\](.*)$")
    child = re.compile(r"^\s+(\S+):\s+#(\d+),\s+reqid\s+\d+,\s+([^,]+),")
    counter = re.compile(r"^\s+(in|out)\s+([^,\s]+).*?,\s*(\d+)\s+bytes(?:,|$)")
    rows = []
    cur = None
    skipped = 0

    def flush():
        nonlocal cur, skipped
        if cur is not None:
            if cur.get("user"):
                rows.append(cur)
            else:
                skipped += 1
        cur = None

    for line in text.splitlines():
        # Any top-level SA header ends the previous SA, including IKEv1,
        # CONNECTING, and unrelated connection profiles.
        if line and not line[0].isspace():
            flush()
            m = header.match(line)
            if m and m[1] == CONNECTION and m[3] == "ESTABLISHED":
                spis = ike_spis.search(line, m.end())
                epoch = (
                    hashlib.sha256(":".join(spis.groups()).lower().encode()).hexdigest()[:24]
                    if spis else ""
                )
                cur = {"ike_id": m[2], "ike_epoch": epoch, "children": [], "child": None}
            elif line.startswith(CONNECTION + ":") and not m:
                skipped += 1
            continue
        if cur is None:
            continue
        m = remote.match(line)
        if m:
            rid, host, port, tail = m.groups()
            eap = re.search(r"\bEAP:\s*'([^']*)'", tail)
            # If an explicit EAP field exists, never substitute remote-id
            # when it is malformed or names another account.
            user = eap[1] if eap else rid
            if ("EAP:" in tail and eap is None) or user not in users or not USERNAME.fullmatch(user):
                continue
            try:
                host = ipaddress.ip_address(host)
                if not 1 <= int(port) <= 65535:
                    continue
            except ValueError:
                continue
            cur["user"] = user
            cur["real_address"] = f"[{host}]:{port}" if host.version == 6 else f"{host}:{port}"
            vips = re.search(r"\[([^\]]*)\]\s*$", tail)
            if vips:
                valid = []
                for item in vips[1].split():
                    try:
                        valid.append(ipaddress.ip_address(item))
                    except ValueError:
                        continue
                cur["virtual_ip"] = str(next((v for v in valid if v.version == 4), valid[0] if valid else ""))
            continue
        m = re.search(r"established\s+(\d+)s\s+ago", line)
        if m:
            cur["established_seconds"] = int(m[1])
        m = child.match(line)
        if m:
            cur["child"] = {"id": m[2]} if m[1] == "irangate-ikev2-child" and m[3] in ("INSTALLED", "REKEYED", "DELETING") else None
            if cur["child"] is not None:
                cur["children"].append(cur["child"])
            continue
        m = counter.match(line)
        if m and cur["child"] is not None:
            direction = "rx" if m[1] == "in" else "tx"
            cur["child"][direction] = int(m[3])
            if re.fullmatch(r"[a-fA-F0-9]{8}", m[2]):
                cur["child"][direction + "_spi"] = m[2].lower()
    flush()
    return rows, skipped


def previous_published_counters():
    try:
        rows = json.loads(OUT.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(rows, list):
        return {}
    return {
        (row.get("ike_id"), row.get("client_name"), row.get("connected_since")):
        (row["current_received"], row["current_sent"])
        for row in rows if isinstance(row, dict)
        and all(type(row.get(field)) is int and row[field] >= 0
                for field in ("current_received", "current_sent"))
    }


def child_identity(child):
    if child.get("rx_spi") and child.get("tx_spi"):
        return child["rx_spi"] + ":" + child["tx_spi"]
    return child["id"]


def accumulate_children(old, children, baseline, prior_children):
    # A rekey can expose two CHILD_SAs together. Their IDs identify disjoint
    # counters. Retain the last value of a retired CHILD until the IKE SA ends.
    stored = dict(old.get("children", {}))
    inherited = dict(old.get("inherited_children", {}))
    for child in children:
        identity = child_identity(child)
        if identity not in stored and identity in prior_children:
            # An IKE rekey may move an existing CHILD to the new IKE SA.
            # The previous stream already owns the earlier counter values.
            inherited[identity] = prior_children[identity]
        prior_rx, prior_tx = stored.get(identity, (0, 0))
        stored[identity] = (max(prior_rx, child["rx"]), max(prior_tx, child["tx"]))
    rx = sum(max(0, counters[0] - inherited.get(identity, (0, 0))[0]) for identity, counters in stored.items())
    tx = sum(max(0, counters[1] - inherited.get(identity, (0, 0))[1]) for identity, counters in stored.items())
    offset_rx, offset_tx = old.get("child_offset", (0, 0))
    if not old.get("children"):
        # Preserve the last visible legacy counters when adopting this
        # ledger for an already active IKE SA.
        offset_rx = max(0, baseline[0] - rx)
        offset_tx = max(0, baseline[1] - tx)
    return stored, inherited, (offset_rx, offset_tx), rx + offset_rx, tx + offset_tx


def parse():
    state = load_state()
    history = load_history()
    sessions_state = state.get("sessions")
    if not isinstance(sessions_state, dict):
        sessions_state = {}

    text = run_swanctl()
    rows, skipped = parse_sas(text, known_users())
    if skipped:
        print("IKEV2_UNATTRIBUTED_ESTABLISHED_SESSIONS =", skipped, file=sys.stderr)
    items = []
    complete_snapshot = skipped == 0
    active_keys = set()
    claimed_children = set()
    historical_children = {}
    for past in sessions_state.values():
        if not isinstance(past, dict):
            continue
        history_by_user = historical_children.setdefault(past.get("user"), {})
        for identity, (rx, tx) in past.get("children", {}).items():
            if ":" in identity:
                left, right = history_by_user.get(identity, (0, 0))
                history_by_user[identity] = (max(left, rx), max(right, tx))
    published = None
    for cur in rows:
        user, ike_id, epoch = cur["user"], cur["ike_id"], cur["ike_epoch"]
        real = cur.get("real_address") or ""
        vip = cur.get("virtual_ip") or ""
        n = now()
        key = f"{ike_id}:{user}"
        if key in active_keys:
            complete_snapshot = False
            continue
        active_keys.add(key)

        old = sessions_state.get(key)
        if isinstance(old, dict) and old.get("ike_epoch") and not epoch:
            complete_snapshot = False
            continue
        if not isinstance(old, dict) or (old.get("ike_epoch") and old["ike_epoch"] != epoch):
            old = {}

        established_seconds = cur.get("established_seconds")
        observed_start = n - timedelta(seconds=established_seconds) if isinstance(established_seconds, int) else n
        if old.get("connected_since"):
            prior_start = datetime.fromisoformat(old["connected_since"].replace("Z", "+00:00"))
            if not old.get("ike_epoch") and "established_seconds" in cur and abs((observed_start - prior_start).total_seconds()) > 5:
                old = {}

        if old.get("connected_since"):
            connected_since = old["connected_since"]
        else:
            connected_since = iso(observed_start)

        children = []
        for child in cur["children"]:
            if not {"rx", "tx"} <= child.keys():
                continue
            identity = child_identity(child)
            if ":" in identity:
                if (user, identity) in claimed_children:
                    continue
                claimed_children.add((user, identity))
            children.append(child)
        if len(children) != len(cur["children"]) or not children:
            complete_snapshot = False
            print("IKEV2_PARTIAL_CHILD_COUNTERS", file=sys.stderr)
        if not children:
            continue
        baseline = (0, 0)
        if old and "children" not in old:
            if published is None:
                published = previous_published_counters()
            baseline = published.get((ike_id, user, connected_since), baseline)
        prior_children = historical_children.get(user, {})
        child_ledger, inherited, offset, rx, tx = accumulate_children(old, children, baseline, prior_children)
        session_id = old.get("session_id") or f"ike:{ike_id}"
        if not old and epoch:
            session_id = f"{session_id}:{epoch}"

        sessions_state[key] = {
            "user": user,
            "ike_id": ike_id,
            "ike_epoch": epoch,
            "session_id": session_id,
            "real_address": real,
            "virtual_ip": vip,
            "connected_since": connected_since,
            "last_total": rx + tx,
            "last_seen": iso(n),
            "children": child_ledger,
            "inherited_children": inherited,
            "child_offset": offset,
        }

        history[user] = {
            "source_id": "ikev2-history",
            "client_name": user,
            "last_seen": iso(n),
            "connected": False,
        }

        items.append({
            "source_id": "ikev2",
            "ike_id": ike_id,
            "ike_epoch": epoch,
            "session_id": session_id,
            "client_name": user,
            "current_received": rx,
            "current_sent": tx,
            "current_total": rx + tx,
            "last_seen": iso(n),
            "connected": True,
            "real_address": real,
            "virtual_ip": vip,
            "connected_since": connected_since,
        })

    if complete_snapshot:
        for key in sessions_state.keys() - active_keys:
            del sessions_state[key]

    state["sessions"] = sessions_state
    save_state(state)
    save_history(history)

    return items, complete_snapshot

def target_session_ids(text, target, epoch=None):
    """Identify a specific account even after its credential row was removed."""
    if not USERNAME.fullmatch(target):
        raise ValueError("invalid username")
    rows, _ = parse_sas(text, {target})
    return [row["ike_id"] for row in rows if row["user"] == target
            and (epoch is None or row["ike_epoch"] == epoch)]


def main():
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with STATE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        publish()


def publish():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    data, complete = parse()
    tmp = OUT.with_suffix(".json.tmp")
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    tmp.write_bytes(raw)
    os.replace(tmp, OUT)
    # Keep the legacy list format for existing web-panel readers. Bind the
    # completeness proof to this exact published file and current boot.
    # A missing/mismatched proof must never authorize removal of live SAs.
    proof = OUT.with_suffix(".meta.json")
    proof_tmp = proof.with_suffix(".tmp")
    proof_tmp.write_text(json.dumps({
        "version": 1,
        "complete": complete,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "mtime_ns": OUT.stat().st_mtime_ns,
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }))
    os.replace(proof_tmp, proof)

    print("ikev2_clients =", len(data), "complete_snapshot =", complete)
    # Aggregate only; do not put account names or IP addresses in the journal.

def self_test():
    sample = """irangate-ikev2-mschapv2: #11, ESTABLISHED, IKEv2, 1:2
  remote 'alice' @ 192.0.2.1[4500] [10.10.0.10]
  established 12s ago
  irangate-ikev2-child: #21, reqid 1, INSTALLED, TUNNEL, ESP
    in abc, 1024 bytes, 2 packets
    out def, 2048 bytes, 4 packets
irangate-ikev2-mschapv2: #12, ESTABLISHED, IKEv2, 3:4
  remote 'device-id' @ 2001:db8::1[4500] EAP: 'bob' [2001:db8::2 10.10.0.11]
  irangate-ikev2-child: #22, reqid 2, INSTALLED, TUNNEL, ESP
    in abc, 7 bytes, 1 packets
    out def, 8 bytes, 1 packets
other-connection: #13, ESTABLISHED, IKEv2, 5:6
  remote 'alice' @ 192.0.2.2[4500] EAP: 'alice' [10.10.0.12]
irangate-ikev2-mschapv2: #14, ESTABLISHED, IKEv2, 7:8
  remote 'alice' @ 192.0.2.3[4500] EAP: 'unknown' [10.10.0.13]
irangate-ikev2-mschapv2: #15, CONNECTING, IKEv2, 9:0
  remote 'alice' @ 192.0.2.4[4500]
"""
    rows, skipped = parse_sas(sample, {"alice","bob"})
    assert [r["ike_id"] for r in rows] == ["11","12"]
    assert rows[0]["user"] == "alice" and rows[0]["children"] == [{"id":"21","rx":1024,"tx":2048}]
    assert rows[1]["user"] == "bob" and rows[1]["real_address"] == "[2001:db8::1]:4500"
    assert rows[1]["virtual_ip"] == "10.10.0.11" and skipped == 1
    assert parse_sas("", {"alice"}) == ([],0)
    # Termination must find residual SAs after credential deletion without
    # expanding the accounting inventory or targeting unrelated connections.
    assert target_session_ids(sample, "alice") == ["11"]
    assert target_session_ids(sample, "unknown") == ["14"]
    assert target_session_ids(sample, "bob") == ["12"]
    assert target_session_ids(sample, "absent") == []
    # Exercise the actual publisher, stable source identity, and failed query.
    import tempfile
    from unittest.mock import patch
    global OUT, STATE, HISTORY
    old_paths = OUT,STATE,HISTORY
    try:
        with tempfile.TemporaryDirectory() as d:
            OUT,STATE,HISTORY = (Path(d)/n for n in ("out.json","state.json","history.json"))
            with patch(__name__+".known_users",return_value={"alice","bob"}), patch(__name__+".run_swanctl",return_value=sample):
                main()
                first=json.loads(OUT.read_text())
                main()
                second=json.loads(OUT.read_text())
            assert first[0]["session_id"] == second[0]["session_id"] == "ike:11"
            assert first[0]["connected_since"] == second[0]["connected_since"]
            assert first[0]["current_total"] == second[0]["current_total"] == 3072
            proof=OUT.with_suffix(".meta.json")
            assert json.loads(proof.read_text())["complete"] is False

            # An established legacy SA keeps its billing key when a real SPI
            # starts being recorded. Rekey can show two CHILDs in one snapshot.
            alice = sample.split("irangate-ikev2-mschapv2: #12")[0].replace(
                "1:2", "0000000000000001_i* 0000000000000002_r")
            new_child = """  irangate-ikev2-child: #23, reqid 1, INSTALLED, TUNNEL, ESP
    in ghi, 10 bytes, 1 packets
    out jkl, 20 bytes, 1 packets
"""
            rekey = alice.replace("1024", "1030") + new_child
            rekey_row, _ = parse_sas(rekey, {"alice"})
            epoch = rekey_row[0]["ike_epoch"]
            assert epoch and target_session_ids(rekey, "alice", epoch) == ["11"]
            assert target_session_ids(rekey, "alice", "0" * 24) == []
            with patch(__name__+".known_users", return_value={"alice"}):
                with patch(__name__+".run_swanctl", return_value=rekey):
                    main()
                result = json.loads(OUT.read_text())[0]
                assert result["session_id"] == "ike:11" and result["ike_epoch"] == epoch
                assert (result["current_received"], result["current_sent"]) == (1040, 2068)
                retired = alice.split("  irangate-ikev2-child:")[0] + new_child.replace("10 bytes", "15 bytes")
                with patch(__name__+".run_swanctl", return_value=retired):
                    main()
                    main()
                result = json.loads(OUT.read_text())[0]
                assert (result["current_received"], result["current_sent"]) == (1045, 2068)
                # The same numeric IKE and CHILD IDs can recur after daemon
                # restart. A new SPI pair must start an independent watermark.
                reused = retired.replace("0000000000000002_r", "0000000000000003_r")
                with patch(__name__+".run_swanctl", return_value=reused):
                    main()
                result = json.loads(OUT.read_text())[0]
                assert result["session_id"].startswith("ike:11:") and result["ike_epoch"] != epoch
                assert (result["current_received"], result["current_sent"]) == (15, 20)

                # The CHILD keeps its SPIs when an IKE rekey moves it. The
                # new accounting stream owns usage from that point onward.
                parent = reused.replace("#11", "#16").replace("ghi", "12345678").replace("jkl", "9abcdef0")
                with patch(__name__+".run_swanctl", return_value=parent):
                    main()
                moved = parent.replace("#16", "#17").replace("0000000000000003_r", "0000000000000004_r")
                moved = moved.replace("15 bytes", "18 bytes").replace("20 bytes", "23 bytes")
                with patch(__name__+".run_swanctl", return_value=moved):
                    main()
                    main()
                result = json.loads(OUT.read_text())[0]
                assert result["session_id"].startswith("ike:17:")
                assert (result["current_received"], result["current_sent"]) == (3, 3)

            with patch(__name__+".known_users",return_value={"alice"}), patch(__name__+".run_swanctl",return_value=""):
                main()
            assert json.loads(OUT.read_text()) == []
            meta=json.loads(proof.read_text())
            assert meta["complete"] is True
            assert meta["sha256"] == hashlib.sha256(OUT.read_bytes()).hexdigest()
            assert meta["mtime_ns"] == OUT.stat().st_mtime_ns
            # A real established SA with incomplete CHILD counters is not empty.
            incomplete=sample.split("irangate-ikev2-mschapv2: #12")[0].replace("    out def, 2048 bytes, 4 packets\n","")
            with patch(__name__+".known_users",return_value={"alice"}), patch(__name__+".run_swanctl",return_value=incomplete):
                main()
            assert json.loads(OUT.read_text()) == []
            assert json.loads(proof.read_text())["complete"] is False
            old=OUT.read_bytes()
            old_proof=proof.read_bytes()
            with patch(__name__+".run_swanctl",side_effect=subprocess.CalledProcessError(1,"swanctl")):
                try: main()
                except subprocess.CalledProcessError: pass
                else: raise AssertionError("query failure accepted")
            assert OUT.read_bytes()==old and proof.read_bytes()==old_proof
    finally:
        OUT,STATE,HISTORY=old_paths
    print("IKEV2_IDENTITY_AND_SNAPSHOT_REGRESSION=PASS")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    elif len(sys.argv) in (3, 4) and sys.argv[1] == "--session-ids":
        target=sys.argv[2]
        if not USERNAME.fullmatch(target):
            raise SystemExit("invalid username")
        epoch = sys.argv[3] if len(sys.argv) == 4 else None
        if epoch is not None and not re.fullmatch(r"[0-9a-f]{24}", epoch):
            raise SystemExit("invalid IKE epoch")
        for ike_id in target_session_ids(run_swanctl(), target, epoch):
            print(ike_id)
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("invalid arguments")
