package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"helmsman/internal/httpapi"
)

func makeOrderHandler(t *testing.T, transport roundTripFunc, timeout time.Duration) http.Handler {
	t.Helper()
	handler, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test", OrdersURL: "http://orders.test", Timeout: timeout, Client: &http.Client{Transport: transport}})
	if err != nil {
		t.Fatal(err)
	}
	return httpapi.WithRequestID(handler)
}

func verifiedIdentity() *http.Response {
	return jsonResponse(200, fmt.Sprintf(`{"userId":"user-1","expiresAt":%d}`, time.Now().Add(time.Minute).Unix()))
}

func orderJSON(id, owner, sku string, quantity int, notification string) string {
	return fmt.Sprintf(`{"id":%q,"userId":%q,"sku":%q,"quantity":%d,"status":"CREATED","notificationStatus":%q}`, id, owner, sku, quantity, notification)
}

func orderRequest(handler http.Handler, method, path, body, token, key string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Request-ID", "order-gateway-test")
	r.Header.Set("X-User-ID", "attacker")
	if token != "" {
		r.Header.Set("Authorization", token)
	}
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func TestOrderConfigValidatesOptionalOrdersURL(t *testing.T) {
	for _, value := range []string{"ftp://orders.test", "http://user:password@orders.test", "http://orders.test/path", "http://orders.test?secret=value", "http://orders.test/#fragment"} {
		if _, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test", OrdersURL: value}); err == nil {
			t.Fatal("unsafe OrdersURL accepted")
		}
	}
	_, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test"})
	if err != nil {
		t.Fatal("optional OrdersURL broke an existing consumer")
	}
}

func TestCreateOrderForwardsVerifiedIdentityAndIntent(t *testing.T) {
	for _, notification := range []string{"SENT", "FAILED"} {
		calls := 0
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			calls++
			if r.Header.Get("X-Request-ID") != "order-gateway-test" || r.Header.Get("Authorization") != "" || r.Header.Get("X-User-ID") != "" {
				t.Fatal("caller credential/identity header leaked, or request ID was lost")
			}
			if r.URL.Host == "auth.test" {
				if r.URL.Path != "/verify" || r.Header.Get("Idempotency-Key") != "" {
					t.Fatal("authentication call leaked an intent key")
				}
				return verifiedIdentity(), nil
			}
			if r.Method != "POST" || r.URL.String() != "http://orders.test/orders" || r.Header.Get("Idempotency-Key") != "intent-1" {
				t.Fatal("order intent was not forwarded unchanged")
			}
			if r.GetBody != nil {
				t.Fatal("order POST can be automatically retried by the transport")
			}
			var input struct {
				UserID   string `json:"userId"`
				SKU      string `json:"sku"`
				Quantity int    `json:"quantity"`
			}
			if err := json.NewDecoder(r.Body).Decode(&input); err != nil || input.UserID != "user-1" || input.SKU != "widget-1" || input.Quantity != 2 {
				t.Fatal("gateway did not derive order identity from authentication")
			}
			return jsonResponse(201, orderJSON("order-1", "user-1", "widget-1", 2, notification)), nil
		}, 0)
		w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":2}`, "Bearer valid-token", "intent-1")
		if w.Code != 201 || calls != 2 || !strings.Contains(w.Body.String(), `"notificationStatus":"`+notification+`"`) || w.Header().Get("X-Request-ID") != "order-gateway-test" {
			t.Fatalf("create response=%d calls=%d", w.Code, calls)
		}
	}
}

func TestOrderAuthenticationBlocksAllDownstreamWork(t *testing.T) {
	for _, method := range []string{"GET", "HEAD", "POST"} {
		path := "/api/orders"
		body := `{"sku":"widget-1","quantity":1}`
		if method != "POST" {
			path += "/order-1"
			body = ""
		}
		for _, token := range []string{"", "Basic abc", "Bearer", "Bearer one two"} {
			handler := makeOrderHandler(t, func(*http.Request) (*http.Response, error) {
				t.Fatal("malformed credentials reached a dependency")
				return nil, nil
			}, 0)
			if w := orderRequest(handler, method, path, body, token, "intent-1"); w.Code != 401 {
				t.Fatalf("unauthenticated order status=%d", w.Code)
			}
		}
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host != "auth.test" {
				t.Fatal("rejected auth reached orders")
			}
			return jsonResponse(401, `{"error":{"code":"UNAUTHORIZED","message":"private"},"requestId":"old"}`), nil
		}, 0)
		if w := orderRequest(handler, method, path, body, "Bearer invalid", "intent-1"); w.Code != 401 || strings.Contains(w.Body.String(), "private") {
			t.Fatal("auth rejection was not preserved safely")
		}
	}
}

func TestPublicOrderInputCannotImpersonateOrChangeIntent(t *testing.T) {
	handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host != "auth.test" {
			t.Fatal("invalid public input reached orders")
		}
		return verifiedIdentity(), nil
	}, 0)
	for _, body := range []string{
		`{"sku":"widget-1","quantity":1,"userId":"attacker"}`,
		`{"sku":"widget-1","quantity":0}`, `{"sku":"widget-1","quantity":101}`,
		`{"sku":"bad sku","quantity":1}`, `{"sku":"widget-1","quantity":"1"}`,
		`{"sku":"widget-1","quantity":1} {}`, `null`,
	} {
		if w := orderRequest(handler, "POST", "/api/orders", body, "Bearer token", "intent-1"); w.Code != 400 {
			t.Fatalf("invalid order status=%d", w.Code)
		}
	}
	for _, key := range []string{"", "bad key", strings.Repeat("a", 129)} {
		if w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, "Bearer token", key); w.Code != 400 {
			t.Fatal("invalid intent key accepted")
		}
	}
	r := httptest.NewRequest("POST", "/api/orders", strings.NewReader(`{"sku":"widget-1","quantity":1}`))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer token")
	r.Header.Add("Idempotency-Key", "intent-1")
	r.Header.Add("Idempotency-Key", "intent-2")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	if w.Code != 400 {
		t.Fatal("ambiguous intent keys accepted")
	}
}

func TestReadOrderRequiresOwnerAndMatchingResponse(t *testing.T) {
	for _, tc := range []struct {
		id, owner string
		code      int
	}{
		{"order-1", "user-1", 200}, {"order-1", "user-2", 403}, {"wrong-order", "user-1", 502},
	} {
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "auth.test" {
				return verifiedIdentity(), nil
			}
			if r.Method != "GET" || r.URL.Path != "/orders/order-1" || r.Header.Get("Idempotency-Key") != "" {
				t.Fatal("read request mismatch")
			}
			return jsonResponse(200, orderJSON(tc.id, tc.owner, "widget-1", 1, "SENT")), nil
		}, 0)
		w := orderRequest(handler, "GET", "/api/orders/order-1", "", "Bearer token", "untrusted-read-key")
		if w.Code != tc.code {
			t.Fatalf("read order status=%d expected=%d", w.Code, tc.code)
		}
		if tc.code == 403 && strings.Contains(w.Body.String(), "user-2") {
			t.Fatal("another user's order was disclosed")
		}
	}
}

func TestCreateOrderRejectsInvalidDownstreamOrder(t *testing.T) {
	for _, body := range []string{
		`{}`, `null`, orderJSON("bad id", "user-1", "widget-1", 1, "SENT"),
		orderJSON("order-1", "user-2", "widget-1", 1, "SENT"), orderJSON("order-1", "user-1", "other-sku", 1, "SENT"),
		orderJSON("order-1", "user-1", "widget-1", 2, "SENT"), orderJSON("order-1", "user-1", "widget-1", 1, "UNKNOWN"),
		strings.Replace(orderJSON("order-1", "user-1", "widget-1", 1, "SENT"), `"CREATED"`, `"PENDING"`, 1),
		orderJSON("order-1", "user-1", "widget-1", 1, "SENT") + ` {}`,
		strings.Repeat("x", (1<<20)+1),
	} {
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "auth.test" {
				return verifiedIdentity(), nil
			}
			return jsonResponse(201, body), nil
		}, 0)
		if w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, "Bearer token", "intent-1"); w.Code != 502 {
			t.Fatal("invalid downstream order was accepted")
		}
	}
}

func TestOrderDomainErrorsAreSanitizedWithoutRetry(t *testing.T) {
	for _, tc := range []struct {
		status int
		code   string
	}{
		{400, "INVALID_REQUEST"}, {401, "UNAUTHORIZED"}, {403, "FORBIDDEN"}, {404, "NOT_FOUND"}, {409, "CONFLICT"}, {409, "IN_PROGRESS"}, {502, "BAD_GATEWAY"}, {504, "GATEWAY_TIMEOUT"},
	} {
		orderCalls := 0
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "auth.test" {
				return verifiedIdentity(), nil
			}
			orderCalls++
			return jsonResponse(tc.status, fmt.Sprintf(`{"error":{"code":%q,"message":"private failure"},"requestId":"previous-hop"}`, tc.code)), nil
		}, 0)
		w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, "Bearer token", "intent-1")
		if w.Code != tc.status || !strings.Contains(w.Body.String(), tc.code) || !strings.Contains(w.Body.String(), "order-gateway-test") || strings.Contains(w.Body.String(), "private") || strings.Contains(w.Body.String(), "previous-hop") || orderCalls != 1 {
			t.Fatalf("unsafe error or retry: status=%d calls=%d", w.Code, orderCalls)
		}
	}
}

func TestOrderDependencyFailuresAndDeadlines(t *testing.T) {
	for _, failure := range []error{context.DeadlineExceeded, errors.New("private network detail")} {
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "auth.test" {
				return verifiedIdentity(), nil
			}
			return nil, failure
		}, 0)
		expected := 502
		if errors.Is(failure, context.DeadlineExceeded) {
			expected = 504
		}
		w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, "Bearer token", "intent-1")
		if w.Code != expected || strings.Contains(w.Body.String(), "private") {
			t.Fatal("order dependency failure leaked or mapped incorrectly")
		}
	}
	handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "auth.test" {
			return verifiedIdentity(), nil
		}
		<-r.Context().Done()
		return nil, r.Context().Err()
	}, 10*time.Millisecond)
	if w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, "Bearer token", "intent-1"); w.Code != 504 {
		t.Fatal("order deadline was not enforced")
	}
}

func TestOrderRoutingAndUnsupportedMethods(t *testing.T) {
	handler := makeOrderHandler(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("unsupported route reached dependencies")
		return nil, nil
	}, 0)
	for _, tc := range []struct {
		method, path string
		status       int
	}{{"GET", "/api/orders", 405}, {"DELETE", "/api/orders/order-1", 405}, {"GET", "/api/missing", 404}} {
		if w := orderRequest(handler, tc.method, tc.path, "", "", ""); w.Code != tc.status {
			t.Fatalf("route status=%d", w.Code)
		}
	}
}

func TestOrderResponseContentTypeAndStatusAreStrict(t *testing.T) {
	for _, tc := range []struct {
		status int
		media  string
	}{{200, "application/json"}, {202, "application/json"}, {201, "text/plain"}, {503, "application/json"}, {307, "application/json"}} {
		handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host == "auth.test" {
				return verifiedIdentity(), nil
			}
			response := jsonResponse(tc.status, orderJSON("order-1", "user-1", "widget-1", 1, "SENT"))
			response.Header.Set("Content-Type", tc.media)
			return response, nil
		}, 0)
		if w := orderRequest(handler, "POST", "/api/orders", `{"sku":"widget-1","quantity":1}`, "Bearer token", "intent-1"); w.Code != 502 {
			t.Fatal("unexpected order status or content type accepted")
		}
	}
}

func TestOrderPublicBodyIsNotPassedThroughRaw(t *testing.T) {
	handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "auth.test" {
			return verifiedIdentity(), nil
		}
		body, _ := io.ReadAll(r.Body)
		if strings.Contains(string(body), "attacker") {
			t.Fatal("caller identity leaked")
		}
		return jsonResponse(201, orderJSON("order-1", "user-1", "widget-1", 1, "SENT")), nil
	}, 0)
	if w := orderRequest(handler, "POST", "/api/orders", `{ "quantity":1, "sku":"widget-1" }`, "Bearer token", "intent-1"); w.Code != 201 {
		t.Fatal("decoded public input did not produce an order")
	}
}

func TestMultipleAuthorizationHeadersCannotReachOrders(t *testing.T) {
	handler := makeOrderHandler(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("ambiguous bearer credentials reached a dependency")
		return nil, nil
	}, 0)
	r := httptest.NewRequest("POST", "/api/orders", strings.NewReader(`{"sku":"widget-1","quantity":1}`))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Idempotency-Key", "intent-1")
	r.Header.Add("Authorization", "Bearer one")
	r.Header.Add("Authorization", "Bearer two")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	if w.Code != 401 {
		t.Fatal("ambiguous bearer credentials were accepted")
	}
}

func TestOrderCallerDeadlineBoundsOutboundCreation(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "auth.test" {
			return verifiedIdentity(), nil
		}
		<-r.Context().Done()
		return nil, r.Context().Err()
	}, 0)
	r := httptest.NewRequest("POST", "/api/orders", strings.NewReader(`{"sku":"widget-1","quantity":1}`)).WithContext(ctx)
	r.Header.Set("Authorization", "Bearer token")
	r.Header.Set("Idempotency-Key", "intent-1")
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	if w.Code != 504 {
		t.Fatal("caller deadline did not bound creation")
	}
}

func TestReadOrderRejectsInvalidIDsWithoutCallingOrders(t *testing.T) {
	handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host != "auth.test" {
			t.Fatal("invalid order ID reached orders")
		}
		return verifiedIdentity(), nil
	}, 0)
	if w := orderRequest(handler, "GET", "/api/orders/bad%20id", "", "Bearer token", ""); w.Code != 400 {
		t.Fatalf("invalid order ID status=%d", w.Code)
	}
}

func TestOrderPublicBodyLimitsAreAppliedBeforeCreation(t *testing.T) {
	handler := makeOrderHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host != "auth.test" {
			t.Fatal("oversized or unsupported public body reached orders")
		}
		return verifiedIdentity(), nil
	}, 0)
	if w := orderRequest(handler, "POST", "/api/orders", `{"sku":"`+strings.Repeat("x", 1<<20)+`","quantity":1}`, "Bearer token", "intent-1"); w.Code != 413 {
		t.Fatalf("oversized order status=%d", w.Code)
	}
	r := httptest.NewRequest("POST", "/api/orders", strings.NewReader(`{"sku":"widget-1","quantity":1}`))
	r.Header.Set("Authorization", "Bearer token")
	r.Header.Set("Idempotency-Key", "intent-1")
	r.Header.Set("Content-Type", "text/plain")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	if w.Code != 400 {
		t.Fatal("unsupported public content type accepted")
	}
}
