#!/usr/bin/env bash
# Usage: run-tests.sh [checkout] [ike-sa|child-sa|quota|quota-kernel] [userspace|xfrm]
# Runs disposable strongSwan peers on a dedicated local Docker daemon.
set -euo pipefail
umask 077
fixture_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo=$(git -C "${1:-$fixture_dir}" rev-parse --show-toplevel)
docker_local=(env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker --host=unix:///var/run/docker.sock)
image=surena-pr36-ikev2-test:bookworm-quota
backend="${3:-userspace}"
case "$backend" in
    userspace) config=strongswan.conf; devices=(--device /dev/net/tun);;
    xfrm) config=strongswan-xfrm.conf; devices=();;
    *) printf '%s\n' 'Use userspace or xfrm' >&2; exit 2;;
esac

case "${2:-ike-sa}" in
    ike-sa)
        childless=force
        initiate=(--ike fixture)
        server_child=
        client_child=
        ;;
    child-sa|quota|quota-kernel)
        childless=never
        initiate=(--child fixture-child)
        server_child='children {
            irangate-ikev2-child {
                local_ts = 192.0.2.1/32
                esp_proposals = aes256-sha256
            }
        }'
        client_child='children {
            fixture-child {
                local_ts = dynamic
                remote_ts = 192.0.2.1/32
                esp_proposals = aes256-sha256
            }
        }'
        ;;
    *)
        printf '%s\n' 'Usage: run-tests.sh [checkout] [ike-sa|child-sa|quota|quota-kernel] [userspace|xfrm]' >&2
        exit 2
        ;;
esac
if ! "${docker_local[@]}" image inspect "$image" >/dev/null 2>&1; then
    "${docker_local[@]}" build --tag "$image" "$fixture_dir"
fi
fixture=$(mktemp -d)
network=
server=
client=
watcher=
echo_job=
cleanup() {
    local rc=$?
    if ((rc != 0)); then
        if [[ -f "$fixture/watcher.log" ]]; then cat "$fixture/watcher.log" >&2; fi
        for peer in "$server" "$client"; do
            if [[ -n "$peer" ]]; then
                "${docker_local[@]}" logs --tail 80 "$peer" >&2 || true
            fi
        done
    fi
    for peer in "$client" "$server"; do
        if [[ -n "$peer" ]]; then
            "${docker_local[@]}" rm -f "$peer" >/dev/null 2>&1 || true
        fi
    done
    for pid in "$watcher" "$echo_job"; do
        if [[ -n "$pid" ]]; then wait "$pid" 2>/dev/null || true; fi
    done
    if [[ -n "$network" ]]; then
        "${docker_local[@]}" network rm "$network" >/dev/null 2>&1 || true
    fi
    rm -rf -- "$fixture"
}
trap cleanup EXIT
network=$("${docker_local[@]}" network create --internal "surena-ikev2-${fixture##*.}")
start_peer() {
    "${docker_local[@]}" run --detach --tty --network "$network" --cap-add=NET_ADMIN \
        --label io.surena.ikev2-final-lab=true \
        "${devices[@]}" --security-opt no-new-privileges \
        --mount "type=bind,source=$fixture_dir/$config,target=/etc/strongswan.conf,readonly" --entrypoint /usr/lib/ipsec/charon "$image"
}
server=$(start_peer)
client=$(start_peer)
for peer in "$server" "$client"; do
    for attempt in {1..15}; do
        if "${docker_local[@]}" exec "$peer" swanctl --stats > /dev/null 2>&1; then
            break
        fi
        sleep 1
    done
    "${docker_local[@]}" exec "$peer" swanctl --stats > /dev/null
    if [[ "$backend" == userspace ]]; then
        "${docker_local[@]}" exec "$peer" ip link show ipsec0 > /dev/null
    fi
done
"${docker_local[@]}" exec "$server" ip addr replace 192.0.2.1/32 dev lo
server_ip=$("${docker_local[@]}" inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$server")
client_ip=$("${docker_local[@]}" inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$client")
user=qa-delete
password=$(openssl rand -hex 16)
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -sha256 \
    -subj '/CN=Surena disposable IKEv2 CA' -addext 'basicConstraints=critical,CA:TRUE' \
    -keyout "$fixture/ca.key" -out "$fixture/ca.pem" 2>/dev/null
openssl req -new -newkey rsa:2048 -nodes -sha256 -subj '/CN=ike-server.test' \
    -keyout "$fixture/server.key" -out "$fixture/server.csr" 2>/dev/null
printf '%s\n' 'subjectAltName=DNS:ike-server.test' 'extendedKeyUsage=serverAuth' > "$fixture/server.ext"
openssl x509 -req -days 1 -sha256 -in "$fixture/server.csr" -CA "$fixture/ca.pem" \
    -CAkey "$fixture/ca.key" -CAcreateserial -extfile "$fixture/server.ext" -out "$fixture/server.pem" 2>/dev/null

cat > "$fixture/server.conf" <<SERVER
connections {
    irangate-ikev2-mschapv2 {
        version = 2
        childless = $childless
        local_addrs = $server_ip
        remote_addrs = $client_ip
        proposals = aes256-sha256-modp2048
        pools = fixture
        local {
            auth = pubkey
            id = ike-server.test
            certs = fixture.pem
        }
        remote {
            auth = eap-mschapv2
            eap_id = %any
        }
        $server_child
    }
}
pools {
    fixture {
        addrs = 10.221.90.10-10.221.90.20
    }
}
include conf.d/irangate-ikev2-users.conf
SERVER
cat > "$fixture/client.conf" <<CLIENT
connections {
    fixture {
        version = 2
        childless = $childless
        local_addrs = $client_ip
        remote_addrs = $server_ip
        vips = 0.0.0.0
        proposals = aes256-sha256-modp2048
        local {
            auth = eap-mschapv2
            id = $user
            eap_id = $user
        }
        remote {
            auth = pubkey
            id = ike-server.test
        }
        $client_child
    }
}
secrets {
    eap-fixture {
        id = $user
        secret = "$password"
    }
}
CLIENT
"${docker_local[@]}" cp "$fixture/server.conf" "$server:/etc/swanctl/swanctl.conf"
"${docker_local[@]}" cp "$fixture/client.conf" "$client:/etc/swanctl/swanctl.conf"
"${docker_local[@]}" cp "$fixture/server.key" "$server:/etc/swanctl/private/fixture.pem"
"${docker_local[@]}" cp "$fixture/server.pem" "$server:/etc/swanctl/x509/fixture.pem"
"${docker_local[@]}" cp "$fixture/ca.pem" "$client:/etc/swanctl/x509ca/fixture.pem"
"${docker_local[@]}" cp "$repo/deploy/master/ikev2/irangate-ikev2" "$server:/usr/local/sbin/irangate-ikev2"
"${docker_local[@]}" cp "$repo/deploy/master/ikev2/irangate-ikev2-stats-snapshot.py" "$server:/usr/local/sbin/irangate-ikev2-stats-snapshot"
"${docker_local[@]}" exec "$server" /usr/local/sbin/irangate-ikev2 add "$user" "$password" >/dev/null
"${docker_local[@]}" exec "$client" swanctl --load-all --noprompt >/dev/null
if [[ "${2:-ike-sa}" != ike-sa ]]; then
    "${docker_local[@]}" exec "$server" /usr/local/sbin/irangate-ikev2-stats-snapshot --watch-events >"$fixture/watcher.log" 2>&1 &
    watcher=$!
    for attempt in {1..20}; do
        if grep -Fq IKEV2_FINAL_SUBSCRIPTION_READY "$fixture/watcher.log"; then break; fi
        sleep .25
    done
    grep -F IKEV2_FINAL_SUBSCRIPTION_READY "$fixture/watcher.log"
fi
if [[ "${2:-ike-sa}" == quota || "${2:-ike-sa}" == quota-kernel ]]; then
    env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH \
        python3 "$fixture_dir/quota-probe.py" "$server" "$client" "$user" "$2"
    exit
fi
tunnel_traffic() {
    "${docker_local[@]}" exec "$server" python3 -c 'import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(20)
s.bind(("192.0.2.1", 41990))
for _ in range(8):
    payload, source = s.recvfrom(1024)
    s.sendto(payload, source)' &
    echo_job=$!
    for attempt in {1..20}; do
        if "${docker_local[@]}" exec "$server" ss -Hl 'sport = :41990' | grep -Fq 41990; then break; fi
        sleep .2
    done
    "${docker_local[@]}" exec "$client" python3 -c 'import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(3)
s.bind(("10.221.90.10", 0))
s.connect(("192.0.2.1", 41990))
for i in range(8):
    sample = bytes([i]) * 1000
    s.send(sample)
    assert s.recv(1024) == sample
print("LIVE_IKEV2_TUNNELED_UDP_ECHO=PASS")'
    wait "$echo_job"
    echo_job=
}
"${docker_local[@]}" exec "$client" swanctl --initiate "${initiate[@]}" --timeout 15
if [[ "${2:-ike-sa}" == child-sa ]]; then
    tunnel_traffic
    "${docker_local[@]}" exec "$client" swanctl --terminate --ike fixture --timeout 10 >/dev/null
    "${docker_local[@]}" exec "$server" python3 -c 'import json, time
from pathlib import Path
for _ in range(30):
    for path in Path("/opt/irangate/ikev2/finals").glob("*.json"):
        row = json.loads(path.read_text())
        if row["current_received"] == 8224 and row["current_sent"] == 8224:
            print("LIVE_IKEV2_SHORT_UNSAMPLED_FINAL=PASS", row["current_received"], row["current_sent"])
            raise SystemExit(0)
    time.sleep(.2)
raise SystemExit("VICI did not record the terminated CHILD_SA")'
    "${docker_local[@]}" exec "$client" swanctl --initiate "${initiate[@]}" --timeout 15
    tunnel_traffic
    "${docker_local[@]}" exec "$client" swanctl --rekey --child fixture-child >/dev/null
    "${docker_local[@]}" exec "$server" python3 -c 'import json, time
from pathlib import Path
for _ in range(30):
    rows = (json.loads(path.read_text()) for path in Path("/opt/irangate/ikev2/finals").glob("*.json"))
    epochs = {row["ike_epoch"] for row in rows
              if row["current_received"] == 8224 and row["current_sent"] == 8224}
    if len(epochs) == 2:
        print("LIVE_IKEV2_REKEY_WATERMARK=PASS")
        raise SystemExit(0)
    time.sleep(.2)
raise SystemExit("VICI did not record the rekeyed CHILD_SA")'
fi
"${docker_local[@]}" exec "$server" swanctl --list-sas
before=$("${docker_local[@]}" exec "$server" /usr/local/sbin/irangate-ikev2-stats-snapshot --session-ids "$user")
[[ "$before" =~ ^[0-9]+$ ]]
"${docker_local[@]}" exec "$server" /usr/local/sbin/irangate-ikev2 del "$user"
remaining=$("${docker_local[@]}" exec "$server" /usr/local/sbin/irangate-ikev2-stats-snapshot --session-ids "$user")
[[ -z "$remaining" ]]
"${docker_local[@]}" exec "$server" awk -F '\t' -v user="$user" '$1 == user { found = 1 } END { exit found }' /opt/irangate/ikev2/users.tsv
if "${docker_local[@]}" exec "$client" swanctl --initiate "${initiate[@]}" --timeout 15 >"$fixture/reauth.log" 2>&1; then
    printf '%s\n' 'Deleted IKEv2 account reauthenticated' >&2
    exit 1
fi
grep -Eiq 'AUTH(ENTICATION)?_FAILED|EAP_FAILURE|EAP authentication failed' "$fixture/reauth.log"
printf '%s\n' 'LIVE_IKEV2_DELETE_TERMINATE_AND_REAUTH_DENIAL=PASS'
