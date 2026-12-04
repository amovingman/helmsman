package notifications

import (
	"crypto/rand"
	"net/http"
	"sync"

	"helmsman/internal/httpapi"
)

type notificationRequest struct {
	OrderID string `json:"orderId"`
	UserID  string `json:"userId"`
}

type notification struct {
	ID        string `json:"id"`
	OrderID   string `json:"orderId"`
	Status    string `json:"status"`
	Simulated bool   `json:"simulated"`
}

type intent struct {
	request notificationRequest
	result  notification
	failed  bool
}

type notifications struct {
	mu      sync.Mutex
	fail    bool
	intents map[string]intent
}

// New accepts simulated notifications only. Intent records remain local to this
// process and disappear on restart; no external message provider is invoked.
func New(fail bool) http.Handler {
	app := &notifications{fail: fail, intents: make(map[string]intent)}
	router := httpapi.NewRouter()
	router.HandleFunc("POST /notifications", app.accept)
	return router
}

func (app *notifications) accept(w http.ResponseWriter, r *http.Request) {
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || !httpapi.ValidID(keys[0]) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "One valid Idempotency-Key is required")
		return
	}
	var input notificationRequest
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	if !httpapi.ValidID(input.OrderID) || !httpapi.ValidID(input.UserID) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Valid orderId and userId are required")
		return
	}
	app.mu.Lock()
	if existing, ok := app.intents[keys[0]]; ok {
		app.mu.Unlock()
		if existing.request != input {
			httpapi.Error(w, r, 409, "CONFLICT", "Idempotency key was reused with different input")
			return
		}
		writeIntent(w, r, existing)
		return
	}
	value := intent{request: input, failed: app.fail}
	if !value.failed {
		value.result = notification{ID: "notification-" + rand.Text(), OrderID: input.OrderID, Status: "ACCEPTED", Simulated: true}
	}
	app.intents[keys[0]] = value
	app.mu.Unlock()
	writeIntent(w, r, value)
}

func writeIntent(w http.ResponseWriter, r *http.Request, value intent) {
	if value.failed {
		httpapi.Error(w, r, 503, "NOTIFICATION_UNAVAILABLE", "Simulated notification service is unavailable")
		return
	}
	httpapi.JSON(w, 202, value.result)
}
