package main

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"golang.org/x/crypto/scrypt"
)

// Versioned, authenticated streaming format. Every chunk authenticates the
// immutable header, record length and sequence number. A final authenticated
// empty record prevents truncation; concatenated/trailing data is rejected.
const backupEncryptedMagic = "SURENA-BACKUP-ENC1\n"
const backupEncryptedChunk = 1 << 20
const backupPassphrasePath = "/etc/irangate/backup-encryption.passphrase"

var backupCryptoSlots = make(chan struct{}, 2)

func readBackupPassphrase() (string, error) {
	return readBackupPassphraseFile(backupPassphrasePath)
}

func readBackupPassphraseFile(path string) (string, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return "", err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || stat.Uid != 0 || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 4096 {
		return "", errors.New("backup encryption passphrase file must be a root-owned regular file with mode 0600")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	pass := strings.TrimSuffix(strings.TrimSuffix(string(raw), "\n"), "\r")
	if len(pass) < 16 || len(pass) > 1024 {
		return "", errors.New("backup passphrase must contain 16–1024 bytes")
	}
	return pass, nil
}

// installBackupPassphrase atomically replaces the destination passphrase
// with the operator-supplied import password after a successful restore, so
// future scheduled/Telegram backups keep using the same passphrase as the
// restored archive instead of silently diverging. The previous passphrase
// is retained once as a root-only .previous file for recovery.
func installBackupPassphrase(pass string) error {
	return installBackupPassphraseFile(backupPassphrasePath, pass)
}

func installBackupPassphraseFile(path, pass string) error {
	if len(pass) < 16 || len(pass) > 1024 {
		return errors.New("invalid backup passphrase length")
	}
	if current, err := readBackupPassphraseFile(path); err == nil && current == pass {
		return nil
	}
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	if _, err := os.Lstat(path); err == nil {
		previous := path + ".previous"
		raw, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		if err := os.WriteFile(previous, raw, 0600); err != nil {
			return err
		}
		if err := os.Chmod(previous, 0600); err != nil {
			return err
		}
	}
	temp, err := os.CreateTemp(dir, ".backup-passphrase-*.tmp")
	if err != nil {
		return err
	}
	tempName := temp.Name()
	defer os.Remove(tempName)
	if err := temp.Chmod(0600); err != nil {
		temp.Close()
		return err
	}
	if _, err := temp.WriteString(pass + "\n"); err != nil {
		temp.Close()
		return err
	}
	if err := temp.Sync(); err != nil {
		temp.Close()
		return err
	}
	if err := temp.Close(); err != nil {
		return err
	}
	return os.Rename(tempName, path)
}

func backupCipher(pass string, salt []byte) (cipher.AEAD, error) {
	if len(pass) < 16 || len(pass) > 1024 {
		return nil, errors.New("invalid backup passphrase length")
	}
	key, err := scrypt.Key([]byte(pass), salt, 1<<16, 8, 1, 32)
	if err != nil {
		return nil, err
	}
	defer clear(key)
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	return cipher.NewGCM(block)
}

func backupRecord(header []byte, index uint64, size uint32) ([]byte, []byte) {
	nonce := make([]byte, 12)
	copy(nonce[:4], header[len(header)-4:])
	binary.BigEndian.PutUint64(nonce[4:], index)
	aad := append([]byte(nil), header...)
	aad = binary.BigEndian.AppendUint64(aad, index)
	aad = binary.BigEndian.AppendUint32(aad, size)
	return nonce, aad
}

func encryptBackup(dst io.Writer, src io.Reader, pass string) error {
	header := append([]byte(backupEncryptedMagic), make([]byte, 20)...)
	if _, err := rand.Read(header[len(backupEncryptedMagic):]); err != nil {
		return err
	}
	gcm, err := backupCipher(pass, header[len(backupEncryptedMagic):len(header)-4])
	if err != nil {
		return err
	}
	if _, err = dst.Write(header); err != nil {
		return err
	}
	buf := make([]byte, backupEncryptedChunk)
	for index := uint64(0); ; index++ {
		n, readErr := io.ReadFull(src, buf)
		if readErr != nil && readErr != io.EOF && readErr != io.ErrUnexpectedEOF {
			return readErr
		}
		size := uint32(n)
		nonce, aad := backupRecord(header, index, size)
		if err = binary.Write(dst, binary.BigEndian, size); err != nil {
			return err
		}
		if _, err = dst.Write(gcm.Seal(nil, nonce, buf[:n], aad)); err != nil {
			return err
		}
		if n == 0 {
			return nil
		}
	}
}

func decryptBackup(dst io.Writer, src io.Reader, pass string) error {
	header := make([]byte, len(backupEncryptedMagic)+20)
	if _, err := io.ReadFull(src, header); err != nil || !bytes.Equal(header[:len(backupEncryptedMagic)], []byte(backupEncryptedMagic)) {
		return errors.New("unsupported encrypted backup")
	}
	gcm, err := backupCipher(pass, header[len(backupEncryptedMagic):len(header)-4])
	if err != nil {
		return err
	}
	for index := uint64(0); ; index++ {
		var size uint32
		if err := binary.Read(src, binary.BigEndian, &size); err != nil || size > backupEncryptedChunk {
			return errors.New("invalid or truncated encrypted backup")
		}
		record := make([]byte, int(size)+gcm.Overhead())
		if _, err := io.ReadFull(src, record); err != nil {
			return errors.New("truncated encrypted backup")
		}
		nonce, aad := backupRecord(header, index, size)
		plain, err := gcm.Open(nil, nonce, record, aad)
		if err != nil {
			return errors.New("incorrect backup password or damaged archive")
		}
		if size == 0 {
			var tail [1]byte
			if n, err := io.ReadFull(src, tail[:]); n != 0 || err != io.EOF {
				return errors.New("unexpected data after encrypted backup")
			}
			return nil
		}
		if _, err = dst.Write(plain); err != nil {
			return err
		}
	}
}

func encryptedBackupCopy(path, pass string) (string, func(), error) {
	select {
	case backupCryptoSlots <- struct{}{}:
		defer func() { <-backupCryptoSlots }()
	default:
		return "", nil, errors.New("another backup encryption operation is running")
	}
	dir, err := os.MkdirTemp(filepath.Dir(path), ".encrypted-backup-")
	if err != nil {
		return "", nil, err
	}
	cleanup := func() { _ = os.RemoveAll(dir) }
	src, err := os.Open(path)
	if err != nil {
		cleanup()
		return "", nil, err
	}
	defer src.Close()
	target := filepath.Join(dir, filepath.Base(path)+".enc")
	dst, err := os.OpenFile(target, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		cleanup()
		return "", nil, err
	}
	err = encryptBackup(dst, src, pass)
	closeErr := dst.Close()
	if err != nil || closeErr != nil {
		cleanup()
		return "", nil, errors.Join(err, closeErr)
	}
	return target, cleanup, nil
}

func decryptBackupUpload(path, pass string) error {
	select {
	case backupCryptoSlots <- struct{}{}:
		defer func() { <-backupCryptoSlots }()
	default:
		return errors.New("another backup decryption operation is running")
	}
	src, err := os.Open(path)
	if err != nil {
		return err
	}
	defer src.Close()
	dst, err := os.CreateTemp(filepath.Dir(path), "decrypted-*.tar.gz")
	if err != nil {
		return err
	}
	defer os.Remove(dst.Name())
	err = decryptBackup(dst, src, pass)
	closeErr := dst.Close()
	if err != nil || closeErr != nil {
		return errors.Join(err, closeErr)
	}
	if err = src.Close(); err != nil {
		return fmt.Errorf("close encrypted upload: %w", err)
	}
	return os.Rename(dst.Name(), path)
}

// Encrypt, authenticate a full read-back, and publish atomically in the
// destination directory. The caller retains ownership of the source.
func publishEncryptedBackup(source, destination, pass string) error {
	src, err := os.Open(source)
	if err != nil {
		return err
	}
	defer src.Close()
	info, err := src.Stat()
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return errors.New("backup source is not a regular file")
	}
	return publishEncryptedStream(src, destination, pass)
}

func publishEncryptedStream(src io.Reader, destination, pass string) error {
	if !strings.HasSuffix(destination, ".tar.gz.enc") && !strings.HasSuffix(destination, ".dump.enc") {
		return errors.New("encrypted backup destination must end in .tar.gz.enc")
	}
	select {
	case backupCryptoSlots <- struct{}{}:
		defer func() { <-backupCryptoSlots }()
	default:
		return errors.New("another backup encryption operation is running")
	}
	dst, err := os.CreateTemp(filepath.Dir(destination), ".backup-encrypted-*")
	if err != nil {
		return err
	}
	defer os.Remove(dst.Name())
	defer dst.Close()
	expected := sha256.New()
	if err := encryptBackup(dst, io.TeeReader(src, expected), pass); err != nil {
		return err
	}
	if err := dst.Sync(); err != nil {
		return err
	}
	if _, err := dst.Seek(0, io.SeekStart); err != nil {
		return err
	}
	actual := sha256.New()
	if err := decryptBackup(actual, dst, pass); err != nil {
		return err
	}
	if !bytes.Equal(expected.Sum(nil), actual.Sum(nil)) {
		return errors.New("encrypted backup read-back mismatch")
	}
	if err := dst.Close(); err != nil {
		return err
	}
	// Hard-link publication is atomic and refuses to overwrite a prior backup.
	if err := os.Link(dst.Name(), destination); err != nil {
		return err
	}
	dir, err := os.Open(filepath.Dir(destination))
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

// New exports are temporary. Never retain raw archives after a successful
// exporter invocation, even when validation/encryption fails.
func createProtectedBackup(destination string, pass string) (result string, err error) {
	work, err := newBackupWorkspace(backupV2Root, ".raw-export-")
	if err != nil {
		return "", err
	}
	defer func() {
		if removeErr := work.cleanup(); removeErr != nil {
			result = ""
			err = errors.Join(err, fmt.Errorf("remove temporary raw backup: %w", removeErr))
		}
	}()
	raw, err := runBackupV2Export(work)
	if err != nil {
		return "", err
	}
	if err := validateBackupV2(raw, work.lock); err != nil {
		return "", fmt.Errorf("backup validation failed: %w", err)
	}
	if destination == "" {
		destination = filepath.Join(backupV2Root, filepath.Base(raw)+".enc")
	}
	if err := publishEncryptedBackup(raw, destination, pass); err != nil {
		return "", err
	}
	return destination, nil
}

// These root-only commands reuse the exact panel format without starting
// the HTTP server or scheduled jobs. Passwords never travel in argv.
func backupCommandMode() bool {
	if len(os.Args) < 2 {
		return false
	}
	switch os.Args[1] {
	case "--export-encrypted-backup", "--decrypt-backup-to", "--encrypt-legacy-backup", "--sync-admin-from-env", "--seal-rollback-stream", "--verify-rollback", "--open-rollback-stream":
		return true
	}
	return false
}

func backupCLI(args []string) (string, error) {
	if os.Geteuid() != 0 {
		return "", errors.New("backup commands require root")
	}
	switch args[0] {
	case "--seal-rollback-stream", "--verify-rollback", "--open-rollback-stream":
		if len(args) != 2 || (!strings.HasSuffix(args[1], ".tar.gz.enc") && !strings.HasSuffix(args[1], ".dump.enc")) {
			return "", errors.New("select an encrypted rollback archive or dump")
		}
		keyFile := os.Getenv("SURENA_BACKUP_PASSWORD_FILE")
		if keyFile == "" {
			keyFile = backupPassphrasePath
		}
		pass, err := readBackupPassphraseFile(keyFile)
		if err != nil {
			return "", err
		}
		if args[0] == "--seal-rollback-stream" {
			return "", publishEncryptedStream(os.Stdin, args[1], pass)
		}
		info, err := os.Lstat(args[1])
		if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
			return "", errors.New("rollback must be a private regular file")
		}
		f, err := os.Open(args[1])
		if err != nil {
			return "", err
		}
		defer f.Close()
		if err := decryptBackup(io.Discard, f, pass); err != nil {
			return "", err
		}
		if args[0] == "--verify-rollback" {
			return "", nil
		}
		if _, err := f.Seek(0, io.SeekStart); err != nil {
			return "", err
		}
		return "", decryptBackup(os.Stdout, f, pass)
	case "--export-encrypted-backup":
		if len(args) != 1 {
			return "", errors.New("unexpected export arguments")
		}
		pass, err := readBackupPassphrase()
		if err != nil {
			return "", err
		}
		return createProtectedBackup("", pass)
	case "--encrypt-legacy-backup":
		if len(args) != 2 || !strings.HasSuffix(args[1], ".tar.gz") {
			return "", errors.New("select a legacy .tar.gz file")
		}
		source := args[1]
		info, err := os.Lstat(source)
		if err != nil || !info.Mode().IsRegular() {
			return "", errors.New("legacy backup must be a regular file")
		}
		pass, err := readBackupPassphrase()
		if err != nil {
			return "", err
		}
		if err := validateBackupV2(source); err != nil {
			return "", err
		}
		target := source + ".enc"
		if err := publishEncryptedBackup(source, target, pass); err != nil {
			return "", err
		}
		if err := os.Remove(source); err != nil {
			return "", err
		}
		return target, nil
	case "--decrypt-backup-to":
		if len(args) != 3 || !strings.HasSuffix(args[1], ".tar.gz.enc") {
			return "", errors.New("encrypted source and private temporary destination required")
		}
		keyFile := os.Getenv("SURENA_BACKUP_PASSWORD_FILE")
		if keyFile == "" {
			keyFile = backupPassphrasePath
		}
		pass, err := readBackupPassphraseFile(keyFile)
		if err != nil {
			return "", err
		}
		source, err := os.Open(args[1])
		if err != nil {
			return "", err
		}
		defer source.Close()
		target, err := os.OpenFile(args[2], os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
		if err != nil {
			return "", err
		}
		ok := false
		defer func() {
			target.Close()
			if !ok {
				os.Remove(args[2])
			}
		}()
		if err := decryptBackup(target, source, pass); err != nil {
			return "", err
		}
		if err := target.Sync(); err != nil {
			return "", err
		}
		if err := target.Close(); err != nil {
			return "", err
		}
		ok = true
		return args[2], nil
	default:
		return "", errors.New("unknown backup command")
	}
}
