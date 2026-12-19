package main

import (
	"net"
	"net/http"
	"os"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// ---- Login rate limiting / lockout -------------------------------------
//
// In-memory, per (client IP, username). After loginMaxFailures consecutive
// failures the pair is locked for loginLockout. A successful login clears
// the counter. State is intentionally not persisted: a panel restart clears
// lockouts, which is acceptable because restarting the panel already
// requires host access. MFA is NOT implemented; see CAPACITY_AND_SUPPORT.md.

const (
	loginMaxFailures = 5
	loginLockout     = 15 * time.Minute
	loginWindow      = 15 * time.Minute
)

type loginAttemptState struct {
	failures    int
	windowStart time.Time
	lockedUntil time.Time
}

var loginLimiter struct {
	sync.Mutex
	entries map[string]*loginAttemptState
}

func loginLimiterKey(r *http.Request, username string) string {
	ip := r.RemoteAddr
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		ip = host
	}
	// X-Forwarded-For is only trusted when the operator opts in, because the
	// panel normally sits behind a local TLS reverse proxy; trusting it
	// unconditionally would let a direct client spoof its way around the
	// limiter.
	if os.Getenv("WEBPANEL_TRUST_PROXY_HEADERS") == "1" {
		if xff := r.Header.Get("X-Forwarded-For"); xff != "" {
			ip = strings.TrimSpace(strings.Split(xff, ",")[0])
		}
	}
	return ip + "\x00" + strings.ToLower(strings.TrimSpace(username))
}

// loginLockedFor returns >0 when the pair is currently locked out.
func loginLockedFor(r *http.Request, username string, now time.Time) time.Duration {
	loginLimiter.Lock()
	defer loginLimiter.Unlock()
	if loginLimiter.entries == nil {
		return 0
	}
	st := loginLimiter.entries[loginLimiterKey(r, username)]
	if st == nil || !now.Before(st.lockedUntil) {
		return 0
	}
	return time.Until(st.lockedUntil)
}

func recordLoginFailure(r *http.Request, username string, now time.Time) {
	loginLimiter.Lock()
	defer loginLimiter.Unlock()
	if loginLimiter.entries == nil {
		loginLimiter.entries = map[string]*loginAttemptState{}
	}
	// Bound memory: drop expired entries when the table grows.
	if len(loginLimiter.entries) > 4096 {
		for k, st := range loginLimiter.entries {
			if now.After(st.lockedUntil) && now.Sub(st.windowStart) > loginWindow {
				delete(loginLimiter.entries, k)
			}
		}
	}
	key := loginLimiterKey(r, username)
	st := loginLimiter.entries[key]
	if st == nil || now.Sub(st.windowStart) > loginWindow {
		st = &loginAttemptState{windowStart: now}
		loginLimiter.entries[key] = st
	}
	st.failures++
	if st.failures >= loginMaxFailures {
		st.lockedUntil = now.Add(loginLockout)
		st.failures = 0
		st.windowStart = now
	}
}

func recordLoginSuccess(r *http.Request, username string) {
	loginLimiter.Lock()
	defer loginLimiter.Unlock()
	if loginLimiter.entries != nil {
		delete(loginLimiter.entries, loginLimiterKey(r, username))
	}
}

// ---- Security headers + request body ceiling ----------------------------

func panelSecurityMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		h := w.Header()
		h.Set("X-Content-Type-Options", "nosniff")
		h.Set("X-Frame-Options", "DENY")
		h.Set("Referrer-Policy", "no-referrer")
		h.Set("Cross-Origin-Opener-Policy", "same-origin")
		if strings.HasPrefix(r.URL.Path, "/api/") || strings.HasPrefix(r.URL.Path, "/sub/") {
			h.Set("Cache-Control", "no-store")
		}
		// A strict CSP would break the current inline-script frontend; this
		// policy still blocks framing/plugins/base hijacking and restricts
		// object/embed. Tightening script-src requires removing inline
		// handlers from the frontend first (tracked as remaining work).
		h.Set("Content-Security-Policy",
			"default-src 'self'; script-src 'self' 'unsafe-inline'; "+
				"style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "+
				"font-src 'self' data:; connect-src 'self' ws: wss:; "+
				"object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'")
		if r.TLS != nil || (os.Getenv("WEBPANEL_TRUST_PROXY_HEADERS") == "1" &&
			strings.EqualFold(r.Header.Get("X-Forwarded-Proto"), "https")) {
			h.Set("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
		}
		if r.Body != nil && r.Method != http.MethodGet && r.Method != http.MethodHead {
			limit := int64(1 << 20) // 1 MiB default JSON ceiling
			switch {
			case r.URL.Path == "/api/backup/import":
				limit = 600 << 20 // matches the existing 512 MiB import cap + multipart overhead
			case r.URL.Path == "/api/clients/bulk-import":
				limit = 16 << 20
			case strings.HasPrefix(r.URL.Path, "/api/docs"):
				limit = 4 << 20
			}
			r.Body = http.MaxBytesReader(w, r.Body, limit)
		}
		next.ServeHTTP(w, r)
	})
}

// ---- Capacity / admission ------------------------------------------------
//
// Registered-client capacity is NOT concurrent-connection capacity. The
// widened /16 pools no longer cap addressing below 5,000 (Master main and
// Node are bounded by max-clients 8192/4096, IKEv2 by its ~65k pool, extra
// port locations stay /24), but 5,000 simultaneous tunnels remain untested
// for CPU/NAT/conntrack/accounting, so they are still not claimed as
// supported. The numbers below are surfaced verbatim in the API/UI/docs so
// nobody sells what has not been load-tested.

func maxRegisteredClients() int {
	if raw := strings.TrimSpace(os.Getenv("SORENA_MAX_REGISTERED_CLIENTS")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n >= 0 {
			return n // 0 = operator explicitly disabled the guard
		}
	}
	return 5000
}

var unsupportedProtocols = []map[string]interface{}{
	{"id": "wireguard_node", "name": "WireGuard on Node", "supported": false,
		"reason": "WireGuard is Master-only; Node WireGuard has no quota accounting or enforcement and must not be enabled manually."},
	{"id": "ikev2_node", "name": "IKEv2 on Node", "supported": false,
		"reason": "IKEv2 is Master-only; Node IKEv2 has no quota accounting or enforcement and must not be enabled manually."},
	{"id": "l2tp_ipsec", "name": "L2TP/IPsec", "supported": false,
		"reason": "L2TP/IPsec is not implemented; enabling it manually bypasses quota entirely."},
}

func capacityReport() map[string]interface{} {
	registered := clientIndexCount()
	limit := maxRegisteredClients()
	return map[string]interface{}{
		"registered_clients":     registered,
		"max_registered_clients": limit,
		"admission_open":         limit == 0 || registered < limit,
		"concurrent_connection_ceilings": map[string]interface{}{
			"openvpn_master_main":         8192,
			"openvpn_master_per_location": 63,
			"openvpn_per_node":            4096,
			"ikev2_master":                65521,
			"wireguard_master":            "address space is /16 but 5,000 concurrent peers are untested (snapshot/CPU/NAT/conntrack)",
			"note":                        "Address pools now exceed 5,000 (Master main max-clients 8192, per Node 4096, IKEv2 pool 65521; extra port locations remain ~63), but 5,000 simultaneous connections are NOT yet supported or load-tested; 5,000 refers to registered clients only.",
		},
		"unsupported_protocols": unsupportedProtocols,
	}
}

func capacityHandler(w http.ResponseWriter, r *http.Request) {
	sendSuccess(w, "Capacity retrieved", capacityReport())
}

// admissionAllowed reports whether a new registered client may be created.
func admissionAllowed() bool {
	limit := maxRegisteredClients()
	if limit == 0 {
		return true
	}
	return clientIndexCount() < limit
}

// ---- Server-side pagination / search for the client list -----------------
//
// Backward compatible: without page/per_page/search parameters the full
// list is returned exactly as before. With any of them, data stays an array
// (the requested page) and pagination metadata is added at the top level.

type paginationParams struct {
	Requested bool
	Page      int
	PerPage   int
	Search    string
}

func parsePagination(r *http.Request) paginationParams {
	q := r.URL.Query()
	p := paginationParams{Page: 1, PerPage: 50, Search: strings.TrimSpace(q.Get("search"))}
	if q.Has("page") || q.Has("per_page") || p.Search != "" {
		p.Requested = true
	}
	if v, err := strconv.Atoi(q.Get("page")); err == nil && v > 0 {
		p.Page = v
	}
	if v, err := strconv.Atoi(q.Get("per_page")); err == nil && v > 0 {
		p.PerPage = v
	}
	if p.PerPage > 500 {
		p.PerPage = 500
	}
	return p
}

func clientRowName(row interface{}) string {
	if m, ok := row.(map[string]interface{}); ok {
		return strings.TrimSpace(toString(m["name"]))
	}
	return ""
}

func toString(v interface{}) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

// paginateClientRows filters by search (name substring, case-insensitive),
// sorts by name for stable pages, and returns the page plus metadata.
func paginateClientRows(rows []interface{}, p paginationParams) ([]interface{}, map[string]interface{}) {
	filtered := rows
	if p.Search != "" {
		needle := strings.ToLower(p.Search)
		filtered = make([]interface{}, 0, len(rows))
		for _, row := range rows {
			if strings.Contains(strings.ToLower(clientRowName(row)), needle) {
				filtered = append(filtered, row)
			}
		}
	}
	sort.SliceStable(filtered, func(i, j int) bool {
		return strings.ToLower(clientRowName(filtered[i])) < strings.ToLower(clientRowName(filtered[j]))
	})
	total := len(filtered)
	totalPages := 0
	if total > 0 {
		totalPages = (total + p.PerPage - 1) / p.PerPage
	}
	start := (p.Page - 1) * p.PerPage
	if start > total {
		start = total
	}
	end := start + p.PerPage
	if end > total {
		end = total
	}
	page := filtered[start:end]
	if page == nil {
		page = []interface{}{}
	}
	return page, map[string]interface{}{
		"page": p.Page, "per_page": p.PerPage, "total": total, "total_pages": totalPages,
	}
}
