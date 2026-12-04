package auth

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"helmsman/internal/httpapi"
)

const tokenLifetime = 900

type credentials struct {
	Username string `json:"username"`
	Password string `json:"password"`
}

type claims struct {
	Subject   string `json:"sub"`
	ExpiresAt int64  `json:"exp"`
}

type handler struct {
	key            []byte
	passwordDigest [sha256.Size]byte
	now            func() time.Time
}

func New(signingKey, password string) (http.Handler, error) {
	return NewWithClock(signingKey, password, time.Now)
}

// NewWithClock keeps expiration tests independent of wall-clock delays.
func NewWithClock(signingKey, password string, now func() time.Time) (http.Handler, error) {
	if len(signingKey) < 32 {
		return nil, fmt.Errorf("AUTH_SIGNING_KEY must contain at least 32 bytes")
	}
	if password == "" {
		return nil, fmt.Errorf("DEMO_PASSWORD must be nonempty")
	}
	if now == nil {
		return nil, fmt.Errorf("auth clock must not be nil")
	}
	auth := &handler{key: []byte(signingKey), passwordDigest: sha256.Sum256([]byte(password)), now: now}
	router := httpapi.NewRouter()
	router.HandleFunc("POST /login", auth.login)
	router.HandleFunc("POST /verify", auth.verify)
	return router, nil
}

func (auth *handler) login(w http.ResponseWriter, r *http.Request) {
	var input credentials
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	if input.Username == "" || input.Password == "" {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Username and password are required")
		return
	}
	passwordDigest := sha256.Sum256([]byte(input.Password))
	validUser := subtle.ConstantTimeCompare([]byte(input.Username), []byte("demo"))
	validPassword := subtle.ConstantTimeCompare(passwordDigest[:], auth.passwordDigest[:])
	if validUser&validPassword != 1 {
		httpapi.Error(w, r, 401, "UNAUTHORIZED", "Invalid credentials")
		return
	}
	payload, _ := json.Marshal(claims{Subject: "user-1", ExpiresAt: auth.now().Unix() + tokenLifetime})
	part := "v1." + base64.RawURLEncoding.EncodeToString(payload)
	mac := hmac.New(sha256.New, auth.key)
	_, _ = mac.Write([]byte(part))
	token := part + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
	httpapi.JSON(w, 200, struct {
		Token     string `json:"token"`
		TokenType string `json:"tokenType"`
		ExpiresIn int    `json:"expiresIn"`
	}{Token: token, TokenType: "Bearer", ExpiresIn: tokenLifetime})
}

func (auth *handler) verify(w http.ResponseWriter, r *http.Request) {
	var input struct {
		Token string `json:"token"`
	}
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	if input.Token == "" {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Token is required")
		return
	}
	value, ok := auth.verifyToken(input.Token)
	if !ok {
		httpapi.Error(w, r, 401, "UNAUTHORIZED", "Invalid or expired token")
		return
	}
	httpapi.JSON(w, 200, struct {
		UserID    string `json:"userId"`
		ExpiresAt int64  `json:"expiresAt"`
	}{UserID: value.Subject, ExpiresAt: value.ExpiresAt})
}

func (auth *handler) verifyToken(token string) (claims, bool) {
	parts := strings.Split(token, ".")
	if len(parts) != 3 || parts[0] != "v1" {
		return claims{}, false
	}
	signature, err := decodePart(parts[2])
	if err != nil || len(signature) != sha256.Size {
		return claims{}, false
	}
	mac := hmac.New(sha256.New, auth.key)
	_, _ = mac.Write([]byte(parts[0] + "." + parts[1]))
	// https://pkg.go.dev/crypto/hmac#Equal: compare authentication codes without leaking timing.
	if !hmac.Equal(signature, mac.Sum(nil)) {
		return claims{}, false
	}
	payload, err := decodePart(parts[1])
	if err != nil {
		return claims{}, false
	}
	var value claims
	decoder := json.NewDecoder(bytes.NewReader(payload))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&value); err != nil {
		return claims{}, false
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return claims{}, false
	}
	if value.Subject != "user-1" || value.ExpiresAt <= auth.now().Unix() {
		return claims{}, false
	}
	return value, true
}

func decodePart(value string) ([]byte, error) {
	decoded, err := base64.RawURLEncoding.Strict().DecodeString(value)
	// Strict decoding still ignores line breaks; require canonical unpadded encoding too.
	if err != nil || base64.RawURLEncoding.EncodeToString(decoded) != value {
		return nil, fmt.Errorf("invalid token encoding")
	}
	return decoded, nil
}
