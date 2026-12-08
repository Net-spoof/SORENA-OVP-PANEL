package main

import (
	"log"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

const panelWSProtocol = "surena-v1"

func panelWSOrigin(r *http.Request) bool {
	values := r.Header.Values("Origin")
	if len(values)!=1 || len(values[0])>2048 { return false }
	origin,err:=url.Parse(values[0])
	if err!=nil || origin.User!=nil || origin.Path!="" || origin.RawQuery!="" || origin.Fragment!="" || !strings.EqualFold(origin.Host,r.Host) { return false }
	if origin.Scheme=="https" { return true }
	host:=origin.Hostname()
	ip:=net.ParseIP(host)
	return origin.Scheme=="http" && (strings.EqualFold(host,"localhost") || (ip!=nil && ip.IsLoopback()))
}

var upgrader = websocket.Upgrader{
	HandshakeTimeout: 5*time.Second,
	Subprotocols: []string{panelWSProtocol},
	CheckOrigin: panelWSOrigin,
}

func panelWSClaims(r *http.Request) (*Claims, error) {
	// Browser WebSocket cannot set Authorization. Send a credential as an
	// offered subprotocol, never as a URL parameter or an echoed protocol.
	header:=r.Header.Get("Sec-WebSocket-Protocol")
	if len(header)>panelJWTMaxBytes+128 { return parsePanelJWT("") }
	protocols:=websocket.Subprotocols(r)
	if len(protocols)!=2 || protocols[0]!=panelWSProtocol || !strings.HasPrefix(protocols[1],"bearer.") { return parsePanelJWT("") }
	return parsePanelJWT(strings.TrimPrefix(protocols[1],"bearer."))
}

type WSEventType string
const (
	EventClientConnected       WSEventType = "client_connected"
	EventClientDisconnected    WSEventType = "client_disconnected"
	EventClientCreated         WSEventType = "client_created"
	EventClientRemoved         WSEventType = "client_removed"
	EventStatsUpdate           WSEventType = "stats_update"
	EventSystemResourcesUpdate WSEventType = "system_resources_update"
	EventServerRestart         WSEventType = "server_restart"
	EventOrphanedFound         WSEventType = "orphaned_found"
)
type WSMessage struct {
	Type      WSEventType `json:"type"`
	Timestamp time.Time   `json:"timestamp"`
	Data      interface{} `json:"data"`
}
type panelWSClient struct {
	conn *websocket.Conn
	send chan interface{}
	done chan struct{}
	once sync.Once
	expires time.Time
}

func (c *panelWSClient) stop() {
	c.once.Do(func(){ close(c.done); _=c.conn.Close() })
}

func (c *panelWSClient) enqueue(message interface{}) bool {
	select { case <-c.done: return false; default: }
	select { case c.send<-message: return true; case <-c.done: return false; default: return false }
}

// Exactly one goroutine writes data frames. A slow reader cannot block
// the hub; its bounded queue is disconnected instead.
func (c *panelWSClient) writeLoop() {
	defer c.stop()
	ping:=time.NewTicker(30*time.Second)
	defer ping.Stop()
	expiry:=time.NewTimer(time.Until(c.expires))
	defer expiry.Stop()
	for {
		select {
		case <-c.done: return
		case <-expiry.C: return
		case message:=<-c.send:
			if time.Now().After(c.expires) { return }
			_ = c.conn.SetWriteDeadline(time.Now().Add(5*time.Second))
			if c.conn.WriteJSON(message)!=nil { return }
		case <-ping.C:
			if c.conn.WriteControl(websocket.PingMessage,nil,time.Now().Add(5*time.Second))!=nil { return }
		}
	}
}

type Hub struct {
	clients map[*panelWSClient]bool
	broadcast chan WSMessage
	register chan *panelWSClient
	unregister chan *panelWSClient
}

func newPanelHub() *Hub {
	return &Hub{clients:make(map[*panelWSClient]bool),broadcast:make(chan WSMessage,256),register:make(chan *panelWSClient),unregister:make(chan *panelWSClient)}
}

var hub=newPanelHub()

func (h *Hub) run() {
	for {
		select {
		case c:=<-h.register:
			h.clients[c]=true
		case c:=<-h.unregister:
			delete(h.clients,c)
			c.stop()
		case message:=<-h.broadcast:
			for c:=range h.clients {
				if !c.enqueue(message) { delete(h.clients,c);c.stop() }
			}
		}
	}
}

func BroadcastEvent(eventType WSEventType, data interface{}) {
	message:=WSMessage{Type:eventType,Timestamp:time.Now(),Data:data}
	select { case hub.broadcast<-message: default: log.Println("Broadcast channel full, message dropped") }
}

func wsHandler(w http.ResponseWriter,r *http.Request) {
	servePanelWS(hub,w,r)
}

func servePanelWS(h *Hub,w http.ResponseWriter,r *http.Request) {
	if !panelWSOrigin(r) { sendError(w,"WebSocket origin denied",http.StatusForbidden);return }
	claims,err:=panelWSClaims(r)
	if err!=nil { sendError(w,"Invalid or expired token",http.StatusUnauthorized);return }
	root,err:=loadRootAdmin()
	if err!=nil || root.Username!=claims.Username {
		// Global events contain data belonging to other accounts. Delegated
		// users must use their existing authorized polling endpoints.
		sendError(w,"WebSocket requires root administrator",http.StatusForbidden);return
	}
	conn,err:=upgrader.Upgrade(w,r,nil)
	if err!=nil { return }
	c:=&panelWSClient{conn:conn,send:make(chan interface{},64),done:make(chan struct{}),expires:claims.ExpiresAt.Time}
	conn.SetReadLimit(16<<10)
	refresh:=func() error {
		deadline:=time.Now().Add(70*time.Second)
		if c.expires.Before(deadline) { deadline=c.expires }
		return conn.SetReadDeadline(deadline)
	}
	_ = refresh()
	conn.SetPongHandler(func(string)error{return refresh()})
	c.enqueue(WSMessage{Type:"connected",Timestamp:time.Now(),Data:map[string]string{"message":"Connected to SURENA WebSocket"}})
	h.register<-c
	defer func(){ c.stop();h.unregister<-c }()
	go c.writeLoop()
	for {
		var msg map[string]interface{}
		if conn.ReadJSON(&msg)!=nil { return }
		if msg["type"]=="ping" && !c.enqueue(map[string]string{"type":"pong"}) { return }
	}
}

func startStatsBroadcaster() {
	ticker := time.NewTicker(5 * time.Second)
	go func() {
		for range ticker.C {
			stats := map[string]interface{}{
				"timestamp":         time.Now(),
				"connected_clients": 0,
				"cpu_usage":         0.0,
				"memory_usage_mb":   0.0,
			}
			BroadcastEvent(EventStatsUpdate, stats)
		}
	}()
}