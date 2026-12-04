package auth

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"helmsman/internal/httpapi"
)

// These synthetic credentials are used only by in-process tests.
const testKey = "synthetic-test-signing-key-32-bytes-minimum"
const testPassword = "synthetic-local-password"

func serve(t *testing.T, handler http.Handler, method, path, body, contentType string) *httptest.ResponseRecorder {
	t.Helper()
	request := httptest.NewRequest(method, path, strings.NewReader(body))
	request.Header.Set("X-Request-ID", "auth-test-1")
	if contentType != "" {
		request.Header.Set("Content-Type", contentType)
	}
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, request)
	return response
}

func newTestHandler(t *testing.T, now func() time.Time) http.Handler {
	t.Helper()
	handler, err := NewWithClock(testKey, testPassword, now)
	if err != nil {
		t.Fatal(err)
	}
	return httpapi.WithRequestID(handler)
}

func readCode(t *testing.T, response *httptest.ResponseRecorder) string {
	t.Helper()
	var result struct {
		Error     struct{ Code string } `json:"error"`
		RequestID string                `json:"requestId"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &result); err != nil {
		t.Fatalf("response is not JSON: %v: %s", err, response.Body.String())
	}
	if result.RequestID != "auth-test-1" || response.Header().Get("X-Request-ID") != result.RequestID {
		t.Fatal("error response lost the request ID")
	}
	return result.Error.Code
}

func TestConfigurationRequiresExplicitCredentials(t *testing.T) {
	for _, tc := range []struct{ key, password string }{
		{"", testPassword}, {"short", testPassword}, {strings.Repeat("k", 31), testPassword}, {testKey, ""},
	} {
		if _, err := New(tc.key, tc.password); err == nil {
			t.Fatal("invalid auth configuration accepted")
		}
	}
	if _, err := NewWithClock(testKey, testPassword, nil); err == nil {
		t.Fatal("nil clock accepted")
	}
}

func TestLoginIssuesTokenThatVerifiesAndExpires(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	handler := newTestHandler(t, func() time.Time { return now })
	response := serve(t, handler, "POST", "/login", `{"username":"demo","password":"`+testPassword+`"}`, "application/json")
	if response.Code != http.StatusOK {
		t.Fatalf("login status=%d: %s", response.Code, response.Body.String())
	}
	var login struct {
		Token     string `json:"token"`
		TokenType string `json:"tokenType"`
		ExpiresIn int    `json:"expiresIn"`
	}
	if err := json.Unmarshal(response.Body.Bytes(), &login); err != nil {
		t.Fatal(err)
	}
	if login.TokenType != "Bearer" || login.ExpiresIn != 900 || len(strings.Split(login.Token, ".")) != 3 {
		t.Fatalf("invalid login response: tokenType=%s expiresIn=%d", login.TokenType, login.ExpiresIn)
	}
	requestBody, _ := json.Marshal(map[string]string{"token": login.Token})
	verified := serve(t, handler, "POST", "/verify", string(requestBody), "application/json")
	var claims struct {
		UserID    string `json:"userId"`
		ExpiresAt int64  `json:"expiresAt"`
	}
	if err := json.Unmarshal(verified.Body.Bytes(), &claims); err != nil {
		t.Fatal(err)
	}
	if verified.Code != 200 || claims.UserID != "user-1" || claims.ExpiresAt != now.Unix()+900 {
		t.Fatalf("verify status=%d subject=%q expiry=%d", verified.Code, claims.UserID, claims.ExpiresAt)
	}
	now = now.Add(900 * time.Second)
	expired := serve(t, handler, "POST", "/verify", string(requestBody), "application/json")
	if expired.Code != 401 || readCode(t, expired) != "UNAUTHORIZED" {
		t.Fatalf("expired token status=%d", expired.Code)
	}
}

func TestLoginRejectsIncorrectCredentialsWithoutTrimming(t *testing.T) {
	handler := newTestHandler(t, time.Now)
	for _, body := range []string{
		`{"username":"someone","password":"` + testPassword + `"}`,
		`{"username":"demo","password":"wrong"}`,
		`{"username":"demo","password":" ` + testPassword + ` "}`,
	} {
		response := serve(t, handler, "POST", "/login", body, "application/json")
		if response.Code != 401 || readCode(t, response) != "UNAUTHORIZED" {
			t.Fatalf("incorrect credentials status=%d", response.Code)
		}
		if strings.Contains(response.Body.String(), testPassword) {
			t.Fatal("response leaked a password")
		}
	}
}

func TestAuthRejectsMalformedRequests(t *testing.T) {
	handler := newTestHandler(t, time.Now)
	for _, tc := range []struct{ name, path, body, contentType string }{
		{"missing password", "/login", `{"username":"demo"}`, "application/json"},
		{"missing username", "/login", `{"password":"x"}`, "application/json"},
		{"wrong type", "/login", `{"username":12,"password":"x"}`, "application/json"},
		{"unknown field", "/login", `{"username":"demo","password":"x","admin":true}`, "application/json"},
		{"trailing object", "/login", `{"username":"demo","password":"x"} {}`, "application/json"},
		{"null body", "/login", `null`, "application/json"},
		{"array body", "/login", `[]`, "application/json"},
		{"invalid JSON", "/login", `{`, "application/json"},
		{"unsupported content type", "/login", `{"username":"demo","password":"x"}`, "text/plain"},
		{"missing content type", "/login", `{"username":"demo","password":"x"}`, ""},
		{"missing token", "/verify", `{}`, "application/json"},
		{"empty token", "/verify", `{"token":""}`, "application/json"},
		{"wrong token type", "/verify", `{"token":12}`, "application/json"},
		{"extra verify field", "/verify", `{"token":"x","sub":"user-1"}`, "application/json"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			response := serve(t, handler, "POST", tc.path, tc.body, tc.contentType)
			if response.Code != 400 || readCode(t, response) != "INVALID_REQUEST" {
				t.Fatalf("status=%d body=%s", response.Code, response.Body.String())
			}
		})
	}
	for _, path := range []string{"/login", "/verify"} {
		response := serve(t, handler, "POST", path, `{"token":"`+strings.Repeat("x", 1<<20)+`"}`, "application/json")
		if response.Code != 413 || readCode(t, response) != "BODY_TOO_LARGE" {
			t.Fatalf("oversized body status=%d", response.Code)
		}
	}
}

func signedToken(payload string) string {
	part := "v1." + base64.RawURLEncoding.EncodeToString([]byte(payload))
	mac := hmac.New(sha256.New, []byte(testKey))
	_, _ = mac.Write([]byte(part))
	return part + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func TestVerifyRejectsTamperingMalformedAndInvalidClaims(t *testing.T) {
	now := time.Unix(1_800_000_000, 0)
	handler := newTestHandler(t, func() time.Time { return now })
	valid := signedToken(`{"sub":"user-1","exp":1800000900}`)
	parts := strings.Split(valid, ".")
	for _, token := range []string{
		"not-a-token", "v1.x.y", valid + ".extra", "v2." + parts[1] + "." + parts[2],
		parts[0] + "." + parts[1] + "." + base64.RawURLEncoding.EncodeToString(make([]byte, sha256.Size)),
		signedToken(`{"sub":"user-1","exp":1800000000}`),
		signedToken(`{"sub":"someone-else","exp":1800000900}`),
		signedToken(`{"sub":"","exp":1800000900}`),
		signedToken(`{"sub":"user-1"}`),
		signedToken(`{"sub":"user-1","exp":"1800000900"}`),
		signedToken(`{"sub":"user-1","exp":1800000900,"admin":true}`),
		signedToken(`{"sub":"user-1","exp":1800000900} {}`),
	} {
		body, _ := json.Marshal(map[string]string{"token": token})
		response := serve(t, handler, "POST", "/verify", string(body), "application/json")
		if response.Code != 401 || readCode(t, response) != "UNAUTHORIZED" {
			t.Fatalf("invalid token accepted; status=%d", response.Code)
		}
	}
}

func TestAuthRoutesUseCommonJSONErrors(t *testing.T) {
	handler := newTestHandler(t, time.Now)
	response := serve(t, handler, "GET", "/login", "", "")
	if response.Code != 405 || readCode(t, response) != "METHOD_NOT_ALLOWED" || response.Header().Get("Allow") != "POST" {
		t.Fatalf("unsupported method status=%d allow=%q", response.Code, response.Header().Get("Allow"))
	}
	response = serve(t, handler, "GET", "/missing", "", "")
	if response.Code != 404 || readCode(t, response) != "NOT_FOUND" {
		t.Fatalf("unknown route status=%d", response.Code)
	}
}
