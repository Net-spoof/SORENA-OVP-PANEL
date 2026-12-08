package main

import "testing"

func TestNodeEndpointReplacementPreservesID(t *testing.T) {
	old := NodeConfig{ID: "turkey", Name: "Turkey", AgentURL: "http://old.example:8091"}
	patch := NodeConfig{ID: "germany", Name: "Germany", Location: "DE", AgentURL: "http://new.example:8091/"}
	got := preserveNodeIdentity(old, patch)
	if got.ID != old.ID || got.AgentURL != "http://new.example:8091" || got.Name != "Germany" || got.Location != "DE" {
		t.Fatalf("replacement lost identity or endpoint: %+v", got)
	}
	if got := preserveNodeIdentity(old, NodeConfig{Name: "Renamed"}); got.ID != old.ID || got.AgentURL != old.AgentURL {
		t.Fatalf("rename lost node identity or endpoint: %+v", got)
	}
}
