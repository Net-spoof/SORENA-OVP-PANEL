package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestPanelWebSocketAccessAndBroadcast(t *testing.T) {
	oldSecret,oldPath:=JWTSecret,AdminDBPath
	JWTSecret="only-an-isolated-websocket-test-secret"
	AdminDBPath=filepath.Join(t.TempDir(),"admin.json")
	defer func(){JWTSecret=oldSecret;AdminDBPath=oldPath}()
	if err:=os.WriteFile(AdminDBPath,[]byte(`{"username":"root-test"}`),0600);err!=nil {t.Fatal(err)}
	rootToken,_,err:=generateToken("root-test")
	if err!=nil {t.Fatal(err)}
	otherToken,_,err:=generateToken("dealer-test")
	if err!=nil {t.Fatal(err)}
	h:=newPanelHub()
	go h.run()
	s:=httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){servePanelWS(h,w,r)}))
	defer s.Close()
	wsURL:="ws"+strings.TrimPrefix(s.URL,"http")
	dial:=func(origin,token string)(*websocket.Conn,*http.Response,error){
		d:=websocket.Dialer{HandshakeTimeout:3*time.Second}
		if token!="" {d.Subprotocols=[]string{panelWSProtocol,"bearer."+token}}
		headers:=http.Header{}
		if origin!="" {headers.Set("Origin",origin)}
		return d.Dial(wsURL,headers)
	}
	for _,tc:=range []struct{origin,token string;status int}{
		{s.URL,"",401},{s.URL,otherToken,403},{"https://untrusted.example",rootToken,403},{"",rootToken,403},
	} {
		conn,res,err:=dial(tc.origin,tc.token)
		if conn!=nil {conn.Close();t.Fatal("unauthorized websocket connected")}
		if err==nil || res==nil || res.StatusCode!=tc.status {t.Fatalf("unexpected refusal: %v %v",res,err)}
		res.Body.Close()
	}
	conn,_,err:=dial(s.URL,rootToken)
	if err!=nil {t.Fatal(err)}
	defer conn.Close()
	if conn.Subprotocol()!=panelWSProtocol {t.Fatal("credential protocol echoed")}
	conn.SetReadDeadline(time.Now().Add(5*time.Second))
	var welcome WSMessage
	if err:=conn.ReadJSON(&welcome);err!=nil || welcome.Type!="connected" {t.Fatal(welcome,err)}
	for i:=0;i<10;i++ {
		h.broadcast<-WSMessage{Type:EventStatsUpdate}
		if err:=conn.WriteJSON(map[string]string{"type":"ping"});err!=nil {t.Fatal(err)}
	}
	stats,pongs:=0,0
	for i:=0;i<20;i++ {
		var msg map[string]json.RawMessage
		if err:=conn.ReadJSON(&msg);err!=nil {t.Fatal(err)}
		switch string(msg["type"]) {case `"pong"`:pongs++;case `"stats_update"`:stats++}
	}
	if stats!=10 || pongs!=10 {t.Fatal(stats,pongs)}
}
