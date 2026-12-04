package httpapi

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestStrictJSONBoundary(t *testing.T) {
	for _, tc := range []struct {
		name, body, contentType string
		status                  int
	}{
		{"valid", `{"name":"demo"}`, "application/json; charset=utf-8", 200},
		{"unknown field", `{"name":"demo","extra":true}`, "application/json", 400},
		{"trailing JSON", `{"name":"demo"} {}`, "application/json", 400},
		{"null", `null`, "application/json", 400},
		{"array", `[]`, "application/json", 400},
		{"type", `{"name":1}`, "application/json", 400},
		{"wrong content type", `{"name":"demo"}`, "text/plain", 400},
		{"oversize", `{"name":"` + strings.Repeat("a", 1<<20) + `"}`, "application/json", 413},
	} {
		t.Run(tc.name, func(t *testing.T) {
			handler := WithRequestID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var input struct {
					Name string `json:"name"`
				}
				if DecodeJSON(w, r, &input) {
					JSON(w, 200, input)
				}
			}))
			r := httptest.NewRequest("POST", "/", strings.NewReader(tc.body))
			r.Header.Set("Content-Type", tc.contentType)
			r.Header.Set("X-Request-ID", "json-check")
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, r)
			if w.Code != tc.status {
				t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
			}
			if w.Code >= 400 {
				var body struct {
					RequestID string `json:"requestId"`
				}
				if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.RequestID != "json-check" {
					t.Fatalf("error lost request ID: %s", w.Body.String())
				}
			}
		})
	}
}

func TestRouterErrorsAreJSONAndKeepRouteTemplate(t *testing.T) {
	router := NewRouter()
	router.HandleFunc("GET /users/{id}", func(w http.ResponseWriter, r *http.Request) { JSON(w, 200, r.PathValue("id")) })
	for _, tc := range []struct {
		method, path string
		status       int
	}{
		{"GET", "/users/user-1", 200},
		{"POST", "/users/user-1", 405},
		{"GET", "/missing", 404},
	} {
		r := httptest.NewRequest(tc.method, tc.path, nil)
		w := httptest.NewRecorder()
		WithRequestID(router).ServeHTTP(w, r)
		if w.Code != tc.status || w.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("%s %s: %d %s", tc.method, tc.path, w.Code, w.Body.String())
		}
		if tc.status == 405 && w.Header().Get("Allow") != "GET, HEAD" {
			t.Fatal("missing allowed methods")
		}
	}
}

func TestRequestIDIsBoundedAndSharedWithContext(t *testing.T) {
	for _, supplied := range []string{"ok-123", "", "bad value", strings.Repeat("x", 129)} {
		h := WithRequestID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			id := RequestID(r.Context())
			if !ValidID(id) || id != r.Header.Get("X-Request-ID") || id != w.Header().Get("X-Request-ID") {
				t.Fatal("request ID was not normalized consistently")
			}
			if supplied == "ok-123" && id != supplied {
				t.Fatal("valid caller ID replaced")
			}
		}))
		r := httptest.NewRequest("GET", "/", nil)
		r.Header.Set("X-Request-ID", supplied)
		h.ServeHTTP(httptest.NewRecorder(), r)
	}
}
