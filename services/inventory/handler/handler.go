package inventory

import (
	"crypto/rand"
	"net/http"
	"sync"

	"helmsman/internal/httpapi"
)

type reservationRequest struct {
	SKU      string `json:"sku"`
	Quantity int    `json:"quantity"`
}

type reservation struct {
	ID       string `json:"id"`
	SKU      string `json:"sku"`
	Quantity int    `json:"quantity"`
}

type intent struct {
	request reservationRequest
	result  reservation
	status  int
	code    string
	message string
}

type inventory struct {
	mu       sync.Mutex
	quantity int
	intents  map[string]intent
}

// New owns one process's fixture stock and intent records. The state resets on
// restart and is not shared with other inventory replicas.
func New() http.Handler {
	app := &inventory{quantity: 1000, intents: make(map[string]intent)}
	router := httpapi.NewRouter()
	router.HandleFunc("GET /inventory/{sku}", app.lookup)
	router.HandleFunc("POST /reservations", app.reserve)
	return router
}

func (app *inventory) lookup(w http.ResponseWriter, r *http.Request) {
	sku := r.PathValue("sku")
	if !httpapi.ValidID(sku) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Invalid SKU")
		return
	}
	if sku != "widget-1" {
		httpapi.Error(w, r, 404, "NOT_FOUND", "SKU not found")
		return
	}
	app.mu.Lock()
	quantity := app.quantity
	app.mu.Unlock()
	httpapi.JSON(w, 200, struct {
		SKU      string `json:"sku"`
		Quantity int    `json:"quantity"`
	}{SKU: sku, Quantity: quantity})
}

func (app *inventory) reserve(w http.ResponseWriter, r *http.Request) {
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || !httpapi.ValidID(keys[0]) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "One valid Idempotency-Key is required")
		return
	}
	var input reservationRequest
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	if !httpapi.ValidID(input.SKU) || input.Quantity < 1 || input.Quantity > 100 {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "A valid SKU and quantity from 1 through 100 are required")
		return
	}

	// Checking the intent, checking stock, decrementing, and recording the
	// result linearize under one lock; a retry cannot perform the effect twice.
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
	value := intent{request: input}
	switch {
	case input.SKU != "widget-1":
		value.status, value.code, value.message = 404, "NOT_FOUND", "SKU not found"
	case app.quantity < input.Quantity:
		value.status, value.code, value.message = 409, "CONFLICT", "Insufficient stock"
	default:
		value.status = 201
		value.result = reservation{ID: "reservation-" + rand.Text(), SKU: input.SKU, Quantity: input.Quantity}
		app.quantity -= input.Quantity
	}
	app.intents[keys[0]] = value
	app.mu.Unlock()
	writeIntent(w, r, value)
}

func writeIntent(w http.ResponseWriter, r *http.Request, value intent) {
	if value.code != "" {
		httpapi.Error(w, r, value.status, value.code, value.message)
		return
	}
	httpapi.JSON(w, value.status, value.result)
}
