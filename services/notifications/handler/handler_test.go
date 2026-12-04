package notifications

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"helmsman/internal/httpapi"
)

func call(handler http.Handler, body, key, requestID string) *httptest.ResponseRecorder {
	r := httptest.NewRequest("POST", "/notifications", strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Request-ID", requestID)
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	httpapi.WithRequestID(handler).ServeHTTP(w, r)
	return w
}

func TestAcceptanceIsSimulatedAndReplayPreservesID(t *testing.T) {
	handler := New(false)
	first := call(handler, `{"orderId":"order-1","userId":"user-1"}`, "notify-1", "first")
	replay := call(handler, `{ "userId":"user-1", "orderId":"order-1" }`, "notify-1", "replay")
	var value struct {
		ID        string `json:"id"`
		OrderID   string `json:"orderId"`
		Status    string `json:"status"`
		Simulated bool   `json:"simulated"`
	}
	if first.Code != 202 || json.Unmarshal(first.Body.Bytes(), &value) != nil || !httpapi.ValidID(value.ID) || value.OrderID != "order-1" || value.Status != "ACCEPTED" || !value.Simulated {
		t.Fatalf("invalid simulated acceptance: %d %s", first.Code, first.Body.String())
	}
	if replay.Code != 202 || replay.Body.String() != first.Body.String() {
		t.Fatal("replay accepted a second notification intent")
	}
	changed := call(handler, `{"orderId":"order-2","userId":"user-1"}`, "notify-1", "changed")
	if changed.Code != 409 || !strings.Contains(changed.Body.String(), `"code":"CONFLICT"`) {
		t.Fatal("same key with different input was accepted")
	}
}

func TestConfiguredFailureIsStableAndGuardsPayload(t *testing.T) {
	handler := New(true)
	for _, id := range []string{"failed", "failed-replay"} {
		response := call(handler, `{"orderId":"order-1","userId":"user-1"}`, "failure-key", id)
		if response.Code != 503 || !strings.Contains(response.Body.String(), `"code":"NOTIFICATION_UNAVAILABLE"`) || !strings.Contains(response.Body.String(), `"requestId":"`+id+`"`) || strings.Contains(response.Body.String(), `"ACCEPTED"`) {
			t.Fatal("configured failure did not preserve the safe current error")
		}
	}
	response := call(handler, `{"orderId":"order-1","userId":"user-2"}`, "failure-key", "changed-failure")
	if response.Code != 409 || !strings.Contains(response.Body.String(), `"code":"CONFLICT"`) {
		t.Fatal("failure mode did not retain the intent's payload")
	}
}

func TestConcurrentReplayAllocatesOneNotificationID(t *testing.T) {
	handler := New(false)
	var workers sync.WaitGroup
	responses := make(chan *httptest.ResponseRecorder, 64)
	for index := 0; index < 64; index++ {
		workers.Add(1)
		go func() {
			defer workers.Done()
			responses <- call(handler, `{"orderId":"order-1","userId":"user-1"}`, "one-intent", "concurrent-notify")
		}()
	}
	workers.Wait()
	close(responses)
	var first string
	for response := range responses {
		if response.Code != 202 {
			t.Fatalf("replay status=%d", response.Code)
		}
		if first == "" {
			first = response.Body.String()
		} else if response.Body.String() != first {
			t.Fatal("same notification intent allocated another ID")
		}
	}
}

func TestNotificationValidationAndRouterErrors(t *testing.T) {
	handler := New(false)
	for _, tc := range []struct{ body, key string }{
		{`{"orderId":"order-1","userId":"user-1"}`, ""},
		{`{"orderId":"order-1","userId":"user-1"}`, "bad key"},
		{`{"orderId":"order-1","userId":"user-1"}`, strings.Repeat("k", 129)},
		{`{"orderId":"","userId":"user-1"}`, "validation"},
		{`{"orderId":"bad order","userId":"user-1"}`, "validation"},
		{`{"orderId":"order-1","userId":""}`, "validation"},
		{`{"orderId":"order-1","userId":"bad user"}`, "validation"},
		{`{"orderId":1,"userId":"user-1"}`, "validation"},
		{`{"orderId":"order-1","userId":"user-1","fail":true}`, "validation"},
		{`{"orderId":"order-1","userId":"user-1"} {}`, "validation"},
		{`null`, "validation"},
	} {
		if response := call(handler, tc.body, tc.key, "invalid-notify"); response.Code != 400 {
			t.Fatalf("invalid notification status=%d", response.Code)
		}
	}
	for _, tc := range []struct {
		method, path, contentType, body string
		status                          int
	}{
		{"GET", "/notifications", "application/json", "", 405},
		{"POST", "/missing", "application/json", `{}`, 404},
		{"POST", "/notifications", "text/plain", `{"orderId":"order-1","userId":"user-1"}`, 400},
		{"POST", "/notifications", "application/json", `{"orderId":"` + strings.Repeat("a", 1<<20) + `","userId":"user-1"}`, 413},
	} {
		r := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
		r.Header.Set("Content-Type", tc.contentType)
		r.Header.Set("Idempotency-Key", "boundary")
		w := httptest.NewRecorder()
		httpapi.WithRequestID(handler).ServeHTTP(w, r)
		if w.Code != tc.status || w.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("boundary status=%d expected=%d", w.Code, tc.status)
		}
	}
	r := httptest.NewRequest("POST", "/notifications", strings.NewReader(`{"orderId":"order-1","userId":"user-1"}`))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Add("Idempotency-Key", "one")
	r.Header.Add("Idempotency-Key", "two")
	w := httptest.NewRecorder()
	httpapi.WithRequestID(handler).ServeHTTP(w, r)
	if w.Code != 400 {
		t.Fatal("ambiguous idempotency key was accepted")
	}
}
