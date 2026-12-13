#!/usr/bin/env python3
import importlib.util
import sys
import tempfile
import time
from pathlib import Path
root=Path(__file__).resolve().parents[1]/"deploy/master/scripts"
sys.path.insert(0,str(root))
import irangate_local_snapshot as snapshots
spec=importlib.util.spec_from_file_location("hook",root/"irangate-openvpn-accounting-hook.py")
hook=importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
with tempfile.TemporaryDirectory() as tmp:
    hook.SPOOL=snapshots.FINAL_SPOOL=Path(tmp)
    for name in ("starts","finals"):
        (hook.SPOOL/name).mkdir()
    hook.BLOCK_DIR=Path(tmp)/"blocked-clients"
    hook.BLOCK_DIR.mkdir()
    from unittest.mock import patch
    with patch.dict(hook.os.environ,{"common_name":"blocked-test"},clear=True),patch.object(hook.sys,"argv",["hook","connect","/test/openvpn-status.log","-"]):
        (hook.BLOCK_DIR/"blocked-test").touch()
        try:
            hook.main()
            raise AssertionError("blocked connect admitted")
        except PermissionError:
            pass
        assert not list((hook.SPOOL/"starts").iterdir())
        (hook.BLOCK_DIR/"blocked-test").unlink()
        with patch.object(hook.os,"access",return_value=False):
            try:
                hook.require_quota_admission(hook.os.environ)
                raise AssertionError("inaccessible quota guard admitted")
            except PermissionError:
                pass
        hook.require_quota_admission(hook.os.environ)
    print("OPENVPN_V7_QUOTA_ADMISSION_GUARD=PASS")
    listener="/test/openvpn-status.log"
    env=dict(common_name="test-user",time_unix=str(int(time.time())),ifconfig_pool_remote_ip="10.8.0.2",trusted_ip="192.0.2.1",trusted_port="1234",bytes_received="1200000",bytes_sent="100")
    start=hook.record_connect(listener,env)
    try:
        hook.record_connect(listener,env)
        raise AssertionError("duplicate alias accepted")
    except FileExistsError:
        pass
    row=hook.record_disconnect(listener,env)
    assert snapshots.tracked_session_id(row)==start["token"]
    assert snapshots.session_key(dict(row,connected=True))=="local@v7-"+start["token"]
    assert hook.record_disconnect(listener,env)["final_accounting_id"]==start["token"]
    batch=snapshots.final_events()
    assert len(batch)==1 and batch[0][1]["current_total"]==1200100
    assert not batch[0][1]["connected"]
    # Reconnect within the same second after durable final. The previous
    # unacknowledged event must still retain its original billing identity.
    first_env=dict(env)
    env["trusted_port"]="1235"
    second=hook.record_connect(listener,env)
    assert second["token"]!=start["token"]
    live=dict(row,connected=True)
    live.pop("final_accounting_id")
    # Late old disconnect and old live snapshot must not close the new session.
    assert hook.record_disconnect(listener,first_env)["final_accounting_id"]==start["token"]
    assert snapshots.tracked_live_sample(live)==(second["token"],True)
    live["real_address"]="192.0.2.1:1235"
    assert snapshots.tracked_live_sample(live)==(second["token"],True)
    live["sampled_ns"]=time.time_ns()
    assert snapshots.tracked_live_sample(live)==(second["token"],False)
    newer=hook.record_disconnect(listener,env)
    assert newer["final_accounting_id"]==second["token"]
    batch=snapshots.final_events()
    assert len(batch)==2
    for path,event in batch:
        snapshots.acknowledge_final(path,event)
        import os
        marker=hook.SPOOL/"done"/event["final_accounting_id"]
        os.utime(marker,(time.time()-90000,)*2)
    assert snapshots.prune_acknowledged()==2
    assert not list((hook.SPOOL/"starts").glob("*.json"))
    assert not list((hook.SPOOL/"done").iterdir())
    # Previous versions left an empty marker and an alias-only start.
    legacy={"alias":"a"*64,"token":"b"*32}
    import json
    (hook.SPOOL/"starts"/("a"*64+".json")).write_text(json.dumps(legacy))
    marker=hook.SPOOL/"done"/("b"*32);marker.touch()
    os.utime(marker,(time.time()-90000,)*2)
    assert snapshots.prune_acknowledged()==1
    assert not list((hook.SPOOL/"starts").glob("*.json"))
    # Identical alias AND transport endpoint: no false attribution, evidence kept.
    env["time_unix"]=str(int(time.time()))
    third=hook.record_connect(listener,env)
    assert hook.record_disconnect(listener,env)["final_accounting_id"]==third["token"]
    fourth=hook.record_connect(listener,env)
    assert fourth["token"]!=third["token"]
    assert hook.record_disconnect(listener,env) is None
    assert not (hook.SPOOL/"finals"/(fourth["token"]+".json")).exists()
    assert list((hook.SPOOL/"starts").glob("unmatched-*.event"))
    unknown=dict(env,common_name="out-of-order")
    assert hook.record_disconnect(listener,unknown) is None
    hook.QUARANTINE_WARNING_THRESHOLD=2
    before=list((hook.SPOOL/"starts").glob("unmatched-*.event"))
    assert len(before)==2
    # Exceed the old cap; the hot path must not enumerate the directory.
    from unittest.mock import patch
    import contextlib,io
    started=time.monotonic()
    with contextlib.redirect_stderr(io.StringIO()),patch.object(Path,"glob",side_effect=AssertionError("hot path scanned directory")),patch.object(hook.os,"scandir",side_effect=AssertionError("hot path scanned directory")):
        for n in range(4098):
            event=dict(unknown,bytes_received=str(n),bytes_sent="7")
            assert hook.record_disconnect(listener,event) is None
    elapsed=time.monotonic()-started
    status=hook.quarantine_status()
    assert status["retained"]==4100 and status["legacy_overflow"]==0 and status["warning"]
    assert not (hook.SPOOL/"finals"/(fourth["token"]+".json")).exists()
    assert all(path.exists() for path in before)
    events=[json.loads(path.read_text()) for path in (hook.SPOOL/"starts").glob("unmatched-*.event") if path not in before]
    assert len(events)==4098
    assert {int(event["bytes_received"]) for event in events}==set(range(4098))
    assert all(event["bytes_sent"]=="7" for event in events)
    # The legacy overflow count is retained as an explicit historical loss.
    (hook.SPOOL/"starts"/"unmatched-overflow.state").write_text('{"count":3}')
    assert hook.quarantine_status()["legacy_overflow"]==3
    print("OpenVPN quarantine retained 4098 additional complete records in %.2fs" % elapsed)
print("OpenVPN durable connect/final counter regression PASS")
