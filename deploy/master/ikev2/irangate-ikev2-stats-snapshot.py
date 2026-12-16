#!/usr/bin/env python3
import json
import hashlib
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
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    os.replace(tmp, STATE)
    os.chmod(STATE, 0o600)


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
    remote = re.compile(r"^\s+remote '([^']*)'\s+@\s+([^\s\[]+)\[(\d+)\](.*)$")
    child = re.compile(r"^\s+(\S+):\s+#\d+,\s+reqid\s+\d+,\s+([^,]+),")
    counter = re.compile(r"^\s+(in|out)\s+.*?,\s*(\d+)\s+bytes(?:,|$)")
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
                cur = {"ike_id": m[2], "children": [], "child": None}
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
            cur["child"] = {} if m[1] == "irangate-ikev2-child" and m[2] == "INSTALLED" else None
            if cur["child"] is not None:
                cur["children"].append(cur["child"])
            continue
        m = counter.match(line)
        if m and cur["child"] is not None:
            cur["child"]["rx" if m[1] == "in" else "tx"] = int(m[2])
    flush()
    return rows, skipped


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
    cur = None

    def flush():
        nonlocal cur
        if not cur:
            return

        user = cur.get("user")
        ike_id = cur.get("ike_id")
        if not user or not ike_id:
            cur = None
            return

        rx = int(cur.get("rx") or 0)
        tx = int(cur.get("tx") or 0)
        total = rx + tx
        real = cur.get("real_address") or ""
        vip = cur.get("virtual_ip") or ""
        n = now()

        key = f"{ike_id}:{user}"
        active_keys.add(key)

        old = sessions_state.get(key)
        if not isinstance(old, dict):
            old = {}

        established_seconds = cur.get("established_seconds")
        if old.get("connected_since"):
            connected_since = old["connected_since"]
        elif isinstance(established_seconds, int) and established_seconds >= 0:
            connected_since = iso(n - timedelta(seconds=established_seconds))
        else:
            connected_since = iso(n)

        sessions_state[key] = {
            "user": user,
            "ike_id": ike_id,
            "real_address": real,
            "virtual_ip": vip,
            "connected_since": connected_since,
            "last_total": total,
            "last_seen": iso(n),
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
            "session_id": f"ike:{ike_id}",
            "client_name": user,
            "current_received": rx,
            "current_sent": tx,
            "current_total": total,
            "last_seen": iso(n),
            "connected": True,
            "real_address": real,
            "virtual_ip": vip,
            "connected_since": connected_since,
        })

        cur = None

    for cur in rows:
        complete = [child for child in cur["children"] if set(child) == {"rx", "tx"}]
        if len(complete) != 1 or len(cur["children"]) != 1:
            # Do not publish a fake zero or switch existing counter semantics
            # mid-rekey. Full multi-CHILD accounting needs its own migration.
            complete_snapshot = False
            print("IKEV2_AMBIGUOUS_CHILD_COUNTERS: skipping sample", file=sys.stderr)
            key = f'{cur["ike_id"]}:{cur["user"]}'
            active_keys.add(key)
            continue
        cur.update(complete[0])
        flush()

    for key in list(sessions_state.keys()):
        if key not in active_keys:
            sessions_state.pop(key, None)

    state["sessions"] = sessions_state
    save_state(state)
    save_history(history)

    return items, complete_snapshot

def target_session_ids(text, target):
    """Identify a specific account even after its credential row was removed."""
    if not USERNAME.fullmatch(target):
        raise ValueError("invalid username")
    rows, _ = parse_sas(text, {target})
    return [row["ike_id"] for row in rows if row["user"] == target]


def main():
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
    assert rows[0]["user"] == "alice" and rows[0]["children"] == [{"rx":1024,"tx":2048}]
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
    elif len(sys.argv) == 3 and sys.argv[1] == "--session-ids":
        target=sys.argv[2]
        if not USERNAME.fullmatch(target):
            raise SystemExit("invalid username")
        for ike_id in target_session_ids(run_swanctl(), target):
            print(ike_id)
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("invalid arguments")
