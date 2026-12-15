package main

import (
    "context"
    "github.com/gorilla/mux"
    "encoding/json"
    "net/http"
    "net/http/httptest"
    "os"
    "path/filepath"
    "strings"
    "testing"
    "time"
)

func TestDelegatedQuotaReadOnlyPolicy(t *testing.T) {
    now := time.Now().UTC()
    cases := []struct {
        name string
        admin DelegatedAdmin
        login, mutation, readonly bool
    }{
        {"active", DelegatedAdmin{Active:true, ExpiresAt:now.Add(time.Hour), TrafficLimitBytes:100, TrafficUsedBytes:10}, true, true, false},
        {"expired", DelegatedAdmin{Active:true, ExpiresAt:now.Add(-time.Second), TrafficLimitBytes:100, TrafficUsedBytes:10, Suspended:true, SuspendReason:"expired"}, true, false, true},
        {"traffic", DelegatedAdmin{Active:true, ExpiresAt:now.Add(time.Hour), TrafficLimitBytes:100, TrafficUsedBytes:100, Suspended:true, SuspendReason:"traffic_exhausted"}, true, false, true},
        {"both", DelegatedAdmin{Active:true, ExpiresAt:now.Add(-time.Second), TrafficLimitBytes:100, TrafficUsedBytes:100, Suspended:true, SuspendReason:"expired"}, true, false, true},
        {"manual_disable", DelegatedAdmin{Active:false, ExpiresAt:now.Add(time.Hour), TrafficLimitBytes:100, TrafficUsedBytes:10, Suspended:true, SuspendReason:"disabled"}, false, false, false},
    }
    for _, tt := range cases {
        t.Run(tt.name,func(t *testing.T) {
            if got:=delegatedLoginPermitted(tt.admin,now);got!=tt.login {t.Fatalf("login=%v want %v",got,tt.login)}
            if got:=delegatedMutationAllowed(tt.admin,now);got!=tt.mutation {t.Fatalf("mutation=%v want %v",got,tt.mutation)}
            if got:=delegatedQuotaReadOnly(tt.admin,now);got!=tt.readonly {t.Fatalf("readonly=%v want %v",got,tt.readonly)}
        })
    }
}

func TestDelegatedExpiredLoginReadOnlyAndRenewal(t *testing.T) {
    oldData, oldAdmins, oldRoot, oldJWT := DataBaseDir, DelegatedAdminsDBPath, AdminDBPath, JWTSecret
    dir := t.TempDir()
    DataBaseDir=dir
    DelegatedAdminsDBPath=filepath.Join(dir,"webpanel","delegated_admins.json")
    AdminDBPath=filepath.Join(dir,"webpanel","admin.json")
    JWTSecret="delegated-readonly-test-secret"
    t.Cleanup(func(){DataBaseDir,DelegatedAdminsDBPath,AdminDBPath,JWTSecret=oldData,oldAdmins,oldRoot,oldJWT})
    if err:=os.MkdirAll(filepath.Join(dir,"database","clients"),0755);err!=nil {t.Fatal(err)}
    if err:=os.MkdirAll(filepath.Join(dir,"webpanel"),0755);err!=nil {t.Fatal(err)}
    admin:=DelegatedAdmin{
        Username:"resellertest", PasswordHash:hashPassword("strong-pass-123"),
        Active:true, TrafficLimitBytes:100,TrafficUsedBytes:30,
        ExpiresAt:time.Now().UTC().Add(-time.Hour),
        Suspended:true,SuspendReason:"expired",
    }
    if err:=saveDelegatedAdminsLocked([]DelegatedAdmin{admin});err!=nil{t.Fatal(err)}

    login:=httptest.NewRecorder()
    delegatedLoginHandler(login,httptest.NewRequest(http.MethodPost,"/api/login",
        strings.NewReader(`{"username":"resellertest","password":"strong-pass-123"}`)))
    if login.Code!=http.StatusOK {t.Fatalf("expired login status=%d body=%s",login.Code,login.Body.String())}
    var payload struct {Data struct {Token string `json:"token"`} `json:"data"`}
    if err:=json.Unmarshal(login.Body.Bytes(),&payload);err!=nil{t.Fatal(err)}
    if payload.Data.Token=="" {t.Fatal("login missing token")}

    handler:=delegatedAuthMiddleware(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request) {
        if currentDelegatedPrincipal(r).Role!=delegatedRoleAdmin {t.Error("incorrect delegated role")}
        w.WriteHeader(http.StatusNoContent)
    }))
    call:=func(method,path string)int{
        t.Helper()
        req:=httptest.NewRequest(method,path,nil)
        req.Header.Set("Authorization","Bearer "+payload.Data.Token)
        rec:=httptest.NewRecorder()
        handler.ServeHTTP(rec,req)
        return rec.Code
    }
    if got:=call(http.MethodGet,"/api/me");got!=http.StatusNoContent{t.Fatalf("expired /me=%d",got)}
    if got:=call(http.MethodGet,"/api/clients");got!=http.StatusNoContent{t.Fatalf("expired /clients GET=%d",got)}
    for _,tt:=range []struct{method,path string}{
        {http.MethodPost,"/api/clients"},
        {http.MethodPut,"/api/clients/test"},
        {http.MethodDelete,"/api/clients/test"},
        {http.MethodPost,"/api/clients/test/deactivate"},
    }{
        if got:=call(tt.method,tt.path);got!=http.StatusForbidden {
            t.Fatalf("expired %s %s status=%d",tt.method,tt.path,got)
        }
    }

    delegatedAdminsMu.Lock()
    list,err:=loadDelegatedAdminsLocked()
    if err==nil {
        list[0].ExpiresAt=time.Now().UTC().Add(time.Hour)
        err=saveDelegatedAdminsLocked(list)
    }
    delegatedAdminsMu.Unlock()
    if err!=nil {t.Fatal(err)}
    if got:=call(http.MethodPost,"/api/clients");got!=http.StatusNoContent{
        t.Fatalf("renewed POST status=%d",got)
    }
    // The same token stays valid after the quota reaches its limit.
    delegatedAdminsMu.Lock()
    list,err=loadDelegatedAdminsLocked()
    if err==nil{
        list[0].TrafficUsedBytes=100
        err=saveDelegatedAdminsLocked(list)
    }
    delegatedAdminsMu.Unlock()
    if err!=nil {t.Fatal(err)}
    if got:=call(http.MethodGet,"/api/me");got!=http.StatusNoContent{t.Fatalf("traffic exhausted GET=%d",got)}
    if got:=call(http.MethodPost,"/api/clients");got!=http.StatusForbidden{t.Fatalf("traffic exhausted POST=%d",got)}

    delegatedAdminsMu.Lock()
    list,err=loadDelegatedAdminsLocked()
    if err==nil{
        list[0].TrafficLimitBytes=200
        err=saveDelegatedAdminsLocked(list)
    }
    delegatedAdminsMu.Unlock()
    if err!=nil{t.Fatal(err)}
    if got:=call(http.MethodPost,"/api/clients");got!=http.StatusNoContent{
        t.Fatalf("traffic renewed POST status=%d",got)
    }

    delegatedAdminsMu.Lock()
    list,err=loadDelegatedAdminsLocked()
    if err==nil{
        list[0].Active=false
        err=saveDelegatedAdminsLocked(list)
    }
    delegatedAdminsMu.Unlock()
    if err!=nil{t.Fatal(err)}
    if got:=call(http.MethodGet,"/api/me");got!=http.StatusForbidden{
        t.Fatalf("disabled delegated GET status=%d",got)
    }
}


func TestDelegatedUnlimitedValidity(t *testing.T) {
    now := time.Now().UTC()
    cases := []struct{
        name string
        req createDelegatedAdminRequest
        valid, unlimited bool
    }{
        {"implicit zero rejected", createDelegatedAdminRequest{}, false, false},
        {"explicit unlimited", createDelegatedAdminRequest{UnlimitedTime:true}, true, true},
        {"conflicting days rejected", createDelegatedAdminRequest{UnlimitedTime:true,ExpirationDays:30}, false, false},
        {"finite", createDelegatedAdminRequest{ExpirationDays:30}, true, false},
    }
    for _, tt := range cases {
        t.Run(tt.name,func(t *testing.T){
            expiry, err := delegatedCreateExpiry(tt.req,now)
            if (err==nil)!=tt.valid {t.Fatalf("expiry=%v err=%v",expiry,err)}
            if tt.valid && expiry.IsZero()!=tt.unlimited {t.Fatalf("expiry=%v",expiry)}
        })
    }
    admin:=DelegatedAdmin{Active:true,TrafficLimitBytes:100,TrafficUsedBytes:10}
    if got:=delegatedEffectiveReason(admin,now);got!="" {t.Fatal(got)}
    if !delegatedMutationAllowed(admin,now) {t.Fatal("unlimited time blocked valid quota")}
    if !delegatedAdminToView(admin).UnlimitedTime {t.Fatal("missing unlimited flag")}
    admin.TrafficUsedBytes=100
    if got:=delegatedEffectiveReason(admin,now);got!="traffic_exhausted" {t.Fatal(got)}
    admin.Active=false
    if got:=delegatedEffectiveReason(admin,now);got!="disabled" {t.Fatal(got)}
}

func TestDelegatedRequestedExpiryValidation(t *testing.T) {
    yes,no:=true,false
    finite:=time.Now().UTC().Add(time.Hour)
    zero:=time.Time{}
    for _, tt:=range []struct{
        req delegatedExpiryRequest
        valid, unlimited bool
    }{
        {delegatedExpiryRequest{},false,false},
        {delegatedExpiryRequest{UnlimitedTime:&yes},false,false},
        {delegatedExpiryRequest{UnlimitedTime:&yes,Expected:&finite},true,true},
        {delegatedExpiryRequest{UnlimitedTime:&yes,Expected:&finite,ExpiresAt:&finite},false,false},
        {delegatedExpiryRequest{UnlimitedTime:&no,Expected:&zero},false,false},
        {delegatedExpiryRequest{UnlimitedTime:&no,Expected:&zero,ExpiresAt:&zero},false,false},
        {delegatedExpiryRequest{UnlimitedTime:&no,Expected:&zero,ExpiresAt:&finite},true,false},
    } {
        desired,err:=delegatedRequestedExpiry(tt.req)
        if (err==nil)!=tt.valid {t.Fatalf("req=%+v err=%v",tt.req,err)}
        if tt.valid && desired.IsZero()!=tt.unlimited {t.Fatalf("desired=%v",desired)}
    }
}


func TestDelegatedExpiryHandlerPreservesAccount(t *testing.T) {
    dir := t.TempDir()
    oldData,oldAdmins:=DataBaseDir,DelegatedAdminsDBPath
    DataBaseDir=dir
    DelegatedAdminsDBPath=filepath.Join(dir,"webpanel","delegated_admins.json")
    t.Cleanup(func(){DataBaseDir,DelegatedAdminsDBPath=oldData,oldAdmins})
    if err:=os.MkdirAll(filepath.Dir(DelegatedAdminsDBPath),0700);err!=nil {t.Fatal(err)}
    expiry:=time.Now().UTC().Truncate(time.Second).Add(time.Hour)
    admin:=DelegatedAdmin{Username:"agent",Active:false,TrafficLimitBytes:100,TrafficUsedBytes:100,ExpiresAt:expiry,PasswordHash:"unchanged",Suspended:true,SuspendReason:"disabled",UsageSnapshots:map[string]int64{"one":10}}
    if err:=saveDelegatedAdminsLocked([]DelegatedAdmin{admin});err!=nil {t.Fatal(err)}
    yes,no:=true,false
    call:=func(role string,req delegatedExpiryRequest)int{
        body,err:=json.Marshal(req);if err!=nil {t.Fatal(err)}
        request:=httptest.NewRequest(http.MethodPut,"/api/delegated-admins/agent/expiry",strings.NewReader(string(body)))
        request=mux.SetURLVars(request,map[string]string{"username":"agent"})
        request=request.WithContext(context.WithValue(request.Context(),delegatedPrincipalContextKey{},delegatedPrincipal{Username:"root",Role:role}))
        rec:=httptest.NewRecorder()
        setDelegatedAdminExpiryHandler(rec,request)
        return rec.Code
    }
    zero:=time.Time{}
    wrong:=expiry.Add(time.Minute)
    if got:=call(delegatedRoleAdmin,delegatedExpiryRequest{UnlimitedTime:&yes,Expected:&expiry});got!=http.StatusForbidden{t.Fatalf("nonroot=%d",got)}
    if got:=call(delegatedRoleRoot,delegatedExpiryRequest{UnlimitedTime:&yes,Expected:&wrong});got!=http.StatusConflict{t.Fatalf("stale=%d",got)}
    for i:=0;i<2;i++{
        if got:=call(delegatedRoleRoot,delegatedExpiryRequest{UnlimitedTime:&yes,Expected:&expiry});got!=http.StatusOK{t.Fatalf("set=%d",got)}
    }
    list,err:=loadDelegatedAdminsLocked()
    if err!=nil||len(list)!=1{t.Fatalf("load %v",err)}
    a:=list[0]
    if !a.ExpiresAt.IsZero()||a.Active||a.TrafficLimitBytes!=100||a.TrafficUsedBytes!=100||a.PasswordHash!="unchanged"||a.UsageSnapshots["one"]!=10||!a.Suspended||a.SuspendReason!="disabled"{t.Fatalf("unrelated fields changed: %+v",a)}
    if got:=call(delegatedRoleRoot,delegatedExpiryRequest{UnlimitedTime:&no,Expected:&zero,ExpiresAt:&expiry});got!=http.StatusOK{t.Fatalf("restore=%d",got)}
    list,err=loadDelegatedAdminsLocked()
    if err!=nil||len(list)!=1||!list[0].ExpiresAt.Equal(expiry){t.Fatalf("restore failed: %v",err)}
}
