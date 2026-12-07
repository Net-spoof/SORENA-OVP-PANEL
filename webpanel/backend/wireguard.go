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
}

func validWireGuardClientName(name string) bool { return wireGuardClientName.MatchString(name) }

func wireGuardSelected(data map[string]interface{}) bool {
	selected, _ := data["wireguard_enabled"].(bool)
	id, _ := data["wireguard_credential_id"].(string)
	return selected && len(id) == 32
}

func runMasterWireGuard(args ...string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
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
	var req struct { Host string `json:"host"` }
	if err := json.NewDecoder(http.MaxBytesReader(w,r.Body,4096)).Decode(&req); err != nil || strings.TrimSpace(req.Host) == "" {
		sendError(w,"Invalid WireGuard hostname",http.StatusBadRequest)
		return
	}
	if _, err := runMasterWireGuard("host", strings.TrimSpace(req.Host)); err != nil {
		sendError(w,"Invalid hostname or WireGuard not configured",http.StatusBadRequest)
		return
	}
	sendSuccess(w, "WireGuard endpoint saved", getMasterWireGuardStatus())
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
