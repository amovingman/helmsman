package integration

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"helmsman/internal/service"
	auth "helmsman/services/auth/handler"
	gateway "helmsman/services/gateway/handler"
	users "helmsman/services/users/handler"
)

func TestAuthenticatedReadAcrossThreeServices(t *testing.T) {
	password := "integration-only-password"
	authHandler, err := auth.New(strings.Repeat("integration-key-", 3), password)
	if err != nil {
		t.Fatal(err)
	}
	var authCalls, userCalls atomic.Int64
	var wrongID atomic.Bool
	authServer := httptest.NewServer(service.New("auth", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		authCalls.Add(1)
		if service.RequestID(r.Context()) != "integration-flow" {
			wrongID.Store(true)
		}
		authHandler.ServeHTTP(w, r)
	})).Handler())
	defer authServer.Close()
	userHandler := users.New()
	userServer := httptest.NewServer(service.New("users", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		userCalls.Add(1)
		if service.RequestID(r.Context()) != "integration-flow" {
			wrongID.Store(true)
		}
		userHandler.ServeHTTP(w, r)
	})).Handler())
	defer userServer.Close()
	gatewayHandler, err := gateway.New(gateway.Config{AuthURL: authServer.URL, UsersURL: userServer.URL, Timeout: 200 * time.Millisecond})
	if err != nil {
		t.Fatal(err)
	}
	public := httptest.NewServer(service.New("gateway", gatewayHandler).Handler())
	defer public.Close()
	client := &http.Client{Timeout: time.Second}
	call := func(method, path, body, token string) (int, http.Header, []byte) {
		t.Helper()
		request, err := http.NewRequest(method, public.URL+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		request.Header.Set("Content-Type", "application/json")
		request.Header.Set("X-Request-ID", "integration-flow")
		if token != "" {
			request.Header.Set("Authorization", "Bearer "+token)
		}
		response, err := client.Do(request)
		if err != nil {
			t.Fatal(err)
		}
		defer response.Body.Close()
		data, err := io.ReadAll(response.Body)
		if err != nil {
			t.Fatal(err)
		}
		return response.StatusCode, response.Header, data
	}
	status, _, body := call("POST", "/api/login", `{"username":"demo","password":"`+password+`"}`, "")
	var login struct {
		Token string `json:"token"`
	}
	if status != 200 || json.Unmarshal(body, &login) != nil || login.Token == "" {
		t.Fatal("login did not return a token")
	}
	status, headers, body := call("GET", "/api/users/user-1", "", login.Token)
	var user struct{ ID, Name string }
	if status != 200 || json.Unmarshal(body, &user) != nil || user.ID != "user-1" || user.Name != "Demo User" {
		t.Fatal("authenticated read did not return the user fixture")
	}
	if headers.Get("X-Request-ID") != "integration-flow" || wrongID.Load() || authCalls.Load() != 2 || userCalls.Load() != 1 {
		t.Fatal("request identity or routing was not preserved across all hops")
	}
	for _, tc := range []struct {
		path, token string
		code        int
	}{
		{"/api/users/user-1", "", 401},
		{"/api/users/user-1", "invalid-token", 401},
		{"/api/users/another-user", login.Token, 403},
	} {
		status, _, body := call("GET", tc.path, "", tc.token)
		if status != tc.code || !bytes.Contains(body, []byte(`"requestId":"integration-flow"`)) {
			t.Fatalf("auth boundary status=%d expected=%d", status, tc.code)
		}
	}
	if userCalls.Load() != 1 {
		t.Fatal("rejected authentication/ownership check called users")
	}
	userServer.Close()
	status, _, body = call("GET", "/api/users/user-1", "", login.Token)
	if status != 502 || !bytes.Contains(body, []byte(`"code":"BAD_GATEWAY"`)) {
		t.Fatal("unavailable users service was not mapped to BAD_GATEWAY")
	}
	for _, path := range []string{"/healthz", "/metrics"} {
		status, _, _ := call("GET", path, "", "")
		if status != 200 {
			t.Fatal("dependency outage broke the operational endpoint")
		}
	}
}
