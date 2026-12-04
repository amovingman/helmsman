package telemetry

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"

	"helmsman/internal/httpapi"
)

func TestRequestMetricsUseRouteTemplatesAndStatusClasses(t *testing.T) {
	registry := New("users", nil)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /users/{id}", func(w http.ResponseWriter, r *http.Request) {
		if r.PathValue("id") == "missing" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = w.Write([]byte("ok"))
	})
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	handler := registry.Instrument(mux)
	for _, path := range []string{"/users/user-1", "/users/missing", "/healthz"} {
		handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", path, nil))
	}
	metrics := scrape(registry)
	for _, sample := range []string{
		`helmsman_service_info{service="users"} 1`,
		`http_requests_total{service="users",method="GET",route="/users/{id}",status_class="2xx"} 1`,
		`http_requests_total{service="users",method="GET",route="/users/{id}",status_class="4xx"} 1`,
		`http_requests_total{service="users",method="GET",route="/healthz",status_class="2xx"} 1`,
	} {
		if !strings.Contains(metrics, sample+"\n") {
			t.Fatalf("missing metric %s in:\n%s", sample, metrics)
		}
	}
	if strings.Contains(metrics, "user-1") || strings.Contains(metrics, "missing") {
		t.Fatal("raw resource identifier leaked into metric labels")
	}
}

func TestHistogramIsCumulativeAndCountsEveryObservedRequest(t *testing.T) {
	registry := New("gateway", nil)
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/login", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
	})
	handler := registry.Instrument(mux)
	for range 3 {
		handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("POST", "/api/login", nil))
	}
	metrics := scrape(registry)
	base := `service="gateway",method="POST",route="/api/login",status_class="4xx"`
	if !strings.Contains(metrics, "http_request_duration_seconds_count{"+base+"} 3\n") {
		t.Fatalf("histogram count did not match requests:\n%s", metrics)
	}
	previous, buckets := uint64(0), 0
	for _, line := range strings.Split(metrics, "\n") {
		if strings.HasPrefix(line, "http_request_duration_seconds_bucket{"+base+",") {
			fields := strings.Fields(line)
			value, err := strconv.ParseUint(fields[len(fields)-1], 10, 64)
			if err != nil || value < previous || value > 3 {
				t.Fatalf("non-cumulative histogram bucket: %s", line)
			}
			previous = value
			buckets++
		}
	}
	if buckets != 12 || previous != 3 || !strings.Contains(metrics, `le="0.25"`) || !strings.Contains(metrics, `le="+Inf"} 3`) {
		t.Fatalf("missing histogram boundaries or infinite bucket:\n%s", metrics)
	}
	for _, line := range strings.Split(metrics, "\n") {
		if strings.HasPrefix(line, "http_request_duration_seconds_sum{"+base+"}") {
			fields := strings.Fields(line)
			value, err := strconv.ParseFloat(fields[len(fields)-1], 64)
			if err != nil || value < 0 {
				t.Fatalf("invalid duration sum: %s", line)
			}
			return
		}
	}
	t.Fatal("missing histogram sum")
}

func TestUnknownPathsAndMethodsHaveBoundedLabels(t *testing.T) {
	registry := New("gateway", nil)
	handler := registry.Instrument(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Even an accidental raw path assigned by a handler must not add labels.
		r.Pattern = r.URL.Path
		w.WriteHeader(http.StatusNotFound)
	}))
	for i := range 100 {
		handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(fmt.Sprintf("ATTACK%d", i), fmt.Sprintf("/private-%d?token=sensitive", i), nil))
	}
	metrics := scrape(registry)
	if strings.Count(metrics, "\nhttp_requests_total{") != 1 || !strings.Contains(metrics, `method="OTHER",route="unmatched",status_class="4xx"} 100`) {
		t.Fatalf("unbounded labels created:\n%s", metrics)
	}
	if strings.Contains(metrics, "private-") || strings.Contains(metrics, "sensitive") || strings.Contains(metrics, "ATTACK") {
		t.Fatal("untrusted path, query, or method reached metrics")
	}
}

func TestLogsCorrelateRequestsWithoutSecrets(t *testing.T) {
	var logs bytes.Buffer
	registry := New("auth", slog.New(slog.NewJSONHandler(&logs, nil)))
	mux := http.NewServeMux()
	mux.HandleFunc("POST /login", func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
	})
	request := httptest.NewRequest("POST", "/login?password=query-secret", strings.NewReader(`{"password":"body-secret"}`))
	request.Header.Set("Authorization", "Bearer bearer-secret")
	request.Header.Set("X-Request-ID", "request-123")
	httpapi.WithRequestID(registry.Instrument(mux)).ServeHTTP(httptest.NewRecorder(), request)
	var event map[string]any
	if err := json.Unmarshal(logs.Bytes(), &event); err != nil {
		t.Fatal(err)
	}
	for key, value := range map[string]any{"event": "http_request", "service": "auth", "requestId": "request-123", "method": "POST", "route": "/login", "status": float64(401), "entryPoint": "http"} {
		if event[key] != value {
			t.Fatalf("log field %s=%v, want %v", key, event[key], value)
		}
	}
	if _, ok := event["durationSeconds"].(float64); !ok {
		t.Fatal("log duration missing or not numeric")
	}
	for _, secret := range []string{"query-secret", "body-secret", "bearer-secret"} {
		if strings.Contains(logs.String(), secret) || strings.Contains(scrape(registry), secret) {
			t.Fatal("sensitive request data reached telemetry")
		}
	}
}

func TestConcurrentRequestsAndScrapesPreserveCounts(t *testing.T) {
	registry := New("gateway", nil)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {})
	handler := registry.Instrument(mux)
	var workers sync.WaitGroup
	for range 10 {
		workers.Add(1)
		go func() {
			defer workers.Done()
			for range 50 {
				handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", "/healthz", nil))
				_ = scrape(registry)
			}
		}()
	}
	workers.Wait()
	metrics := scrape(registry)
	if !strings.Contains(metrics, `http_requests_total{service="gateway",method="GET",route="/healthz",status_class="2xx"} 500`) {
		t.Fatalf("concurrent requests lost observations:\n%s", metrics)
	}
}

func TestResponseStatusTracksFinalHeaderAndImplicitSuccess(t *testing.T) {
	for _, tc := range []struct {
		name   string
		serve  http.HandlerFunc
		status int
		class  string
	}{
		{"implicit success", func(w http.ResponseWriter, r *http.Request) { _, _ = w.Write([]byte("ok")) }, 200, "2xx"},
		{"first final header wins", func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(201); w.WriteHeader(500) }, 201, "2xx"},
		{"empty response", func(w http.ResponseWriter, r *http.Request) {}, 200, "2xx"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			registry := New("users", nil)
			response := httptest.NewRecorder()
			registry.Instrument(tc.serve).ServeHTTP(response, httptest.NewRequest("GET", "/anything", nil))
			if response.Code != tc.status || !strings.Contains(scrape(registry), `status_class="`+tc.class+`"} 1`) {
				t.Fatalf("status=%d metrics=%s", response.Code, scrape(registry))
			}
		})
	}
}

func TestInstrumentationPreservesImplicitContentType(t *testing.T) {
	registry := New("users", nil)
	handler := registry.Instrument(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("hello"))
	}))
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, httptest.NewRequest("GET", "/anything", nil))
	if got := response.Header().Get("Content-Type"); got != "text/plain; charset=utf-8" {
		t.Fatalf("instrumentation changed default content detection: %q", got)
	}
}

func scrape(registry *Registry) string {
	response := httptest.NewRecorder()
	registry.ServeHTTP(response, httptest.NewRequest("GET", "/metrics", nil))
	return response.Body.String()
}
