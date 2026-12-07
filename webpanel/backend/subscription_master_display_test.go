package main

import "testing"

func TestSubscriptionMasterDisplayName(t *testing.T) {
	for input, want := range map[string]string{
		"Germany Master": "Germany",
		"Sweden MASTER":  "Sweden",
		"Master":         "OpenVPN",
		"Masterton":      "Masterton",
		"Turkey":         "Turkey",
	} {
		if got := subscriptionMasterDisplayName(input); got != want {
			t.Errorf("display name %q = %q, want %q", input, got, want)
		}
	}
}
