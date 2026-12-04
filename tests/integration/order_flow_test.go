package integration

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"helmsman/internal/service"
	auth "helmsman/services/auth/handler"
	gateway "helmsman/services/gateway/handler"
	inventory "helmsman/services/inventory/handler"
	notifications "helmsman/services/notifications/handler"
	orders "helmsman/services/orders/handler"
	users "helmsman/services/users/handler"
)

type orderStack struct {
	public, inventory, orders string
	token                     string
	servers                   map[string]*httptest.Server
	reservationCalls          atomic.Int64
	notificationCalls         atomic.Int64
	badPropagation            atomic.Bool
}

type orderResult struct {
	status int
	body   []byte
	err    error
}

func (stack *orderStack) call(base, method, path, body, token, key string) orderResult {
	r, err := http.NewRequest(method, base+path, strings.NewReader(body))
	if err != nil {
		return orderResult{err: err}
	}
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Request-ID", "six-flow")
	if token != "" {
		r.Header.Set("Authorization", "Bearer "+token)
	}
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
		r.GetBody = nil
	}
	response, err := (&http.Client{Timeout: 4 * time.Second}).Do(r)
	if err != nil {
		return orderResult{err: err}
	}
	defer response.Body.Close()
	data, err := io.ReadAll(response.Body)
	if response.Header.Get("X-Request-ID") != "six-flow" {
		stack.badPropagation.Store(true)
	}
	return orderResult{status: response.StatusCode, body: data, err: err}
}

func resultObject(t *testing.T, result orderResult, expected int) map[string]any {
	t.Helper()
	if result.err != nil || result.status != expected {
		t.Fatalf("HTTP result status=%d expected=%d error=%v", result.status, expected, result.err)
	}
	var value map[string]any
	if err := json.Unmarshal(result.body, &value); err != nil {
		t.Fatal(err)
	}
	return value
}

func newOrderStack(t *testing.T, failNotifications bool, inventoryWrap func(http.Handler) http.Handler, timeout time.Duration) *orderStack {
	t.Helper()
	stack := &orderStack{servers: make(map[string]*httptest.Server)}
	start := func(name string, handler http.Handler) string {
		server := httptest.NewServer(service.New(name, handler).Handler())
		stack.servers[name] = server
		t.Cleanup(server.Close)
		return server.URL
	}
	authHandler, err := auth.New(strings.Repeat("six-flow-fixture-key-", 2), "six-flow-fixture-password")
	if err != nil {
		t.Fatal(err)
	}
	authURL := start("auth", authHandler)
	usersURL := start("users", users.New())
	inv := inventory.New()
	if inventoryWrap != nil {
		inv = inventoryWrap(inv)
	}
	stack.inventory = start("inventory", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/reservations" {
			stack.reservationCalls.Add(1)
			if r.Header.Get("Idempotency-Key") != "six-order" || service.RequestID(r.Context()) != "six-flow" {
				stack.badPropagation.Store(true)
			}
		}
		inv.ServeHTTP(w, r)
	}))
	notify := notifications.New(failNotifications)
	notificationsURL := start("notifications", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/notifications" {
			stack.notificationCalls.Add(1)
			if r.Header.Get("Idempotency-Key") != "six-order" || service.RequestID(r.Context()) != "six-flow" {
				stack.badPropagation.Store(true)
			}
		}
		notify.ServeHTTP(w, r)
	}))
	orderHandler, err := orders.New(orders.Config{InventoryURL: stack.inventory, NotificationsURL: notificationsURL, Timeout: timeout})
	if err != nil {
		t.Fatal(err)
	}
	stack.orders = start("orders", orderHandler)
	publicHandler, err := gateway.New(gateway.Config{AuthURL: authURL, UsersURL: usersURL, OrdersURL: stack.orders, Timeout: 2 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	stack.public = start("gateway", publicHandler)
	login := resultObject(t, stack.call(stack.public, "POST", "/api/login", `{"username":"demo","password":"six-flow-fixture-password"}`, "", ""), 200)
	stack.token, _ = login["token"].(string)
	if stack.token == "" {
		t.Fatal("login returned no token")
	}
	return stack
}

func (stack *orderStack) stock(t *testing.T) float64 {
	t.Helper()
	return resultObject(t, stack.call(stack.inventory, "GET", "/inventory/widget-1", "", "", ""), 200)["quantity"].(float64)
}

func TestSixServiceOrderCreationAndReplay(t *testing.T) {
	stack := newOrderStack(t, false, nil, time.Second)
	user := resultObject(t, stack.call(stack.public, "GET", "/api/users/user-1", "", stack.token, ""), 200)
	if user["id"] != "user-1" || stack.stock(t) != 1000 {
		t.Fatal("fixture setup failed")
	}
	body := `{"sku":"widget-1","quantity":1}`
	created := resultObject(t, stack.call(stack.public, "POST", "/api/orders", body, stack.token, "six-order"), 201)
	if created["userId"] != "user-1" || created["notificationStatus"] != "SENT" || stack.stock(t) != 999 {
		t.Fatal("order did not reserve once and notify")
	}
	read := resultObject(t, stack.call(stack.public, "GET", "/api/orders/"+created["id"].(string), "", stack.token, ""), 200)
	replayed := resultObject(t, stack.call(stack.public, "POST", "/api/orders", ` { "quantity":1, "sku":"widget-1" } `, stack.token, "six-order"), 201)
	if !reflect.DeepEqual(created, read) || !reflect.DeepEqual(created, replayed) || stack.stock(t) != 999 || stack.reservationCalls.Load() != 1 || stack.notificationCalls.Load() != 1 {
		t.Fatal("replay changed an order or repeated side effects")
	}
	conflict := resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":2}`, stack.token, "six-order"), 409)
	if conflict["error"].(map[string]any)["code"] != "CONFLICT" {
		t.Fatal("changed intent payload did not produce CONFLICT")
	}
	resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1,"userId":"another-user"}`, stack.token, "injected"), 400)
	resultObject(t, stack.call(stack.public, "POST", "/api/orders", body, "invalid-token", "unauthorized"), 401)
	resultObject(t, stack.call(stack.public, "POST", "/api/orders", body, stack.token, ""), 400)
	resultObject(t, stack.call(stack.public, "GET", "/api/orders/missing", "", stack.token, ""), 404)
	resultObject(t, stack.call(stack.public, "GET", "/api/orders/order-demo", "", stack.token, ""), 200)
	if stack.stock(t) != 999 || stack.reservationCalls.Load() != 1 || stack.notificationCalls.Load() != 1 || stack.badPropagation.Load() {
		t.Fatal("rejected requests caused effects or intent/request IDs changed")
	}
	for name, server := range stack.servers {
		resultObject(t, stack.call(server.URL, "GET", "/healthz", "", "", ""), 200)
		metrics := stack.call(server.URL, "GET", "/metrics", "", "", "")
		if metrics.status != 200 || !strings.Contains(string(metrics.body), "http_request_duration_seconds_bucket") {
			t.Fatal("missing live telemetry for " + name)
		}
	}
}

func TestSixServiceEarlyOrderRejectionDoesNotDrainBody(t *testing.T) {
	stack := newOrderStack(t, false, nil, time.Second)
	for _, tc := range []struct {
		name, authorization string
		status              int
	}{
		{"missing authentication", "", 401},
		{"missing idempotency key", "Authorization: Bearer " + stack.token + "\r\n", 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			connection, err := net.DialTimeout("tcp", strings.TrimPrefix(stack.public, "http://"), time.Second)
			if err != nil {
				t.Fatal(err)
			}
			defer connection.Close()
			_ = connection.SetDeadline(time.Now().Add(2 * time.Second))
			_, _ = fmt.Fprintf(connection, "POST /api/orders HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n%sContent-Length: 100\r\n\r\n{", tc.authorization)
			response, err := http.ReadResponse(bufio.NewReader(connection), nil)
			if err != nil {
				t.Fatal("early rejection tried to drain the partial body")
			}
			defer response.Body.Close()
			if response.StatusCode != tc.status {
				t.Fatalf("status=%d expected=%d", response.StatusCode, tc.status)
			}
		})
	}
	if stack.reservationCalls.Load() != 0 || stack.notificationCalls.Load() != 0 {
		t.Fatal("early rejection caused a side effect")
	}
}

func TestSixServiceNotificationFailureKeepsCreatedOrder(t *testing.T) {
	stack := newOrderStack(t, true, nil, time.Second)
	call := func() orderResult {
		return stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, stack.token, "six-order")
	}
	first := resultObject(t, call(), 201)
	replay := resultObject(t, call(), 201)
	if first["notificationStatus"] != "FAILED" || !reflect.DeepEqual(first, replay) || stack.stock(t) != 999 || stack.reservationCalls.Load() != 1 || stack.notificationCalls.Load() != 1 || stack.badPropagation.Load() {
		t.Fatal("notification failure duplicated or lost an order")
	}
}

func TestSixServiceUnknownReservationOutcomeRetriesSameIntent(t *testing.T) {
	var first atomic.Bool
	stack := newOrderStack(t, false, func(actual http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/reservations" && first.CompareAndSwap(false, true) {
				actual.ServeHTTP(httptest.NewRecorder(), r)
				<-r.Context().Done()
				return
			}
			actual.ServeHTTP(w, r)
		})
	}, 100*time.Millisecond)
	resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, stack.token, "six-order"), 504)
	if stack.stock(t) != 999 || stack.notificationCalls.Load() != 0 {
		t.Fatal("unknown reservation fixture did not apply exactly once")
	}
	resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":2}`, stack.token, "six-order"), 409)
	retry := resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, stack.token, "six-order"), 201)
	if retry["notificationStatus"] != "SENT" || stack.stock(t) != 999 || stack.reservationCalls.Load() != 2 || stack.notificationCalls.Load() != 1 || stack.badPropagation.Load() {
		t.Fatal("same-intent retry after response loss repeated a reservation")
	}
}

func TestSixServiceInFlightDuplicateDoesNotReserveAgain(t *testing.T) {
	applied, release := make(chan struct{}), make(chan struct{}, 1)
	var first atomic.Bool
	stack := newOrderStack(t, false, func(actual http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/reservations" && first.CompareAndSwap(false, true) {
				recorder := httptest.NewRecorder()
				actual.ServeHTTP(recorder, r)
				close(applied)
				select {
				case <-release:
				case <-r.Context().Done():
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(recorder.Code)
				_, _ = w.Write(recorder.Body.Bytes())
				return
			}
			actual.ServeHTTP(w, r)
		})
	}, time.Second)
	t.Cleanup(func() { close(release) })
	done := make(chan orderResult, 1)
	go func() {
		done <- stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, stack.token, "six-order")
	}()
	select {
	case <-applied:
	case <-time.After(2 * time.Second):
		t.Fatal("first reservation did not start")
	}
	duplicate := resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, stack.token, "six-order"), 409)
	if duplicate["error"].(map[string]any)["code"] != "IN_PROGRESS" || stack.reservationCalls.Load() != 1 {
		t.Fatal("in-flight duplicate was admitted")
	}
	// Let the original exchange finish without waiting for its deadline.
	// Cleanup also closes this channel; send a value rather than closing here.
	release <- struct{}{}
	resultObject(t, <-done, 201)
	if stack.stock(t) != 999 || stack.notificationCalls.Load() != 1 {
		t.Fatal("concurrent duplicate caused extra side effects")
	}
}

func TestSixServiceOrderOwnershipAndFinalReservationRejection(t *testing.T) {
	t.Run("order ownership", func(t *testing.T) {
		stack := newOrderStack(t, false, nil, time.Second)
		foreign := resultObject(t, stack.call(stack.orders, "POST", "/orders", `{"userId":"another-user","sku":"widget-1","quantity":1}`, "", "six-order"), 201)
		resultObject(t, stack.call(stack.public, "GET", "/api/orders/"+foreign["id"].(string), "", stack.token, ""), 403)
	})
	t.Run("definitive rejection replay", func(t *testing.T) {
		stack := newOrderStack(t, false, nil, time.Second)
		for range 2 {
			resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"missing","quantity":1}`, stack.token, "six-order"), 404)
		}
		resultObject(t, stack.call(stack.public, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, stack.token, "six-order"), 409)
		if stack.stock(t) != 1000 || stack.reservationCalls.Load() != 1 || stack.notificationCalls.Load() != 0 {
			t.Fatal("a definitive rejection was retried or caused a side effect")
		}
	})
}
