package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/mux"
)

const (
	delegatedRoleRoot  = "root"
	delegatedRoleAdmin = "delegated_admin"
)

var (
	DelegatedAdminsDBPath     = filepath.Join(DataBaseDir, "webpanel", "delegated_admins.json")
	delegatedAdminsMu         sync.Mutex
	delegatedUsernameRE       = regexp.MustCompile(`^[A-Za-z0-9._-]{3,64}$`)
	errDelegatedQuotaOverflow = errors.New("Traffic credit exceeds the supported range")
)

type DelegatedAdmin struct {
	Username          string           `json:"username"`
	PasswordHash      string           `json:"password_hash"`
	Active            bool             `json:"active"`
	TrafficLimitBytes int64            `json:"traffic_limit_bytes"`
	TrafficUsedBytes  int64            `json:"traffic_used_bytes"`
	ExpiresAt         time.Time        `json:"expires_at"`
	CreatedAt         time.Time        `json:"created_at"`
	UpdatedAt         time.Time        `json:"updated_at"`
	LastLogin         time.Time        `json:"last_login"`
	Suspended         bool             `json:"suspended"`
	SuspendReason     string           `json:"suspend_reason,omitempty"`
	UsageSnapshots    map[string]int64 `json:"usage_snapshots,omitempty"`
	// Enforcement state machine: "" (settled), "suspend_pending" or
	// "resume_pending". Pending states are persisted and retried by the
	// monitor with backoff until every backend acknowledges.
	EnforcementState    string    `json:"enforcement_state,omitempty"`
	EnforcementAttempts int       `json:"enforcement_attempts,omitempty"`
	EnforcementError    string    `json:"enforcement_error,omitempty"`
	EnforcementRetryAt  time.Time `json:"enforcement_retry_at,omitempty"`
}

type delegatedPrincipal struct {
	Username string
	Role     string
}

type delegatedPrincipalContextKey struct{}

type delegatedAdminView struct {
	Username              string    `json:"username"`
	Active                bool      `json:"active"`
	TrafficLimitBytes     int64     `json:"traffic_limit_bytes"`
	TrafficUsedBytes      int64     `json:"traffic_used_bytes"`
	TrafficRemainingBytes int64     `json:"traffic_remaining_bytes"`
	ExpiresAt             time.Time `json:"expires_at"`
	DaysRemaining         int       `json:"days_remaining"`
	CreatedAt             time.Time `json:"created_at"`
	UpdatedAt             time.Time `json:"updated_at"`
	LastLogin             time.Time `json:"last_login"`
	Suspended             bool      `json:"suspended"`
	SuspendReason         string    `json:"suspend_reason,omitempty"`
	Status                string    `json:"status"`
	ClientCount           int       `json:"client_count"`
	EnforcementState      string    `json:"enforcement_state,omitempty"`
	EnforcementError      string    `json:"enforcement_error,omitempty"`
	ReservedBytes         int64     `json:"reserved_bytes"`
}

type createDelegatedAdminRequest struct {
	Username          string `json:"username"`
	Password          string `json:"password"`
	TrafficLimitBytes int64  `json:"traffic_limit_bytes"`
	ExpirationDays    int    `json:"expiration_days"`
}

type delegatedTrafficTopupRequest struct {
	Bytes int64 `json:"bytes"`
}

type delegatedTimeTopupRequest struct {
	Days int `json:"days"`
}

type delegatedPasswordRequest struct {
	Password string `json:"password"`
}

func loadDelegatedAdminsLocked() ([]DelegatedAdmin, error) {
	data, err := os.ReadFile(DelegatedAdminsDBPath)
	if err != nil {
		if os.IsNotExist(err) {
			return []DelegatedAdmin{}, nil
		}
		return nil, err
	}

	if len(bytes.TrimSpace(data)) == 0 {
		return []DelegatedAdmin{}, nil
	}

	var admins []DelegatedAdmin
	if err := json.Unmarshal(data, &admins); err != nil {
		return nil, fmt.Errorf("parse delegated admin database: %w", err)
	}

	for i := range admins {
		if admins[i].UsageSnapshots == nil {
			admins[i].UsageSnapshots = map[string]int64{}
		}
	}

	return admins, nil
}

func saveDelegatedAdminsLocked(admins []DelegatedAdmin) error {
	if err := os.MkdirAll(filepath.Dir(DelegatedAdminsDBPath), 0755); err != nil {
		return err
	}

	data, err := json.MarshalIndent(admins, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')

	tmp := DelegatedAdminsDBPath + ".tmp"
	if err := os.WriteFile(tmp, data, 0600); err != nil {
		return err
	}
	if err := os.Rename(tmp, DelegatedAdminsDBPath); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return os.Chmod(DelegatedAdminsDBPath, 0600)
}

func delegatedAdminIndex(admins []DelegatedAdmin, username string) int {
	for i := range admins {
		if strings.EqualFold(strings.TrimSpace(admins[i].Username), strings.TrimSpace(username)) {
			return i
		}
	}
	return -1
}

func getDelegatedAdmin(username string) (DelegatedAdmin, bool, error) {
	delegatedAdminsMu.Lock()
	defer delegatedAdminsMu.Unlock()

	admins, err := loadDelegatedAdminsLocked()
	if err != nil {
		return DelegatedAdmin{}, false, err
	}
	idx := delegatedAdminIndex(admins, username)
	if idx < 0 {
		return DelegatedAdmin{}, false, nil
	}
	return admins[idx], true, nil
}

func loadRootAdmin() (Admin, error) {
	var admin Admin
	data, err := os.ReadFile(AdminDBPath)
	if err != nil {
		return admin, err
	}
	if err := json.Unmarshal(data, &admin); err != nil {
		return admin, err
	}
	return admin, nil
}

func currentDelegatedPrincipal(r *http.Request) delegatedPrincipal {
	value, _ := r.Context().Value(delegatedPrincipalContextKey{}).(delegatedPrincipal)
	return value
}

// Build the ownership inventory once per full monitor pass, rather than
// opening every client JSON once per delegated admin.
// Ownership inventory comes from the cached client index; the previous
// implementation re-read and re-parsed every client JSON on each call,
// including under delegatedAdminsMu on every delegated-admin request.
func delegatedClientInventory() map[string][]string {
	snap := getClientIndex(clientIndexMaxAge)
	result := make(map[string][]string, len(snap.byOwner))
	for owner, names := range snap.byOwner {
		// Restore the stored owner casing from any entry.
		display := owner
		if len(names) > 0 {
			if e := snap.byName[names[0]]; e != nil && e.Owner != "" {
				display = e.Owner
			}
		}
		result[display] = append([]string(nil), names...)
	}
	return result
}

func delegatedNamesFromInventory(inventory map[string][]string, username string) []string {
	result := make([]string, 0)
	for owner, names := range inventory {
		if strings.EqualFold(owner, username) {
			result = append(result, names...)
		}
	}
	sort.Strings(result)
	return result
}

func delegatedOwnedClientNames(username string) []string {
	return delegatedNamesFromInventory(delegatedClientInventory(), username)
}

func delegatedClientOwner(name string) string {
	name = strings.TrimSpace(name)
	if name == "" || filepath.Base(name) != name || strings.ContainsAny(name, `/\\`) {
		return ""
	}
	if e := getClientIndex(clientIndexMaxAge).byName[name]; e != nil {
		return e.Owner
	}
	// Index miss (e.g. file created externally within the cache window):
	// fall back to reading just this one file, never a full scan.
	client, err := readDelegatedClientData(name)
	if err != nil {
		return ""
	}
	owner := strings.TrimSpace(fmt.Sprintf("%v", client["owner_admin"]))
	if owner == "<nil>" {
		return ""
	}
	return owner
}

func delegatedOwnsClient(username, name string) bool {
	owner := delegatedClientOwner(name)
	return owner != "" && strings.EqualFold(owner, username)
}

// Read only per-client totals, using integer decoding. Missing or malformed
// rows are unknown, not zero; callers must preserve their accounting baseline.
func delegatedGlobalUsageMap() map[string]int64 {
	totals := globalUsageRawTotals()
	if totals == nil {
		return nil
	}
	result := make(map[string]int64, len(totals))
	for rawName, raw := range totals {
		var row struct {
			Total *int64 `json:"total"`
			RX    *int64 `json:"rx"`
			TX    *int64 `json:"tx"`
		}
		if json.Unmarshal(raw, &row) != nil {
			continue
		}
		var total int64
		switch {
		case row.Total != nil && *row.Total >= 0:
			total = *row.Total
		case row.Total == nil && row.RX != nil && row.TX != nil &&
			*row.RX >= 0 && *row.TX >= 0 && *row.RX <= int64(1<<63-1)-*row.TX:
			total = *row.RX + *row.TX
		default:
			continue
		}
		// Existing client identity is exact/case-sensitive.
		if rawName != "" && strings.TrimSpace(rawName) == rawName {
			result[rawName] = total
		}
	}
	return result
}

func delegatedInt64(value interface{}) int64 {
	switch v := value.(type) {
	case float64:
		return int64(v)
	case float32:
		return int64(v)
	case int:
		return int64(v)
	case int64:
		return v
	case int32:
		return int64(v)
	case json.Number:
		n, _ := v.Int64()
		return n
	case string:
		var n int64
		_, _ = fmt.Sscanf(strings.TrimSpace(v), "%d", &n)
		return n
	default:
		return 0
	}
}

func delegatedEffectiveReason(admin DelegatedAdmin, now time.Time) string {
	if !admin.Active {
		return "disabled"
	}
	if !admin.ExpiresAt.IsZero() && !now.Before(admin.ExpiresAt) {
		return "expired"
	}
	if admin.TrafficLimitBytes > 0 && admin.TrafficUsedBytes >= admin.TrafficLimitBytes {
		return "traffic_exhausted"
	}
	return ""
}

const delegatedMirrorMaxAge = 180 * time.Second

// delegatedMirrorFresh is the gate for quota decisions that depend on the
// usage mirror (creating clients, raising quotas, suspending for traffic).
func delegatedMirrorFresh(now time.Time) bool {
	age, ok := globalUsageMirrorAge(now)
	return ok && age <= delegatedMirrorMaxAge && age >= -time.Minute
}

// delegatedReservedBytes sums the per-client traffic quotas of an admin's
// clients. unlimited=true when any owned client has no quota, which is
// only acceptable when the admin pool itself is unlimited.
func delegatedReservedBytes(username string, excludeName string) (total int64, unlimited bool) {
	snap := getClientIndex(2 * time.Second)
	for _, name := range snap.byOwner[strings.ToLower(strings.TrimSpace(username))] {
		if name == excludeName {
			continue
		}
		e := snap.byName[name]
		if e == nil {
			continue
		}
		if e.TrafficLimit <= 0 {
			unlimited = true
			continue
		}
		if total > (1<<63-1)-e.TrafficLimit {
			return 1<<63 - 1, unlimited
		}
		total += e.TrafficLimit
	}
	return total, unlimited
}

// checkDelegatedReservation enforces the pool ceiling on the SUM of client
// quotas, so a reseller cannot promise more than the pool holds. A finite
// pool requires every client to carry a finite quota.
func checkDelegatedReservation(admin DelegatedAdmin, newClientQuota int64, excludeName string) error {
	if admin.TrafficLimitBytes <= 0 {
		return nil // unlimited pool
	}
	if newClientQuota <= 0 {
		return fmt.Errorf("a finite traffic quota is required: the admin pool is finite, unlimited clients would oversell it")
	}
	// Existing unlimited clients do not block new finite-quota clients:
	// they reserve nothing, and the pool's hard usage cap still cuts every
	// owned client when the admin pool is exhausted. Only the sum of
	// finite reservations must fit the pool.
	reserved, _ := delegatedReservedBytes(admin.Username, excludeName)
	if reserved > admin.TrafficLimitBytes-newClientQuota {
		return fmt.Errorf("quota reservation exceeds the admin pool: reserved=%d requested=%d pool=%d", reserved, newClientQuota, admin.TrafficLimitBytes)
	}
	return nil
}

// checkDelegatedQuotaReservation validates a quota edit on an owned client.
func checkDelegatedQuotaReservation(clientData map[string]interface{}, newQuota int64) error {
	owner := strings.TrimSpace(fmt.Sprintf("%v", clientData["owner_admin"]))
	if owner == "" || owner == "<nil>" {
		return nil
	}
	admin, exists, err := getDelegatedAdmin(owner)
	if err != nil {
		return fmt.Errorf("unable to validate admin pool reservation")
	}
	if !exists {
		return fmt.Errorf("client owner admin no longer exists")
	}
	name := strings.TrimSpace(fmt.Sprintf("%v", clientData["name"]))
	return checkDelegatedReservation(admin, newQuota, name)
}

func updateDelegatedUsageRecord(admin *DelegatedAdmin, global map[string]int64) bool {
	return updateDelegatedUsageForNames(admin, global, delegatedOwnedClientNames(admin.Username))
}

func updateDelegatedUsageForNames(admin *DelegatedAdmin, global map[string]int64, names []string) bool {
	changed := false
	if admin.TrafficUsedBytes < 0 {
		admin.TrafficUsedBytes = 0
		changed = true
	}
	if admin.UsageSnapshots == nil {
		admin.UsageSnapshots = map[string]int64{}
	}

	for _, clientName := range names {
		key := strings.TrimSpace(clientName)
		current, present := global[key]
		if !present || current < 0 {
			continue // a failed or incomplete mirror is not a counter reset
		}
		previous, exists := admin.UsageSnapshots[key]
		if !exists || previous < 0 {
			// New ownership starts from the current global counter. Future deltas are charged.
			admin.UsageSnapshots[key] = current
			changed = true
			continue
		}
		if current > previous {
			delta := current - previous
			if room := math.MaxInt64 - admin.TrafficUsedBytes; delta > room {
				delta = room
			}
			admin.TrafficUsedBytes += delta
		}
		// A per-client traffic reset must never refund the delegated-admin pool.
		if current != previous {
			admin.UsageSnapshots[key] = current
			changed = true
		}
	}

	return changed
}

// delegatedReasonWithMirrorStaleness: when the usage mirror is stale we do
// not newly suspend for traffic_exhausted on old numbers, and we do not
// lift an existing traffic suspension either. Expiry/disabled are local
// facts and always apply.
func delegatedReasonWithMirrorStaleness(admin DelegatedAdmin, now time.Time, mirrorFresh bool) string {
	reason := delegatedEffectiveReason(admin, now)
	if reason == "traffic_exhausted" && !mirrorFresh && !admin.Suspended {
		return ""
	}
	if reason == "" && !mirrorFresh && admin.Suspended && admin.SuspendReason == "traffic_exhausted" {
		return "traffic_exhausted"
	}
	return reason
}

func enforcementBackoff(attempts int) time.Duration {
	d := time.Duration(1<<min(attempts, 6)) * 15 * time.Second
	if d > 15*time.Minute {
		d = 15 * time.Minute
	}
	return d
}

// applyDelegatedEnforcement runs the suspend/resume workers and records the
// outcome in the persisted state machine. It returns the updated admin.
func applyDelegatedEnforcement(admin DelegatedAdmin) DelegatedAdmin {
	var err error
	switch admin.EnforcementState {
	case "suspend_pending":
		err = suspendDelegatedAdminClients(admin.Username, admin.SuspendReason)
	case "resume_pending":
		err = resumeDelegatedAdminClients(admin.Username)
	default:
		return admin
	}
	now := time.Now().UTC()
	if err == nil {
		admin.EnforcementState = ""
		admin.EnforcementAttempts = 0
		admin.EnforcementError = ""
		admin.EnforcementRetryAt = time.Time{}
	} else {
		admin.EnforcementAttempts++
		admin.EnforcementError = err.Error()
		admin.EnforcementRetryAt = now.Add(enforcementBackoff(admin.EnforcementAttempts))
		log.Printf("Delegated admin %s enforcement %s attempt %d failed: %v (retry at %s)",
			admin.Username, admin.EnforcementState, admin.EnforcementAttempts, err, admin.EnforcementRetryAt.Format(time.RFC3339))
	}
	admin.UpdatedAt = now
	delegatedAdminsMu.Lock()
	if admins, lerr := loadDelegatedAdminsLocked(); lerr == nil {
		if idx := delegatedAdminIndex(admins, admin.Username); idx >= 0 {
			admins[idx].EnforcementState = admin.EnforcementState
			admins[idx].EnforcementAttempts = admin.EnforcementAttempts
			admins[idx].EnforcementError = admin.EnforcementError
			admins[idx].EnforcementRetryAt = admin.EnforcementRetryAt
			admins[idx].UpdatedAt = now
			_ = saveDelegatedAdminsLocked(admins)
		}
	}
	delegatedAdminsMu.Unlock()
	return admin
}

func refreshDelegatedAdmin(username string, enforce bool) (DelegatedAdmin, error) {
	delegatedAdminsMu.Lock()
	global := delegatedGlobalUsageMap()
	now := time.Now().UTC()
	mirrorFresh := delegatedMirrorFresh(now)
	admins, err := loadDelegatedAdminsLocked()
	if err != nil {
		delegatedAdminsMu.Unlock()
		return DelegatedAdmin{}, err
	}
	idx := delegatedAdminIndex(admins, username)
	if idx < 0 {
		delegatedAdminsMu.Unlock()
		return DelegatedAdmin{}, os.ErrNotExist
	}
	admin := admins[idx]
	wasSuspended := admin.Suspended
	oldReason := admin.SuspendReason
	oldUsed := admin.TrafficUsedBytes
	usageChanged := false
	if mirrorFresh {
		usageChanged = updateDelegatedUsageRecord(&admin, global)
	}
	reason := delegatedReasonWithMirrorStaleness(admin, now, mirrorFresh)
	admin.Suspended = reason != ""
	admin.SuspendReason = reason
	// State-machine transitions are persisted before enforcement runs, so a
	// crash mid-enforcement resumes as pending, not as settled.
	switch {
	case admin.Suspended && (!wasSuspended || oldReason != reason || admin.EnforcementState == "resume_pending"):
		admin.EnforcementState = "suspend_pending"
	case !admin.Suspended && (wasSuspended || admin.EnforcementState == "suspend_pending"):
		admin.EnforcementState = "resume_pending"
	}
	if oldUsed != admin.TrafficUsedBytes || wasSuspended != admin.Suspended || oldReason != reason {
		admin.UpdatedAt = now
	}
	if usageChanged || wasSuspended != admin.Suspended || oldReason != reason || admin.EnforcementState != admins[idx].EnforcementState {
		admins[idx] = admin
		err = saveDelegatedAdminsLocked(admins)
	}
	delegatedAdminsMu.Unlock()
	if err != nil {
		return DelegatedAdmin{}, err
	}
	if enforce && admin.EnforcementState != "" &&
		(admin.EnforcementRetryAt.IsZero() || !now.Before(admin.EnforcementRetryAt)) {
		admin = applyDelegatedEnforcement(admin)
	}
	return admin, nil
}

func reconcileAllDelegatedAdmins(force bool) {
	delegatedAdminsMu.Lock()
	global := delegatedGlobalUsageMap()
	now := time.Now().UTC()
	mirrorFresh := delegatedMirrorFresh(now)
	admins, err := loadDelegatedAdminsLocked()
	if err != nil {
		delegatedAdminsMu.Unlock()
		log.Printf("Delegated admin monitor: load failed: %v", err)
		return
	}
	changed := false
	var inventory map[string][]string
	if len(admins) > 0 {
		inventory = delegatedClientInventory()
	}
	pending := make([]DelegatedAdmin, 0)
	for i := range admins {
		before := admins[i]
		if mirrorFresh && updateDelegatedUsageForNames(&admins[i], global, delegatedNamesFromInventory(inventory, admins[i].Username)) {
			changed = true
		}
		reason := delegatedReasonWithMirrorStaleness(admins[i], now, mirrorFresh)
		admins[i].Suspended = reason != ""
		admins[i].SuspendReason = reason
		switch {
		case admins[i].Suspended && (!before.Suspended || before.SuspendReason != reason || admins[i].EnforcementState == "resume_pending" || (force && admins[i].EnforcementState == "")):
			if admins[i].EnforcementState != "suspend_pending" {
				admins[i].EnforcementRetryAt = time.Time{}
			}
			admins[i].EnforcementState = "suspend_pending"
		case !admins[i].Suspended && (before.Suspended || admins[i].EnforcementState == "suspend_pending"):
			admins[i].EnforcementState = "resume_pending"
			admins[i].EnforcementRetryAt = time.Time{}
		}
		if before.TrafficUsedBytes != admins[i].TrafficUsedBytes || before.Suspended != admins[i].Suspended ||
			before.SuspendReason != reason || before.EnforcementState != admins[i].EnforcementState {
			admins[i].UpdatedAt = now
			changed = true
		}
		if admins[i].EnforcementState != "" &&
			(force || admins[i].EnforcementRetryAt.IsZero() || !now.Before(admins[i].EnforcementRetryAt)) {
			pending = append(pending, admins[i])
		}
	}
	if changed {
		if err := saveDelegatedAdminsLocked(admins); err != nil {
			log.Printf("Delegated admin monitor: save failed: %v", err)
			delegatedAdminsMu.Unlock()
			return
		}
	}
	delegatedAdminsMu.Unlock()
	for _, admin := range pending {
		applyDelegatedEnforcement(admin)
	}
}

func StartDelegatedAdminMonitor(intervalSeconds int) {
	if intervalSeconds <= 0 {
		intervalSeconds = 15
	}

	// Re-assert persisted suspension state after every web-panel restart.
	reconcileAllDelegatedAdmins(true)

	ticker := time.NewTicker(time.Duration(intervalSeconds) * time.Second)
	defer ticker.Stop()
	log.Printf("Delegated admin quota monitor started (every %d seconds)", intervalSeconds)
	for range ticker.C {
		reconcileAllDelegatedAdmins(false)
	}
}

func delegatedClientPath(name string) string {
	return filepath.Join(DataBaseDir, "database", "clients", name+".json")
}

func readDelegatedClientData(name string) (map[string]interface{}, error) {
	if name == "" || filepath.Base(name) != name || strings.ContainsAny(name, `/\\`) {
		return nil, fmt.Errorf("invalid client name")
	}
	data, err := os.ReadFile(delegatedClientPath(name))
	if err != nil {
		return nil, err
	}
	var client map[string]interface{}
	if err := json.Unmarshal(data, &client); err != nil {
		return nil, err
	}
	return client, nil
}

func writeDelegatedClientData(name string, client map[string]interface{}) error {
	data, err := json.MarshalIndent(client, "", "  ")
	if err != nil {
		return err
	}
	data = append(data, '\n')
	path := delegatedClientPath(name)
	tmp := path + ".admin.tmp"
	if err := os.WriteFile(tmp, data, 0600); err != nil {
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	_ = os.Chmod(path, 0600)
	invalidateClientIndex()
	clientsCache.mutex.Lock()
	clientsCache.data = nil
	clientsCache.timestamp = time.Time{}
	clientsCache.mutex.Unlock()
	return nil
}

func delegatedBool(value interface{}) bool {
	switch v := value.(type) {
	case bool:
		return v
	case string:
		return strings.EqualFold(strings.TrimSpace(v), "true") || strings.TrimSpace(v) == "1"
	case float64:
		return v != 0
	case int:
		return v != 0
	default:
		return false
	}
}

func ikev2WasBlocked(name string) bool {
	out, err := ikev2Run("show", name)
	if err != nil {
		return false
	}
	for _, line := range strings.Split(out, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "Status:") {
			return strings.EqualFold(strings.TrimSpace(strings.TrimPrefix(line, "Status:")), "blocked")
		}
	}
	return false
}

func suspendDelegatedClient(name, reason string) error {
	client, err := readDelegatedClientData(name)
	if err != nil {
		return err
	}

	alreadySuspended := delegatedBool(client["admin_suspended"])
	if !alreadySuspended {
		client["admin_suspended_prev_active"] = delegatedBool(client["active"])
		client["admin_suspended_prev_status"] = strings.TrimSpace(fmt.Sprintf("%v", client["status"]))
		_, statErr := os.Stat(filepath.Join("/etc/openvpn/blocked-clients", name))
		client["admin_suspended_prev_blocked"] = statErr == nil
		client["admin_suspended_prev_ikev2_blocked"] = ikev2WasBlocked(name)
	}

	client["admin_suspended"] = true
	client["admin_suspend_reason"] = reason
	client["admin_suspended_at"] = time.Now().UTC().Format(time.RFC3339)
	client["active"] = false
	client["status"] = "admin_" + reason
	client["last_update"] = time.Now().UTC().Format(time.RFC3339)

	if err := writeDelegatedClientData(name, client); err != nil {
		return err
	}

	blockLocalClient(name)
	if err := killOpenVPNClientEverywhere(name); err != nil {
		return fmt.Errorf("local OpenVPN kill not confirmed for %s: %w", name, err)
	}
	if err := blockRemoteNodesAck(name); err != nil {
		return err
	}
	if out, err := ikev2Run("block", name); err != nil {
		return fmt.Errorf("IKEv2 block failed for %s: %v (%s)", name, err, strings.TrimSpace(out))
	}
	// WireGuard must be cut synchronously with ack, not only via the 10s
	// snapshot eligibility check. Failure leaves the admin suspend state
	// machine in suspend_pending so it retries.
	if _, err := runMasterWireGuardOptional("block", name); err != nil {
		return fmt.Errorf("WireGuard block failed for %s: %w", name, err)
	}
	return nil
}

func delegatedClientOwnLimitReason(name string, client map[string]interface{}) string {
	now := time.Now().UTC()
	expiresRaw := strings.TrimSpace(fmt.Sprintf("%v", client["expires_at"]))
	if expiresRaw != "" && expiresRaw != "<nil>" && !strings.HasPrefix(expiresRaw, "0001-01-01") {
		if expiresAt, err := time.Parse(time.RFC3339, expiresRaw); err == nil && !now.Before(expiresAt) {
			return "expired"
		}
	}

	limit := delegatedInt64(client["traffic_limit_bytes"])
	if limit > 0 {
		used := fastEnforceGlobalUsage(name)
		if used >= limit {
			return "traffic_limit_exceeded"
		}
	}
	return ""
}

// delegatedResumeBlockReason: a manual disable or a pending retirement
// recorded during suspension must survive resume — the admin suspension
// ending is not consent to re-enable a client someone deliberately turned
// off or is deleting.
func delegatedResumeBlockReason(name string, client map[string]interface{}) string {
	if client[clientRetirementPendingKey] == true {
		return "retirement_pending"
	}
	if delegatedBool(client["wireguard_manual_disabled"]) {
		return "inactive"
	}
	return delegatedClientOwnLimitReason(name, client)
}

func resumeDelegatedClient(name string) error {
	client, err := readDelegatedClientData(name)
	if err != nil {
		return err
	}
	if !delegatedBool(client["admin_suspended"]) {
		return nil
	}

	prevActive := delegatedBool(client["admin_suspended_prev_active"])
	prevBlocked := delegatedBool(client["admin_suspended_prev_blocked"])
	prevIKEBlocked := delegatedBool(client["admin_suspended_prev_ikev2_blocked"])
	prevStatus := strings.TrimSpace(fmt.Sprintf("%v", client["admin_suspended_prev_status"]))
	if prevStatus == "<nil>" || strings.HasPrefix(prevStatus, "admin_") {
		prevStatus = "Active"
	}

	ownReason := delegatedResumeBlockReason(name, client)
	delete(client, "admin_suspended")
	delete(client, "admin_suspend_reason")
	delete(client, "admin_suspended_at")
	delete(client, "admin_suspended_prev_active")
	delete(client, "admin_suspended_prev_status")
	delete(client, "admin_suspended_prev_blocked")
	delete(client, "admin_suspended_prev_ikev2_blocked")

	if ownReason != "" {
		client["active"] = false
		client["status"] = ownReason
		client["last_update"] = time.Now().UTC().Format(time.RFC3339)
		if err := writeDelegatedClientData(name, client); err != nil {
			return err
		}
		blockLocalClient(name)
		if err := killOpenVPNClientEverywhere(name); err != nil {
			return err
		}
		if err := blockRemoteNodesAck(name); err != nil {
			return err
		}
		if out, err := ikev2Run("block", name); err != nil {
			return fmt.Errorf("IKEv2 block failed for %s: %v (%s)", name, err, strings.TrimSpace(out))
		}
		if _, err := runMasterWireGuardOptional("block", name); err != nil {
			return fmt.Errorf("WireGuard block failed for %s: %w", name, err)
		}
		return nil
	}

	client["active"] = prevActive
	client["status"] = prevStatus
	client["last_update"] = time.Now().UTC().Format(time.RFC3339)
	if err := writeDelegatedClientData(name, client); err != nil {
		return err
	}

	if !prevBlocked {
		unblockLocalClient(name)
		if err := unblockRemoteNodesAck(name); err != nil {
			// Re-mark suspended so the state machine retries the resume
			// instead of believing the client is back everywhere.
			client["admin_suspended"] = true
			client["admin_suspend_reason"] = "resume_pending"
			// Preserve pre-suspension state so the retry does not lose it.
			client["admin_suspended_prev_active"] = prevActive
			client["admin_suspended_prev_status"] = prevStatus
			client["admin_suspended_prev_blocked"] = prevBlocked
			client["admin_suspended_prev_ikev2_blocked"] = prevIKEBlocked
			_ = writeDelegatedClientData(name, client)
			return err
		}
	}
	if !prevIKEBlocked {
		if out, err := ikev2Run("unblock", name); err != nil {
			client["admin_suspended"] = true
			client["admin_suspend_reason"] = "resume_pending"
			// Preserve pre-suspension state so the retry does not lose it.
			client["admin_suspended_prev_active"] = prevActive
			client["admin_suspended_prev_status"] = prevStatus
			client["admin_suspended_prev_blocked"] = prevBlocked
			client["admin_suspended_prev_ikev2_blocked"] = prevIKEBlocked
			_ = writeDelegatedClientData(name, client)
			return fmt.Errorf("IKEv2 unblock failed for %s: %v (%s)", name, err, strings.TrimSpace(out))
		}
	}
	if !prevBlocked {
		if _, err := runMasterWireGuardOptional("unblock", name); err != nil {
			client["admin_suspended"] = true
			client["admin_suspend_reason"] = "resume_pending"
			// Preserve pre-suspension state so the retry does not lose it.
			client["admin_suspended_prev_active"] = prevActive
			client["admin_suspended_prev_status"] = prevStatus
			client["admin_suspended_prev_blocked"] = prevBlocked
			client["admin_suspended_prev_ikev2_blocked"] = prevIKEBlocked
			_ = writeDelegatedClientData(name, client)
			return fmt.Errorf("WireGuard unblock failed for %s: %w", name, err)
		}
	}
	return nil
}

func runDelegatedClientWorkers(names []string, worker func(string) error) error {
	if len(names) == 0 {
		return nil
	}
	jobs := make(chan string)
	var wg sync.WaitGroup
	var mu sync.Mutex
	var failures []string
	workers := 8
	if len(names) < workers {
		workers = len(names)
	}
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for name := range jobs {
				if err := worker(name); err != nil {
					mu.Lock()
					failures = append(failures, name+": "+err.Error())
					mu.Unlock()
				}
			}
		}()
	}
	for _, name := range names {
		jobs <- name
	}
	close(jobs)
	wg.Wait()
	if len(failures) > 0 {
		sort.Strings(failures)
		return fmt.Errorf("%d client(s) failed enforcement: %s", len(failures), strings.Join(failures, "; "))
	}
	return nil
}

func suspendDelegatedAdminClients(username, reason string) error {
	names := delegatedOwnedClientNames(username)
	err := runDelegatedClientWorkers(names, func(name string) error {
		return suspendDelegatedClient(name, reason)
	})
	log.Printf("Delegated admin %s suspended: reason=%s clients=%d err=%v", username, reason, len(names), err)
	return err
}

func resumeDelegatedAdminClients(username string) error {
	names := delegatedOwnedClientNames(username)
	err := runDelegatedClientWorkers(names, resumeDelegatedClient)
	log.Printf("Delegated admin %s resumed: clients=%d err=%v", username, len(names), err)
	return err
}

func stampDelegatedClientOwner(name, username string) error {
	delegatedAdminsMu.Lock()
	defer delegatedAdminsMu.Unlock()
	client, err := readDelegatedClientData(name)
	if err != nil {
		return err
	}
	owner := strings.TrimSpace(fmt.Sprintf("%v", client["owner_admin"]))
	if owner != "" && owner != "<nil>" && !strings.EqualFold(owner, username) {
		return fmt.Errorf("client already belongs to another admin")
	}
	admins, err := loadDelegatedAdminsLocked()
	if err != nil {
		return err
	}
	idx := delegatedAdminIndex(admins, username)
	if idx < 0 {
		return os.ErrNotExist
	}
	if admins[idx].UsageSnapshots == nil {
		admins[idx].UsageSnapshots = map[string]int64{}
	}
	previous, exists := admins[idx].UsageSnapshots[name]
	alreadyOwned := strings.EqualFold(owner, username)
	if alreadyOwned && exists {
		return nil
	}
	updatedAt := admins[idx].UpdatedAt
	// This path follows a new-client create. Before PostgreSQL publishes the
	// first row, the initial usage of that client is zero.
	admins[idx].UsageSnapshots[name] = delegatedGlobalUsageMap()[name]
	now := time.Now().UTC()
	admins[idx].UpdatedAt = now
	if err := saveDelegatedAdminsLocked(admins); err != nil {
		return err
	}
	if alreadyOwned {
		return nil
	}
	client["owner_admin"] = username
	client["owner_assigned_at"] = now.Format(time.RFC3339)
	if err := writeDelegatedClientData(name, client); err != nil {
		if exists {
			admins[idx].UsageSnapshots[name] = previous
		} else {
			delete(admins[idx].UsageSnapshots, name)
		}
		admins[idx].UpdatedAt = updatedAt
		return errors.Join(err, saveDelegatedAdminsLocked(admins))
	}
	return nil
}

func delegatedAdminToView(admin DelegatedAdmin) delegatedAdminView {
	remaining := max(int64(0), admin.TrafficLimitBytes) - max(int64(0), admin.TrafficUsedBytes)
	remaining = max(int64(0), remaining)
	days := 0
	if !admin.ExpiresAt.IsZero() {
		hours := time.Until(admin.ExpiresAt).Hours()
		if hours > 0 {
			days = int(math.Ceil(hours / 24))
		}
	}
	status := "active"
	if reason := delegatedEffectiveReason(admin, time.Now().UTC()); reason != "" {
		status = reason
	}
	return delegatedAdminView{
		Username:              admin.Username,
		Active:                admin.Active,
		TrafficLimitBytes:     admin.TrafficLimitBytes,
		TrafficUsedBytes:      admin.TrafficUsedBytes,
		TrafficRemainingBytes: remaining,
		ExpiresAt:             admin.ExpiresAt,
		DaysRemaining:         days,
		CreatedAt:             admin.CreatedAt,
		UpdatedAt:             admin.UpdatedAt,
		LastLogin:             admin.LastLogin,
		Suspended:             admin.Suspended,
		SuspendReason:         admin.SuspendReason,
		Status:                status,
		ClientCount:           len(delegatedOwnedClientNames(admin.Username)),
		EnforcementState:      admin.EnforcementState,
		EnforcementError:      admin.EnforcementError,
		ReservedBytes:         reservedBytesForView(admin.Username),
	}
}

// Quota exhaustion limits delegated administration, not authenticated visibility.
// Explicitly disabled accounts remain unable to sign in; owned client VPN
// suspension remains controlled by the existing quota reconciliation.
func reservedBytesForView(username string) int64 {
	total, _ := delegatedReservedBytes(username, "")
	return total
}

func delegatedQuotaReadOnly(admin DelegatedAdmin, now time.Time) bool {
	reason := delegatedEffectiveReason(admin, now)
	return admin.Active && (reason == "expired" || reason == "traffic_exhausted")
}

func delegatedLoginPermitted(admin DelegatedAdmin, now time.Time) bool {
	return delegatedEffectiveReason(admin, now) == "" || delegatedQuotaReadOnly(admin, now)
}

func delegatedMutationAllowed(admin DelegatedAdmin, now time.Time) bool {
	return admin.Active && delegatedEffectiveReason(admin, now) == "" && !admin.Suspended
}

func delegatedRootOnly(w http.ResponseWriter, r *http.Request) bool {
	principal := currentDelegatedPrincipal(r)
	if principal.Role != delegatedRoleRoot {
		sendError(w, "Root admin access required", http.StatusForbidden)
		return false
	}
	return true
}

func delegatedLoginHandler(w http.ResponseWriter, r *http.Request) {
	var req LoginRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		sendError(w, "Invalid request body", http.StatusBadRequest)
		return
	}
	req.Username = strings.TrimSpace(req.Username)
	if retry := loginLockedFor(r, req.Username, time.Now()); retry > 0 {
		w.Header().Set("Retry-After", fmt.Sprintf("%d", int(retry.Seconds())+1))
		sendError(w, "Too many failed login attempts; try again later", http.StatusTooManyRequests)
		return
	}

	root, rootErr := loadRootAdmin()
	if rootErr == nil && root.Username == req.Username && verifyPassword(req.Password, root.PasswordHash) {
		recordLoginSuccess(r, req.Username)
		token, expiresAt, err := generateToken(req.Username)
		if err != nil {
			sendError(w, "Failed to generate token", http.StatusInternalServerError)
			return
		}
		root.LastLogin = time.Now().UTC()
		if data, err := json.MarshalIndent(root, "", "  "); err == nil {
			if err := os.WriteFile(AdminDBPath, data, 0600); err != nil {
				log.Printf("Warning: failed to update root admin last login: %v", err)
			}
		}
		sendSuccess(w, "Login successful", map[string]interface{}{
			"token": token, "username": req.Username, "expires_at": expiresAt, "role": delegatedRoleRoot,
		})
		return
	}

	admin, exists, err := getDelegatedAdmin(req.Username)
	if err != nil {
		sendError(w, "Authentication failed", http.StatusInternalServerError)
		return
	}
	if !exists || !verifyPassword(req.Password, admin.PasswordHash) {
		recordLoginFailure(r, req.Username, time.Now())
		sendError(w, "Invalid username or password", http.StatusUnauthorized)
		return
	}
	recordLoginSuccess(r, req.Username)

	admin, err = refreshDelegatedAdmin(admin.Username, true)
	if err != nil {
		sendError(w, "Authentication failed", http.StatusInternalServerError)
		return
	}
	if !delegatedLoginPermitted(admin, time.Now().UTC()) {
		sendError(w, "Admin account is disabled", http.StatusForbidden)
		return
	}

	token, expiresAt, err := generateToken(admin.Username)
	if err != nil {
		sendError(w, "Failed to generate token", http.StatusInternalServerError)
		return
	}

	delegatedAdminsMu.Lock()
	admins, loadErr := loadDelegatedAdminsLocked()
	if loadErr == nil {
		idx := delegatedAdminIndex(admins, admin.Username)
		if idx >= 0 {
			admins[idx].LastLogin = time.Now().UTC()
			admins[idx].UpdatedAt = time.Now().UTC()
			loadErr = saveDelegatedAdminsLocked(admins)
		}
	}
	delegatedAdminsMu.Unlock()
	if loadErr != nil {
		log.Printf("Warning: failed to update delegated admin last login: %v", loadErr)
	}

	sendSuccess(w, "Login successful", map[string]interface{}{
		"token": token, "username": admin.Username, "expires_at": expiresAt, "role": delegatedRoleAdmin,
	})
}

func delegatedClientNameFromPath(path string) string {
	trimmed := strings.TrimPrefix(path, "/api/clients/")
	if trimmed == path || trimmed == "" {
		return ""
	}
	part := strings.SplitN(trimmed, "/", 2)[0]
	name, err := url.PathUnescape(part)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(name)
}

func delegatedRequestAllowed(r *http.Request, principal delegatedPrincipal) bool {
	if principal.Role == delegatedRoleRoot {
		return true
	}
	if principal.Role != delegatedRoleAdmin {
		return false
	}

	path := r.URL.Path
	method := r.Method
	if path == "/api/me" && method == http.MethodGet {
		return true
	}
	if path == "/api/capacity" && method == http.MethodGet {
		return true
	}
	if path == "/api/clients" && (method == http.MethodGet || method == http.MethodPost) {
		return true
	}
	if path == "/api/nodes" && method == http.MethodGet {
		return true
	}
	if path == "/api/wireguard/status" && method == http.MethodGet {
		return true
	}
	if path == "/api/openvpn/configs" && method == http.MethodGet {
		return true
	}
	if path == "/api/openvpn-port-locations" && method == http.MethodGet {
		return true
	}
	if strings.HasPrefix(path, "/api/clients/") {
		name := delegatedClientNameFromPath(path)
		return name != "" && delegatedOwnsClient(principal.Username, name)
	}
	return false
}

func delegatedAuthMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		claims, err := panelBearerToken(r)
		if err != nil {
			sendError(w, "Invalid or expired token", http.StatusUnauthorized)
			return
		}

		principal := delegatedPrincipal{Username: claims.Username}
		if root, err := loadRootAdmin(); err == nil && root.Username == claims.Username {
			principal.Role = delegatedRoleRoot
		} else {
			admin, exists, err := getDelegatedAdmin(claims.Username)
			if err != nil || !exists {
				sendError(w, "Account no longer exists", http.StatusUnauthorized)
				return
			}
			admin, err = refreshDelegatedAdmin(admin.Username, true)
			if err != nil {
				sendError(w, "Failed to validate delegated admin", http.StatusInternalServerError)
				return
			}
			now := time.Now().UTC()
			if !delegatedLoginPermitted(admin, now) {
				sendError(w, "Admin account is disabled", http.StatusForbidden)
				return
			}
			if !delegatedMutationAllowed(admin, now) && r.Method != http.MethodGet {
				sendError(w, "Panel quota or time exhausted: read-only access until renewal", http.StatusForbidden)
				return
			}
			principal.Role = delegatedRoleAdmin
		}

		if !delegatedRequestAllowed(r, principal) {
			sendError(w, "This account is limited to its own OpenVPN clients", http.StatusForbidden)
			return
		}
		ctx := context.WithValue(r.Context(), delegatedPrincipalContextKey{}, principal)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func delegatedMeHandler(w http.ResponseWriter, r *http.Request) {
	principal := currentDelegatedPrincipal(r)
	if principal.Role == delegatedRoleRoot {
		sendSuccess(w, "Account loaded", map[string]interface{}{
			"username": principal.Username, "role": delegatedRoleRoot,
		})
		return
	}
	admin, err := refreshDelegatedAdmin(principal.Username, false)
	if err != nil {
		sendError(w, "Failed to load account", http.StatusInternalServerError)
		return
	}
	sendSuccess(w, "Account loaded", map[string]interface{}{
		"username": principal.Username, "role": delegatedRoleAdmin, "quota": delegatedAdminToView(admin),
	})
}

func forwardRecordedResponse(w http.ResponseWriter, rec *httptest.ResponseRecorder) {
	for key, values := range rec.Header() {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	code := rec.Code
	if code == 0 {
		code = http.StatusOK
	}
	w.WriteHeader(code)
	_, _ = w.Write(rec.Body.Bytes())
}

func delegatedGetClientsHandler(w http.ResponseWriter, r *http.Request) {
	principal := currentDelegatedPrincipal(r)
	rec := httptest.NewRecorder()
	getClientsWithNodeStatsHandler(rec, r)
	if rec.Code >= 400 {
		forwardRecordedResponse(w, rec)
		return
	}
	var payload map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		forwardRecordedResponse(w, rec)
		return
	}
	items, _ := payload["data"].([]interface{})
	if principal.Role != delegatedRoleRoot {
		owned := map[string]bool{}
		for _, name := range delegatedOwnedClientNames(principal.Username) {
			owned[name] = true
		}
		filtered := make([]interface{}, 0, len(items))
		for _, raw := range items {
			if owned[clientRowName(raw)] {
				filtered = append(filtered, raw)
			}
		}
		items = filtered
	}
	if p := parsePagination(r); p.Requested {
		page, meta := paginateClientRows(items, p)
		payload["data"] = page
		payload["pagination"] = meta
	} else {
		payload["data"] = items
	}
	payload["capacity"] = capacityReport()
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(payload)
}

func delegatedCreateClientHandler(w http.ResponseWriter, r *http.Request) {
	principal := currentDelegatedPrincipal(r)
	if principal.Role == delegatedRoleRoot {
		createClientHandler(w, r)
		return
	}
	body, err := io.ReadAll(r.Body)
	if err != nil {
		sendError(w, "Invalid request body", http.StatusBadRequest)
		return
	}
	_ = r.Body.Close()
	var request struct {
		Name              string `json:"name"`
		TrafficLimitBytes int64  `json:"traffic_limit_bytes"`
	}
	if json.Unmarshal(body, &request) != nil || strings.TrimSpace(request.Name) == "" {
		sendError(w, "Client name is required", http.StatusBadRequest)
		return
	}
	admin, err := refreshDelegatedAdmin(principal.Username, true)
	if err != nil || admin.Suspended {
		sendError(w, "Admin quota expired or account disabled", http.StatusForbidden)
		return
	}
	// Fail closed on a stale usage mirror: creating against unknown pool
	// consumption is how resellers oversell.
	if admin.TrafficLimitBytes > 0 && !delegatedMirrorFresh(time.Now().UTC()) {
		sendError(w, "Usage accounting mirror is stale; client creation is paused until accounting recovers", http.StatusServiceUnavailable)
		return
	}
	quota := canonicalTrafficQuotaBytes(request.TrafficLimitBytes)
	if err := checkDelegatedReservation(admin, quota, ""); err != nil {
		sendError(w, err.Error(), http.StatusConflict)
		return
	}
	r.Body = io.NopCloser(bytes.NewReader(body))
	rec := httptest.NewRecorder()
	createClientHandler(rec, r)
	if rec.Code < 200 || rec.Code >= 300 {
		forwardRecordedResponse(w, rec)
		return
	}
	name := canonicalClientNameForCreate(request.Name)
	if err := stampDelegatedClientOwner(name, principal.Username); err != nil {
		// Atomicity: a client without an owner is outside every pool. Do
		// not leave it usable — compensate through the real deletion path
		// (retirement intent + acked deny/kill + revoke). If compensation
		// itself is pending, the client remains retirement-pending and
		// manual-disabled, and that state is reported, not hidden.
		log.Printf("CRITICAL: ownership stamp failed for %s (%v); compensating via deletion", name, err)
		clientCreateIdentityMu.Lock()
		compErr := deleteClientCore(name)
		clientCreateIdentityMu.Unlock()
		if compErr != nil {
			sendError(w, "Ownership registration failed and compensating deletion is pending; the client is disabled and retirement-pending, root admin must retry deletion", http.StatusServiceUnavailable)
			return
		}
		sendError(w, "Ownership registration failed; the created client was deleted and its access revoked", http.StatusInternalServerError)
		return
	}
	forwardRecordedResponse(w, rec)
}

func delegatedNodesHandler(w http.ResponseWriter, r *http.Request) {
	principal := currentDelegatedPrincipal(r)
	if principal.Role == delegatedRoleRoot {
		getNodesHandler(w, r)
		return
	}

	data, err := os.ReadFile(NodesDBPath)
	if err != nil {
		sendSuccess(w, "Nodes retrieved", []interface{}{})
		return
	}

	var file NodesFile
	if err := json.Unmarshal(data, &file); err != nil {
		var direct []NodeConfig
		if json.Unmarshal(data, &direct) != nil {
			sendError(w, "Failed to load nodes", http.StatusInternalServerError)
			return
		}
		file.Nodes = direct
	}

	safe := make([]map[string]interface{}, 0, len(file.Nodes))
	for _, node := range file.Nodes {
		safe = append(safe, map[string]interface{}{
			"id": node.ID, "name": node.Name, "flag": node.Flag, "location": node.Location,
			"enabled": node.Enabled, "is_local": node.IsLocal,
		})
	}
	sendSuccess(w, "Nodes retrieved", safe)
}

func listDelegatedAdminsHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}
	reconcileAllDelegatedAdmins(false)

	delegatedAdminsMu.Lock()
	admins, err := loadDelegatedAdminsLocked()
	delegatedAdminsMu.Unlock()
	if err != nil {
		sendError(w, "Failed to load admins", http.StatusInternalServerError)
		return
	}
	views := make([]delegatedAdminView, 0, len(admins))
	for _, admin := range admins {
		views = append(views, delegatedAdminToView(admin))
	}
	sort.Slice(views, func(i, j int) bool { return strings.ToLower(views[i].Username) < strings.ToLower(views[j].Username) })
	sendSuccess(w, "Admins retrieved", views)
}

func createDelegatedAdminHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}
	var req createDelegatedAdminRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		sendError(w, "Invalid request body", http.StatusBadRequest)
		return
	}
	req.TrafficLimitBytes = canonicalTrafficQuotaBytes(req.TrafficLimitBytes)
	req.Username = strings.TrimSpace(req.Username)
	if !delegatedUsernameRE.MatchString(req.Username) {
		sendError(w, "Username must be 3-64 characters: letters, numbers, dot, underscore or hyphen", http.StatusBadRequest)
		return
	}
	if len(req.Password) < 8 || len(req.Password) > 128 {
		sendError(w, "Password must be 8-128 characters", http.StatusBadRequest)
		return
	}
	if req.TrafficLimitBytes <= 0 {
		sendError(w, "Traffic quota must be greater than zero", http.StatusBadRequest)
		return
	}
	if req.ExpirationDays <= 0 || req.ExpirationDays > 3650 {
		sendError(w, "Expiration days must be between 1 and 3650", http.StatusBadRequest)
		return
	}
	if root, err := loadRootAdmin(); err == nil && strings.EqualFold(root.Username, req.Username) {
		sendError(w, "Username is already used by root admin", http.StatusConflict)
		return
	}

	now := time.Now().UTC()
	admin := DelegatedAdmin{
		Username: req.Username, PasswordHash: hashPassword(req.Password), Active: true,
		TrafficLimitBytes: req.TrafficLimitBytes, TrafficUsedBytes: 0,
		ExpiresAt: now.Add(time.Duration(req.ExpirationDays) * 24 * time.Hour),
		CreatedAt: now, UpdatedAt: now, UsageSnapshots: map[string]int64{},
	}

	delegatedAdminsMu.Lock()
	admins, err := loadDelegatedAdminsLocked()
	if err == nil && delegatedAdminIndex(admins, admin.Username) >= 0 {
		err = fmt.Errorf("exists")
	} else if err == nil {
		admins = append(admins, admin)
		err = saveDelegatedAdminsLocked(admins)
	}
	delegatedAdminsMu.Unlock()
	if err != nil {
		if err.Error() == "exists" {
			sendError(w, "Admin username already exists", http.StatusConflict)
		} else {
			sendError(w, "Failed to create admin", http.StatusInternalServerError)
		}
		return
	}
	sendSuccess(w, "Admin created", delegatedAdminToView(admin))
}

func deleteDelegatedAdminHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}

	username := strings.TrimSpace(mux.Vars(r)["username"])
	if username == "" {
		sendError(w, "Admin username is required", http.StatusBadRequest)
		return
	}

	admin, exists, err := getDelegatedAdmin(username)
	if err != nil {
		sendError(w, "Failed to load delegated admin", http.StatusInternalServerError)
		return
	}
	if !exists {
		sendError(w, "Admin not found", http.StatusNotFound)
		return
	}

	// Delete every client owned by this delegated admin first.  If any client
	// cannot be removed, keep the admin record so the operation is retryable and
	// no orphaned owner_admin reference is intentionally created.
	ownedClients := delegatedOwnedClientNames(admin.Username)
	deletedClients := 0
	for _, clientName := range ownedClients {
		req := httptest.NewRequest(
			http.MethodDelete,
			"/api/clients/"+url.PathEscape(clientName),
			nil,
		)
		req = mux.SetURLVars(req, map[string]string{"name": clientName})
		rec := httptest.NewRecorder()
		deleteClientHandler(rec, req)
		if rec.Code < 200 || rec.Code >= 300 {
			log.Printf(
				"Delegated admin delete aborted: admin=%s client=%s status=%d body=%s",
				admin.Username,
				clientName,
				rec.Code,
				strings.TrimSpace(rec.Body.String()),
			)
			sendError(
				w,
				fmt.Sprintf("Failed to remove owned client %s; delegated admin was kept", clientName),
				http.StatusInternalServerError,
			)
			return
		}
		deletedClients++
	}

	delegatedAdminsMu.Lock()
	admins, loadErr := loadDelegatedAdminsLocked()
	if loadErr != nil {
		delegatedAdminsMu.Unlock()
		sendError(w, "Failed to load delegated admins", http.StatusInternalServerError)
		return
	}
	idx := delegatedAdminIndex(admins, username)
	if idx < 0 {
		delegatedAdminsMu.Unlock()
		sendError(w, "Admin not found", http.StatusNotFound)
		return
	}
	admins = append(admins[:idx], admins[idx+1:]...)
	saveErr := saveDelegatedAdminsLocked(admins)
	delegatedAdminsMu.Unlock()
	if saveErr != nil {
		sendError(w, "Failed to delete delegated admin", http.StatusInternalServerError)
		return
	}

	sendSuccess(w, "Delegated admin deleted", map[string]interface{}{
		"username":        admin.Username,
		"deleted_clients": deletedClients,
	})
}

func addDelegatedAdminTrafficHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}
	var req delegatedTrafficTopupRequest
	if json.NewDecoder(r.Body).Decode(&req) != nil || req.Bytes <= 0 {
		sendError(w, "Positive traffic bytes are required", http.StatusBadRequest)
		return
	}
	req.Bytes = canonicalTrafficQuotaBytes(req.Bytes)
	username := strings.TrimSpace(mux.Vars(r)["username"])

	delegatedAdminsMu.Lock()
	admins, err := loadDelegatedAdminsLocked()
	if err == nil {
		idx := delegatedAdminIndex(admins, username)
		if idx < 0 {
			err = os.ErrNotExist
		} else if admins[idx].TrafficLimitBytes < 0 || req.Bytes > math.MaxInt64-admins[idx].TrafficLimitBytes {
			err = errDelegatedQuotaOverflow
		} else {
			admins[idx].TrafficLimitBytes += req.Bytes
			admins[idx].UpdatedAt = time.Now().UTC()
			err = saveDelegatedAdminsLocked(admins)
		}
	}
	delegatedAdminsMu.Unlock()
	if err != nil {
		if os.IsNotExist(err) {
			sendError(w, "Admin not found", http.StatusNotFound)
		} else if errors.Is(err, errDelegatedQuotaOverflow) {
			sendError(w, err.Error(), http.StatusBadRequest)
		} else {
			sendError(w, "Failed to add traffic", http.StatusInternalServerError)
		}
		return
	}
	admin, _ := refreshDelegatedAdmin(username, true)
	sendSuccess(w, "Traffic added", delegatedAdminToView(admin))
}

func addDelegatedAdminTimeHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}
	var req delegatedTimeTopupRequest
	if json.NewDecoder(r.Body).Decode(&req) != nil || req.Days <= 0 || req.Days > 3650 {
		sendError(w, "Days must be between 1 and 3650", http.StatusBadRequest)
		return
	}
	username := strings.TrimSpace(mux.Vars(r)["username"])
	now := time.Now().UTC()

	delegatedAdminsMu.Lock()
	admins, err := loadDelegatedAdminsLocked()
	if err == nil {
		idx := delegatedAdminIndex(admins, username)
		if idx < 0 {
			err = os.ErrNotExist
		} else {
			base := admins[idx].ExpiresAt
			if base.IsZero() || base.Before(now) {
				base = now
			}
			admins[idx].ExpiresAt = base.Add(time.Duration(req.Days) * 24 * time.Hour)
			admins[idx].UpdatedAt = now
			err = saveDelegatedAdminsLocked(admins)
		}
	}
	delegatedAdminsMu.Unlock()
	if err != nil {
		if os.IsNotExist(err) {
			sendError(w, "Admin not found", http.StatusNotFound)
		} else {
			sendError(w, "Failed to add time", http.StatusInternalServerError)
		}
		return
	}
	admin, _ := refreshDelegatedAdmin(username, true)
	sendSuccess(w, "Time added", delegatedAdminToView(admin))
}

func resetDelegatedAdminPasswordHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}
	var req delegatedPasswordRequest
	if json.NewDecoder(r.Body).Decode(&req) != nil || len(req.Password) < 8 || len(req.Password) > 128 {
		sendError(w, "Password must be 8-128 characters", http.StatusBadRequest)
		return
	}
	username := strings.TrimSpace(mux.Vars(r)["username"])

	delegatedAdminsMu.Lock()
	admins, err := loadDelegatedAdminsLocked()
	if err == nil {
		idx := delegatedAdminIndex(admins, username)
		if idx < 0 {
			err = os.ErrNotExist
		} else {
			admins[idx].PasswordHash = hashPassword(req.Password)
			admins[idx].UpdatedAt = time.Now().UTC()
			err = saveDelegatedAdminsLocked(admins)
		}
	}
	delegatedAdminsMu.Unlock()
	if err != nil {
		if os.IsNotExist(err) {
			sendError(w, "Admin not found", http.StatusNotFound)
		} else {
			sendError(w, "Failed to reset password", http.StatusInternalServerError)
		}
		return
	}
	sendSuccess(w, "Password updated", nil)
}

func setDelegatedAdminActive(w http.ResponseWriter, r *http.Request, active bool) {
	if !delegatedRootOnly(w, r) {
		return
	}
	username := strings.TrimSpace(mux.Vars(r)["username"])
	now := time.Now().UTC()

	delegatedAdminsMu.Lock()
	admins, err := loadDelegatedAdminsLocked()
	if err == nil {
		idx := delegatedAdminIndex(admins, username)
		if idx < 0 {
			err = os.ErrNotExist
		} else {
			admins[idx].Active = active
			admins[idx].UpdatedAt = now
			if !active {
				admins[idx].Suspended = true
				admins[idx].SuspendReason = "disabled"
				admins[idx].EnforcementState = "suspend_pending"
				admins[idx].EnforcementRetryAt = time.Time{}
			} else if admins[idx].Suspended {
				admins[idx].EnforcementState = "resume_pending"
				admins[idx].EnforcementRetryAt = time.Time{}
			}
			err = saveDelegatedAdminsLocked(admins)
		}
	}
	delegatedAdminsMu.Unlock()
	if err != nil {
		if os.IsNotExist(err) {
			sendError(w, "Admin not found", http.StatusNotFound)
		} else {
			sendError(w, "Failed to update admin", http.StatusInternalServerError)
		}
		return
	}

	admin, err := refreshDelegatedAdmin(username, true)
	if err != nil {
		sendError(w, "Admin state saved but enforcement refresh failed", http.StatusInternalServerError)
		return
	}
	sendSuccess(w, "Admin state updated", delegatedAdminToView(admin))
}

func disableDelegatedAdminHandler(w http.ResponseWriter, r *http.Request) {
	setDelegatedAdminActive(w, r, false)
}

func enableDelegatedAdminHandler(w http.ResponseWriter, r *http.Request) {
	setDelegatedAdminActive(w, r, true)
}
