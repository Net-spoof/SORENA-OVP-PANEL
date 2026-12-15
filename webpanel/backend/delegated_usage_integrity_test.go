package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestDelegatedUsageMirrorFailurePreservesBaseline(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	clientDir := filepath.Join(dir, "database", "clients")
	for _, name := range []string{"Alice", "alice"} {
		if err := os.WriteFile(filepath.Join(clientDir, name+".json"), []byte(`{"owner_admin":"agent"}`), 0600); err != nil {
			t.Fatal(err)
		}
	}
	admin := DelegatedAdmin{Username: "agent", TrafficUsedBytes: 500, UsageSnapshots: map[string]int64{"Alice": 100, "alice": 200}}
	mirror := filepath.Join(dir, "traffic", "global_usage_totals.json")
	for _, payload := range []string{"", "{", `{}`, `{"totals":{}}`, `{"totals":{"Alice":null,"alice":{"total":-1}}}`, `{"totals":{"Alice":{"total":"bad"},"alice":{"rx":0}}}`} {
		if err := os.WriteFile(mirror, []byte(payload), 0600); err != nil {
			t.Fatal(err)
		}
		if updateDelegatedUsageRecord(&admin, delegatedGlobalUsageMap()) || admin.TrafficUsedBytes != 500 || admin.UsageSnapshots["Alice"] != 100 || admin.UsageSnapshots["alice"] != 200 {
			t.Fatalf("unknown usage altered baseline: %q %+v", payload, admin)
		}
	}
	if err := os.Remove(mirror); err != nil {
		t.Fatal(err)
	}
	if updateDelegatedUsageRecord(&admin, delegatedGlobalUsageMap()) {
		t.Fatal("missing mirror altered baseline")
	}
	if err := os.WriteFile(mirror, []byte(`{"totals":{"Alice":{"total":130}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if !updateDelegatedUsageRecord(&admin, delegatedGlobalUsageMap()) || admin.TrafficUsedBytes != 530 || admin.UsageSnapshots["alice"] != 200 {
		t.Fatalf("partial mirror failed: %+v", admin)
	}
	if err := os.WriteFile(mirror, []byte(`{"totals":{"Alice":{"total":130},"alice":{"total":240}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if !updateDelegatedUsageRecord(&admin, delegatedGlobalUsageMap()) || admin.TrafficUsedBytes != 570 {
		t.Fatalf("recovered mirror double charged: %+v", admin)
	}
	if updateDelegatedUsageRecord(&admin, delegatedGlobalUsageMap()) || admin.TrafficUsedBytes != 570 {
		t.Fatal("replay changed usage")
	}
	// An explicit valid zero is different from an absent row.
	if !updateDelegatedUsageRecord(&admin, map[string]int64{"Alice": 0}) || admin.TrafficUsedBytes != 570 || admin.UsageSnapshots["Alice"] != 0 {
		t.Fatal("explicit reset baseline not changed without refund")
	}
	if !updateDelegatedUsageRecord(&admin, map[string]int64{"Alice": 7}) || admin.TrafficUsedBytes != 577 {
		t.Fatal("post-reset traffic not charged")
	}
}

func TestDelegatedUsageMirrorIntegerPrecision(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	if err := os.WriteFile(filepath.Join(dir, "traffic", "global_usage_totals.json"), []byte(`{"totals":{"Exact":{"total":9007199254740993},"Zero":{"total":0,"rx":10,"tx":20},"Fallback":{"rx":11,"tx":12},"Overflow":{"rx":9223372036854775807,"tx":1}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	got := delegatedGlobalUsageMap()
	if got["Exact"] != 9007199254740993 || got["Zero"] != 0 || got["Fallback"] != 23 {
		t.Fatalf("unexpected totals: %v", got)
	}
	if _, ok := got["Overflow"]; ok {
		t.Fatal("overflow accepted")
	}
}

func TestDelegatedMonitorPersistsResetBaseline(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	old := DelegatedAdminsDBPath
	DelegatedAdminsDBPath = filepath.Join(dir, "webpanel", "delegated_admins.json")
	t.Cleanup(func() { DelegatedAdminsDBPath = old })
	if err := os.WriteFile(filepath.Join(dir, "database", "clients", "alice.json"), []byte(`{"owner_admin":"agent"}`), 0600); err != nil {
		t.Fatal(err)
	}
	if err := saveDelegatedAdminsLocked([]DelegatedAdmin{{Username: "agent", Active: true, TrafficUsedBytes: 100, UsageSnapshots: map[string]int64{"alice": 100}}}); err != nil {
		t.Fatal(err)
	}
	mirror := filepath.Join(dir, "traffic", "global_usage_totals.json")
	if err := os.WriteFile(mirror, []byte(`{"totals":{"alice":{"total":0}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	reconcileAllDelegatedAdmins(false)
	admins, err := loadDelegatedAdminsLocked()
	if err != nil || len(admins) != 1 || admins[0].UsageSnapshots["alice"] != 0 || admins[0].TrafficUsedBytes != 100 {
		t.Fatalf("reset baseline not persisted: %+v %v", admins, err)
	}
	if err := os.WriteFile(mirror, []byte(`{"totals":{"alice":{"total":20}}}`), 0600); err != nil {
		t.Fatal(err)
	}
	reconcileAllDelegatedAdmins(false)
	admins, err = loadDelegatedAdminsLocked()
	if err != nil || len(admins) != 1 || admins[0].TrafficUsedBytes != 120 {
		t.Fatalf("post-reset traffic not persisted: %+v %v", admins, err)
	}
}
