package main

import (
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// The tick publishes by atomic rename. Reuse an immutable decoded index only
// for the same file generation. No TTL or stale fallback: reset, restore,
// replacement and a missing/corrupt snapshot remain visible to callers.
var globalUsageSnapshot struct {
	sync.Mutex
	path   string
	info   os.FileInfo
	totals map[string]json.RawMessage
}

func sameUsageGeneration(a, b os.FileInfo) bool {
	return a != nil && b != nil && os.SameFile(a, b) &&
		a.Size() == b.Size() && a.ModTime().Equal(b.ModTime()) && a.Mode() == b.Mode()
}

// Returned maps are read-only; callers must never mutate the index or rows.
func globalUsageRawTotals() map[string]json.RawMessage {
	path := filepath.Join(DataBaseDir, "traffic", "global_usage_totals.json")
	globalUsageSnapshot.Lock()
	defer globalUsageSnapshot.Unlock()

	info, err := os.Stat(path)
	if err == nil && info.Mode().IsRegular() && globalUsageSnapshot.path == path &&
		sameUsageGeneration(info, globalUsageSnapshot.info) {
		return globalUsageSnapshot.totals
	}
	globalUsageSnapshot.path = ""
	globalUsageSnapshot.info = nil
	globalUsageSnapshot.totals = nil
	if err != nil || !info.Mode().IsRegular() {
		return nil
	}

	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	before, err := f.Stat()
	if err != nil || !before.Mode().IsRegular() {
		return nil
	}
	data, err := io.ReadAll(f)
	if err != nil {
		return nil
	}
	after, err := f.Stat()
	if err != nil || !sameUsageGeneration(before, after) {
		return nil
	}
	var root struct {
		Totals map[string]json.RawMessage `json:"totals"`
	}
	if json.Unmarshal(data, &root) != nil || root.Totals == nil {
		return nil
	}
	globalUsageSnapshot.path = path
	globalUsageSnapshot.info = after
	globalUsageSnapshot.totals = root.Totals
	return root.Totals
}

// globalUsageMirrorAge reports the age of the published usage mirror.
// ok=false means the mirror is missing/unreadable. Callers that make
// quota decisions must treat a stale mirror as unknown, not as current
// usage: the tick publishes every ~10s, so anything older than
// delegatedMirrorMaxAge means accounting is stalled.
func globalUsageMirrorAge(now time.Time) (age time.Duration, ok bool) {
	info, err := os.Stat(filepath.Join(DataBaseDir, "traffic", "global_usage_totals.json"))
	if err != nil || !info.Mode().IsRegular() {
		return 0, false
	}
	return now.Sub(info.ModTime()), true
}
