package httpapi

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"regexp"
	"time"
)

const MaxBodyBytes = 1 << 20

type requestIDKey struct{}

var identifier = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)

func ValidID(value string) bool { return identifier.MatchString(value) }

func RequestID(ctx context.Context) string {
	value, _ := ctx.Value(requestIDKey{}).(string)
	return value
}

func WithRequestID(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.Header.Get("X-Request-ID")
		if !ValidID(id) {
			data := make([]byte, 16)
			_, _ = rand.Read(data)
			id = hex.EncodeToString(data)
		}
		w.Header().Set("X-Request-ID", id)
		r.Header.Set("X-Request-ID", id)
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), requestIDKey{}, id)))
	})
}

func JSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}

func Error(w http.ResponseWriter, r *http.Request, status int, code, message string) {
	if r.Body != nil && r.Body != http.NoBody {
		// Early auth/key failures may leave an incomplete body unread. Avoid
		// net/http draining it while writing the error or closing the request.
		w.Header().Set("Connection", "close")
		_ = http.NewResponseController(w).SetReadDeadline(time.Now())
	}
	JSON(w, status, map[string]any{
		"error":     map[string]string{"code": code, "message": message},
		"requestId": RequestID(r.Context()),
	})
}

// DecodeJSON accepts exactly one object and rejects unknown fields before a
// handler performs domain validation. MaxBytesReader enforces the byte limit.
func DecodeJSON(w http.ResponseWriter, r *http.Request, target any) bool {
	deadline, hasDeadline := r.Context().Deadline()
	controller := http.NewResponseController(w)
	if hasDeadline {
		// ResponseController follows instrumentation wrappers through Unwrap.
		// In-memory test recorders may not support connection deadlines.
		_ = controller.SetReadDeadline(deadline)
		defer func() { _ = controller.SetReadDeadline(time.Time{}) }()
	}
	contentType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil || contentType != "application/json" {
		// An unread body must not make net/http delay this rejection while it
		// drains a client that has stopped sending. Discard this connection.
		w.Header().Set("Connection", "close")
		_ = controller.SetReadDeadline(time.Now())
		Error(w, r, 400, "INVALID_REQUEST", "Content-Type must be application/json")
		return false
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, MaxBodyBytes))
	if err != nil {
		_ = r.Body.Close()
		if hasDeadline && !time.Now().Before(deadline) {
			w.Header().Set("Connection", "close")
			Error(w, r, 504, "GATEWAY_TIMEOUT", "Request deadline exceeded")
			return false
		}
		var limit *http.MaxBytesError
		if errors.As(err, &limit) {
			Error(w, r, 413, "BODY_TOO_LARGE", "Request body exceeds 1 MiB")
		} else {
			Error(w, r, 400, "INVALID_REQUEST", "Unable to read request body")
		}
		return false
	}
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		Error(w, r, 400, "INVALID_REQUEST", "Request body must be a JSON object")
		return false
	}
	decoder := json.NewDecoder(bytes.NewReader(trimmed))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		Error(w, r, 400, "INVALID_REQUEST", "Invalid request body")
		return false
	}
	var extra any
	if decoder.Decode(&extra) != io.EOF {
		Error(w, r, 400, "INVALID_REQUEST", "Request body must contain one JSON object")
		return false
	}
	return true
}
