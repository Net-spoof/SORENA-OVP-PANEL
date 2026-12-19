package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/gorilla/mux"
)

func updateClientWithGlobalResetHandler(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	_ = r.Body.Close()

	resetRequested := hasResetTrafficFlag(body, r.URL.Query())
	clientName := strings.TrimSpace(mux.Vars(r)["name"])
	if clientName == "" {
		clientName = clientNameFromBody(body)
	}

	r.Body = io.NopCloser(bytes.NewReader(body))

	rec := httptest.NewRecorder()
	updateClientHandler(rec, r, resetRequested)

	code := rec.Code
	if code == 0 {
		code = http.StatusOK
	}

	// IRANGATE_GLOBAL_RESET_ERROR_STAGE7C
	if resetRequested &&
		code >= 200 &&
		code < 300 &&
		clientName != "" {

		if err :=
			resetClientPersistentUsage(
				clientName,
			); err != nil {

			log.Printf(
				"global reset failed for %s: %v",
				clientName,
				err,
			)

			errorRecorder :=
				httptest.NewRecorder()

			sendError(
				errorRecorder,
				"Traffic reset failed: "+
					err.Error(),
				http.StatusInternalServerError,
			)

			rec = errorRecorder
			code = rec.Code

		} else {
			log.Printf(
				"global reset done for %s",
				clientName,
			)
			var requested struct {
				Active *bool `json:"active"`
			}
			if json.Unmarshal(body, &requested) == nil && requested.Active == nil {
				// Reset alone must reactivate a quota-blocked client
				// immediately (and flip the panel back to active), while
				// manual disable / admin suspension / retirement win.
				if data, err := readDelegatedClientData(clientName); err == nil &&
					!delegatedBool(data["admin_suspended"]) &&
					!delegatedBool(data["wireguard_manual_disabled"]) &&
					data[clientRetirementPendingKey] != true {
					data[clientAccessPendingKey] = true
					if err := writeDelegatedClientData(clientName, data); err == nil {
						if err := reconcileClientAccess(clientName, data); err != nil {
							log.Printf("reset reactivation pending for %s: %v", clientName, err)
							queueClientAccessRetry(clientName)
						}
					}
				}
			}
			if json.Unmarshal(body, &requested) == nil && requested.Active != nil && *requested.Active {
				rec = httptest.NewRecorder()
				if err := ActivateClient(clientName); err != nil {
					sendClientAccessError(rec, err)
				} else if data, err := readDelegatedClientData(clientName); err != nil {
					sendClientAccessError(rec, err)
				} else {
					sendSuccess(rec, "Client updated successfully", data)
				}
				code = rec.Code
			}
		}

		// updateClientHandler invalidates before the PostgreSQL reset. A GET
		// during that interval can cache pre-reset usage for 20 seconds.
		// Invalidate again after the reset finishes (even on failure, since
		// client.json may already have changed). In-flight GETs cannot
		// repopulate this cache due to its generation check.
		invalidateClientsCache()
		requestClientPolicySync()
	}

	for k, vals := range rec.Header() {
		for _, v := range vals {
			w.Header().Add(k, v)
		}
	}

	w.WriteHeader(code)
	_, _ = w.Write(rec.Body.Bytes())
}

func hasResetTrafficFlag(body []byte, q url.Values) bool {
	for k, vals := range q {
		if isResetTrafficKey(k) {
			for _, v := range vals {
				if isTruthyString(v) {
					return true
				}
			}
		}
	}

	var v interface{}
	if json.Unmarshal(body, &v) != nil {
		return false
	}

	return walkResetFlag("", v)
}

func walkResetFlag(key string, v interface{}) bool {
	if isResetTrafficKey(key) && isTruthyValue(v) {
		return true
	}

	switch t := v.(type) {
	case map[string]interface{}:
		for k, val := range t {
			if walkResetFlag(k, val) {
				return true
			}
		}
	case []interface{}:
		for _, val := range t {
			if walkResetFlag(key, val) {
				return true
			}
		}
	}

	return false
}

func isResetTrafficKey(k string) bool {
	k = strings.ToLower(strings.ReplaceAll(k, "-", "_"))

	if !strings.Contains(k, "reset") {
		return false
	}

	return strings.Contains(k, "traffic") ||
		strings.Contains(k, "usage") ||
		strings.Contains(k, "used") ||
		strings.Contains(k, "data")
}

func isTruthyValue(v interface{}) bool {
	switch t := v.(type) {
	case bool:
		return t
	case string:
		return isTruthyString(t)
	case float64:
		return t == 1
	case int:
		return t == 1
	}

	return false
}

func isTruthyString(s string) bool {
	s = strings.ToLower(strings.TrimSpace(s))
	return s == "1" || s == "true" || s == "yes" || s == "on"
}

func clientNameFromBody(body []byte) string {
	var m map[string]interface{}
	if json.Unmarshal(body, &m) != nil {
		return ""
	}

	for _, k := range []string{"name", "client_name", "common_name", "username"} {
		if v, ok := m[k].(string); ok && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}

	return ""
}

func resetClientPersistentUsage(name string) error {
	name = strings.TrimSpace(name)
	if name == "" || strings.ContainsAny(name, `/\`) {
		return nil
	}

	cmd := exec.Command("/usr/local/bin/irangate-pg-reset-client.py", name)
	out, err := cmd.CombinedOutput()
	if len(out) > 0 {
		log.Printf("postgres reset output for %s: %s", name, strings.TrimSpace(string(out)))
	}
	if err != nil {
		return err
	}

	return nil
}

func resetGlobalUsageFile(name string) error {
	path := "/opt/irangate/traffic/global_usage_totals.json"

	data := readJSONMap(path)
	if data == nil {
		data = map[string]interface{}{}
	}

	last := ensureMap(data, "last")
	totals := ensureMap(data, "totals")
	blocked := ensureMap(data, "blocked")

	for k := range last {
		if k == name || strings.HasSuffix(k, ":"+name) {
			delete(last, k)
		}
	}

	totals[name] = map[string]interface{}{
		"rx":         0,
		"tx":         0,
		"total":      0,
		"updated_at": time.Now().Unix(),
	}

	delete(blocked, name)

	baselineCurrentStats(last, "local", "/opt/irangate/traffic/current_stats.json", name)
	baselineNodeStats(last, "/opt/irangate/traffic/node_current_stats.json", name)

	return writeJSONFile(path, data)
}

func baselineCurrentStats(last map[string]interface{}, source string, path string, name string) {
	arr := readJSONArray(path)

	for _, item := range arr {
		if itemName(item) != name {
			continue
		}

		last[source+":"+name] = counterMap(item)
	}
}

func baselineNodeStats(last map[string]interface{}, path string, name string) {
	arr := readJSONArray(path)

	for _, item := range arr {
		if itemName(item) != name {
			continue
		}

		nodeID, _ := item["node_id"].(string)
		nodeID = strings.TrimSpace(nodeID)
		if nodeID == "" {
			nodeID = "node"
		}

		last[nodeID+":"+name] = counterMap(item)
	}
}

func counterMap(item map[string]interface{}) map[string]interface{} {
	rx := resetNum(item, "bytes_received", "current_received", "upload")
	tx := resetNum(item, "bytes_sent", "current_sent", "download")
	total := resetNum(item, "total_bytes", "current_total", "used_bytes", "usage", "traffic")

	if total <= 0 {
		total = rx + tx
	}

	return map[string]interface{}{
		"rx":    rx,
		"tx":    tx,
		"total": total,
	}
}

func cleanGenericUsageFile(path string, name string) {
	data := readJSONMap(path)
	if data == nil {
		return
	}

	delete(data, name)

	for _, section := range []string{"last", "totals", "blocked"} {
		m, ok := data[section].(map[string]interface{})
		if !ok {
			continue
		}

		for k := range m {
			if k == name || strings.HasSuffix(k, ":"+name) {
				delete(m, k)
			}
		}
	}

	_ = writeJSONFile(path, data)
}

func readJSONMap(path string) map[string]interface{} {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}

	var m map[string]interface{}
	if json.Unmarshal(b, &m) != nil {
		return nil
	}

	return m
}

func readJSONArray(path string) []map[string]interface{} {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}

	var arr []map[string]interface{}
	if json.Unmarshal(b, &arr) != nil {
		return nil
	}

	return arr
}

func writeJSONFile(path string, data interface{}) error {
	b, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}

	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, b, 0600); err != nil {
		return err
	}

	return os.Rename(tmp, path)
}

func ensureMap(data map[string]interface{}, key string) map[string]interface{} {
	if m, ok := data[key].(map[string]interface{}); ok {
		return m
	}

	m := map[string]interface{}{}
	data[key] = m
	return m
}

func itemName(item map[string]interface{}) string {
	for _, k := range []string{"name", "client_name", "common_name", "username"} {
		if v, ok := item[k].(string); ok && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}

	return ""
}

func resetNum(m map[string]interface{}, keys ...string) float64 {
	for _, k := range keys {
		v, ok := m[k]
		if !ok {
			continue
		}

		switch t := v.(type) {
		case float64:
			return t
		case int:
			return float64(t)
		case int64:
			return float64(t)
		case json.Number:
			f, _ := t.Float64()
			return f
		}
	}

	return 0
}

func blockLocalClient(name string) {
	_ = os.MkdirAll("/etc/openvpn/blocked-clients", 0755)
	_ = os.WriteFile(filepath.Join("/etc/openvpn/blocked-clients", name), []byte("blocked\n"), 0600)
}

func unblockLocalClient(name string) {
	_ = os.Remove(filepath.Join("/etc/openvpn/blocked-clients", name))
}

func killLocalOpenVPNClient(name string) {
	if err := killOpenVPNClientEverywhere(name); err != nil {
		log.Printf("local OpenVPN disconnect incomplete for %s: %v", name, err)
	}
}

type resetNode struct {
	ID       string `json:"id"`
	Name     string `json:"name"`
	AgentURL string `json:"agent_url"`
	Token    string `json:"token"`
	IsLocal  bool   `json:"is_local"`
}

// Node control requests use a direct connection to the configured endpoint.
var resetNodeHTTPClient = &http.Client{
	Transport: &http.Transport{
		DisableKeepAlives: true,
		ForceAttemptHTTP2: true,
	},
	Timeout: 4 * time.Second,
	CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	},
}

func loadResetNodes() []resetNode {
	b, err := os.ReadFile("/opt/irangate/webpanel/nodes.json")
	if err != nil {
		return nil
	}

	var arr []resetNode
	if json.Unmarshal(b, &arr) == nil && len(arr) > 0 {
		return arr
	}

	var obj struct {
		Nodes []resetNode `json:"nodes"`
	}
	if json.Unmarshal(b, &obj) == nil {
		return obj.Nodes
	}

	return nil
}

func blockRemoteNodes(name string) { _ = blockRemoteNodesAck(name) }

func unblockRemoteNodes(name string) { _ = unblockRemoteNodesAck(name) }

// Ack-aware variants: a node that does not acknowledge is an error, so
// callers with a retry state machine can keep the operation pending
// instead of believing the client is blocked everywhere.
func blockRemoteNodesAck(name string) error {
	failed := []string{}
	for _, node := range loadResetNodes() {
		if node.IsLocal {
			continue
		}
		if !callResetNode(node, "/block-client", name) {
			failed = append(failed, node.ID)
		}
	}
	if len(failed) > 0 {
		return fmt.Errorf("node block not acknowledged by: %s", strings.Join(failed, ","))
	}
	return nil
}

func unblockRemoteNodesAck(name string) error {
	failed := []string{}
	for _, node := range loadResetNodes() {
		if node.IsLocal {
			continue
		}
		if !callResetNode(node, "/unblock-client", name) {
			failed = append(failed, node.ID)
		}
	}
	if len(failed) > 0 {
		return fmt.Errorf("node unblock not acknowledged by: %s", strings.Join(failed, ","))
	}
	return nil
}

func callResetNode(node resetNode, path string, name string) bool {
	u, err := url.Parse(node.AgentURL)
	if err != nil || u.Hostname() == "" || (u.Scheme != "http" && u.Scheme != "https") || node.Token == "" {
		log.Printf("node enforcement configuration invalid: %s", node.ID)
		return false
	}
	if path != "/block-client" && path != "/unblock-client" {
		return false
	}

	target := u.Scheme + "://" + net.JoinHostPort(u.Hostname(), "5024") + path + "?name=" + url.QueryEscape(name)
	req, err := http.NewRequest(http.MethodPost, target, nil)
	if err != nil {
		return false
	}
	req.Header.Set("Authorization", "Bearer "+node.Token)
	resp, err := resetNodeHTTPClient.Do(req)
	if err != nil {
		log.Printf("node enforcement call failed %s %s: %v", node.ID, path, err)
		return false
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 8193))
	if err != nil || len(body) > 8192 || resp.StatusCode < 200 || resp.StatusCode >= 300 || validateNodeBlockAck(body, name) != nil {
		log.Printf("node enforcement acknowledgement failed %s %s HTTP %d", node.ID, path, resp.StatusCode)
		return false
	}
	return true
}

func validateNodeBlockAck(body []byte, name string) error {
	var ack struct {
		Success bool   `json:"success"`
		Name    string `json:"name"`
	}
	if err := json.Unmarshal(body, &ack); err != nil || !ack.Success || ack.Name != name {
		return fmt.Errorf("missing or mismatched block acknowledgement")
	}
	return nil
}
