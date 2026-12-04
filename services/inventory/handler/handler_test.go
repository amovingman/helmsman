package inventory

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"helmsman/internal/httpapi"
)

func call(handler http.Handler, method, path, body, key, requestID string) *httptest.ResponseRecorder {
	request := httptest.NewRequest(method, path, strings.NewReader(body))
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("X-Request-ID", requestID)
	if key != "" {
		request.Header.Set("Idempotency-Key", key)
	}
	response := httptest.NewRecorder()
	httpapi.WithRequestID(handler).ServeHTTP(response, request)
	return response
}

func stock(t *testing.T, handler http.Handler) int {
	t.Helper()
	response := call(handler, "GET", "/inventory/widget-1", "", "", "stock-read")
	var value struct {
		Quantity int `json:"quantity"`
	}
	if response.Code != 200 || json.Unmarshal(response.Body.Bytes(), &value) != nil {
		t.Fatal("stock lookup failed")
	}
	return value.Quantity
}

func TestInventoryFixtureAndLookupErrors(t *testing.T) {
	handler := New()
	if quantity := stock(t, handler); quantity != 1000 {
		t.Fatalf("initial stock=%d", quantity)
	}
	for _, tc := range []struct {
		method, path string
		status       int
	}{
		{"GET", "/inventory/unknown", 404},
		{"GET", "/inventory/bad%20sku", 400},
		{"POST", "/inventory/widget-1", 405},
		{"GET", "/unknown", 404},
	} {
		response := call(handler, tc.method, tc.path, "", "", "lookup-test")
		if response.Code != tc.status || response.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("%s %s: %d %s", tc.method, tc.path, response.Code, response.Body.String())
		}
	}
}

func TestReservationReplayPreservesIDAndStock(t *testing.T) {
	handler := New()
	first := call(handler, "POST", "/reservations", `{"sku":"widget-1","quantity":3}`, "reserve-1", "first")
	replay := call(handler, "POST", "/reservations", `{ "quantity":3, "sku":"widget-1" }`, "reserve-1", "replay")
	var value struct {
		ID, SKU  string
		Quantity int
	}
	if first.Code != 201 || json.Unmarshal(first.Body.Bytes(), &value) != nil || !httpapi.ValidID(value.ID) || value.SKU != "widget-1" || value.Quantity != 3 {
		t.Fatalf("invalid reservation: %d %s", first.Code, first.Body.String())
	}
	if replay.Code != 201 || replay.Body.String() != first.Body.String() || stock(t, handler) != 997 {
		t.Fatal("replay changed the result or decremented stock again")
	}
	conflict := call(handler, "POST", "/reservations", `{"sku":"widget-1","quantity":4}`, "reserve-1", "conflict")
	if conflict.Code != 409 || !strings.Contains(conflict.Body.String(), `"code":"CONFLICT"`) || stock(t, handler) != 997 {
		t.Fatal("changed payload was not rejected without a new decrement")
	}
}

func TestRejectedIntentIsRetainedWithCurrentRequestID(t *testing.T) {
	handler := New()
	for _, id := range []string{"first-rejection", "replayed-rejection"} {
		response := call(handler, "POST", "/reservations", `{"sku":"unknown","quantity":1}`, "missing-intent", id)
		if response.Code != 404 || !strings.Contains(response.Body.String(), `"requestId":"`+id+`"`) {
			t.Fatal("domain rejection or its current request ID changed")
		}
	}
	if response := call(handler, "POST", "/reservations", `{"sku":"widget-1","quantity":1}`, "missing-intent", "changed"); response.Code != 409 {
		t.Fatal("failed intent key accepted a changed payload")
	}
	if stock(t, handler) != 1000 {
		t.Fatal("rejected intent changed stock")
	}
}

func TestConcurrentReservationsCannotOversell(t *testing.T) {
	handler := New()
	var workers sync.WaitGroup
	responses := make(chan *httptest.ResponseRecorder, 24)
	for index := 0; index < 24; index++ {
		workers.Add(1)
		go func(index int) {
			defer workers.Done()
			responses <- call(handler, "POST", "/reservations", `{"sku":"widget-1","quantity":100}`, fmt.Sprintf("stock-%d", index), "concurrent-stock")
		}(index)
	}
	workers.Wait()
	close(responses)
	accepted, rejected := 0, 0
	for response := range responses {
		switch response.Code {
		case 201:
			accepted++
		case 409:
			rejected++
		default:
			t.Fatalf("unexpected reservation status=%d", response.Code)
		}
	}
	if accepted != 10 || rejected != 14 || stock(t, handler) != 0 {
		t.Fatalf("stock invariant failed: accepted=%d rejected=%d stock=%d", accepted, rejected, stock(t, handler))
	}
	response := call(handler, "POST", "/reservations", `{"sku":"widget-1","quantity":1}`, "exhausted", "stock-empty")
	if response.Code != 409 || !strings.Contains(response.Body.String(), `"code":"CONFLICT"`) {
		t.Fatal("insufficient stock did not reject the reservation")
	}
}

func TestConcurrentSameIntentReservesOnlyOnce(t *testing.T) {
	handler := New()
	var workers sync.WaitGroup
	responses := make(chan *httptest.ResponseRecorder, 64)
	for index := 0; index < 64; index++ {
		workers.Add(1)
		go func() {
			defer workers.Done()
			responses <- call(handler, "POST", "/reservations", `{"sku":"widget-1","quantity":3}`, "one-intent", "same-intent")
		}()
	}
	workers.Wait()
	close(responses)
	var original string
	for response := range responses {
		if response.Code != 201 {
			t.Fatalf("atomic replay status=%d", response.Code)
		}
		if original == "" {
			original = response.Body.String()
		} else if response.Body.String() != original {
			t.Fatal("same intent allocated a second reservation ID")
		}
	}
	if stock(t, handler) != 997 {
		t.Fatal("same intent decremented stock more than once")
	}
}

func TestReservationValidationDoesNotChangeStock(t *testing.T) {
	handler := New()
	for _, tc := range []struct{ body, key string }{
		{`{"sku":"widget-1","quantity":1}`, ""},
		{`{"sku":"widget-1","quantity":1}`, "bad key"},
		{`{"sku":"widget-1","quantity":1}`, strings.Repeat("k", 129)},
		{`{"sku":"","quantity":1}`, "validation"},
		{`{"sku":"bad sku","quantity":1}`, "validation"},
		{`{"sku":"widget-1","quantity":0}`, "validation"},
		{`{"sku":"widget-1","quantity":-1}`, "validation"},
		{`{"sku":"widget-1","quantity":101}`, "validation"},
		{`{"sku":"widget-1","quantity":"1"}`, "validation"},
		{`{"sku":"widget-1","quantity":1,"extra":true}`, "validation"},
		{`{"sku":"widget-1","quantity":1} {}`, "validation"},
		{`null`, "validation"},
	} {
		response := call(handler, "POST", "/reservations", tc.body, tc.key, "invalid-reservation")
		if response.Code != 400 {
			t.Fatalf("invalid reservation status=%d", response.Code)
		}
	}
	for _, tc := range []struct {
		contentType, body string
		status            int
	}{
		{"text/plain", `{"sku":"widget-1","quantity":1}`, 400},
		{"application/json", `{"sku":"` + strings.Repeat("a", 1<<20) + `","quantity":1}`, 413},
	} {
		r := httptest.NewRequest("POST", "/reservations", strings.NewReader(tc.body))
		r.Header.Set("Content-Type", tc.contentType)
		r.Header.Set("Idempotency-Key", "boundary")
		response := httptest.NewRecorder()
		httpapi.WithRequestID(handler).ServeHTTP(response, r)
		if response.Code != tc.status {
			t.Fatalf("boundary status=%d expected=%d", response.Code, tc.status)
		}
	}
	r := httptest.NewRequest("POST", "/reservations", strings.NewReader(`{"sku":"widget-1","quantity":1}`))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Add("Idempotency-Key", "key-a")
	r.Header.Add("Idempotency-Key", "key-b")
	response := httptest.NewRecorder()
	httpapi.WithRequestID(handler).ServeHTTP(response, r)
	if response.Code != 400 || stock(t, handler) != 1000 {
		t.Fatal("ambiguous or invalid input affected stock")
	}
}
