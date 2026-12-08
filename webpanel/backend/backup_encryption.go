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
	info, err := os.Lstat(backupPassphrasePath)
	if err != nil {
		return "", err
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok || stat.Uid != 0 || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 4096 {
		return "", errors.New("backup encryption passphrase file must be a root-owned regular file with mode 0600")
	}
	raw, err := os.ReadFile(backupPassphrasePath)
	if err != nil {
		return "", err
	}
	pass := strings.TrimSuffix(strings.TrimSuffix(string(raw), "\n"), "\r")
	if len(pass) < 16 || len(pass) > 1024 {
		return "", errors.New("backup passphrase must contain 16–1024 bytes")
	}
	return pass, nil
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
		defer func(){ <-backupCryptoSlots }()
	default:
		return "", nil, errors.New("another backup encryption operation is running")
	}
	dir, err := os.MkdirTemp(filepath.Dir(path), ".encrypted-backup-")
	if err != nil {
		return "", nil, err
	}
	cleanup := func(){ _ = os.RemoveAll(dir) }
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
		defer func(){ <-backupCryptoSlots }()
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
	if !strings.HasSuffix(destination, ".tar.gz.enc") {
		return errors.New("encrypted backup destination must end in .tar.gz.enc")
	}
	select {
	case backupCryptoSlots <- struct{}{}:
		defer func() { <-backupCryptoSlots }()
	default:
		return errors.New("another backup encryption operation is running")
	}
	src, err := os.Open(source)
	if err != nil { return err }
	defer src.Close()
	info, err := src.Stat()
	if err != nil { return err }
	if !info.Mode().IsRegular() { return errors.New("backup source is not a regular file") }
	dst, err := os.CreateTemp(filepath.Dir(destination), ".backup-encrypted-*")
	if err != nil { return err }
	defer os.Remove(dst.Name())
	defer dst.Close()
	expected := sha256.New()
	if err := encryptBackup(dst, io.TeeReader(src, expected), pass); err != nil { return err }
	if err := dst.Sync(); err != nil { return err }
	if _, err := dst.Seek(0, io.SeekStart); err != nil { return err }
	actual := sha256.New()
	if err := decryptBackup(actual, dst, pass); err != nil { return err }
	if !bytes.Equal(expected.Sum(nil), actual.Sum(nil)) { return errors.New("encrypted backup read-back mismatch") }
	if err := dst.Close(); err != nil { return err }
	// Hard-link publication is atomic and refuses to overwrite a prior backup.
	if err := os.Link(dst.Name(), destination); err != nil { return err }
	dir, err := os.Open(filepath.Dir(destination))
	if err != nil { return err }
	defer dir.Close()
	return dir.Sync()
}

// New exports are temporary. Never retain raw archives after a successful
// exporter invocation, even when validation/encryption fails.
func createProtectedBackup(destination string, pass string) (result string, err error) {
	raw, err := runBackupV2Export()
	if err != nil { return "", err }
	defer func() {
		if removeErr := os.Remove(raw); removeErr != nil && !os.IsNotExist(removeErr) {
			result = ""
			err = errors.Join(err, fmt.Errorf("remove temporary raw backup: %w", removeErr))
		}
	}()
	if err := validateBackupV2(raw); err != nil { return "", fmt.Errorf("backup validation failed: %w", err) }
	if destination == "" { destination = raw + ".enc" }
	if err := publishEncryptedBackup(raw, destination, pass); err != nil { return "", err }
	return destination, nil
}
