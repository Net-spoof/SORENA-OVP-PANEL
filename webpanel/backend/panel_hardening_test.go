package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeTestClient(t *testing.T, dir, name string, fields map[string]interface{}) {
	t.Helper()
	fields["name"] = name
	data, err := json.Marshal(fields)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "database", "clients", name+".json")
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	invalidateClientIndex()
}

// Bulk-delete must go through the real deletion path: retirement intent is
// persisted before any external step, and a failure to get deny/kill/revoke
// acknowledged is reported as pending, never as deleted.
func TestBulkDeletePersistsRetirementAndReportsPending(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	writeTestClient(t, dir, "victim", map[string]interface{}{"active": true, "status": "active"})
	req := httptest.NewRequest(http.MethodPost, "/api/clients/bulk-delete",
		strings.NewReader(`{"client_names":["victim","bad/name"]}`))
	rec := httptest.NewRecorder()
	bulkDeleteClientsHandler(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	var payload struct {
		Data BulkOperationResponse `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatal(err)
	}
	if payload.Data.SuccessCount != 0 {
		t.Fatalf("bulk-delete claimed success without acked deny/revoke: %+v", payload.Data)
	}
	var victim *BulkOperationResult
	for i := range payload.Data.Results {
		if payload.Data.Results[i].ClientName == "victim" {
			victim = &payload.Data.Results[i]
		}
	}
	if victim == nil || victim.Success || !victim.Pending {
		t.Fatalf("victim result must be pending failure: %+v", victim)
	}
	client, err := readDelegatedClientData("victim")
	if err != nil {
		t.Fatal(err)
	}
	if client[clientRetirementPendingKey] != true {
		t.Fatal("retirement intent was not persisted; deleted config could reconnect")
	}
	if !delegatedBool(client["wireguard_manual_disabled"]) {
		t.Fatal("manual-disable intent was not persisted for pending deletion")
	}
	// A retirement-pending client must stay blocked across admin resume.
	if reason := delegatedResumeBlockReason("victim", client); reason != "retirement_pending" {
		t.Fatalf("resume would unblock retiring client: %q", reason)
	}
}

func TestResumePreservesManualDisable(t *testing.T) {
	client := map[string]interface{}{"wireguard_manual_disabled": true}
	if reason := delegatedResumeBlockReason("x", client); reason != "inactive" {
		t.Fatalf("manual disable not preserved: %q", reason)
	}
}

func TestDelegatedReservationCeiling(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	writeTestClient(t, dir, "a", map[string]interface{}{"owner_admin": "agent", "traffic_limit_bytes": float64(600)})
	writeTestClient(t, dir, "b", map[string]interface{}{"owner_admin": "agent", "traffic_limit_bytes": float64(300)})
	writeTestClient(t, dir, "legacy-unlimited", map[string]interface{}{"owner_admin": "agent"})
	admin := DelegatedAdmin{Username: "agent", TrafficLimitBytes: 1000}
	if err := checkDelegatedReservation(admin, 100, ""); err != nil {
		t.Fatalf("exactly-at-pool reservation rejected: %v", err)
	}
	if err := checkDelegatedReservation(admin, 101, ""); err == nil {
		t.Fatal("over-pool reservation accepted")
	}
	if err := checkDelegatedReservation(admin, 0, ""); err == nil {
		t.Fatal("unlimited client accepted against finite pool")
	}
	// Editing an existing client excludes its own current quota.
	if err := checkDelegatedReservation(admin, 700, "a"); err != nil {
		t.Fatalf("edit within pool rejected: %v", err)
	}
	if err := checkDelegatedReservation(DelegatedAdmin{Username: "agent"}, 0, ""); err != nil {
		t.Fatalf("unlimited pool must allow unlimited client: %v", err)
	}
}

func TestStampFailureLeavesNoOwner(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	old := DelegatedAdminsDBPath
	DelegatedAdminsDBPath = filepath.Join(dir, "webpanel", "delegated_admins.json")
	t.Cleanup(func() { DelegatedAdminsDBPath = old })
	writeTestClient(t, dir, "orphan", map[string]interface{}{"active": true})
	if err := stampDelegatedClientOwner("orphan", "ghost-admin"); err == nil {
		t.Fatal("stamp for missing admin succeeded")
	}
	client, err := readDelegatedClientData("orphan")
	if err != nil {
		t.Fatal(err)
	}
	if owner, _ := client["owner_admin"].(string); owner != "" {
		t.Fatalf("failed stamp still wrote owner %q", owner)
	}
}

func TestLoginRateLimitLockout(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/api/login", nil)
	req.RemoteAddr = "203.0.113.7:1234"
	now := time.Now()
	for i := 0; i < loginMaxFailures; i++ {
		if loginLockedFor(req, "root", now) > 0 {
			t.Fatalf("locked early after %d failures", i)
		}
		recordLoginFailure(req, "root", now)
	}
	if loginLockedFor(req, "root", now) <= 0 {
		t.Fatal("not locked after max failures")
	}
	// Different username from same IP is a different bucket.
	if loginLockedFor(req, "other", now) > 0 {
		t.Fatal("lockout leaked across usernames")
	}
	recordLoginSuccess(req, "root")
	if loginLockedFor(req, "root", now) > 0 {
		t.Fatal("success did not clear lockout")
	}
}

func TestPaginationAndSearch(t *testing.T) {
	rows := make([]interface{}, 0, 120)
	for i := 0; i < 120; i++ {
		rows = append(rows, map[string]interface{}{"name": fmt.Sprintf("user-%03d", i)})
	}
	page, meta := paginateClientRows(rows, paginationParams{Requested: true, Page: 2, PerPage: 50})
	if len(page) != 50 || meta["total"] != 120 || meta["total_pages"] != 3 {
		t.Fatalf("page2 wrong: len=%d meta=%v", len(page), meta)
	}
	if clientRowName(page[0]) != "user-050" {
		t.Fatalf("unstable page start: %v", page[0])
	}
	found, meta := paginateClientRows(rows, paginationParams{Requested: true, Page: 1, PerPage: 50, Search: "USER-11"})
	if meta["total"] != 10 || len(found) != 10 {
		t.Fatalf("search wrong: %v len=%d", meta, len(found))
	}
	req := httptest.NewRequest(http.MethodGet, "/api/clients", nil)
	if parsePagination(req).Requested {
		t.Fatal("pagination must be opt-in for API compatibility")
	}
}

func TestClientIndexTokenAndOwnerLookup(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	token := strings.Repeat("ab", 24)
	writeTestClient(t, dir, "alice", map[string]interface{}{
		"owner_admin": "agent", "subscription_token": token, "traffic_limit_bytes": float64(10),
	})
	name, ok := lookupSubscriptionToken(token)
	if !ok || name != "alice" {
		t.Fatalf("token lookup failed: %q %v", name, ok)
	}
	if _, ok := lookupSubscriptionToken(strings.Repeat("cd", 24)); ok {
		t.Fatal("bogus token resolved")
	}
	if owner := delegatedClientOwner("alice"); owner != "agent" {
		t.Fatalf("owner lookup failed: %q", owner)
	}
	if names := delegatedOwnedClientNames("AGENT"); len(names) != 1 || names[0] != "alice" {
		t.Fatalf("owned names wrong: %v", names)
	}
	// Written client metadata must be 0600.
	if err := writeDelegatedClientData("alice", map[string]interface{}{"name": "alice"}); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(filepath.Join(dir, "database", "clients", "alice.json"))
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0600 {
		t.Fatalf("client metadata mode=%o want 600", info.Mode().Perm())
	}
}

func TestMirrorStalenessGate(t *testing.T) {
	dir := withIdentityTestDataDir(t)
	now := time.Now().UTC()
	if delegatedMirrorFresh(now) {
		t.Fatal("missing mirror reported fresh")
	}
	path := filepath.Join(dir, "traffic", "global_usage_totals.json")
	if err := os.WriteFile(path, []byte(`{"totals":{}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if !delegatedMirrorFresh(now) {
		t.Fatal("new mirror not fresh")
	}
	old := now.Add(-time.Hour)
	if err := os.Chtimes(path, old, old); err != nil {
		t.Fatal(err)
	}
	if delegatedMirrorFresh(now) {
		t.Fatal("stale mirror reported fresh")
	}
	admin := DelegatedAdmin{Active: true, TrafficLimitBytes: 10, TrafficUsedBytes: 10}
	if reason := delegatedReasonWithMirrorStaleness(admin, now, false); reason != "" {
		t.Fatalf("suspended on stale mirror: %q", reason)
	}
	admin.Suspended = true
	admin.SuspendReason = "traffic_exhausted"
	admin.TrafficUsedBytes = 0
	if reason := delegatedReasonWithMirrorStaleness(admin, now, false); reason != "traffic_exhausted" {
		t.Fatalf("lifted suspension on stale mirror: %q", reason)
	}
}

func TestSecurityHeadersAndBodyLimit(t *testing.T) {
	handler := panelSecurityMiddleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		buf := make([]byte, 2<<20)
		n, _ := r.Body.Read(buf)
		_, _ = w.Write([]byte(fmt.Sprintf("%d", n)))
	}))
	req := httptest.NewRequest(http.MethodPost, "/api/login", strings.NewReader(strings.Repeat("x", 2<<20)))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Header().Get("X-Content-Type-Options") != "nosniff" ||
		rec.Header().Get("X-Frame-Options") != "DENY" ||
		rec.Header().Get("Content-Security-Policy") == "" {
		t.Fatalf("missing security headers: %v", rec.Header())
	}
	if rec.Body.String() == fmt.Sprintf("%d", 2<<20) {
		t.Fatal("body ceiling not enforced")
	}
}

func TestCapacityReportIsHonest(t *testing.T) {
	report := capacityReport()
	ceilings, _ := report["concurrent_connection_ceilings"].(map[string]interface{})
	if ceilings == nil || !strings.Contains(fmt.Sprintf("%v", ceilings["note"]), "NOT yet supported") {
		t.Fatalf("capacity report must not claim 5000 concurrent: %v", report)
	}
	for key, want := range map[string]int{
		"openvpn_master_main":         8192,
		"openvpn_master_per_location": 63,
		"openvpn_per_node":            4096,
		"ikev2_master":                65521,
	} {
		if got, _ := ceilings[key].(int); got != want {
			t.Fatalf("capacity ceiling %s = %v, want %d", key, ceilings[key], want)
		}
	}
	unsupported, _ := report["unsupported_protocols"].([]map[string]interface{})
	if len(unsupported) != 3 {
		t.Fatalf("unsupported protocols incomplete: %v", unsupported)
	}
}
