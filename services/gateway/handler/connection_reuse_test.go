package gateway

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"helmsman/internal/httpapi"
	auth "helmsman/services/auth/handler"
	orders "helmsman/services/orders/handler"
)

func TestGatewayDefaultClientReusesConcurrentDownstreamConnections(t *testing.T) {
	const width = 16
	type wave struct {
		arrived chan struct{}
		release chan struct{}
		once    sync.Once
	}
	waves := []*wave{
		{arrived: make(chan struct{}, width), release: make(chan struct{})},
		{arrived: make(chan struct{}, width), release: make(chan struct{})},
	}
	authHandler, err := auth.New(strings.Repeat("test-signing-key-", 3), "test-password")
	if err != nil {
		t.Fatal(err)
	}
	// Issue the real token in-process, without adding an auth TCP connection.
	login := httptest.NewRequest("POST", "/login", strings.NewReader(`{"username":"demo","password":"test-password"}`))
	login.Header.Set("Content-Type", "application/json")
	loginResponseRecorder := httptest.NewRecorder()
	authHandler.ServeHTTP(loginResponseRecorder, login)
	var loggedIn loginResponse
	if loginResponseRecorder.Code != 200 || decode(loginResponseRecorder.Body.Bytes(), &loggedIn) != nil || !validLogin(loggedIn) {
		t.Fatal("real auth fixture did not issue a valid token")
	}

	var accepted, verified atomic.Int64
	authServer := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		index := int(verified.Add(1)-1) / width
		if r.URL.Path != "/verify" || index >= len(waves) {
			http.Error(w, "unexpected authentication request", 500)
			return
		}
		current := waves[index]
		current.arrived <- struct{}{}
		select {
		case <-current.release:
			authHandler.ServeHTTP(w, r)
		case <-r.Context().Done():
		}
	}))
	authServer.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		if state == http.StateNew {
			accepted.Add(1)
		}
	}
	authServer.Start()
	t.Cleanup(authServer.Close)
	ordersHandler, err := orders.New(orders.Config{InventoryURL: "http://127.0.0.1:1", NotificationsURL: "http://127.0.0.1:1"})
	if err != nil {
		t.Fatal(err)
	}
	ordersServer := httptest.NewServer(ordersHandler)
	t.Cleanup(ordersServer.Close)
	handler, err := New(Config{AuthURL: authServer.URL, UsersURL: ordersServer.URL, OrdersURL: ordersServer.URL})
	if err != nil {
		t.Fatal(err)
	}
	handler = httpapi.WithRequestID(handler)
	// Release blocked fixtures before server cleanup, including on a failed assertion.
	t.Cleanup(func() {
		for _, current := range waves {
			current.once.Do(func() { close(current.release) })
		}
	})

	// Each completed read has two real HTTP exchanges. PutIdleConn reports both
	// accepted and rejected idle-cache insertions, so wave two starts only after
	// all wave-one pool decisions, without sleeps or close-notification races.
	idleDecisions := make(chan error, 4*width)
	for index, current := range waves {
		results := make(chan error, width)
		for range width {
			go func() {
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				ctx = httptrace.WithClientTrace(ctx, &httptrace.ClientTrace{PutIdleConn: func(err error) { idleDecisions <- err }})
				request := httptest.NewRequest("GET", "/api/orders/order-demo", nil).WithContext(ctx)
				request.Header.Set("Authorization", "Bearer "+loggedIn.Token)
				request.Header.Set("X-Request-ID", "reuse-test")
				recorder := httptest.NewRecorder()
				handler.ServeHTTP(recorder, request)
				response := recorder.Result()
				body, readErr := io.ReadAll(response.Body)
				closeErr := response.Body.Close()
				var value order
				if readErr != nil || closeErr != nil || response.StatusCode != 200 || decode(body, &value) != nil || value != (order{ID: "order-demo", UserID: "user-1", SKU: "widget-1", Quantity: 1, Status: "CREATED", NotificationStatus: "SENT"}) {
					results <- fmt.Errorf("read status=%d body=%s read=%v close=%v", response.StatusCode, body, readErr, closeErr)
					return
				}
				results <- nil
			}()
		}
		deadline := time.NewTimer(5 * time.Second)
		for range width {
			select {
			case <-current.arrived:
			case <-deadline.C:
				t.Fatalf("wave %d did not reach the concurrent auth barrier", index+1)
			}
		}
		current.once.Do(func() { close(current.release) })
		for range width {
			select {
			case err := <-results:
				if err != nil {
					t.Fatal(err)
				}
			case <-deadline.C:
				t.Fatalf("wave %d did not finish its public reads", index+1)
			}
		}
		for range 2 * width {
			select {
			case <-idleDecisions:
			case <-deadline.C:
				t.Fatalf("wave %d did not finish its downstream idle-cache decisions", index+1)
			}
		}
		deadline.Stop()
		if got := accepted.Load(); got != width {
			t.Fatalf("wave %d accepted %d auth TCP connections; want %d total after completed concurrent reads", index+1, got, width)
		}
	}
}

func TestGatewayDefaultTransportIsPrivateAndPreservesActivePolicy(t *testing.T) {
	standard, ok := http.DefaultTransport.(*http.Transport)
	if !ok {
		t.Fatal("test requires the standard process default transport")
	}
	originalTotal, originalPerHost := standard.MaxIdleConns, standard.MaxIdleConnsPerHost
	first, ok := gatewayDefaultTransport().(*http.Transport)
	if !ok {
		t.Fatal("default transport was not cloned")
	}
	second := gatewayDefaultTransport().(*http.Transport)
	if first == standard || first == second || first.MaxIdleConns != 256 || first.MaxIdleConnsPerHost != 128 {
		t.Fatal("gateway did not create its own bounded idle pool")
	}
	if standard.MaxIdleConns != originalTotal || standard.MaxIdleConnsPerHost != originalPerHost {
		t.Fatal("gateway changed the process default pool")
	}
	if first.MaxConnsPerHost != standard.MaxConnsPerHost || first.IdleConnTimeout != standard.IdleConnTimeout || first.TLSHandshakeTimeout != standard.TLSHandshakeTimeout || first.ExpectContinueTimeout != standard.ExpectContinueTimeout || first.ForceAttemptHTTP2 != standard.ForceAttemptHTTP2 || first.DisableKeepAlives != standard.DisableKeepAlives || first.DisableCompression != standard.DisableCompression {
		t.Fatal("gateway changed non-pool transport policy")
	}
}

func TestGatewayDefaultTransportPreservesCustomProcessTransport(t *testing.T) {
	original := http.DefaultTransport
	t.Cleanup(func() { http.DefaultTransport = original })
	calls := 0
	custom := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.URL.Host == "auth.test" {
			return verifiedIdentity(), nil
		}
		return jsonResponse(200, orderJSON("order-demo", "user-1", "widget-1", 1, "SENT")), nil
	})}
	http.DefaultTransport = custom.Transport
	handler, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test", OrdersURL: "http://orders.test"})
	if err != nil {
		t.Fatal(err)
	}
	response := orderRequest(httpapi.WithRequestID(handler), "GET", "/api/orders/order-demo", "", "Bearer valid-token", "")
	if response.Code != 200 || calls != 2 {
		t.Fatalf("custom process transport was not preserved: status=%d calls=%d", response.Code, calls)
	}
}
