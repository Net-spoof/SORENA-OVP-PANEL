package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gorilla/mux"
)

func TestExistingWireGuardEnrollmentRejectsUnauthenticatedAndDelegated(t *testing.T) {
	for _, role := range []string{"", delegatedRoleAdmin} {
		req := httptest.NewRequest(http.MethodPost, "/api/clients/legacy-fixture/wireguard/enable", nil)
		req = mux.SetURLVars(req, map[string]string{"name": "legacy-fixture"})
		req = req.WithContext(context.WithValue(req.Context(), delegatedPrincipalContextKey{}, delegatedPrincipal{Role: role}))
		rec := httptest.NewRecorder()
		enableExistingClientWireGuardHandler(rec, req)
		if rec.Code != http.StatusForbidden {
			t.Fatalf("role %q: %d", role, rec.Code)
		}
	}
}

func TestExistingWireGuardEnrollmentRejectsPathTraversal(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/api/clients/test/wireguard/enable", nil)
	req = mux.SetURLVars(req, map[string]string{"name": "../admin"})
	req = req.WithContext(context.WithValue(req.Context(), delegatedPrincipalContextKey{}, delegatedPrincipal{Role: delegatedRoleRoot}))
	rec := httptest.NewRecorder()
	enableExistingClientWireGuardHandler(rec, req)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("invalid name: %d", rec.Code)
	}
}

func TestWireGuardFlagStatusMetadata(t *testing.T) {
	var status masterWireGuardStatus
	if err := json.Unmarshal([]byte(`{"enabled":true,"flag":"🇩🇪","port":51820}`), &status); err != nil {
		t.Fatal(err)
	}
	if status.Flag != "🇩🇪" || status.Port != 51820 {
		t.Fatal("flag metadata not retained")
	}
	data, err := json.Marshal(status)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]interface{}
	if err := json.Unmarshal(data, &fields); err != nil || fields["flag"] != "🇩🇪" {
		t.Fatal("flag missing from public status")
	}
}

func TestWireGuardDownloadFilename(t *testing.T) {
	for _, tc := range []struct {
		name, location, want string
	}{
		{"wgwire", "", "wgwire.conf"},
		{"client_123", "", "client_123.conf"},
		{"alice-test", "", "alice-test.conf"},
		{"wgwire", "turkey", "wgwire-turkey.conf"},
	} {
		if got := wireGuardDownloadFilename(tc.name, tc.location); got != tc.want {
			t.Errorf("filename for %q/%q = %q, want %q", tc.name, tc.location, got, tc.want)
		}
	}
}
