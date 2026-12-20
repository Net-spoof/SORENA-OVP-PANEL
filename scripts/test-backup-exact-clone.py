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
assert "schedule_panel_restart" in importer
assert "4 << 30" in backend

# P0: partial node backup must not restore as full success.
assert mod.node_restore_incomplete({"pending": [], "failed": [], "not_captured": []}) == []
incomplete = mod.node_restore_incomplete({
    "pending": [{"id": "a"}],
    "failed": [{"id": "b", "error": "x"}],
    "not_captured": [{"id": "c", "status": "failed"}],
})
assert [item["id"] for item in incomplete] == ["a", "b", "c"], incomplete
assert '"restore_success": not incomplete_nodes' in importer
assert '"exact_clone": not incomplete_nodes' in importer
assert "not_captured" in importer and "skipped-disabled" in importer

# P0: node accounting spool is in snapshot sources and restore mappings,
# with legacy-snapshot protection for the live spool.
install_node = (ROOT / "node/install-node.sh").read_text()
assert install_node.count("payload/var/lib/surena-node-accounting") >= 2
assert "normalize_accounting_spool" in install_node
assert "accounting_spool_included" in install_node

# P1: passphrase continuity + root-only reveal, never inside archive.
encryption = (ROOT / "webpanel/backend/backup_encryption.go").read_text()
telegram = (ROOT / "webpanel/backend/telegram_backup_scheduler.go").read_text()
assert "installBackupPassphrase" in encryption and "installBackupPassphrase" in backend
assert "backupPassphraseHandler" in backend and "delegatedRootOnly" in backend
assert "backup-encryption.passphrase" in telegram  # caption warning names the file

# P1: torn-snapshot guard fingerprints mutation-sensitive state.
spec2 = importlib.util.spec_from_file_location(
    "backup_export", ROOT / "deploy/master/scripts/irangate-backup-v2-export.py"
)
export_mod = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(export_mod)
with tempfile.TemporaryDirectory() as td:
    clients = Path(td) / "clients"
    clients.mkdir()
    (clients / "alice.json").write_text(
        '{"name":"alice","traffic_used_bytes":10,"last_connection":"t1",'
        '"traffic_limit_bytes":100,"subscription_token":"tok"}'
    )
    before = export_mod.mutation_fingerprint((clients,))
    assert before == export_mod.mutation_fingerprint((clients,))
    # Live usage/presence churn must not fail export on a busy panel.
    (clients / "alice.json").write_text(
        '{"name":"alice","traffic_used_bytes":999,"last_connection":"t2",'
        '"traffic_limit_bytes":100,"subscription_token":"tok"}'
    )
    assert before == export_mod.mutation_fingerprint((clients,))
    # Identity/quota mutation is still detected.
    (clients / "alice.json").write_text(
        '{"name":"alice","traffic_used_bytes":999,"last_connection":"t2",'
        '"traffic_limit_bytes":200,"subscription_token":"tok"}'
    )
    assert before != export_mod.mutation_fingerprint((clients,))
    (clients / "alice.json").write_text(
        '{"name":"alice","traffic_used_bytes":10,"last_connection":"t1",'
        '"traffic_limit_bytes":100,"subscription_token":"tok"}'
    )
    assert before == export_mod.mutation_fingerprint((clients,))
    (clients / "bob.json").write_text('{"name":"bob"}')
    after = export_mod.mutation_fingerprint((clients,))
    assert before != after
    try:
        export_mod.require_no_mutation(before, after)
    except RuntimeError:
        pass
    else:
        raise AssertionError("torn snapshot mutation not detected")

# Telegram parts carry SHA256 checksums.
assert "telegramBackupPartSHA256" in telegram
assert "Part SHA256" in telegram and "Expected SHA256" in telegram

print("backup exact-clone fixture: ok")
