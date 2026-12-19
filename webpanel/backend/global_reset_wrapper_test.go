package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestCallResetNodeAcknowledgement(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.Header.Get("Authorization") != "Bearer test-token" {
			t.Error("invalid node control request")
		}
		if r.URL.Path != "/block-client" && r.URL.Path != "/unblock-client" {
			t.Errorf("unexpected node control path %q", r.URL.Path)
			http.NotFound(w, r)
			return
		}
		name := r.URL.Query().Get("name")
		if name == "redirect" {
			http.Redirect(w, r, "/unexpected", http.StatusFound)
			return
		}
		if name == "mismatched" {
			name = "other"
		}
		_ = json.NewEncoder(w).Encode(map[string]any{"success": true, "name": name})
	}))
	t.Cleanup(server.Close)

	originalClient := resetNodeHTTPClient
	transport := originalClient.Transport.(*http.Transport).Clone()
	if transport.Proxy != nil {
		t.Fatal("node control transport uses a proxy")
	}
	dialer := &net.Dialer{}
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		if address != "node.test:5024" {
			return nil, fmt.Errorf("unexpected node control address %q", address)
		}
		return dialer.DialContext(ctx, network, server.Listener.Addr().String())
	}
	client := *originalClient
	client.Transport = transport
	resetNodeHTTPClient = &client
	t.Cleanup(func() {
		resetNodeHTTPClient = originalClient
	})

	node := resetNode{AgentURL: "http://node.test:8091", Token: "test-token"}
	for _, tc := range []struct {
		path string
		name string
		want bool
	}{
		{"/block-client", "client+one", true},
		{"/unblock-client", "client+one", true},
		{"/block-client", "mismatched", false},
		{"/unblock-client", "redirect", false},
	} {
		if got := callResetNode(node, tc.path, tc.name); got != tc.want {
			t.Errorf("callResetNode(%q, %q) = %t, want %t", tc.path, tc.name, got, tc.want)
		}
	}
}
