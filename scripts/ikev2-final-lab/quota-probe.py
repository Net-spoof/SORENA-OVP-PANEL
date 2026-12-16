#!/usr/bin/env python3
"""Measure the single-tunnel sampling gap inside the disposable strongSwan lab."""

import json
import re
import subprocess
import sys
import time


RECEIVE = """
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("192.0.2.1", 41991))
while True:
    s.recvfrom(1024)
"""
SEND = """
import errno, socket, sys, time
rate, seconds = map(float, sys.argv[1:])
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("10.221.90.10", 0))
payload = bytes(1000)
start = time.monotonic()
for i in range(int(rate * seconds / 1028)):
    time.sleep(max(0, start + i * 1028 / rate - time.monotonic()))
    try:
        s.sendto(payload, ("192.0.2.1", 41991))
    except OSError as error:
        if error.errno != errno.ENETUNREACH:
            raise
        break
"""
FINAL = """
import json, sys
from pathlib import Path
events = (json.loads(path.read_bytes()) for path in Path("/opt/irangate/ikev2/finals").glob("*.json"))
print(max((row["current_total"] for row in events if row["session_id"] == sys.argv[1]), default=0))
"""

MANAGER = "/usr/local/sbin/irangate-ikev2"
COLLECTOR = "/usr/local/sbin/irangate-ikev2-stats-snapshot"


def main():
    if len(sys.argv) != 5 or any(not re.fullmatch(r"[a-f0-9]{64}", name) for name in sys.argv[1:3]):
        raise SystemExit("Run through run-tests.sh with two disposable container IDs")
    server, client, user, mode = sys.argv[1:]
    docker = ["docker", "--host=unix:///var/run/docker.sock"]
    peers = json.loads(subprocess.check_output([*docker, "inspect", server, client], timeout=10))
    if server == client or any(peer["Config"]["Labels"].get("io.surena.ikev2-final-lab") != "true" for peer in peers):
        raise SystemExit("Both peers must belong to this disposable quota lab")

    def command(peer, *arguments, check=True, input=None):
        interactive = ["-i"] if input is not None else []
        return subprocess.run([*docker, "exec", *interactive, peer, *arguments], capture_output=True,
                              text=True, check=check, input=input, timeout=20)

    def current():
        command(server, COLLECTOR)
        obj = json.loads(command(server, "cat", "/opt/irangate/traffic/ikev2_current_stats.json").stdout)
        return next((row for row in obj if row["client_name"] == user), {})

    def kernel_quota(rate, quota):
        rules = f"""
        table inet ikev2_quota_lab {{
            quota allowance {{ over {quota} bytes; }}
            counter permitted {{}}
            chain input {{
                type filter hook input priority filter; policy accept;
                ip saddr 10.221.90.10 ip daddr 192.0.2.1 udp dport 41991 quota name "allowance" drop
                ip saddr 10.221.90.10 ip daddr 192.0.2.1 udp dport 41991 counter name "permitted"
            }}
        }}
        """
        result = command(server, "nft", "-f", "-", input=rules, check=False)
        if result.returncode:
            raise RuntimeError(f"Disposable container cannot install nftables quota: {result.stderr.strip()}")
        try:
            command(client, "python3", "-c", SEND, str(rate), str(quota / rate + 2))
            counters = json.loads(command(server, "nft", "-j", "list", "counter",
                                          "inet", "ikev2_quota_lab", "permitted").stdout)
            accepted = next(row["counter"]["bytes"] for row in counters["nftables"] if "counter" in row)
            assert quota - 1028 <= accepted <= quota, (quota, accepted)
            print(f"IKEV2_KERNEL_QUOTA target_rate_Bps={rate} quota_bytes={quota} "
                  f"accepted_bytes={accepted} overshoot_bytes={max(accepted-quota, 0)}", flush=True)
        finally:
            command(server, "nft", "delete", "table", "inet", "ikev2_quota_lab")

    receiver = subprocess.Popen([*docker, "exec", server, "python3", "-c", RECEIVE],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(25):
            listener = command(server, "ss", "-Hlun", "sport = :41991").stdout
            if "41991" in listener:
                break
            time.sleep(.2)
        else:
            raise RuntimeError("Quota fixture UDP listener did not start")

        interval = 1.0
        for rate in (50_000, 200_000):
            for quota in (65_000, 260_000):
                command(server, MANAGER, "unblock", user)
                command(client, "swanctl", "--initiate", "--child", "fixture-child", "--timeout", "15")
                if mode == "quota-kernel":
                    kernel_quota(rate, quota)
                    command(client, "swanctl", "--terminate", "--ike", "fixture", "--timeout", "10")
                    continue
                session = current()["session_id"]
                duration = quota / rate + interval + 1.5
                sender = subprocess.Popen([*docker, "exec", client, "python3", "-c", SEND,
                                           str(rate), str(duration)], stdout=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + duration + 2
                    while time.monotonic() < deadline:
                        time.sleep(interval)
                        observed = current().get("current_total", 0)
                        if observed >= quota:
                            break
                    else:
                        raise RuntimeError("Tunnel did not reach the synthetic quota")
                    command(server, MANAGER, "block", user)
                    for _ in range(30):
                        terminal = int(command(server, "python3", "-c", FINAL, session).stdout)
                        if terminal >= observed:
                            break
                        time.sleep(.2)
                    else:
                        raise RuntimeError("Quota fixture terminal counters were not published")
                    assert not current(), "The blocked IKEv2 session remained active"
                    denied = command(client, "swanctl", "--initiate", "--child", "fixture-child",
                                     "--timeout", "10", check=False)
                    assert denied.returncode and re.search(r"auth.*failed|eap_failure", denied.stdout + denied.stderr, re.I)
                    print(f"IKEV2_SAMPLED_QUOTA interval={interval}s target_rate_Bps={rate} "
                          f"quota_bytes={quota} final_bytes={terminal} overshoot_bytes={terminal-quota}", flush=True)
                finally:
                    if sender.wait(timeout=15):
                        raise RuntimeError("Quota fixture UDP sender failed")
    finally:
        receiver.terminate()
        receiver.wait(timeout=10)


if __name__ == "__main__":
    main()
