package main

import (
	"strings"
	"testing"
)

func TestOpenVPNKillAcknowledgement(t *testing.T) {
	for _, tc := range []struct {
		name, response string
		ok bool
	}{
		{"success", ">INFO: management\n>BYTECOUNT:1,2\nSUCCESS: common name killed\n", true},
		{"already absent", "ERROR: common name not found\r\n", true},
		{"rejected", "ERROR: invalid command\n", false},
		{"banner only", ">INFO: management\n", false},
		{"empty", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			err := readOpenVPNKillAck(strings.NewReader(tc.response))
			if (err == nil) != tc.ok {
				t.Fatalf("unexpected acknowledgement result: %v", err)
			}
		})
	}
}
