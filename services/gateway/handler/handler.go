// Package gateway implements the public fixture API and its downstream boundary.
package gateway

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"helmsman/internal/httpapi"
)

type Config struct {
	AuthURL   string
	UsersURL  string
	OrdersURL string
	Timeout   time.Duration
	Client    *http.Client
}

type gateway struct {
	authURL   string
	usersURL  string
	ordersURL string
	timeout   time.Duration
	client    *http.Client
}

type credentials struct {
	Username string `json:"username"`
	Password string `json:"password"`
}

type loginResponse struct {
	Token     string `json:"token"`
	TokenType string `json:"tokenType"`
	ExpiresIn int64  `json:"expiresIn"`
}

type identity struct {
	UserID    string `json:"userId"`
	ExpiresAt int64  `json:"expiresAt"`
}

type user struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}

type apiError struct {
	status  int
	code    string
	message string
}

func (err *apiError) Error() string { return err.message }

func New(cfg Config) (http.Handler, error) {
	authURL, err := baseURL(cfg.AuthURL, "AuthURL")
	if err != nil {
		return nil, err
	}
	usersURL, err := baseURL(cfg.UsersURL, "UsersURL")
	if err != nil {
		return nil, err
	}
	if cfg.OrdersURL == "" {
		cfg.OrdersURL = "http://127.0.0.1:8083"
	}
	ordersURL, err := baseURL(cfg.OrdersURL, "OrdersURL")
	if err != nil {
		return nil, err
	}
	if cfg.Timeout == 0 {
		cfg.Timeout = 2 * time.Second
	}
	if cfg.Timeout < 0 || cfg.Timeout > 5*time.Second {
		return nil, errors.New("gateway timeout must be positive and at most 5s")
	}
	client := http.Client{}
	if cfg.Client != nil {
		client = *cfg.Client
	}
	if client.Transport == nil {
		client.Transport = gatewayDefaultTransport()
	}
	if client.Timeout <= 0 || client.Timeout > cfg.Timeout {
		client.Timeout = cfg.Timeout
	}
	// Never forward a login body or token through a dependency redirect.
	// Source: https://pkg.go.dev/net/http#Client
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	client.Jar = nil
	app := &gateway{authURL: authURL, usersURL: usersURL, ordersURL: ordersURL, timeout: cfg.Timeout, client: &client}
	router := httpapi.NewRouter()
	router.HandleFunc("POST /api/login", app.login)
	router.HandleFunc("GET /api/users/{id}", bodylessRead(app.readUser))
	router.HandleFunc("POST /api/orders", app.createOrder)
	router.HandleFunc("GET /api/orders/{id}", bodylessRead(app.readOrder))
	return router, nil
}

func bodylessRead(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.ContentLength != 0 || len(r.TransferEncoding) != 0 {
			// Error closes the connection and stops reads so net/http cannot
			// delay the response while draining an unused, unfinished body.
			httpapi.Error(w, r, http.StatusBadRequest, "INVALID_REQUEST", "Public read requests must not contain a body")
			return
		}
		next(w, r)
	}
}

func baseURL(raw, name string) (string, error) {
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || strings.Contains(raw, "#") || (u.EscapedPath() != "" && u.EscapedPath() != "/") {
		return "", fmt.Errorf("%s must be an absolute HTTP(S) URL without credentials, path, query, or fragment", name)
	}
	return strings.TrimSuffix(u.String(), "/"), nil
}

func (app *gateway) login(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	r = r.WithContext(ctx)
	var input credentials
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	if input.Username == "" || input.Password == "" {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Username and password are required")
		return
	}
	body, err := app.call(ctx, r, "POST", app.authURL+"/login", input, map[int]string{400: "INVALID_REQUEST", 401: "UNAUTHORIZED"})
	if err != nil {
		writeError(w, r, err)
		return
	}
	var result loginResponse
	if decode(body, &result) != nil || !validLogin(result) {
		writeError(w, r, badGateway())
		return
	}
	httpapi.JSON(w, http.StatusOK, result)
}

func validLogin(value loginResponse) bool {
	parts := strings.Split(value.Token, ".")
	if value.TokenType != "Bearer" || value.ExpiresIn != 900 || len(parts) != 3 || parts[0] != "v1" {
		return false
	}
	payload, validPayload := canonicalTokenPart(parts[1])
	signature, validSignature := canonicalTokenPart(parts[2])
	if !validPayload || !validSignature || len(signature) != sha256.Size {
		return false
	}
	var claims struct {
		Subject   string `json:"sub"`
		ExpiresAt int64  `json:"exp"`
	}
	// This validates the auth response's framing and claims only. Auth owns the
	// signing key and verifies the MAC when a protected request uses the token.
	return decode(payload, &claims) == nil && claims.Subject == "user-1" && claims.ExpiresAt > time.Now().Unix()
}

func canonicalTokenPart(value string) ([]byte, bool) {
	decoded, err := base64.RawURLEncoding.Strict().DecodeString(value)
	return decoded, err == nil && base64.RawURLEncoding.EncodeToString(decoded) == value
}

func (app *gateway) readUser(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	headers := r.Header.Values("Authorization")
	var bearer []string
	if len(headers) == 1 {
		bearer = strings.Fields(headers[0])
	}
	if len(bearer) != 2 || !strings.EqualFold(bearer[0], "Bearer") {
		httpapi.Error(w, r, 401, "UNAUTHORIZED", "A valid bearer token is required")
		return
	}
	id := r.PathValue("id")
	if !httpapi.ValidID(id) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Invalid user identifier")
		return
	}
	body, err := app.call(ctx, r, "POST", app.authURL+"/verify", struct {
		Token string `json:"token"`
	}{bearer[1]}, map[int]string{401: "UNAUTHORIZED"})
	if err != nil {
		writeError(w, r, err)
		return
	}
	var verified identity
	if decode(body, &verified) != nil || !httpapi.ValidID(verified.UserID) || verified.ExpiresAt <= time.Now().Unix() {
		writeError(w, r, badGateway())
		return
	}
	if id != verified.UserID {
		httpapi.Error(w, r, 403, "FORBIDDEN", "Access to this user is forbidden")
		return
	}
	body, err = app.call(ctx, r, "GET", app.usersURL+"/users/"+url.PathEscape(id), nil, map[int]string{404: "NOT_FOUND"})
	if err != nil {
		writeError(w, r, err)
		return
	}
	var result user
	if decode(body, &result) != nil || result.ID != id || result.Name == "" {
		writeError(w, r, badGateway())
		return
	}
	httpapi.JSON(w, http.StatusOK, result)
}

// call bounds every outbound exchange, propagating the inbound cancellation and
// request ID. It forwards no caller credentials or identity headers.
// Source: https://pkg.go.dev/net/http#NewRequestWithContext
func (app *gateway) call(ctx context.Context, incoming *http.Request, method, endpoint string, input any, allowedErrors map[int]string) ([]byte, error) {
	allowed := make(map[int][]string, len(allowedErrors))
	for status, code := range allowedErrors {
		allowed[status] = []string{code}
	}
	return app.exchange(ctx, incoming, method, endpoint, input, http.StatusOK, "", allowed)
}

func (app *gateway) exchange(ctx context.Context, incoming *http.Request, method, endpoint string, input any, successStatus int, intentKey string, allowedErrors map[int][]string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, app.timeout)
	defer cancel()
	var payload io.Reader
	if input != nil {
		data, err := json.Marshal(input)
		if err != nil {
			return nil, badGateway()
		}
		payload = bytes.NewReader(data)
	}
	r, err := http.NewRequestWithContext(ctx, method, endpoint, payload)
	if err != nil {
		return nil, badGateway()
	}
	r.Header.Set("X-Request-ID", httpapi.RequestID(incoming.Context()))
	if intentKey != "" {
		r.Header.Set("Idempotency-Key", intentKey)
	}
	// A key makes POST look replayable to net/http.Transport. Preserve intent
	// keys while disabling automatic body replay for every write request.
	if method != http.MethodGet && method != http.MethodHead {
		r.GetBody = nil
	}
	if payload != nil {
		r.Header.Set("Content-Type", "application/json")
	}
	response, err := app.client.Do(r)
	if err != nil {
		return nil, dependencyError(err)
	}
	defer response.Body.Close()
	mediaType, _, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || mediaType != "application/json" {
		return nil, badGateway()
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, (1<<20)+1))
	if err != nil {
		return nil, dependencyError(err)
	}
	if len(body) > 1<<20 {
		return nil, badGateway()
	}
	if response.StatusCode == successStatus {
		return body, nil
	}
	codes, allowed := allowedErrors[response.StatusCode]
	var upstream struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
		RequestID string `json:"requestId"`
	}
	if !allowed || decode(body, &upstream) != nil || !containsCode(codes, upstream.Error.Code) || upstream.Error.Message == "" || !httpapi.ValidID(upstream.RequestID) {
		return nil, badGateway()
	}
	code := upstream.Error.Code
	message := map[string]string{
		"UNAUTHORIZED": "Credentials or token are invalid", "INVALID_REQUEST": "Request is invalid",
		"FORBIDDEN": "Access is forbidden", "NOT_FOUND": "Resource not found", "CONFLICT": "Intent conflicts with an existing request or available stock",
		"IN_PROGRESS": "Intent is already in progress", "BAD_GATEWAY": "Dependency response is unavailable or invalid", "GATEWAY_TIMEOUT": "Dependency deadline exceeded",
	}[code]
	return nil, &apiError{status: response.StatusCode, code: code, message: message}
}

func containsCode(codes []string, wanted string) bool {
	for _, code := range codes {
		if code == wanted {
			return true
		}
	}
	return false
}

func decode(data []byte, output any) error {
	trimmed := bytes.TrimSpace(data)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return errors.New("expected one JSON object")
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(output); err != nil {
		return err
	}
	if decoder.Decode(new(any)) != io.EOF {
		return errors.New("expected one JSON object")
	}
	return nil
}

func badGateway() *apiError {
	return &apiError{status: 502, code: "BAD_GATEWAY", message: "Dependency response is unavailable or invalid"}
}

func dependencyError(err error) *apiError {
	var networkError net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &networkError) && networkError.Timeout()) {
		return &apiError{status: 504, code: "GATEWAY_TIMEOUT", message: "Dependency deadline exceeded"}
	}
	return badGateway()
}

func writeError(w http.ResponseWriter, r *http.Request, err error) {
	var failure *apiError
	if !errors.As(err, &failure) {
		failure = badGateway()
	}
	httpapi.Error(w, r, failure.status, failure.code, failure.message)
}
