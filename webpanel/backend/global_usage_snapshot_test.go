package main

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestGlobalUsageSnapshotReplacementAndFailure(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	path := filepath.Join(dir, "traffic", "global_usage_totals.json")
	publish := func(payload string) {
		t.Helper()
		temp := path + ".tmp"
		if err := os.WriteFile(temp, []byte(payload), 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(temp, path); err != nil {
			t.Fatal(err)
		}
	}
	publish(`{"format":"postgres-display-v1","totals":{"Alice":{"rx":9007199254740993,"tx":0,"total":9007199254740993}},"blocked":{}}`)
	for i := 0; i < 3; i++ {
		rx, _, total, ok := exactGlobalUsage("Alice")
		if !ok || rx != 9007199254740993 || total != rx {
			t.Fatalf("exact usage: %d %d %v", rx, total, ok)
		}
		if delegatedGlobalUsageMap()["Alice"] != total {
			t.Fatal("delegated accounting lost integer precision")
		}
	}
	publish(`{"format":"postgres-display-v1","totals":{"Alice":{"rx":0,"tx":0,"total":0}},"blocked":{}}`)
	if _, _, total, ok := exactGlobalUsage("Alice"); !ok || total != 0 {
		t.Fatalf("reset not visible: %d %v", total, ok)
	}
	if got := delegatedGlobalUsageMap(); len(got) != 1 || got["Alice"] != 0 {
		t.Fatalf("delegated reset not visible: %v", got)
	}
	publish("{")
	if _, _, _, ok := exactGlobalUsage("Alice"); ok || delegatedGlobalUsageMap() != nil {
		t.Fatal("corrupt replacement must not reuse stale totals")
	}
	publish(`{"totals":{"Alice":{"total":23}},"last":{}}`)
	if got := delegatedGlobalUsageMap()["Alice"]; got != 23 {
		t.Fatalf("legacy mirror compatibility: %d", got)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if _, _, _, ok := exactGlobalUsage("Alice"); ok || delegatedGlobalUsageMap() != nil {
		t.Fatal("missing mirror must not reuse stale totals")
	}
}

func TestDelegatedInventorySeparatesOwners(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	clients := filepath.Join(dir, "database", "clients")
	for name, payload := range map[string]string{
		"Alice.json": `{"owner_admin":"AgentA"}`,
		"alice.json": `{"owner_admin":"agenta"}`,
		"Bob.json": `{"name":"Bob","owner_admin":"agentB"}`,
		"root.json": `{}`,
		"bad.json": "{",
	} {
		if err := os.WriteFile(filepath.Join(clients, name), []byte(payload), 0600); err != nil {
			t.Fatal(err)
		}
	}
	inventory := delegatedClientInventory()
	a := delegatedNamesFromInventory(inventory, "agenta")
	b := delegatedNamesFromInventory(inventory, "AGENTB")
	if !reflect.DeepEqual(a, []string{"Alice", "alice"}) || !reflect.DeepEqual(b, []string{"Bob"}) {
		t.Fatalf("owner isolation: %v %v", a, b)
	}
	global := map[string]int64{"Alice": 110, "alice": 220, "Bob": 900, "root": 999}
	adminA := DelegatedAdmin{Username: "agenta", UsageSnapshots: map[string]int64{"Alice": 100, "alice": 200}}
	adminB := DelegatedAdmin{Username: "agentB", UsageSnapshots: map[string]int64{"Bob": 800}}
	updateDelegatedUsageForNames(&adminA, global, a)
	updateDelegatedUsageForNames(&adminB, global, b)
	if adminA.TrafficUsedBytes != 30 || adminB.TrafficUsedBytes != 100 {
		t.Fatalf("cross-owner usage: %d %d", adminA.TrafficUsedBytes, adminB.TrafficUsedBytes)
	}
}
