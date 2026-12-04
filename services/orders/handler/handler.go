// Package orders implements process-local order intents for deployment fixtures.
package orders

import (
	"context"
	"crypto/rand"
	"net/http"
	"sync"
	"time"

	"helmsman/internal/httpapi"
)

type Order struct {
	ID                 string `json:"id"`
	UserID             string `json:"userId"`
	SKU                string `json:"sku"`
	Quantity           int    `json:"quantity"`
	Status             string `json:"status"`
	NotificationStatus string `json:"notificationStatus"`
}

type orderInput struct {
	UserID   string `json:"userId"`
	SKU      string `json:"sku"`
	Quantity int    `json:"quantity"`
}

type outcome struct {
	status  int
	code    string
	message string
	order   *Order
}

type intent struct {
	input   orderInput
	orderID string
	busy    bool
	final   *outcome
}

type handler struct {
	inventoryURL     string
	notificationsURL string
	timeout          time.Duration
	client           *http.Client
	mu               sync.Mutex
	intents          map[string]*intent
	orders           map[string]Order
}

func New(cfg Config) (http.Handler, error) {
	app, err := configured(cfg)
	if err != nil {
		return nil, err
	}
	app.intents = make(map[string]*intent)
	app.orders = map[string]Order{
		"order-demo": {ID: "order-demo", UserID: "user-1", SKU: "widget-1", Quantity: 1, Status: "CREATED", NotificationStatus: "SENT"},
	}
	router := httpapi.NewRouter()
	router.HandleFunc("POST /orders", app.create)
	router.HandleFunc("GET /orders/{id}", app.read)
	return router, nil
}

func (app *handler) create(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	r = r.WithContext(ctx)
	var input orderInput
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	keys := r.Header.Values("Idempotency-Key")
	if !httpapi.ValidID(input.UserID) || !httpapi.ValidID(input.SKU) || input.Quantity < 1 || input.Quantity > 100 || len(keys) != 1 || !httpapi.ValidID(keys[0]) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Valid user, SKU, quantity, and one idempotency key are required")
		return
	}
	key := keys[0]
	app.mu.Lock()
	record, exists := app.intents[key]
	if exists {
		if record.input != input {
			app.mu.Unlock()
			httpapi.Error(w, r, 409, "CONFLICT", "Idempotency key was used with a different order")
			return
		}
		if record.busy {
			app.mu.Unlock()
			httpapi.Error(w, r, 409, "IN_PROGRESS", "Order intent is already in progress")
			return
		}
		if record.final != nil {
			result := *record.final
			app.mu.Unlock()
			result.write(w, r)
			return
		}
		record.busy = true
	} else {
		record = &intent{input: input, orderID: "order-" + rand.Text(), busy: true}
		app.intents[key] = record
	}
	app.mu.Unlock()

	// Claim the intent before the first external effect. An unknown reservation
	// outcome retains this record; a same-key retry must resolve that same intent.
	if failure, definitive := app.reserve(ctx, r, key, input); failure != nil {
		app.mu.Lock()
		record.busy = false
		if definitive {
			record.final = failure
		}
		app.mu.Unlock()
		failure.write(w, r)
		return
	}
	order := Order{ID: record.orderID, UserID: input.UserID, SKU: input.SKU, Quantity: input.Quantity, Status: "CREATED", NotificationStatus: "SENT"}
	if !app.notify(ctx, r, key, order) {
		order.NotificationStatus = "FAILED"
	}
	result := &outcome{status: 201, order: &order}
	app.mu.Lock()
	app.orders[order.ID] = order
	record.final = result
	record.busy = false
	app.mu.Unlock()
	result.write(w, r)
}

func (app *handler) read(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if !httpapi.ValidID(id) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Invalid order identifier")
		return
	}
	app.mu.Lock()
	order, exists := app.orders[id]
	app.mu.Unlock()
	if !exists {
		httpapi.Error(w, r, 404, "NOT_FOUND", "Order not found")
		return
	}
	httpapi.JSON(w, 200, order)
}

func (result *outcome) write(w http.ResponseWriter, r *http.Request) {
	if result.order != nil {
		httpapi.JSON(w, result.status, result.order)
		return
	}
	httpapi.Error(w, r, result.status, result.code, result.message)
}
