package main

import (
    "net/http/httptest"
    "strings"
    "testing"
    "time"
    "github.com/golang-jwt/jwt/v5"
)

func TestPanelJWTStrictParsing(t *testing.T) {
    old := JWTSecret
    JWTSecret = "isolated-test-key-not-a-production-secret"
    defer func(){ JWTSecret=old }()
    valid := &Claims{Username:"admin",RegisteredClaims:jwt.RegisteredClaims{ExpiresAt:jwt.NewNumericDate(time.Now().Add(time.Hour))}}
    sign := func(method jwt.SigningMethod, claims *Claims) string {
        raw,err:=jwt.NewWithClaims(method,claims).SignedString([]byte(JWTSecret));if err!=nil { t.Fatal(err) };return raw
    }
    raw:=sign(jwt.SigningMethodHS256,valid)
    if _,err:=parsePanelJWT(raw);err!=nil { t.Fatal(err) }
    for _,bad:=range []string{"",strings.Repeat(".",5000),raw+".",sign(jwt.SigningMethodHS384,valid),sign(jwt.SigningMethodHS256,&Claims{Username:"admin"}),sign(jwt.SigningMethodHS256,&Claims{Username:"admin",RegisteredClaims:jwt.RegisteredClaims{ExpiresAt:jwt.NewNumericDate(time.Now().Add(-time.Hour))}})} {
        if _,err:=parsePanelJWT(bad);err==nil { t.Fatal("invalid token accepted") }
    }
    r:=httptest.NewRequest("GET","/api/health",nil)
    for _,header:=range []string{raw,"Basic "+raw,"Bearer "+strings.Repeat(".",5000)} {
        r.Header.Set("Authorization",header)
        if _,err:=panelBearerToken(r);err==nil { t.Fatal("invalid authorization accepted") }
    }
    r.Header.Set("Authorization","Bearer "+raw)
    if _,err:=panelBearerToken(r);err!=nil { t.Fatal(err) }
}
