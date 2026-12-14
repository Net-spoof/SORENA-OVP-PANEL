package main

import "testing"

func TestNodeBlockAckRequiresIdentity(t *testing.T) {
	for _, body := range []string{
		`{"success":false,"name":"Alice"}`,
		`{"success":true,"name":"alice"}`,
		`{"success":true}`,
		`{}`,
		"not-json",
	} {
		if validateNodeBlockAck([]byte(body), "Alice") == nil {
			t.Fatalf("accepted invalid acknowledgement: %s", body)
		}
	}
	if err := validateNodeBlockAck([]byte(`{"success":true,"name":"Alice"}`), "Alice"); err != nil {
		t.Fatal(err)
	}
}
