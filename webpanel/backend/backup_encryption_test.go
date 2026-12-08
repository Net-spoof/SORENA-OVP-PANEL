package main

import (
	"bytes"
	"testing"
)

func TestEncryptedBackupRoundTripAndTamper(t *testing.T) {
	pass := "a-long-test-passphrase"
	data := bytes.Repeat([]byte("test backup chunk"), 80000)
	var encrypted bytes.Buffer
	if err := encryptBackup(&encrypted, bytes.NewReader(data), pass); err != nil {
		t.Fatal(err)
	}
	raw := encrypted.Bytes()
	var decoded bytes.Buffer
	if err := decryptBackup(&decoded, bytes.NewReader(raw), pass); err != nil || !bytes.Equal(decoded.Bytes(), data) {
		t.Fatalf("round trip failed: %v", err)
	}
	if err := decryptBackup(&bytes.Buffer{}, bytes.NewReader(raw), "incorrect-passphrase"); err == nil {
		t.Fatal("wrong password accepted")
	}
	changed := append([]byte(nil), raw...)
	changed[len(changed)/2] ^= 1
	for _, bad := range [][]byte{changed, raw[:len(raw)-1], append(append([]byte(nil), raw...), 0)} {
		if err := decryptBackup(&bytes.Buffer{}, bytes.NewReader(bad), pass); err == nil {
			t.Fatal("modified/truncated/trailing backup accepted")
		}
	}
	var second bytes.Buffer
	if err := encryptBackup(&second, bytes.NewReader(data), pass); err != nil || bytes.Equal(raw, second.Bytes()) {
		t.Fatal("encryption must use a fresh random salt/nonce")
	}
}
