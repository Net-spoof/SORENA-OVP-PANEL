package main

import (
	"bytes"
	"html/template"
	"os"
	"strings"
	"testing"
)

func TestSubscriptionMasterDisplayName(t *testing.T) {
	for input, want := range map[string]string{
		"Germany Master": "Germany",
		"Sweden MASTER":  "Sweden",
		"Master":         "OpenVPN",
		"Masterton":      "Masterton",
		"Turkey":         "Turkey",
	} {
		if got := subscriptionMasterDisplayName(input); got != want {
			t.Errorf("display name %q = %q, want %q", input, got, want)
		}
	}
}

func TestSubscriptionWireGuardFlagButton(t *testing.T) {
	src, err := os.ReadFile("api.go")
	if err != nil {
		t.Fatal(err)
	}
	const start = `<a class="btn btn-main fresh-download" href="{{.WireGuardDownloadURL}}">`
	pos := strings.Index(string(src), start)
	if pos < 0 {
		t.Fatal("WireGuard download button missing")
	}
	button := string(src)[pos:]
	end := strings.Index(button, "</a>")
	if end < 0 {
		t.Fatal("incomplete download button")
	}
	tpl, err := template.New("button").Parse(button[:end+4])
	if err != nil {
		t.Fatal(err)
	}
	for _, flag := range []string{"", "🇩🇪", "🇫🇮", "<script>"} {
		var out bytes.Buffer
		if err := tpl.Execute(&out, map[string]string{"WireGuardFlag": flag, "WireGuardDownloadURL": "/sub/token/wireguard.conf"}); err != nil {
			t.Fatal(err)
		}
		s := out.String()
		if !strings.Contains(s, "/sub/token/wireguard.conf") || !strings.Contains(s, "دانلود کانفیگ WireGuard") {
			t.Fatal("download link changed")
		}
		if flag == "" && strings.Contains(s, "Location") {
			t.Fatal("empty flag rendered")
		}
		if flag != "" && flag != "<script>" && !strings.Contains(s, flag) {
			t.Fatal("country flag not rendered")
		}
		if strings.Contains(s, "<script>") {
			t.Fatal("flag was not escaped")
		}
	}
}
