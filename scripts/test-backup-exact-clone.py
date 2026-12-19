#!/usr/bin/env python3
"""Fixture test for exact-clone runtime extras and backup state inventory."""
import importlib.util
import json
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "backup_import", ROOT / "deploy/master/scripts/irangate-backup-v2-import.py"
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

with tempfile.TemporaryDirectory() as td:
    base = Path(td)
    archive = base / "archive"
    dest = base / "dest"
    (archive / "manifest.json").parent.mkdir(parents=True)
    (archive / "manifest.json").write_text(json.dumps({"exact_clone": True}))
    files = {
        "etc/swanctl/private/irangate-server-key.pem": "key",
        "opt/irangate/ikev2/users.tsv": "alice\tsecret\n",
        "opt/irangate/webpanel/server.json": '{"domain":"panel.example","ip":"203.0.113.10"}',
        "opt/irangate/panel-proxy.env": "PANEL_HOST=panel.example\n",
        "opt/irangate/routing/rules.json": '{"rules":[1]}',
    }
    for rel, content in files.items():
        path = archive / "extras/runtime" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    stale = dest / "etc/sing-box/irangate-routing.json"
    stale.parent.mkdir(parents=True)
    stale.write_text("stale destination state")

    assert mod.restore_runtime_extras(archive, dest) is True
    for rel, content in files.items():
        assert (dest / rel).read_text() == content, rel
    assert not stale.exists(), "exact clone must remove managed state absent from archive"
    assert (dest / "opt/irangate/ikev2/users.tsv").stat().st_mode & 0o777 == 0o600

export = (ROOT / "deploy/master/scripts/irangate-backup-v2-export.py").read_text()
importer = (ROOT / "deploy/master/scripts/irangate-backup-v2-import.py").read_text()
backend = (ROOT / "webpanel/backend/backup_v2.go").read_text()
for name in (
    "notification_settings.json", "data_limits.json", "backup_schedule.json",
    "analytics", "autoactions", "devices", "telegram_backup_schedule.json",
):
    assert name in export and name in importer, name
assert '"exact_clone": True' in export
assert '"restore_success": not pending_nodes' in importer
assert "schedule_panel_restart" in importer
assert "4 << 30" in backend
print("backup exact-clone fixture: ok")
