package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const (
	backupV2Root      = "/opt/irangate/backups/v2"
	backupV2MaxUpload = int64(4 << 30) // streamed to a private workspace; Telegram parts reassemble to the same archive
)

var backupV2ArchivePathRE = regexp.MustCompile(`/[^\s]+irangate-backup-v2-[^\s]+\.tar\.gz`)

func extractBackupV2ArchivePath(output string) string {
	matches := backupV2ArchivePathRE.FindAllString(output, -1)
	if len(matches) == 0 {
		return strings.TrimSpace(output)
	}

	return strings.TrimSpace(matches[len(matches)-1])
}

func extractBackupV2JSONPayload(output []byte) []byte {
	start := bytes.IndexByte(output, '{')
	end := bytes.LastIndexByte(output, '}')

	if start < 0 || end < start {
		return output
	}

	return output[start : end+1]
}

func exportBackupV2Handler(w http.ResponseWriter, r *http.Request) {
	// All backup routes share this coordinator. A short wait handles
	// normal contention with scheduled/Telegram exports without an instant
	// "already running" error. Never wait indefinitely on an HTTP request.
	locked := backupExecutionMu.TryLock()
	if !locked {
		ticker := time.NewTicker(500 * time.Millisecond)
		defer ticker.Stop()
		deadline := time.NewTimer(30 * time.Second)
		defer deadline.Stop()

		for !locked {
			select {
			case <-r.Context().Done():
				return
			case <-deadline.C:
				sendError(w,
					"Another IranGate backup is still running; please retry after it finishes",
					http.StatusConflict)
				return
			case <-ticker.C:
				locked = backupExecutionMu.TryLock()
			}
		}
	}

	backupPath, err := func() (string, error) {
		defer backupExecutionMu.Unlock()
		pass, err := readBackupPassphrase()
		if err != nil {
			return "", fmt.Errorf("backup encryption passphrase must be configured: %w", err)
		}
		return createProtectedBackup("", pass)
	}()
	if err != nil {
		sendError(w, "Backup v2 export failed: "+err.Error(), http.StatusInternalServerError)
		return
	}
	filename := filepath.Base(backupPath)

	w.Header().Set(
		"Content-Type",
		"application/octet-stream",
	)

	w.Header().Set(
		"Content-Disposition",
		fmt.Sprintf(
			"attachment; filename=\"%s\"",
			filename,
		),
	)

	w.Header().Set(
		"X-IranGate-Backup-Format",
		"v2",
	)

	http.ServeFile(
		w,
		r,
		backupPath,
	)
}

// backupPassphraseHandler reveals the backup encryption passphrase to the
// root admin only, so it can be saved separately from the archive. The
// passphrase is deliberately NOT inside the archive (that would make every
// archive self-decrypting). Route registration (api.go, outside backup
// files): api.HandleFunc("/backup/passphrase", backupPassphraseHandler).Methods("POST")
func backupPassphraseHandler(w http.ResponseWriter, r *http.Request) {
	if !delegatedRootOnly(w, r) {
		return
	}
	pass, err := readBackupPassphrase()
	if err != nil {
		sendError(w, "Backup encryption passphrase is not configured: "+err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	sendSuccess(w, "Save this passphrase separately from every backup archive; without it encrypted backups cannot be restored", map[string]interface{}{
		"passphrase":      pass,
		"passphrase_file": backupPassphrasePath,
		"warning":         "Anyone with this passphrase and a backup archive can decrypt the full panel clone. Store it offline, never inside the archive or the same Telegram chat.",
	})
}

func importBackupV2Handler(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(
		w,
		r.Body,
		backupV2MaxUpload,
	)

	// Stream multipart into a locked private workspace instead of allowing
	// net/http to spill plaintext to anonymous files in /tmp.
	work, err := newBackupWorkspace(backupV2Root, ".import-work-")
	if err != nil {
		sendError(w, "Failed to create import workspace", http.StatusInternalServerError)
		return
	}
	removeTempOnReturn := true
	defer func() {
		if removeTempOnReturn {
			_ = work.cleanup()
		}
	}()
	tempPath := filepath.Join(work.dir, "upload.tar.gz")
	name, fields, err := receiveBackupMultipart(r, tempPath)
	if err != nil {
		sendError(w, "Backup upload is invalid or too large", http.StatusBadRequest)
		return
	}
	encrypted := strings.HasSuffix(strings.ToLower(name), ".tar.gz.enc")
	if !encrypted && fields["allow_legacy_raw"] != "1" {
		sendError(w, "Explicit administrator consent required for unencrypted legacy backup", http.StatusBadRequest)
		return
	}
	name = strings.ToLower(name)
	if !encrypted && !strings.HasSuffix(name, ".tar.gz") && !strings.HasSuffix(name, ".tgz") && !strings.HasSuffix(name, ".gz") {
		sendError(w, "Backup v2 file must use .tar.gz, .tgz, .gz or .tar.gz.enc", http.StatusBadRequest)
		return
	}
	if encrypted {
		if err := decryptBackupUpload(tempPath, fields["backup_password"]); err != nil {
			sendError(w, err.Error(), http.StatusBadRequest)
			return
		}
	}
	mode := "--restore"
	if r.URL.Query().Get("validate_only") == "1" {
		mode = "--validate-only"
	}
	asyncRestore := mode == "--restore" && r.URL.Query().Get("async") == "1"

	if mode == "--restore" {
		// Lock before responding so two requests cannot start overlapping
		// destructive restores or race the scheduled/manual backup exporter.
		if !backupExecutionMu.TryLock() {
			sendError(
				w,
				"Another backup or restore is already running; retry after it completes",
				http.StatusConflict,
			)
			return
		}
		if !asyncRestore {
			defer backupExecutionMu.Unlock()
		}
	}

	if asyncRestore {
		job, jobErr := createBackupImportJob()
		if jobErr != nil {
			backupExecutionMu.Unlock()
			sendError(
				w,
				"Failed to start tracked backup restore: "+jobErr.Error(),
				http.StatusInternalServerError,
			)
			return
		}
		// Ownership of the exclusive lock and uploaded archive passes to
		// the worker, which persists completion/failure for later polling.
		removeTempOnReturn = false
		go runBackupImportAsync(job, tempPath, work, fields["backup_password"])
		sendSuccess(
			w,
			"Backup restore started in background",
			map[string]interface{}{
				"job_id": job.ID,
				"status": "running",
			},
		)
		return
	}

	cmd := exec.Command(
		"/usr/local/bin/irangate-backup-v2-import",
		mode,
		tempPath,
	)
	cmd.ExtraFiles = []*os.File{work.lock}
	cmd.Env = append(os.Environ(), "TMPDIR="+work.dir)

	var stderr bytes.Buffer

	cmd.Stderr = &stderr

	output, cmdErr := cmd.Output()

	var result map[string]interface{}

	jsonErr := json.Unmarshal(
		extractBackupV2JSONPayload(output),
		&result,
	)

	if cmdErr != nil {
		message := strings.TrimSpace(
			stderr.String(),
		)

		if jsonErr == nil {
			if value, ok := result["error"].(string); ok &&
				strings.TrimSpace(value) != "" {

				message = value
			}
		}

		if message == "" {
			message = cmdErr.Error()
		}

		sendError(
			w,
			"Backup v2 import failed: "+message,
			http.StatusInternalServerError,
		)

		return
	}

	if jsonErr != nil {
		sendError(
			w,
			"Backup importer returned invalid output",
			http.StatusInternalServerError,
		)

		return
	}

	if mode == "--restore" && encrypted && fields["backup_password"] != "" {
		// Master state was restored (possibly partial on nodes): keep
		// passphrase continuity for future backups.
		if err := installBackupPassphrase(fields["backup_password"]); err != nil {
			result["passphrase_installed"] = false
			result["passphrase_warning"] = "Restore completed but installing the supplied backup passphrase failed: " + err.Error()
		} else {
			result["passphrase_installed"] = true
		}
	}

	sendSuccess(
		w,
		func() string {
			if mode == "--validate-only" {
				return "Backup v2 validation successful"
			}
			if partial, _ := result["partial_success"].(bool); partial {
				return "Backup v2 restore is PARTIAL; inspect incomplete_nodes and retry node restore"
			}
			return "Backup v2 restored successfully"
		}(),
		result,
	)
}
