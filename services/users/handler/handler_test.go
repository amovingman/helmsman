package users

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"helmsman/internal/httpapi"
)

func TestUserFixtureAndCommonErrors(t *testing.T) {
	handler := httpapi.WithRequestID(New())
	for _, tc := range []struct {
		method, path string
		status       int
		code         string
	}{
		{"GET", "/users/user-1", 200, ""},
		{"GET", "/users/not-found", 404, "NOT_FOUND"},
		{"GET", "/users/invalid!", 400, "INVALID_REQUEST"},
		{"GET", "/users/" + strings.Repeat("a", 129), 400, "INVALID_REQUEST"},
		{"POST", "/users/user-1", 405, "METHOD_NOT_ALLOWED"},
		{"GET", "/missing", 404, "NOT_FOUND"},
	} {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			request := httptest.NewRequest(tc.method, tc.path, nil)
			request.Header.Set("X-Request-ID", "users-test-1")
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, request)
			if response.Code != tc.status {
				t.Fatalf("status=%d body=%s", response.Code, response.Body.String())
			}
			if response.Header().Get("X-Request-ID") != "users-test-1" {
				t.Fatal("request ID not echoed")
			}
			if tc.code == "" {
				var user struct {
					ID   string `json:"id"`
					Name string `json:"name"`
				}
				if err := json.Unmarshal(response.Body.Bytes(), &user); err != nil {
					t.Fatal(err)
				}
				if user.ID != "user-1" || user.Name != "Demo User" {
					t.Fatalf("unexpected user=%+v", user)
				}
			} else {
				var body struct {
					Error     struct{ Code string } `json:"error"`
					RequestID string                `json:"requestId"`
				}
				if err := json.Unmarshal(response.Body.Bytes(), &body); err != nil {
					t.Fatal(err)
				}
				if body.Error.Code != tc.code || body.RequestID != "users-test-1" {
					t.Fatalf("unexpected error=%+v", body)
				}
			}
			if tc.status == 405 && response.Header().Get("Allow") != "GET, HEAD" {
				t.Fatalf("unexpected Allow=%q", response.Header().Get("Allow"))
			}
		})
	}
}

func TestUserFixtureHandlesConcurrentReads(t *testing.T) {
	handler := httpapi.WithRequestID(New())
	done := make(chan int, 32)
	for i := 0; i < 32; i++ {
		go func() {
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "/users/user-1", nil))
			done <- response.Code
		}()
	}
	for i := 0; i < 32; i++ {
		if status := <-done; status != 200 {
			t.Fatalf("concurrent read status=%d", status)
		}
	}
}
