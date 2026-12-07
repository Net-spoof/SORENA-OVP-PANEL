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
	"time"

	"github.com/gorilla/mux"
)

const masterWireGuardTool = "/usr/local/sbin/irangate-wireguard"

var wireGuardClientName = regexp.MustCompile("^[A-Za-z0-9_-]{3,50}$")

type masterWireGuardStatus struct {
	Enabled bool   `json:"enabled"`
	Running bool   `json:"running"`
	Host    string `json:"host,omitempty"`
	Port    int    `json:"port,omitempty"`
	DNS []string `json:"dns,omitempty"`
	MTU int `json:"mtu,omitempty"`
	Address string `json:"address,omitempty"`
	PeerCount int `json:"peer_count"`
}

func validWireGuardClientName(name string) bool { return wireGuardClientName.MatchString(name) }

func wireGuardSelected(data map[string]interface{}) bool {
	selected, _ := data["wireguard_enabled"].(bool)
	id, _ := data["wireguard_credential_id"].(string)
	return selected && len(id) == 32
}

func runMasterWireGuard(args ...string) ([]byte, error) {
	timeout := 45 * time.Second
	if len(args) > 0 && args[0] == "settings" {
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
	if len(args) == 2 && !validWireGuardClientName(args[1]) { return nil, nil }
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
	if currentDelegatedPrincipal(r).Role != delegatedRoleRoot {
		sendError(w, "Root administrator required", http.StatusForbidden)
		return
	}
	var req struct {
		Host string `json:"host"`
		DNS *[]string `json:"dns,omitempty"`
		MTU *int `json:"mtu,omitempty"`
		Address *string `json:"address,omitempty"`
		ConfirmReaddress bool `json:"confirm_readdress,omitempty"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w,r.Body,4096)).Decode(&req); err != nil || strings.TrimSpace(req.Host) == "" {
		sendError(w,"Invalid WireGuard settings",http.StatusBadRequest)
		return
	}
	payload, err := json.Marshal(req)
	if err != nil {
		sendError(w,"Invalid WireGuard settings",http.StatusBadRequest)
		return
	}
	out, err := runMasterWireGuard("settings",string(payload))
	if err != nil {
		sendError(w,"WireGuard settings operation failed; check service status",http.StatusInternalServerError)
		return
	}
	var result struct {
		OK bool `json:"ok"`
		Message string `json:"message"`
		Data masterWireGuardStatus `json:"data"`
	}
	if err := json.Unmarshal(out,&result); err != nil {
		sendError(w,"Invalid WireGuard runtime response",http.StatusInternalServerError)
		return
	}
	if !result.OK {
		sendError(w,result.Message,http.StatusBadRequest)
		return
	}
	sendSuccess(w, "WireGuard settings saved", result.Data)
}

func prepareWireGuardClientDelete(name string) error {
	if !validWireGuardClientName(name) {
		return nil // legacy names cannot own WireGuard credentials
	}
	data, err := os.ReadFile(filepath.Join(DataBaseDir,"database","clients",name+".json"))
	if err != nil {
		if os.IsNotExist(err) { return nil }
		return err
	}
	var metadata map[string]interface{}
	if err := json.Unmarshal(data,&metadata); err != nil { return err }
	if !wireGuardSelected(metadata) { return nil }
	if _, err := runMasterWireGuard("kick",name); err != nil { return err }
	ctx,cancel := context.WithTimeout(context.Background(),90*time.Second)
	defer cancel()
	// Bill observable final counters while the client metadata is still present.
	return exec.CommandContext(ctx,"/usr/local/bin/irangate-pg-usage-tick.py","--apply").Run()
}

func subscriptionWireGuardDownloadHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control","no-store, no-cache, must-revalidate, max-age=0")
	w.Header().Set("Pragma","no-cache")
	w.Header().Set("Referrer-Policy","no-referrer")
	w.Header().Set("X-Content-Type-Options","nosniff")
	name, data, err := findClientBySubscriptionToken(mux.Vars(r)["token"])
	if err != nil { http.Error(w,"Subscription not found",http.StatusNotFound); return }
	if !validWireGuardClientName(name) || !wireGuardSelected(data) {
		http.Error(w,"WireGuard not selected",http.StatusForbidden); return
	}
	out, err := runMasterWireGuard("config",name)
	if err != nil || len(out) == 0 {
		http.Error(w,"WireGuard unavailable or subscription disabled",http.StatusForbidden); return
	}
	w.Header().Set("Content-Type","application/octet-stream")
	w.Header().Set("Content-Disposition",fmt.Sprintf("attachment; filename=%q",name+"-wireguard.conf"))
	_, _ = w.Write(out)
}
