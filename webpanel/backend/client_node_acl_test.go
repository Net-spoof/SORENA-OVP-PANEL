package main

import "testing"

func TestNodeACLAcknowledgement(t *testing.T) {
	for _, tc := range []struct {
		name   string
		body   string
		denied bool
		wantOK bool
	}{
		{"deny", `{"success":true,"name":"Alice","denied":true}`, true, true},
		{"allow", `{"success":true,"name":"Alice","denied":false}`, false, true},
		{"failure", `{"success":false,"name":"Alice","denied":true}`, true, false},
		{"wrong identity", `{"success":true,"name":"alice","denied":true}`, true, false},
		{"wrong direction", `{"success":true,"name":"Alice","denied":false}`, true, false},
		{"missing flag", `{"success":true,"name":"Alice"}`, false, false},
		{"null flag", `{"success":true,"name":"Alice","denied":null}`, false, false},
		{"missing identity", `{"success":true,"denied":true}`, true, false},
		{"proxy page", "<html>OK</html>", true, false},
		{"empty response", "", true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := validateNodeACLAcknowledgement([]byte(tc.body), "Alice", tc.denied)
			if (err == nil) != tc.wantOK {
				t.Fatalf("want success=%v; got %v", tc.wantOK, err)
			}
		})
	}
}
