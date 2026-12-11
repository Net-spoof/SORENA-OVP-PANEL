package main

import (
    "context"
    "net/http"
    "net/http/httptest"
    "testing"

    "github.com/gorilla/mux"
)

func TestExistingWireGuardEnrollmentRejectsUnauthenticatedAndDelegated(t *testing.T) {
    for _, role := range []string{"", delegatedRoleAdmin} {
        req := httptest.NewRequest(http.MethodPost, "/api/clients/legacy-fixture/wireguard/enable", nil)
        req = mux.SetURLVars(req,map[string]string{"name":"legacy-fixture"})
        req = req.WithContext(context.WithValue(req.Context(),delegatedPrincipalContextKey{},delegatedPrincipal{Role:role}))
        rec := httptest.NewRecorder()
        enableExistingClientWireGuardHandler(rec,req)
        if rec.Code != http.StatusForbidden { t.Fatalf("role %q: %d",role,rec.Code) }
    }
}

func TestExistingWireGuardEnrollmentRejectsPathTraversal(t *testing.T) {
    req:=httptest.NewRequest(http.MethodPost,"/api/clients/test/wireguard/enable",nil)
    req=mux.SetURLVars(req,map[string]string{"name":"../admin"})
    req=req.WithContext(context.WithValue(req.Context(),delegatedPrincipalContextKey{},delegatedPrincipal{Role:delegatedRoleRoot}))
    rec:=httptest.NewRecorder()
    enableExistingClientWireGuardHandler(rec,req)
    if rec.Code!=http.StatusBadRequest {t.Fatalf("invalid name: %d",rec.Code)}
}
