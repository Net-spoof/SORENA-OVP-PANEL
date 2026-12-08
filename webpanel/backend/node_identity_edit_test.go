package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestNodeReplacementPreservesLogicalID(t *testing.T) {
	old := NodeConfig{ID: "finland", Name: "Finland", Location: "FI", AgentURL: "http://old:8091", Token: "test-token", CreatedAt: "original", Enabled: true}
	called := false
	newNode := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/clients" || r.Header.Get("Authorization") != "Bearer test-token" { t.Errorf("incorrect replacement API request"); w.WriteHeader(400); return }
		called = true
		_, _ = w.Write([]byte(`{"success":true}`))
	}))
	defer newNode.Close()
	patch := NodeConfig{ID: "turkey", Name: "Turkey", Location: "TR", AgentURL: newNode.URL+"/", PublicIP: "192.0.2.2", Enabled: true}
	got := mergeNodeEdit(old, patch)
	if got.ID != old.ID || got.CreatedAt != old.CreatedAt || got.Token != old.Token || got.AgentURL != newNode.URL || got.Name != "Turkey" || got.Location != "TR" {
		t.Fatalf("logical identity or replacement endpoint incorrect: %+v", got)
	}
	data := map[string]interface{}{"nodes": []interface{}{"finland"}}
	if !clientHasNode(data, got.ID) {
		t.Fatal("old client node assignment was lost")
	}
	if err := createClientOnNode(got, "existing"); err != nil || !called { t.Fatalf("could not provision via replacement endpoint: %v",err) }
}
