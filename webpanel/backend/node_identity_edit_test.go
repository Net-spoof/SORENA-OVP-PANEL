package main

import "testing"

func TestNodeReplacementPreservesLogicalID(t *testing.T) {
	old := NodeConfig{ID: "finland", Name: "Finland", Location: "FI", AgentURL: "http://old:8091", Token: "test-token", CreatedAt: "original", Enabled: true}
	patch := NodeConfig{ID: "turkey", Name: "Turkey", Location: "TR", AgentURL: "http://new:8091/", PublicIP: "192.0.2.2", Enabled: true}
	got := mergeNodeEdit(old, patch)
	if got.ID != old.ID || got.CreatedAt != old.CreatedAt || got.Token != old.Token || got.AgentURL != "http://new:8091" || got.Name != "Turkey" || got.Location != "TR" {
		t.Fatalf("logical identity or replacement endpoint incorrect: %+v", got)
	}
	data := map[string]interface{}{"nodes": []interface{}{"finland"}}
	if !clientHasNode(data, got.ID) {
		t.Fatal("old client node assignment was lost")
	}
}
