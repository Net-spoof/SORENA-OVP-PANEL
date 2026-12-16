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
	called := false
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/clients" || r.Header.Get("Authorization") != "Bearer test-token" {
			t.Errorf("wrong replacement request")
			w.WriteHeader(400)
			return
		}
		called = true
		_, _ = w.Write([]byte(`{"success":true}`))
	}))
	defer server.Close()
	node := preserveNodeIdentity(NodeConfig{ID: "finland", AgentURL: "http://old:8091"}, NodeConfig{ID: "turkey", AgentURL: server.URL + "/", Token: "test-token"})
	if !clientHasNode(map[string]interface{}{"nodes": []interface{}{"finland"}}, node.ID) {
		t.Fatal("old assignment lost")
	}
	if err := createClientOnNode(node, "existing"); err != nil || !called {
		t.Fatalf("replacement provisioning: %v", err)
	}
}

func TestNodeControlUsesLoopbackManagementTransport(t *testing.T) {
	for _, tc := range []struct {
		agent, public, want string
	}{
		{"http://127.0.0.1:8091", "192.0.2.10", "http://127.0.0.1:5024/block-client?name=alice"},
		{"http://[::1]:8091", "192.0.2.10", "http://[::1]:5024/block-client?name=alice"},
		{"http://localhost:8091", "192.0.2.10", "http://localhost:5024/block-client?name=alice"},
		{"http://agent.example:8091", "192.0.2.10", "http://192.0.2.10:5024/block-client?name=alice"},
		{"http://agent.example:8091", "", "http://agent.example:5024/block-client?name=alice"},
	} {
		got, err := nodeControlEndpoint(NodeConfig{AgentURL: tc.agent, PublicIP: tc.public}, "/block-client", "alice")
		if err != nil || got != tc.want {
			t.Fatalf("control endpoint: got %q want %q err=%v", got, tc.want, err)
		}
	}
}

func TestNodeProfileCreateNeedsAcknowledgement(t *testing.T) {
	for _, tc := range []struct {
		name   string
		status int
		body   string
		ok     bool
	}{
		{"current agent", 200, `{"success":true,"name":"alice"}`, true},
		{"legacy agent", 200, `{"success":true}`, true},
		{"wrong client", 200, `{"success":true,"name":"bob"}`, false},
		{"proxy page", 200, `<html>unexpected response</html>`, false},
		{"no acknowledgement", 200, `{"name":"alice"}`, false},
		{"agent failure", 500, `{"success":false}`, false},
		{"redirect", 302, `{"success":true}`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/clients" || r.Header.Get("Authorization") != "Bearer fixture" {
					t.Errorf("unexpected provisioning request to %s", r.URL.Path)
				}
				w.Header().Set("Location", "/unexpected")
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			t.Cleanup(server.Close)
			err := createClientOnNode(NodeConfig{ID: "qa", AgentURL: server.URL, Token: "fixture"}, "alice")
			if (err == nil) != tc.ok {
				t.Fatalf("unexpected provisioning result: %v", err)
			}
		})
	}
}
