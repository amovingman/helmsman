// Package telemetry records bounded request metrics and structured HTTP events.
package telemetry

import (
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"helmsman/internal/httpapi"
)

var durationBounds = [...]float64{0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10}

type labels struct {
	method string
	route  string
	class  string
}

type observation struct {
	count   uint64
	sum     float64
	buckets [len(durationBounds)]uint64
}

// Registry owns one service's counters and histograms. It is safe to observe and
// scrape concurrently; no process-global registry or logger is used.
type Registry struct {
	service string
	logger  *slog.Logger
	mu      sync.Mutex
	series  map[labels]observation
}

func New(serviceName string, logger *slog.Logger) *Registry {
	if logger == nil {
		logger = slog.New(slog.NewJSONHandler(io.Discard, nil))
	}
	return &Registry{service: serviceName, logger: logger, series: make(map[labels]observation)}
}

// Instrument runs outside the router so Request.Pattern contains the final
// template rather than a resource ID. Unknown patterns and methods collapse to
// fixed labels even if a handler accidentally assigns untrusted input.
// Source: https://pkg.go.dev/net/http#Request.Pattern
func (registry *Registry) Instrument(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		started := time.Now()
		response := &responseWriter{ResponseWriter: w}
		next.ServeHTTP(response, r)
		status := response.status
		if status == 0 {
			status = http.StatusOK
		}
		seconds := time.Since(started).Seconds()
		key := labels{method: methodLabel(r.Method), route: routeLabel(r.Pattern), class: statusClass(status)}
		registry.observe(key, seconds)
		registry.logger.LogAttrs(r.Context(), slog.LevelInfo, "HTTP request",
			slog.String("event", "http_request"),
			slog.String("entryPoint", "http"),
			slog.String("service", registry.service),
			slog.String("requestId", httpapi.RequestID(r.Context())),
			slog.String("method", key.method),
			slog.String("route", key.route),
			slog.Int("status", status),
			slog.Float64("durationSeconds", seconds),
		)
	})
}

func (registry *Registry) observe(key labels, seconds float64) {
	registry.mu.Lock()
	defer registry.mu.Unlock()
	value := registry.series[key]
	value.count++
	value.sum += seconds
	for index, boundary := range durationBounds {
		if seconds <= boundary {
			value.buckets[index]++
		}
	}
	registry.series[key] = value
}

// ServeHTTP emits Prometheus text format with cumulative histogram buckets.
func (registry *Registry) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	registry.mu.Lock()
	values := make(map[labels]observation, len(registry.series))
	keys := make([]labels, 0, len(registry.series))
	for key, value := range registry.series {
		values[key] = value
		keys = append(keys, key)
	}
	registry.mu.Unlock()
	sort.Slice(keys, func(i, j int) bool {
		left, right := keys[i], keys[j]
		if left.method != right.method {
			return left.method < right.method
		}
		if left.route != right.route {
			return left.route < right.route
		}
		return left.class < right.class
	})
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	_, _ = fmt.Fprintf(w, "# HELP helmsman_service_info Service identity.\n# TYPE helmsman_service_info gauge\nhelmsman_service_info{service=%s} 1\n", quoteLabel(registry.service))
	_, _ = io.WriteString(w, "# HELP http_requests_total Completed HTTP requests.\n# TYPE http_requests_total counter\n")
	for _, key := range keys {
		_, _ = fmt.Fprintf(w, "http_requests_total{%s} %d\n", registry.labelText(key), values[key].count)
	}
	_, _ = io.WriteString(w, "# HELP http_request_duration_seconds HTTP request duration in seconds.\n# TYPE http_request_duration_seconds histogram\n")
	for _, key := range keys {
		value := values[key]
		labelText := registry.labelText(key)
		for index, boundary := range durationBounds {
			_, _ = fmt.Fprintf(w, "http_request_duration_seconds_bucket{%s,le=\"%s\"} %d\n", labelText, strconv.FormatFloat(boundary, 'g', -1, 64), value.buckets[index])
		}
		_, _ = fmt.Fprintf(w, "http_request_duration_seconds_bucket{%s,le=\"+Inf\"} %d\n", labelText, value.count)
		_, _ = fmt.Fprintf(w, "http_request_duration_seconds_sum{%s} %s\n", labelText, strconv.FormatFloat(value.sum, 'g', -1, 64))
		_, _ = fmt.Fprintf(w, "http_request_duration_seconds_count{%s} %d\n", labelText, value.count)
	}
}

func (registry *Registry) labelText(key labels) string {
	return "service=" + quoteLabel(registry.service) + ",method=" + quoteLabel(key.method) + ",route=" + quoteLabel(key.route) + ",status_class=" + quoteLabel(key.class)
}

func quoteLabel(value string) string {
	return `"` + strings.NewReplacer(`\`, `\\`, "\n", `\n`, `"`, `\"`).Replace(value) + `"`
}

func methodLabel(method string) string {
	switch method {
	case http.MethodGet, http.MethodHead, http.MethodPost, http.MethodPut, http.MethodPatch, http.MethodDelete, http.MethodOptions:
		return method
	default:
		return "OTHER"
	}
}

func routeLabel(pattern string) string {
	if _, path, found := strings.Cut(pattern, " "); found {
		pattern = path
	}
	switch pattern {
	case "/healthz", "/readyz", "/metrics", "/login", "/verify", "/users/{id}", "/orders", "/orders/{id}", "/inventory/{sku}", "/reservations", "/notifications", "/api/login", "/api/users/{id}", "/api/orders", "/api/orders/{id}":
		return pattern
	default:
		return "unmatched"
	}
}

func statusClass(status int) string {
	if status < 100 || status > 599 {
		return "5xx"
	}
	return strconv.Itoa(status/100) + "xx"
}

// Preserve the first final status; informational headers do not finalize it.
// Unwrap keeps net/http.ResponseController available to outer layers.
// Source: https://pkg.go.dev/net/http#ResponseWriter
type responseWriter struct {
	http.ResponseWriter
	status int
}

func (w *responseWriter) WriteHeader(status int) {
	if w.status != 0 {
		return
	}
	if status >= 100 && status < 200 && status != http.StatusSwitchingProtocols {
		w.ResponseWriter.WriteHeader(status)
		return
	}
	w.status = status
	w.ResponseWriter.WriteHeader(status)
}

func (w *responseWriter) Write(body []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(body)
}

func (w *responseWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }
