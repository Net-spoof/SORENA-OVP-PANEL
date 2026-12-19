package main

import "testing"

func TestSecurePanelDefaults(t *testing.T) {
	for _, secret := range []string{"", "your-secret-key-change-this-in-production", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"} {
		if validateJWTSecret(secret) == nil { t.Fatal("insecure JWT accepted") }
	}
	if err := validateJWTSecret("be9f3d2b62aa4d8b9b1e14c218d94c6acf66bc2ac95dbd049a98192ea2796c43"); err != nil { t.Fatal(err) }
	for _, password := range []string{"", "adminadmin", "admin123", "admin12345678", "password1234", "123456789012", "changeme1234"} {
		if validateAdminPassword("admin", password) == nil { t.Fatal("insecure admin password accepted") }
	}
	if err := validateAdminPassword("admin", "different-test-password"); err != nil { t.Fatal(err) }
	for _, origins := range []string{"*", "http://panel.example.com", "https://*.example.com", "https://panel.example.com/a"} {
		if _, err := panelCORSOrigins(origins); err == nil { t.Fatal("insecure origin accepted") }
	}
	if origins, err := panelCORSOrigins(""); err != nil || len(origins)!=0 { t.Fatal("default CORS must be disabled") }
	if origins, err := panelCORSOrigins("https://panel.example.com, https://api.example.com:8443"); err != nil || len(origins)!=2 { t.Fatal("allowlist invalid") }
}
