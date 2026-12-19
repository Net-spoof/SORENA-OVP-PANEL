package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/exec"
	"regexp"
	"time"
)

const (
	clientAccessPendingKey     = "access_reconcile_pending"
	clientRetirementPendingKey = "access_retirement_pending"
)

var (
	errClientAccessPending = errors.New("Access request saved; runtime confirmation is pending")
	errClientAccessBlocked = errors.New("Client remains blocked by its current access policy")
	clientAccessRetries    = make(chan string, 64)
	ikev2AccessName        = regexp.MustCompile(`^[A-Za-z0-9._-]{3,64}$`)
)

func validClientAccessName(name string) bool {
	return name != "." && name != ".." && clientRetirementNamePattern.MatchString(name)
}

func setManualAccessIntent(client map[string]interface{}, active bool) {
	client["wireguard_manual_disabled"] = !active
	client[clientAccessPendingKey] = true
	if !active {
		client["active"] = false
		if !delegatedBool(client["admin_suspended"]) {
			client["status"] = "inactive"
		}
	}
}

func setManualClientAccess(name string, active bool) error {
	if !validClientAccessName(name) {
		return errors.New("invalid client name")
	}
	client, err := readDelegatedClientData(name)
	if err != nil {
		return err
	}
	if active && client[clientRetirementPendingKey] == true {
		return errClientAccessBlocked
	}
	setManualAccessIntent(client, active)
	client["last_update"] = time.Now().UTC().Format(time.RFC3339)
	if err := writeDelegatedClientData(name, client); err != nil {
		return err
	}
	requestClientPolicySync()
	return reconcileClientAccess(name, client)
}

// The caller holds clientWriteGate while applying or retrying saved policy.
func reconcileClientAccess(name string, client map[string]interface{}) error {
	if !validClientAccessName(name) || client[clientAccessPendingKey] != true {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 75*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/usr/local/bin/irangate-pg-enforcer.py", "--reconcile-client-access", name)
	err := cmd.Run()
	retainedBlock := false
	if err != nil {
		var exit *exec.ExitError
		if !errors.As(err, &exit) || exit.ExitCode() != 10 {
			return errClientAccessPending
		}
		retainedBlock = true
	}

	delete(client, clientAccessPendingKey)
	client["active"] = !retainedBlock
	if !retainedBlock {
		client["status"] = "active"
		delete(client, "traffic_exceeded_at")
	} else if !delegatedBool(client["admin_suspended"]) {
		client["status"] = "inactive"
	}
	if err := writeDelegatedClientData(name, client); err != nil {
		return errClientAccessPending
	}
	if retainedBlock && !delegatedBool(client["wireguard_manual_disabled"]) {
		return errClientAccessBlocked
	}
	return nil
}

func queueClientAccessRetry(name string) {
	select {
	case clientAccessRetries <- name:
	default:
	}
}

func runClientAccessRetries() {
	for name := range clientAccessRetries {
		if !clientWriteGate.TryLock() {
			continue
		}
		client, err := readDelegatedClientData(name)
		if err == nil {
			err = reconcileClientAccess(name, client)
			if errors.Is(err, errClientAccessPending) {
				log.Printf("Client access still pending for %s", name)
			}
		}
		clientWriteGate.Unlock()
	}
}

func sendClientAccessError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errClientAccessPending):
		sendError(w, err.Error(), http.StatusServiceUnavailable)
	case errors.Is(err, errClientAccessBlocked):
		sendError(w, err.Error(), http.StatusConflict)
	default:
		sendError(w, "Unable to save client access policy", http.StatusInternalServerError)
	}
}

func deleteIKEv2Access(name string) error {
	if !ikev2AccessName.MatchString(name) {
		return nil
	}
	const manager = "/usr/local/sbin/irangate-ikev2"
	if _, err := os.Stat(manager); os.IsNotExist(err) {
		if _, inventoryErr := os.Stat("/opt/irangate/ikev2/users.tsv"); os.IsNotExist(inventoryErr) {
			return nil
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	return exec.CommandContext(ctx, manager, "del", name).Run()
}
