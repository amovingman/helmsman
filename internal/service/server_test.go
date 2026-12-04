package service

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"helmsman/internal/httpapi"
)

func TestReadinessAndLivenessDuringDraining(t *testing.T) {
	app := New("gateway", nil)
	for _, tc := range []struct {
		ready bool
		path  string
		code  int
	}{
		{false, "/readyz", 503},
		{true, "/readyz", 200},
		{false, "/healthz", 200},
	} {
		app.ready.Store(tc.ready)
		response := httptest.NewRecorder()
		request := httptest.NewRequest("GET", tc.path, nil)
		request.Header.Set("X-Request-ID", "probe-1")
		app.Handler().ServeHTTP(response, request)
		if response.Code != tc.code || response.Header().Get("X-Request-ID") != "probe-1" {
			t.Fatalf("%s ready=%t: status=%d headers=%v", tc.path, tc.ready, response.Code, response.Header())
		}
		var body map[string]any
		if err := json.Unmarshal(response.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		if tc.code == 503 && body["requestId"] != "probe-1" {
			t.Fatal("readiness error lost its request ID")
		}
	}
}

func TestRequestIDValidationAndPropagation(t *testing.T) {
	for _, incoming := range []string{"read-1", "bad value", strings.Repeat("a", 129), ""} {
		var downstreamID string
		app := New("gateway", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			downstreamID = RequestID(r.Context())
			w.WriteHeader(http.StatusNoContent)
		}))
		app.ready.Store(true)
		request := httptest.NewRequest("GET", "/business", nil)
		request.Header.Set("X-Request-ID", incoming)
		response := httptest.NewRecorder()
		app.Handler().ServeHTTP(response, request)
		got := response.Header().Get("X-Request-ID")
		if !httpapi.ValidID(got) || got != downstreamID {
			t.Fatalf("request ID was not validated and propagated: %q", got)
		}
		if incoming == "read-1" && got != incoming {
			t.Fatal("valid request ID was replaced")
		}
	}
}

func TestUnsupportedProbeMethodUsesJSONError(t *testing.T) {
	response := httptest.NewRecorder()
	New("gateway", nil).Handler().ServeHTTP(response, httptest.NewRequest("POST", "/healthz", nil))
	if response.Code != 405 || response.Header().Get("Allow") != "GET, HEAD" || !strings.Contains(response.Body.String(), "METHOD_NOT_ALLOWED") {
		t.Fatalf("unexpected method response: %d %s", response.Code, response.Body.String())
	}
}

func TestReadinessWithdrawalKeepsBusinessTrafficAvailable(t *testing.T) {
	app := New("gateway", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	response := httptest.NewRecorder()
	app.Handler().ServeHTTP(response, httptest.NewRequest("GET", "/business", nil))
	if response.Code != http.StatusNoContent {
		t.Fatalf("traffic from a stale ingress endpoint failed: status=%d", response.Code)
	}
}

func TestMetricsExposeServiceIdentity(t *testing.T) {
	response := httptest.NewRecorder()
	New("gateway", nil).Handler().ServeHTTP(response, httptest.NewRequest("GET", "/metrics", nil))
	if response.Code != 200 || !strings.Contains(response.Body.String(), "helmsman_service_info{service=\"gateway\"} 1") {
		t.Fatalf("unexpected metrics: %d %s", response.Code, response.Body.String())
	}
}

func TestShutdownDrainsInFlightRequest(t *testing.T) {
	started, release := make(chan struct{}), make(chan struct{})
	app := New("gateway", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(started)
		<-release
		_, _ = io.WriteString(w, "finished")
	}))
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	observed := &observedListener{Listener: listener, closed: make(chan struct{})}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	cfg := Config{ReadHeaderTimeout: time.Second, ShutdownTimeout: 2 * time.Second}
	done := make(chan error, 1)
	go func() { done <- app.Serve(ctx, cfg, observed, slog.New(slog.NewTextHandler(io.Discard, nil))) }()
	startupDeadline := time.Now().Add(time.Second)
	for !app.ready.Load() && time.Now().Before(startupDeadline) {
		time.Sleep(time.Millisecond)
	}
	if !app.ready.Load() {
		t.Fatal("server did not become ready")
	}
	client := &http.Client{Timeout: 3 * time.Second}
	result := make(chan string, 1)
	go func() {
		response, err := client.Get("http://" + listener.Addr().String() + "/work")
		if err != nil {
			result <- err.Error()
			return
		}
		defer response.Body.Close()
		body, _ := io.ReadAll(response.Body)
		result <- string(body)
	}()
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		close(release)
		t.Fatal("business request did not start")
	}
	cancel()
	deadline := time.Now().Add(time.Second)
	for app.ready.Load() && time.Now().Before(deadline) {
		time.Sleep(time.Millisecond)
	}
	if app.ready.Load() {
		close(release)
		t.Fatal("shutdown did not withdraw readiness")
	}
	select {
	case <-observed.closed:
	case <-time.After(time.Second):
		close(release)
		t.Fatal("shutdown did not stop accepting new connections")
	}
	select {
	case err := <-done:
		close(release)
		t.Fatalf("server returned before the in-flight request completed: %v", err)
	default:
	}
	close(release)
	if body := <-result; body != "finished" {
		t.Fatalf("in-flight request was interrupted: %s", body)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("server did not finish shutdown")
	}
}

type observedListener struct {
	net.Listener
	closed chan struct{}
	once   sync.Once
}

func (listener *observedListener) Close() error {
	err := listener.Listener.Close()
	listener.once.Do(func() { close(listener.closed) })
	return err
}
