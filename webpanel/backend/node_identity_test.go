package main

import (
    "net/http"
    "net/http/httptest"
    "testing"
)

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

func TestReplacementProvisionsUsingOldLogicalID(t *testing.T) {
    called:=false
    server:=httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){
        if r.URL.Path!="/clients" || r.Header.Get("Authorization")!="Bearer test-token" {t.Errorf("wrong replacement request"); w.WriteHeader(400);return}
        called=true
        _,_=w.Write([]byte(`{"success":true}`))
    }))
    defer server.Close()
    node:=preserveNodeIdentity(NodeConfig{ID:"finland",AgentURL:"http://old:8091"},NodeConfig{ID:"turkey",AgentURL:server.URL+"/",Token:"test-token"})
    if !clientHasNode(map[string]interface{}{"nodes":[]interface{}{"finland"}},node.ID){t.Fatal("old assignment lost")}
    if err:=createClientOnNode(node,"existing");err!=nil||!called{t.Fatalf("replacement provisioning: %v",err)}
}
