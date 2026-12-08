package main

import (
	"bytes"
	"os"
	"path/filepath"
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


func TestAtomicEncryptedBackupPublication(t *testing.T) {
	dir := t.TempDir()
	source := filepath.Join(dir,"old.tar.gz")
	target := source+".enc"
	payload := []byte("private backup payload")
	if err := os.WriteFile(source,payload,0600); err != nil { t.Fatal(err) }
	if err := publishEncryptedBackup(source,target,"too-short"); err == nil { t.Fatal("invalid passphrase accepted") }
	if _, err := os.Stat(target); !os.IsNotExist(err) { t.Fatal("partial output published") }
	if err := publishEncryptedBackup(source,target,"strong-test-backup-password"); err != nil { t.Fatal(err) }
	ciphertext,err := os.ReadFile(target); if err != nil { t.Fatal(err) }
	var recovered bytes.Buffer
	if err := decryptBackup(&recovered,bytes.NewReader(ciphertext),"strong-test-backup-password"); err != nil || !bytes.Equal(recovered.Bytes(),payload) { t.Fatal("readback failed",err) }
	if err := publishEncryptedBackup(source,target,"another-test-password"); err == nil { t.Fatal("existing backup overwritten") }
	if _,err := os.Stat(source);err!=nil { t.Fatal("source lost before migration confirmation",err) }
}

func TestRollbackStreamPublication(t *testing.T) {
	dir := t.TempDir()
	pass := "rollback-test-passphrase"
	data := bytes.Repeat([]byte("sensitive database and keys"), 50000)
	for _, name := range []string{"rollback.tar.gz.enc", "postgresql.dump.enc"} {
		target := filepath.Join(dir, name)
		if err := publishEncryptedStream(bytes.NewReader(data), target, pass); err != nil { t.Fatal(err) }
		f, err := os.Open(target)
		if err != nil { t.Fatal(err) }
		var decoded bytes.Buffer
		err = decryptBackup(&decoded, f, pass)
		f.Close()
		if err != nil || !bytes.Equal(data, decoded.Bytes()) { t.Fatal("rollback roundtrip", err) }
		if err := publishEncryptedStream(bytes.NewReader(data), target, pass); err == nil { t.Fatal("overwrote rollback") }
	}
	if err := publishEncryptedStream(bytes.NewReader(data), filepath.Join(dir,"raw.dump"), pass); err == nil { t.Fatal("accepted raw destination") }
}
