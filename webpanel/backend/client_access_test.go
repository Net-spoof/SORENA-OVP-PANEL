package main

import "testing"

func TestManualClientAccessPersistsReversibleIntent(t *testing.T) {
	client := map[string]interface{}{
		"active":             true,
		"status":             "active",
		"subscription_token": "fixture",
	}
	setManualAccessIntent(client, false)
	if client["active"] != false || client["status"] != "inactive" ||
		client["wireguard_manual_disabled"] != true || client[clientAccessPendingKey] != true {
		t.Fatalf("block intent was not recorded: %#v", client)
	}
	setManualAccessIntent(client, true)
	if client["active"] != false || client["wireguard_manual_disabled"] != false ||
		client[clientAccessPendingKey] != true || client["subscription_token"] != "fixture" {
		t.Fatalf("unblock intent changed configuration or bypassed confirmation: %#v", client)
	}
	client["admin_suspended"] = true
	client["status"] = "admin_traffic_exhausted"
	setManualAccessIntent(client, false)
	if client["status"] != "admin_traffic_exhausted" {
		t.Fatal("manual block overwrote administrative suspension")
	}
}
