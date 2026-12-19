#!/usr/bin/env python3
"""Verify the indexed legacy path without touching installed state."""
import importlib.util,contextlib,os,time
from pathlib import Path
src=Path(__file__).resolve().parents[1]/"deploy/master/scripts/irangate-node-usage-sync.py"
spec=importlib.util.spec_from_file_location("sync",src)
sync=importlib.util.module_from_spec(spec);spec.loader.exec_module(sync)
sync.self_test()
n=10000
rows=[dict(client_name="qa%05d"%i,bytes_received=100,bytes_sent=200,
           connected_since_time_t=1797120000,real_address="192.0.2.1:1234",virtual_ip="10.88.0.2") for i in range(n)]
state={}
with open(os.devnull,"w") as out,contextlib.redirect_stdout(out):
    start=time.monotonic()
    first=sync.process_node_clients(state,"qa","QA",rows,"2026-12-13T00:00:00Z",1797120000)
    first_seconds=time.monotonic()-start
    start=time.monotonic()
    second=sync.process_node_clients(state,"qa","QA",rows,"2026-12-13T00:00:10Z",1797120010)
    replay_seconds=time.monotonic()-start
assert len(first)==len(second)==n
assert all(r["total_bytes"]==300 for r in first+second)
assert len(state["sessions"])==n
print("NODE_LEGACY_INDEX_SCALE=PASS",n,"first_seconds",round(first_seconds,3),"replay_seconds",round(replay_seconds,3))
