package orders

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"helmsman/internal/httpapi"
)

type transportFunc func(*http.Request) (*http.Response, error)

func (fn transportFunc) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }

func response(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(body))}
}

func newTestHandler(t *testing.T, fn transportFunc, timeout time.Duration) http.Handler {
	t.Helper()
	h, err := New(Config{InventoryURL: "http://inventory.test", NotificationsURL: "http://notifications.test", Client: &http.Client{Transport: fn}, Timeout: timeout})
	if err != nil {
		t.Fatal(err)
	}
	return httpapi.WithRequestID(h)
}

func request(h http.Handler, method, path, body, key string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Request-ID", "order-test")
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	return w
}

const validOrder = `{"userId":"user-1","sku":"widget-1","quantity":2}`

func successfulDependency(t *testing.T, r *http.Request) (*http.Response, error) {
	t.Helper()
	if r.Header.Get("X-Request-ID") != "order-test" || r.Header.Get("Idempotency-Key") == "" || r.Header.Get("Authorization") != "" || r.GetBody != nil {
		t.Fatal("unsafe downstream headers or automatic replay body")
	}
	if r.URL.Host == "inventory.test" {
		var input struct {
			SKU      string `json:"sku"`
			Quantity int    `json:"quantity"`
		}
		if json.NewDecoder(r.Body).Decode(&input) != nil || input.SKU != "widget-1" || input.Quantity != 2 || r.URL.Path != "/reservations" {
			t.Fatal("reservation request changed")
		}
		return response(201, `{"id":"reservation-1","sku":"widget-1","quantity":2}`), nil
	}
	if r.URL.Host != "notifications.test" || r.URL.Path != "/notifications" {
		t.Fatal("unexpected dependency endpoint")
	}
	var input struct {
		OrderID string `json:"orderId"`
		UserID  string `json:"userId"`
	}
	if json.NewDecoder(r.Body).Decode(&input) != nil || !httpapi.ValidID(input.OrderID) || input.UserID != "user-1" {
		t.Fatal("notification request changed")
	}
	return response(202, fmt.Sprintf(`{"id":"notification-1","orderId":%q,"status":"ACCEPTED","simulated":true}`, input.OrderID)), nil
}

func TestCreateReadAndReplayPerformEffectsOnce(t *testing.T) {
	var calls atomic.Int64
	h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
		calls.Add(1)
		return successfulDependency(t, r)
	}, 0)
	created := request(h, "POST", "/orders", validOrder, "intent-1")
	var order struct {
		ID, UserID, SKU, Status, NotificationStatus string
		Quantity                                    int
	}
	if created.Code != 201 || json.Unmarshal(created.Body.Bytes(), &order) != nil || !httpapi.ValidID(order.ID) || order.Status != "CREATED" || order.NotificationStatus != "SENT" {
		t.Fatalf("creation failed: %d %s", created.Code, created.Body.String())
	}
	replayed := request(h, "POST", "/orders", ` { "quantity":2,"sku":"widget-1","userId":"user-1" } `, "intent-1")
	read := request(h, "GET", "/orders/"+order.ID, "", "")
	if replayed.Code != 201 || replayed.Body.String() != created.Body.String() || read.Code != 200 || read.Body.String() != created.Body.String() || calls.Load() != 2 {
		t.Fatal("replay/read changed the order or repeated its effects")
	}
	conflict := request(h, "POST", "/orders", `{"userId":"user-1","sku":"widget-1","quantity":3}`, "intent-1")
	if conflict.Code != 409 || !strings.Contains(conflict.Body.String(), `"code":"CONFLICT"`) || calls.Load() != 2 {
		t.Fatal("key reuse with a different payload was not rejected")
	}
}

func TestInFlightDuplicateCannotReserveTwice(t *testing.T) {
	started, release := make(chan struct{}), make(chan struct{})
	var releaseOnce sync.Once
	unblock := func() { releaseOnce.Do(func() { close(release) }) }
	defer unblock()
	var reservations atomic.Int64
	h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "inventory.test" {
			reservations.Add(1)
			close(started)
			<-release
		}
		return successfulDependency(t, r)
	}, 0)
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() { done <- request(h, "POST", "/orders", validOrder, "intent-1") }()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("first reservation did not start")
	}
	duplicates := make(chan *httptest.ResponseRecorder, 1)
	go func() { duplicates <- request(h, "POST", "/orders", validOrder, "intent-1") }()
	var duplicate *httptest.ResponseRecorder
	select {
	case duplicate = <-duplicates:
	case <-time.After(time.Second):
		t.Fatal("in-flight duplicate blocked instead of returning IN_PROGRESS")
	}
	unblock()
	var first *httptest.ResponseRecorder
	select {
	case first = <-done:
	case <-time.After(time.Second):
		t.Fatal("first reservation did not complete")
	}
	if first.Code != 201 || duplicate.Code != 409 || !strings.Contains(duplicate.Body.String(), `"code":"IN_PROGRESS"`) || reservations.Load() != 1 {
		t.Fatal("an in-flight duplicate repeated the reservation")
	}
}

func TestUncertainReservationCanOnlyRetrySameIntent(t *testing.T) {
	var reservations atomic.Int64
	h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.Header.Get("Idempotency-Key") != "stable-intent" {
			t.Fatal("retry replaced the intent key")
		}
		if r.URL.Host == "inventory.test" && reservations.Add(1) == 1 {
			return nil, context.DeadlineExceeded
		}
		return successfulDependency(t, r)
	}, 0)
	failed := request(h, "POST", "/orders", validOrder, "stable-intent")
	if failed.Code != 504 || !strings.Contains(failed.Body.String(), "GATEWAY_TIMEOUT") {
		t.Fatal("unknown reservation did not return timeout")
	}
	changed := request(h, "POST", "/orders", `{"userId":"user-2","sku":"widget-1","quantity":2}`, "stable-intent")
	if changed.Code != 409 || reservations.Load() != 1 {
		t.Fatal("unknown intent allowed a different payload")
	}
	created := request(h, "POST", "/orders", validOrder, "stable-intent")
	replayed := request(h, "POST", "/orders", validOrder, "stable-intent")
	if created.Code != 201 || replayed.Body.String() != created.Body.String() || reservations.Load() != 2 {
		t.Fatal("retry did not retain and resolve the original intent")
	}
}

func TestDefinitiveReservationRejectionIsCached(t *testing.T) {
	for _, tc := range []struct {
		status int
		code   string
	}{{404, "NOT_FOUND"}, {409, "CONFLICT"}} {
		var calls atomic.Int64
		h := newTestHandler(t, func(*http.Request) (*http.Response, error) {
			calls.Add(1)
			return response(tc.status, fmt.Sprintf(`{"error":{"code":%q,"message":"private downstream failure"},"requestId":"old-id"}`, tc.code)), nil
		}, 0)
		for range 2 {
			w := request(h, "POST", "/orders", validOrder, "rejected")
			if w.Code != tc.status || strings.Contains(w.Body.String(), "private") || !strings.Contains(w.Body.String(), `"requestId":"order-test"`) {
				t.Fatal("reservation rejection was not mapped safely")
			}
		}
		if calls.Load() != 1 {
			t.Fatal("definitively rejected intent was sent again")
		}
	}
}

func TestNotificationFailureStillCreatesOneOrder(t *testing.T) {
	for _, failure := range []string{"unavailable", "timeout", "malformed"} {
		var reservations, notifications atomic.Int64
		h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "inventory.test" {
				reservations.Add(1)
				return successfulDependency(t, r)
			}
			notifications.Add(1)
			switch failure {
			case "timeout":
				return nil, context.DeadlineExceeded
			case "malformed":
				return response(202, `{"id":"wrong"}`), nil
			default:
				return response(503, `{"error":{"code":"NOTIFICATION_UNAVAILABLE","message":"disabled"},"requestId":"old"}`), nil
			}
		}, 0)
		first := request(h, "POST", "/orders", validOrder, "intent")
		second := request(h, "POST", "/orders", validOrder, "intent")
		if first.Code != 201 || !strings.Contains(first.Body.String(), `"notificationStatus":"FAILED"`) || first.Body.String() != second.Body.String() || reservations.Load() != 1 || notifications.Load() != 1 {
			t.Fatal("notification failure lost the created order or repeated its effects")
		}
	}
}

func TestPendingInventoryResponseCanBeRetried(t *testing.T) {
	var attempts atomic.Int64
	h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "inventory.test" && attempts.Add(1) == 1 {
			return response(409, `{"error":{"code":"IN_PROGRESS","message":"pending"},"requestId":"old"}`), nil
		}
		return successfulDependency(t, r)
	}, 0)
	if w := request(h, "POST", "/orders", validOrder, "intent"); w.Code != 409 || !strings.Contains(w.Body.String(), "IN_PROGRESS") {
		t.Fatal("pending reservation not preserved")
	}
	if w := request(h, "POST", "/orders", validOrder, "intent"); w.Code != 201 {
		t.Fatal("pending reservation was cached as a definitive rejection")
	}
}

func TestReservationFailureAndMalformedResponsesStayPending(t *testing.T) {
	for _, fn := range []transportFunc{
		func(*http.Request) (*http.Response, error) { return nil, errors.New("sensitive connection failure") },
		func(*http.Request) (*http.Response, error) {
			return response(201, `{"id":"reservation-1","sku":"widget-1","quantity":99}`), nil
		},
		func(*http.Request) (*http.Response, error) {
			return response(201, `{"id":"reservation-1","sku":"widget-1","quantity":2} {}`), nil
		},
		func(*http.Request) (*http.Response, error) { return response(201, strings.Repeat("x", (1<<20)+1)), nil },
		func(*http.Request) (*http.Response, error) {
			r := response(201, `{}`)
			r.Header.Set("Content-Type", "text/html")
			return r, nil
		},
	} {
		var attempts atomic.Int64
		h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "inventory.test" && attempts.Add(1) == 1 {
				return fn(r)
			}
			return successfulDependency(t, r)
		}, 0)
		first := request(h, "POST", "/orders", validOrder, "intent")
		second := request(h, "POST", "/orders", validOrder, "intent")
		if first.Code != 502 || strings.Contains(first.Body.String(), "sensitive") || second.Code != 201 {
			t.Fatal("uncertain inventory response did not retain a retryable intent")
		}
	}
}

func TestInvalidRequestsNeverReachDependencies(t *testing.T) {
	h := newTestHandler(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("invalid request reached dependency")
		return nil, nil
	}, 0)
	for _, tc := range []struct{ body, key string }{
		{validOrder, ""}, {validOrder, "bad key"}, {`{"userId":"user-1","sku":"widget-1","quantity":0}`, "intent"}, {`{"userId":"user-1","sku":"widget-1","quantity":101}`, "intent"},
		{`{"userId":"user-1","sku":"widget-1","quantity":2,"extra":true}`, "intent"}, {`{"userId":"user-1","sku":"widget-1","quantity":"2"}`, "intent"}, {`null`, "intent"}, {validOrder + ` {}`, "intent"},
	} {
		if w := request(h, "POST", "/orders", tc.body, tc.key); w.Code != 400 {
			t.Fatal("invalid order accepted")
		}
	}
	if w := request(h, "POST", "/orders", `{"userId":"`+strings.Repeat("x", 1<<20)+`"}`, "intent"); w.Code != 413 {
		t.Fatal("oversized order body accepted")
	}
	r := httptest.NewRequest("POST", "/orders", strings.NewReader(validOrder))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Add("Idempotency-Key", "a")
	r.Header.Add("Idempotency-Key", "b")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 400 {
		t.Fatal("multiple intent keys accepted")
	}
}

func TestSeededAndUnknownOrderReads(t *testing.T) {
	h := newTestHandler(t, func(*http.Request) (*http.Response, error) { t.Fatal("read reached dependencies"); return nil, nil }, 0)
	for _, tc := range []struct {
		path   string
		status int
	}{{"/orders/order-demo", 200}, {"/orders/missing", 404}, {"/orders/bad%20id", 400}, {"/missing", 404}} {
		if w := request(h, "GET", tc.path, "", ""); w.Code != tc.status {
			t.Fatalf("%s status=%d", tc.path, w.Code)
		}
	}
	if w := request(h, "PUT", "/orders/order-demo", "", ""); w.Code != 405 || w.Header().Get("Allow") != "GET, HEAD" {
		t.Fatal("method error not consistent")
	}
}

func TestConfigAndClientSafety(t *testing.T) {
	for _, value := range []string{"", "inventory:8080", "ftp://inventory", "http://u:p@inventory", "http://inventory/path", "http://inventory?x=1", "http://inventory/#fragment"} {
		if _, err := New(Config{InventoryURL: value, NotificationsURL: "http://notifications.test"}); err == nil {
			t.Fatal("unsafe inventory URL accepted")
		}
	}
	for _, timeout := range []time.Duration{-time.Second, 6 * time.Second} {
		if _, err := New(Config{InventoryURL: "http://inventory", NotificationsURL: "http://notifications", Timeout: timeout}); err == nil {
			t.Fatal("invalid timeout accepted")
		}
	}
	client := &http.Client{}
	if _, err := New(Config{InventoryURL: "http://inventory", NotificationsURL: "http://notifications", Client: client}); err != nil || client.Timeout != 0 || client.CheckRedirect != nil {
		t.Fatal("caller client mutated")
	}
}

func TestDeadlineAndCancellationReachInventory(t *testing.T) {
	h := newTestHandler(t, func(r *http.Request) (*http.Response, error) { <-r.Context().Done(); return nil, r.Context().Err() }, 10*time.Millisecond)
	if w := request(h, "POST", "/orders", validOrder, "intent"); w.Code != 504 {
		t.Fatal("dependency deadline not mapped")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	r := httptest.NewRequest("POST", "/orders", strings.NewReader(validOrder)).WithContext(ctx)
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Idempotency-Key", "canceled")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 502 {
		t.Fatal("cancellation was not propagated")
	}
}

func TestDependencyRedirectIsNotFollowed(t *testing.T) {
	var calls atomic.Int64
	h := newTestHandler(t, func(r *http.Request) (*http.Response, error) {
		calls.Add(1)
		if r.URL.Host != "inventory.test" {
			t.Fatal("intent followed an untrusted dependency redirect")
		}
		redirect := response(302, `{}`)
		redirect.Header.Set("Location", "http://untrusted.test/receive")
		return redirect, nil
	}, 0)
	if w := request(h, "POST", "/orders", validOrder, "intent"); w.Code != 502 || calls.Load() != 1 {
		t.Fatal("redirect was accepted or repeated")
	}
}

func TestCachedRejectionUsesTheCurrentRequestID(t *testing.T) {
	var calls atomic.Int64
	h := newTestHandler(t, func(*http.Request) (*http.Response, error) {
		calls.Add(1)
		return response(409, `{"error":{"code":"CONFLICT","message":"stock"},"requestId":"inventory-original"}`), nil
	}, 0)
	for _, requestID := range []string{"first-request", "replay-request"} {
		r := httptest.NewRequest("POST", "/orders", strings.NewReader(validOrder))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Idempotency-Key", "intent")
		r.Header.Set("X-Request-ID", requestID)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != 409 || !strings.Contains(w.Body.String(), `"requestId":"`+requestID+`"`) {
			t.Fatal("cached domain error reused a previous request ID")
		}
	}
	if calls.Load() != 1 {
		t.Fatal("cached rejection was sent downstream again")
	}
}
