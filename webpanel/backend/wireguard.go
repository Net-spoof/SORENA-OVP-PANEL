package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/mux"
)

const masterWireGuardTool = "/usr/local/sbin/irangate-wireguard"

var wireGuardClientName = regexp.MustCompile("^[A-Za-z0-9_-]{3,50}$")

type masterWireGuardStatus struct {
	Enabled   bool                `json:"enabled"`
	Running   bool                `json:"running"`
	Host      string              `json:"host,omitempty"`
	Flag      string              `json:"flag,omitempty"`
	Port      int                 `json:"port,omitempty"`
	DNS       []string            `json:"dns,omitempty"`
	MTU       int                 `json:"mtu,omitempty"`
	Address   string              `json:"address,omitempty"`
	PeerCount int                 `json:"peer_count"`
	Locations []wireGuardLocation `json:"locations,omitempty"`
}

type wireGuardLocation struct {
	ID         string   `json:"id"`
	Name       string   `json:"name"`
	Interface  string   `json:"interface"`
	Host       string   `json:"host"`
	Port       int      `json:"port"`
	Address    string   `json:"address"`
	Enabled    bool     `json:"enabled"`
	Running    bool     `json:"running"`
	PeerCount  int      `json:"peer_count"`
	TProxyPort int      `json:"tproxy_port"`
	DNS        []string `json:"dns"`
	MTU        int      `json:"mtu"`
}

var wgLocationID = regexp.MustCompile("^[a-z0-9][a-z0-9-]{0,10}$")

func validateWireGuardLocations(status masterWireGuardStatus, ids []string) bool {
	seen := map[string]bool{}
	for _, id := range ids {
		if !wgLocationID.MatchString(id) || seen[id] {
			return false
		}
		seen[id] = true
		found := false
		for _, loc := range status.Locations {
			if loc.ID == id && loc.Enabled && loc.Running {
				found = true
				break
			}
		}
		if !found {
			return false
		}
	}
	return true
}

func wireGuardPrimarySelected(data map[string]interface{}) bool {
	primary, present := data["wireguard_primary"].(bool)
	return wireGuardSelected(data) && (!present || primary)
}

func wireGuardLocationSelected(data map[string]interface{}, id string) bool {
	if !wireGuardSelected(data) || !wgLocationID.MatchString(id) {
		return false
	}
	switch ids := data["wireguard_locations"].(type) {
	case []interface{}:
		for _, v := range ids {
			if v == id {
				return true
			}
		}
	case []string:
		for _, v := range ids {
			if v == id {
				return true
			}
		}
	}
	return false
}

func subscriptionWireGuardLocations(data map[string]interface{}, token, version string, status masterWireGuardStatus) []map[string]interface{} {
	result := []map[string]interface{}{}
	if !wireGuardSelected(data) {
		return result
	}
	for _, loc := range status.Locations {
		if loc.Enabled && loc.Running && wireGuardLocationSelected(data, loc.ID) {
			result = append(result, map[string]interface{}{"Name": loc.Name, "Port": loc.Port, "URL": "/sub/" + token + "/wireguard/" + loc.ID + "/download?v=" + version})
		}
	}
	return result
}

func createWireGuardLocationHandler(w http.ResponseWriter, r *http.Request) {
	openVPNPortLocationsMutex.Lock()
	defer openVPNPortLocationsMutex.Unlock()
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", 403)
		return
	}
	var req struct {
		ID      string    `json:"id"`
		Name    string    `json:"name"`
		Host    string    `json:"host"`
		Address string    `json:"address"`
		Port    int       `json:"port"`
		DNS     *[]string `json:"dns,omitempty"`
		MTU     *int      `json:"mtu,omitempty"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req); err != nil || !wgLocationID.MatchString(req.ID) || req.ID == "primary" || !getMasterWireGuardStatus().Running {
		sendError(w, "Invalid location or Master WireGuard not running", 400)
		return
	}
	payload, err := json.Marshal(req)
	if err != nil {
		sendError(w, "Invalid location", 400)
		return
	}
	out, err := runMasterWireGuard("location-add", string(payload))
	var result []wireGuardLocation
	if err != nil || json.Unmarshal(out, &result) != nil {
		sendError(w, "Location creation failed; check UDP port, subnet overlap, DNS, MTU and listener status", 400)
		return
	}
	sendSuccess(w, "WireGuard location created", result)
}

func toggleWireGuardLocationHandler(w http.ResponseWriter, r *http.Request) {
	openVPNPortLocationsMutex.Lock()
	defer openVPNPortLocationsMutex.Unlock()
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", 403)
		return
	}
	id := mux.Vars(r)["id"]
	var req struct {
		Enabled *bool `json:"enabled"`
	}
	if !wgLocationID.MatchString(id) || json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req) != nil || req.Enabled == nil || !getMasterWireGuardStatus().Running {
		sendError(w, "Invalid location state", 400)
		return
	}
	action := "off"
	if *req.Enabled {
		action = "on"
	}
	out, err := runMasterWireGuard("location-toggle", id, action)
	var result []wireGuardLocation
	if err != nil || json.Unmarshal(out, &result) != nil {
		sendError(w, "Location state change failed", 400)
		return
	}
	sendSuccess(w, "WireGuard location updated", result)
}

func editWireGuardLocationHandler(w http.ResponseWriter, r *http.Request) {
	openVPNPortLocationsMutex.Lock()
	defer openVPNPortLocationsMutex.Unlock()
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", 403)
		return
	}
	id := mux.Vars(r)["id"]
	var req struct {
		Name    string   `json:"name"`
		Host    string   `json:"host"`
		Address string   `json:"address"`
		Port    int      `json:"port"`
		DNS     []string `json:"dns"`
		MTU     int      `json:"mtu"`
		Confirm bool     `json:"confirm_readdress"`
	}
	if !wgLocationID.MatchString(id) || json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req) != nil {
		sendError(w, "Invalid location settings", 400)
		return
	}
	payload, err := json.Marshal(req)
	if err != nil {
		sendError(w, "Invalid settings", 400)
		return
	}
	out, err := runMasterWireGuard("location-edit", id, string(payload))
	var result []wireGuardLocation
	if err != nil || json.Unmarshal(out, &result) != nil {
		sendError(w, "Edit failed; check port, subnet, DNS, MTU and confirmation", 400)
		return
	}
	sendSuccess(w, "WireGuard location updated", result)
}

func deleteWireGuardLocationHandler(w http.ResponseWriter, r *http.Request) {
	openVPNPortLocationsMutex.Lock()
	defer openVPNPortLocationsMutex.Unlock()
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", 403)
		return
	}
	id := mux.Vars(r)["id"]
	if !wgLocationID.MatchString(id) {
		sendError(w, "Invalid location", 400)
		return
	}
	out, err := runMasterWireGuard("location-delete", id)
	var result []wireGuardLocation
	if err != nil || json.Unmarshal(out, &result) != nil {
		sendError(w, "Location deletion failed", 400)
		return
	}
	sendSuccess(w, "Location deleted; historical accounting retained", result)
}

func validWireGuardClientName(name string) bool { return wireGuardClientName.MatchString(name) }

func wireGuardSelected(data map[string]interface{}) bool {
	selected, _ := data["wireguard_enabled"].(bool)
	id, _ := data["wireguard_credential_id"].(string)
	return selected && len(id) == 32
}

func runMasterWireGuard(args ...string) ([]byte, error) {
	timeout := 45 * time.Second
	if len(args) > 0 && (args[0] == "settings" || args[0] == "location-add" || args[0] == "location-toggle" || args[0] == "location-edit" || args[0] == "location-delete") {
		// A network migration includes firewall rollback on failure.
		timeout = 180 * time.Second
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	// Never expose stderr or process errors containing private config data.
	out, err := exec.CommandContext(ctx, masterWireGuardTool, args...).Output()
	if err != nil {
		return nil, errors.New("master WireGuard operation failed")
	}
	return out, nil
}

func runMasterWireGuardOptional(args ...string) ([]byte, error) {
	if len(args) == 2 && !validWireGuardClientName(args[1]) {
		return nil, nil
	}
	if _, err := os.Stat(masterWireGuardTool); os.IsNotExist(err) {
		return nil, nil
	} else if err != nil {
		return nil, err
	}
	return runMasterWireGuard(args...)
}

func getMasterWireGuardStatus() masterWireGuardStatus {
	var status masterWireGuardStatus
	out, err := runMasterWireGuard("status")
	if err != nil || json.Unmarshal(out, &status) != nil {
		return masterWireGuardStatus{}
	}
	return status
}

func masterWireGuardStatusHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	sendSuccess(w, "WireGuard status", getMasterWireGuardStatus())
}

func masterWireGuardSettingsHandler(w http.ResponseWriter, r *http.Request) {
	openVPNPortLocationsMutex.Lock()
	defer openVPNPortLocationsMutex.Unlock()
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", http.StatusForbidden)
		return
	}
	var req struct {
		Host              string    `json:"host"`
		Flag              *string   `json:"flag,omitempty"`
		Port              *int      `json:"port,omitempty"`
		ConfirmPortChange bool      `json:"confirm_port_change,omitempty"`
		DNS               *[]string `json:"dns,omitempty"`
		MTU               *int      `json:"mtu,omitempty"`
		Address           *string   `json:"address,omitempty"`
		ConfirmReaddress  bool      `json:"confirm_readdress,omitempty"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req); err != nil || strings.TrimSpace(req.Host) == "" {
		sendError(w, "Invalid WireGuard settings", http.StatusBadRequest)
		return
	}
	payload, err := json.Marshal(req)
	if err != nil {
		sendError(w, "Invalid WireGuard settings", http.StatusBadRequest)
		return
	}
	out, err := runMasterWireGuard("settings", string(payload))
	if err != nil {
		sendError(w, "WireGuard settings operation failed; check service status", http.StatusInternalServerError)
		return
	}
	var result struct {
		OK      bool                  `json:"ok"`
		Message string                `json:"message"`
		Data    masterWireGuardStatus `json:"data"`
	}
	if err := json.Unmarshal(out, &result); err != nil {
		sendError(w, "Invalid WireGuard runtime response", http.StatusInternalServerError)
		return
	}
	if !result.OK {
		sendError(w, result.Message, http.StatusBadRequest)
		return
	}
	sendSuccess(w, "WireGuard settings saved", result.Data)
}

// Serialize panel-side client and delegated-admin mutations with the
// existing-account opt-in. Administrative CLI operations must still be
// excluded while making panel edits.
var clientWriteGate sync.RWMutex

func serializeClientWrites(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := r.URL.Path
		if r.Method != http.MethodGet && r.Method != http.MethodHead && r.Method != http.MethodOptions &&
			(p == "/api/clients" || strings.HasPrefix(p, "/api/clients/") ||
				p == "/api/delegated-admins" || strings.HasPrefix(p, "/api/delegated-admins/")) {
			clientWriteGate.Lock()
			defer clientWriteGate.Unlock()
		}
		next.ServeHTTP(w, r)
	})
}

func enableExistingClientWireGuardHandler(w http.ResponseWriter, r *http.Request) {
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", http.StatusForbidden)
		return
	}
	name := mux.Vars(r)["name"]
	if !validWireGuardClientName(name) {
		sendError(w, "Invalid existing client name", http.StatusBadRequest)
		return
	}
	if !getMasterWireGuardStatus().Running {
		sendError(w, "Master WireGuard is not running", http.StatusConflict)
		return
	}
	if _, err := runMasterWireGuard("enroll-existing", name); err != nil {
		sendError(w, "Existing account is ineligible or requires WireGuard reconciliation; no account was recreated", http.StatusConflict)
		return
	}
	invalidateClientsCache()
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	if err := exec.CommandContext(ctx, "systemctl", "start", "irangate-pg-usage-tick.service").Run(); err != nil {
		sendError(w, "WireGuard selection saved; accounting tick failed. Repair accounting and retry without rotating credentials.", http.StatusServiceUnavailable)
		return
	}
	if !getMasterWireGuardStatus().Running {
		sendError(w, "WireGuard selection saved but listener is not running; repair accounting/runtime", http.StatusServiceUnavailable)
		return
	}
	sendSuccess(w, "WireGuard enabled on existing account", map[string]interface{}{"name": name, "wireguard_enabled": true})
}

func prepareWireGuardClientDelete(name string) error {
	if !validWireGuardClientName(name) {
		return nil // legacy names cannot own WireGuard credentials
	}
	data, err := os.ReadFile(filepath.Join(DataBaseDir, "database", "clients", name+".json"))
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	var metadata map[string]interface{}
	if err := json.Unmarshal(data, &metadata); err != nil {
		return err
	}
	if !wireGuardSelected(metadata) {
		return nil
	}
	if _, err := runMasterWireGuard("kick", name); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	// Bill observable final counters while the client metadata is still present.
	return exec.CommandContext(ctx, "/usr/local/bin/irangate-pg-usage-tick.py", "--apply").Run()
}

func wireGuardDownloadFilename(name, location string) string {
	if location != "" {
		return name + "-" + location + ".conf"
	}
	return name + ".conf"
}

func subscriptionWireGuardDownloadHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
	w.Header().Set("Pragma", "no-cache")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	name, data, err := findClientBySubscriptionToken(mux.Vars(r)["token"])
	if err != nil {
		http.Error(w, "Subscription not found", http.StatusNotFound)
		return
	}
	if !validWireGuardClientName(name) || !wireGuardSelected(data) {
		http.Error(w, "WireGuard not selected", http.StatusForbidden)
		return
	}
	location := mux.Vars(r)["location"]
	args := []string{"config", name}
	if location != "" {
		if !wireGuardLocationSelected(data, location) {
			http.Error(w, "Location not selected", 403)
			return
		}
		args = append(args, location)
	} else if !wireGuardPrimarySelected(data) {
		http.Error(w, "Primary WireGuard not selected", 403)
		return
	}
	out, err := runMasterWireGuard(args...)
	if err != nil || len(out) == 0 {
		http.Error(w, "WireGuard unavailable or subscription disabled", http.StatusForbidden)
		return
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", fmt.Sprintf("attachment; filename=%q", wireGuardDownloadFilename(name, location)))
	_, _ = w.Write(out)
}
