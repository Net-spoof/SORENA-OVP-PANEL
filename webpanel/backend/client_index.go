package main

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// clientIndex is a cached, read-only projection of the per-client JSON
// metadata files. It exists so hot request paths (delegated-admin auth,
// ownership checks, the client list and subscription lookup) do not scan
// and parse every client file on every request.
//
// Freshness contract: the index is rebuilt when (a) any backend write path
// calls invalidateClientIndex, (b) the clients directory mtime changes
// (external create/delete/rename), or (c) it is older than
// clientIndexMaxAge. Content edits made outside the backend can therefore
// be stale for at most clientIndexMaxAge; ownership changes only happen
// through the backend, which invalidates explicitly.
const clientIndexMaxAge = 5 * time.Second

type clientIndexEntry struct {
	Name            string
	Owner           string
	TrafficLimit    int64
	ExpiresAt       string
	Email           string
	Nodes           interface{}
	ConnectionLimit interface{}
	WireGuard       bool
	AdminSuspended  bool
	SuspendReason   string
	Status          string
	ManualDisabled  bool
	RetirementPend  bool
	SubscriptionTok string
}

type clientIndexSnapshot struct {
	builtAt   time.Time
	dirMod    time.Time
	byName    map[string]*clientIndexEntry
	byOwner   map[string][]string // lower-cased owner -> sorted names
	byTokHash map[string]string   // sha256 hex of subscription token -> name
	names     []string            // sorted
}

var clientIndexState struct {
	sync.Mutex
	snap *clientIndexSnapshot
}

func clientsDirPath() string {
	return filepath.Join(DataBaseDir, "database", "clients")
}

func invalidateClientIndex() {
	clientIndexState.Lock()
	clientIndexState.snap = nil
	clientIndexState.Unlock()
}

func subscriptionTokenHash(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

func buildClientIndex() *clientIndexSnapshot {
	snap := &clientIndexSnapshot{
		builtAt:   time.Now(),
		byName:    map[string]*clientIndexEntry{},
		byOwner:   map[string][]string{},
		byTokHash: map[string]string{},
	}
	dir := clientsDirPath()
	if info, err := os.Stat(dir); err == nil {
		snap.dirMod = info.ModTime()
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return snap
	}
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(dir, entry.Name()))
		if err != nil {
			continue
		}
		var client map[string]interface{}
		if json.Unmarshal(data, &client) != nil || client == nil {
			continue
		}
		name := strings.TrimSpace(fmt.Sprintf("%v", client["name"]))
		if name == "" || name == "<nil>" {
			name = strings.TrimSuffix(entry.Name(), ".json")
		}
		if name == "" {
			continue
		}
		owner := strings.TrimSpace(fmt.Sprintf("%v", client["owner_admin"]))
		if owner == "<nil>" {
			owner = ""
		}
		e := &clientIndexEntry{
			Name:            name,
			Owner:           owner,
			TrafficLimit:    delegatedInt64(client["traffic_limit_bytes"]),
			Email:           strings.TrimSpace(fmt.Sprintf("%v", client["email"])),
			Nodes:           client["nodes"],
			ConnectionLimit: client["connection_limit"],
			WireGuard:       wireGuardSelected(client),
			AdminSuspended:  delegatedBool(client["admin_suspended"]),
			SuspendReason:   strings.TrimSpace(fmt.Sprintf("%v", client["admin_suspend_reason"])),
			Status:          strings.TrimSpace(fmt.Sprintf("%v", client["status"])),
			ManualDisabled:  delegatedBool(client["wireguard_manual_disabled"]),
			RetirementPend:  client[clientRetirementPendingKey] == true,
		}
		if e.Email == "<nil>" {
			e.Email = ""
		}
		if e.SuspendReason == "<nil>" {
			e.SuspendReason = ""
		}
		if e.Status == "<nil>" {
			e.Status = ""
		}
		if raw, ok := client["expires_at"].(string); ok {
			e.ExpiresAt = raw
		}
		if tok, ok := client["subscription_token"].(string); ok && tok != "" {
			e.SubscriptionTok = tok
			snap.byTokHash[subscriptionTokenHash(tok)] = name
		}
		snap.byName[name] = e
		snap.names = append(snap.names, name)
		if owner != "" {
			key := strings.ToLower(owner)
			snap.byOwner[key] = append(snap.byOwner[key], name)
		}
	}
	sort.Strings(snap.names)
	for key := range snap.byOwner {
		sort.Strings(snap.byOwner[key])
	}
	return snap
}

// getClientIndex returns a snapshot no older than maxAge (and rebuilt if the
// directory changed). Pass 0 to force a rebuild.
func getClientIndex(maxAge time.Duration) *clientIndexSnapshot {
	clientIndexState.Lock()
	defer clientIndexState.Unlock()
	snap := clientIndexState.snap
	if snap != nil && maxAge > 0 && time.Since(snap.builtAt) <= maxAge {
		if info, err := os.Stat(clientsDirPath()); err != nil || info.ModTime().Equal(snap.dirMod) {
			return snap
		}
	}
	snap = buildClientIndex()
	clientIndexState.snap = snap
	return snap
}

func clientIndexCount() int {
	return len(getClientIndex(clientIndexMaxAge).names)
}

// lookupSubscriptionToken resolves a token through the hash index. On a miss
// it rebuilds at most once per clientIndexMaxAge window so a flood of bogus
// tokens cannot force a full directory scan per request.
func lookupSubscriptionToken(token string) (string, bool) {
	if len(token) < 32 {
		return "", false
	}
	hash := subscriptionTokenHash(token)
	snap := getClientIndex(clientIndexMaxAge)
	name, ok := snap.byTokHash[hash]
	if !ok && time.Since(snap.builtAt) > 2*time.Second {
		snap = getClientIndex(0)
		name, ok = snap.byTokHash[hash]
	}
	if !ok {
		return "", false
	}
	entry := snap.byName[name]
	if entry == nil || subtle.ConstantTimeCompare([]byte(entry.SubscriptionTok), []byte(token)) != 1 {
		return "", false
	}
	return name, true
}
