package gateway

import (
	"context"
	"encoding/base64"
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

type roundTripFunc func(*http.Request) (*http.Response, error)

func (fn roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return fn(r) }

func jsonResponse(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(body))}
}

// The gateway checks this synthetic token's framing, not its MAC. Integration
// tests use the auth service to produce and verify actual signed tokens.
func framedToken(payload string) string {
	return "v1." + base64.RawURLEncoding.EncodeToString([]byte(payload)) + "." + base64.RawURLEncoding.EncodeToString(make([]byte, 32))
}

func freshFramedToken() string {
	return framedToken(fmt.Sprintf(`{"sub":"user-1","exp":%d}`, time.Now().Add(time.Minute).Unix()))
}

func makeHandler(t *testing.T, transport roundTripFunc, timeout time.Duration) http.Handler {
	t.Helper()
	handler, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test", Timeout: timeout, Client: &http.Client{Transport: transport}})
	if err != nil {
		t.Fatal(err)
	}
	return httpapi.WithRequestID(handler)
}

func request(handler http.Handler, method, path, body, bearer string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Request-ID", "gateway-test-1")
	if bearer != "" {
		r.Header.Set("Authorization", bearer)
	}
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	return w
}

func TestConfigRejectsUnsafeURLsAndTimeouts(t *testing.T) {
	for _, value := range []string{"", "auth:8080", "ftp://auth.test", "http://user:password@auth.test", "http://auth.test/prefix", "http://auth.test?secret=1", "http://auth.test/#fragment"} {
		_, err := New(Config{AuthURL: value, UsersURL: "http://users.test"})
		if err == nil {
			t.Fatalf("unsafe AuthURL accepted: %q", value)
		}
	}
	for _, timeout := range []time.Duration{-time.Second, 6 * time.Second} {
		if _, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test", Timeout: timeout}); err == nil {
			t.Fatal("invalid timeout accepted")
		}
	}
}

func TestLoginForwardsValidatedCredentialsAndRequestID(t *testing.T) {
	handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.Method != "POST" || r.URL.String() != "http://auth.test/login" || r.Header.Get("X-Request-ID") != "gateway-test-1" {
			t.Fatalf("unexpected auth request: method=%s URL=%s", r.Method, r.URL)
		}
		body, _ := io.ReadAll(r.Body)
		if string(body) != `{"username":"demo","password":"test-password"}` {
			t.Fatal("login body was not validated/forwarded as specified")
		}
		return jsonResponse(200, fmt.Sprintf(`{"token":%q,"tokenType":"Bearer","expiresIn":900}`, freshFramedToken())), nil
	}, 0)
	w := request(handler, "POST", "/api/login", `{"username":"demo","password":"test-password"}`, "")
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"tokenType":"Bearer"`) {
		t.Fatalf("login response: %d %s", w.Code, w.Body.String())
	}
}

func TestLoginRejectsInvalidInputBeforeCallingAuth(t *testing.T) {
	handler := makeHandler(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("invalid input reached auth")
		return nil, nil
	}, 0)
	for _, body := range []string{`{}`, `{"username":"demo","password":""}`, `{"username":"demo","password":1}`, `{"username":"demo","password":"p","userId":"user-2"}`, `{"username":"demo","password":"p"} {}`, `null`} {
		w := request(handler, "POST", "/api/login", body, "")
		if w.Code != 400 {
			t.Fatalf("body=%s status=%d", body, w.Code)
		}
	}
}

func TestLoginRejectsMalformedDownstreamTokens(t *testing.T) {
	valid := freshFramedToken()
	parts := strings.Split(valid, ".")
	for _, token := range []string{
		"v1.%%%.%%%", "v1.payload.signature", "v1.e30.AA", "v2.payload.signature",
		"v1." + parts[1] + "=." + parts[2],
		"v1." + parts[1] + "." + parts[2] + "=",
		"v1." + parts[1] + "." + parts[2] + "\n",
		framedToken(`{"sub":"user-1","exp":1}`),
		framedToken(fmt.Sprintf(`{"sub":"user-2","exp":%d}`, time.Now().Add(time.Minute).Unix())),
		framedToken(`{"sub":"user-1"}`),
		framedToken(`{"sub":"user-1","exp":"9999999999"}`),
		framedToken(`{"sub":"user-1","exp":9999999999,"admin":true}`),
		framedToken(`{"sub":"user-1","exp":9999999999} {}`),
		framedToken(`null`),
		framedToken(`[]`),
	} {
		handler := makeHandler(t, func(*http.Request) (*http.Response, error) {
			return jsonResponse(200, fmt.Sprintf(`{"token":%q,"tokenType":"Bearer","expiresIn":900}`, token)), nil
		}, 0)
		if response := request(handler, "POST", "/api/login", `{"username":"demo","password":"p"}`, ""); response.Code != 502 {
			t.Fatal("malformed downstream token produced a successful login")
		}
	}
}

func TestUserReadVerifiesIdentityAndForwardsOnlyRequestID(t *testing.T) {
	calls := 0
	handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
		calls++
		if r.Header.Get("X-Request-ID") != "gateway-test-1" || r.Header.Get("X-User-ID") != "" || r.Header.Get("Authorization") != "" {
			t.Fatal("unsafe or missing downstream headers")
		}
		switch r.URL.Host {
		case "auth.test":
			body, _ := io.ReadAll(r.Body)
			if r.URL.Path != "/verify" || string(body) != `{"token":"valid-token"}` {
				t.Fatal("auth verify request mismatch")
			}
			return jsonResponse(200, fmt.Sprintf(`{"userId":"user-1","expiresAt":%d}`, time.Now().Add(time.Minute).Unix())), nil
		case "users.test":
			if r.Method != "GET" || r.URL.Path != "/users/user-1" {
				t.Fatal("users request mismatch")
			}
			return jsonResponse(200, `{"id":"user-1","name":"Demo User"}`), nil
		default:
			t.Fatal("unexpected downstream")
			return nil, nil
		}
	}, 0)
	r := httptest.NewRequest("GET", "/api/users/user-1", nil)
	r.Header.Set("X-Request-ID", "gateway-test-1")
	r.Header.Set("Authorization", "Bearer valid-token")
	r.Header.Set("X-User-ID", "user-2")
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, r)
	if w.Code != 200 || calls != 2 || !strings.Contains(w.Body.String(), `"id":"user-1"`) {
		t.Fatalf("user response=%d calls=%d body=%s", w.Code, calls, w.Body.String())
	}
}

func TestMalformedBearerDoesNotCallDependencies(t *testing.T) {
	handler := makeHandler(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("malformed auth reached dependencies")
		return nil, nil
	}, 0)
	for _, header := range []string{"", "Basic value", "Bearer", "Bearer one two"} {
		if w := request(handler, "GET", "/api/users/user-1", "", header); w.Code != 401 {
			t.Fatalf("header=%q status=%d", header, w.Code)
		}
	}
}

func TestAuthFailureAndIdentityMismatchNeverCallUsers(t *testing.T) {
	for _, tc := range []struct {
		body             string
		status, expected int
	}{
		{`{"error":{"code":"UNAUTHORIZED","message":"sensitive downstream text"},"requestId":"old"}`, 401, 401},
		{fmt.Sprintf(`{"userId":"user-2","expiresAt":%d}`, time.Now().Add(time.Minute).Unix()), 200, 403},
	} {
		handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
			if r.URL.Host != "auth.test" {
				t.Fatal("users called before successful authorization")
			}
			return jsonResponse(tc.status, tc.body), nil
		}, 0)
		w := request(handler, "GET", "/api/users/user-1", "", "Bearer token")
		if w.Code != tc.expected || strings.Contains(w.Body.String(), "sensitive") || !strings.Contains(w.Body.String(), "gateway-test-1") {
			t.Fatalf("authorization result: %d %s", w.Code, w.Body.String())
		}
	}
}

func TestInvalidDownstreamResponsesBecomeBadGateway(t *testing.T) {
	for _, body := range []string{`{}`, `null`, `{"userId":1,"expiresAt":9999999999}`, `{"userId":"user-1","expiresAt":1}`, `{"userId":"user-1","expiresAt":9999999999} {}`, strings.Repeat("x", (1<<20)+1)} {
		handler := makeHandler(t, func(*http.Request) (*http.Response, error) { return jsonResponse(200, body), nil }, 0)
		w := request(handler, "GET", "/api/users/user-1", "", "Bearer token")
		if w.Code != 502 {
			t.Fatalf("malformed downstream status=%d", w.Code)
		}
	}
	for _, status := range []int{204, 302, 418, 500} {
		handler := makeHandler(t, func(*http.Request) (*http.Response, error) { return jsonResponse(status, `{}`), nil }, 0)
		if w := request(handler, "GET", "/api/users/user-1", "", "Bearer token"); w.Code != 502 {
			t.Fatalf("unexpected status=%d mapped to %d", status, w.Code)
		}
	}
}

func TestDependencyTimeoutAndConnectionFailureAreMapped(t *testing.T) {
	for _, tc := range []struct {
		err      error
		expected int
	}{
		{context.DeadlineExceeded, 504},
		{errors.New("connection refused with sensitive info"), 502},
	} {
		handler := makeHandler(t, func(*http.Request) (*http.Response, error) { return nil, tc.err }, 0)
		w := request(handler, "GET", "/api/users/user-1", "", "Bearer token")
		if w.Code != tc.expected || strings.Contains(w.Body.String(), "sensitive") {
			t.Fatalf("failure mapped to %d %s", w.Code, w.Body.String())
		}
	}
}

func TestPerHopDeadlineCancelsOutboundWork(t *testing.T) {
	handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
		<-r.Context().Done()
		return nil, r.Context().Err()
	}, 10*time.Millisecond)
	w := request(handler, "GET", "/api/users/user-1", "", "Bearer token")
	if w.Code != 504 {
		t.Fatalf("deadline result=%d", w.Code)
	}
}

func TestUnexpectedContentTypeAndMalformedLoginAreRejected(t *testing.T) {
	token := freshFramedToken()
	for _, tc := range []struct{ contentType, body string }{
		{"text/plain", fmt.Sprintf(`{"token":%q,"tokenType":"Bearer","expiresIn":900}`, token)},
		{"application/json", `{"token":"","tokenType":"Bearer","expiresIn":900}`},
		{"application/json", fmt.Sprintf(`{"token":%q,"tokenType":"Basic","expiresIn":900}`, token)},
		{"application/json", fmt.Sprintf(`{"token":%q,"tokenType":"Bearer","expiresIn":0}`, token)},
		{"application/json", fmt.Sprintf(`{"token":%q,"tokenType":"Bearer","expiresIn":900,"secret":"private"}`, token)},
	} {
		handler := makeHandler(t, func(*http.Request) (*http.Response, error) {
			response := jsonResponse(200, tc.body)
			response.Header.Set("Content-Type", tc.contentType)
			return response, nil
		}, 0)
		w := request(handler, "POST", "/api/login", `{"username":"demo","password":"test-password"}`, "")
		if w.Code != 502 || strings.Contains(w.Body.String(), "private") {
			t.Fatalf("invalid login response was trusted: %d %s", w.Code, w.Body.String())
		}
	}
}

func TestRedirectIsNotFollowedAndClientIsNotMutated(t *testing.T) {
	calls := 0
	client := &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		calls++
		if calls > 1 {
			t.Fatal("redirect received credential-bearing request")
		}
		response := jsonResponse(307, `{}`)
		response.Header.Set("Location", "http://other.test/steal")
		return response, nil
	})}
	handler, err := New(Config{AuthURL: "http://auth.test", UsersURL: "http://users.test", Client: client})
	if err != nil {
		t.Fatal(err)
	}
	w := request(httpapi.WithRequestID(handler), "POST", "/api/login", `{"username":"demo","password":"test-password"}`, "")
	if w.Code != 502 || calls != 1 || client.Timeout != 0 || client.CheckRedirect != nil {
		t.Fatalf("redirect policy/client changed: status=%d calls=%d", w.Code, calls)
	}
}

func TestUserResponseCannotImpersonateAnotherIdentity(t *testing.T) {
	handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "auth.test" {
			return jsonResponse(200, fmt.Sprintf(`{"userId":"user-1","expiresAt":%d}`, time.Now().Add(time.Minute).Unix())), nil
		}
		return jsonResponse(200, `{"id":"user-2","name":"Other User"}`), nil
	}, 0)
	if w := request(handler, "GET", "/api/users/user-1", "", "Bearer token"); w.Code != 502 {
		t.Fatalf("wrong identity accepted: %d", w.Code)
	}
}

func TestUserNotFoundKeepsDomainCodeAndCurrentRequestID(t *testing.T) {
	handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "auth.test" {
			return jsonResponse(200, fmt.Sprintf(`{"userId":"user-1","expiresAt":%d}`, time.Now().Add(time.Minute).Unix())), nil
		}
		return jsonResponse(404, `{"error":{"code":"NOT_FOUND","message":"private database info"},"requestId":"previous-hop"}`), nil
	}, 0)
	w := request(handler, "GET", "/api/users/user-1", "", "Bearer token")
	if w.Code != 404 || !strings.Contains(w.Body.String(), "NOT_FOUND") || !strings.Contains(w.Body.String(), "gateway-test-1") || strings.Contains(w.Body.String(), "private") || strings.Contains(w.Body.String(), "previous-hop") {
		t.Fatalf("domain error propagation mismatch: %d %s", w.Code, w.Body.String())
	}
}

func TestCallerCancellationReachesOutboundRequest(t *testing.T) {
	started := make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	handler := makeHandler(t, func(r *http.Request) (*http.Response, error) {
		close(started)
		<-r.Context().Done()
		return nil, r.Context().Err()
	}, 0)
	r := httptest.NewRequest("GET", "/api/users/user-1", nil).WithContext(ctx)
	r.Header.Set("Authorization", "Bearer token")
	w := httptest.NewRecorder()
	done := make(chan struct{})
	go func() {
		handler.ServeHTTP(w, r)
		close(done)
	}()
	select {
	case <-started:
	case <-time.After(time.Second):
		t.Fatal("downstream did not start")
	}
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("caller cancellation did not stop downstream work")
	}
}

func TestUnsupportedRoutesAndMethodsUseCommonErrors(t *testing.T) {
	handler := makeHandler(t, func(*http.Request) (*http.Response, error) {
		t.Fatal("unsupported route reached a dependency")
		return nil, nil
	}, 0)
	for _, tc := range []struct {
		method, path string
		expected     int
	}{
		{"GET", "/api/login", 405},
		{"POST", "/api/users/user-1", 405},
		{"GET", "/api/missing", 404},
	} {
		w := request(handler, tc.method, tc.path, "", "")
		if w.Code != tc.expected || w.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("route %s %s returned %d %s", tc.method, tc.path, w.Code, w.Body.String())
		}
	}
}
