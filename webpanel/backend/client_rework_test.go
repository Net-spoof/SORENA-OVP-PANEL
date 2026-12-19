package main

import (
	"path/filepath"
	"strings"
	"testing"
)

// The old subscription link must die the moment rework starts, before any
// node/master credential is rotated, and neither link may serve configs
// while rework_in_progress is set.
func TestReworkRotatesTokenFirstAndBlocksLinks(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	oldToken := strings.Repeat("a", 48)
	newToken := strings.Repeat("b", 48)
	writeTestClient(t, dir, "alice", map[string]interface{}{
		"active": true, "status": "active",
		"subscription_token": oldToken,
	})
	if _, _, err := findClientBySubscriptionToken(oldToken); err != nil {
		t.Fatalf("old token should work before rework: %v", err)
	}

	clientPath := filepath.Join(dir, "database", "clients", "alice.json")
	data, err := readDelegatedClientData("alice")
	if err != nil {
		t.Fatal(err)
	}
	if err := clientReworkRotateTokenFirst(
		clientPath, data, newToken, "2026-12-19T00:00:00Z",
	); err != nil {
		t.Fatal(err)
	}

	if _, _, err := findClientBySubscriptionToken(oldToken); err == nil {
		t.Fatal("old link still works during rework; it could download new node configs")
	}
	if _, _, err := findClientBySubscriptionToken(newToken); err == nil {
		t.Fatal("new link must not serve configs while rework is in progress")
	}

	if err := clientReworkClearInProgress(clientPath, []string{"finland"}); err != nil {
		t.Fatal(err)
	}
	if _, _, err := findClientBySubscriptionToken(oldToken); err == nil {
		t.Fatal("old link revived after rework")
	}
	name, latest, err := findClientBySubscriptionToken(newToken)
	if err != nil {
		t.Fatalf("new link should work after rework: %v", err)
	}
	if name != "alice" {
		t.Fatalf("resolved name=%q", name)
	}
	if _, ok := latest["rework_in_progress"]; ok {
		t.Fatal("rework_in_progress flag was not cleared")
	}
	failed, _ := latest["rework_failed_nodes"].([]interface{})
	if len(failed) != 1 || failed[0] != "finland" {
		t.Fatalf("failed nodes not recorded: %v", latest["rework_failed_nodes"])
	}
}

// A stale index entry must not resurrect a rotated token: lookup re-verifies
// against the freshly read client JSON.
func TestFindClientBySubscriptionTokenReverifiesFreshJSON(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	oldToken := strings.Repeat("c", 48)
	newToken := strings.Repeat("d", 48)
	writeTestClient(t, dir, "bob", map[string]interface{}{
		"active": true, "status": "active",
		"subscription_token": oldToken,
	})
	// Warm the index with the old token.
	if _, ok := lookupSubscriptionToken(oldToken); !ok {
		t.Fatal("index lookup failed for current token")
	}
	// Rotate the token on disk without invalidating the index (simulating
	// a stale snapshot / external edit).
	clientPath := filepath.Join(dir, "database", "clients", "bob.json")
	data, err := readDelegatedClientData("bob")
	if err != nil {
		t.Fatal(err)
	}
	data["subscription_token"] = newToken
	if err := clientReworkWriteJSON(clientPath, data); err != nil {
		t.Fatal(err)
	}
	if _, _, err := findClientBySubscriptionToken(oldToken); err == nil {
		t.Fatal("stale index resurrected the rotated-away token")
	}
}
