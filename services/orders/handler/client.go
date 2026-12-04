package orders

import (
	"bytes"
	"context"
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
	InventoryURL     string
	NotificationsURL string
	Timeout          time.Duration
	Client           *http.Client
}

func configured(cfg Config) (*handler, error) {
	inventoryURL, err := baseURL(cfg.InventoryURL, "InventoryURL")
	if err != nil {
		return nil, err
	}
	notificationsURL, err := baseURL(cfg.NotificationsURL, "NotificationsURL")
	if err != nil {
		return nil, err
	}
	if cfg.Timeout == 0 {
		cfg.Timeout = 2 * time.Second
	}
	if cfg.Timeout < 0 || cfg.Timeout > 5*time.Second {
		return nil, errors.New("orders timeout must be positive and at most 5s")
	}
	client := http.Client{}
	if cfg.Client != nil {
		client = *cfg.Client
	}
	if client.Timeout <= 0 || client.Timeout > cfg.Timeout {
		client.Timeout = cfg.Timeout
	}
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	client.Jar = nil
	return &handler{inventoryURL: inventoryURL, notificationsURL: notificationsURL, timeout: cfg.Timeout, client: &client}, nil
}

func baseURL(raw, name string) (string, error) {
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.ForceQuery || strings.Contains(raw, "#") || (u.EscapedPath() != "" && u.EscapedPath() != "/") {
		return "", fmt.Errorf("%s must be an absolute HTTP(S) URL without credentials, path, query, or fragment", name)
	}
	return strings.TrimSuffix(u.String(), "/"), nil
}

func (app *handler) reserve(ctx context.Context, incoming *http.Request, key string, input orderInput) (*outcome, bool) {
	status, body, failure := app.call(ctx, incoming, app.inventoryURL+"/reservations", key, struct {
		SKU      string `json:"sku"`
		Quantity int    `json:"quantity"`
	}{input.SKU, input.Quantity})
	if failure != nil {
		return failure, false
	}
	if status == 201 {
		var reservation struct {
			ID       string `json:"id"`
			SKU      string `json:"sku"`
			Quantity int    `json:"quantity"`
		}
		if decode(body, &reservation) != nil || !httpapi.ValidID(reservation.ID) || reservation.SKU != input.SKU || reservation.Quantity != input.Quantity {
			return badGateway(), false
		}
		return nil, false
	}
	var failureBody struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
		RequestID string `json:"requestId"`
	}
	if decode(body, &failureBody) != nil || failureBody.Error.Message == "" || !httpapi.ValidID(failureBody.RequestID) {
		return badGateway(), false
	}
	switch {
	case status == 404 && failureBody.Error.Code == "NOT_FOUND":
		return &outcome{status: 404, code: "NOT_FOUND", message: "Inventory item not found"}, true
	case status == 409 && failureBody.Error.Code == "CONFLICT":
		return &outcome{status: 409, code: "CONFLICT", message: "Inventory reservation conflicts with available stock or intent"}, true
	case status == 409 && failureBody.Error.Code == "IN_PROGRESS":
		return &outcome{status: 409, code: "IN_PROGRESS", message: "Inventory reservation is in progress"}, false
	default:
		return badGateway(), false
	}
}

func (app *handler) notify(ctx context.Context, incoming *http.Request, key string, order Order) bool {
	status, body, failure := app.call(ctx, incoming, app.notificationsURL+"/notifications", key, struct {
		OrderID string `json:"orderId"`
		UserID  string `json:"userId"`
	}{order.ID, order.UserID})
	if failure != nil || status != 202 {
		return false
	}
	var notification struct {
		ID        string `json:"id"`
		OrderID   string `json:"orderId"`
		Status    string `json:"status"`
		Simulated bool   `json:"simulated"`
	}
	return decode(body, &notification) == nil && httpapi.ValidID(notification.ID) && notification.OrderID == order.ID && notification.Status == "ACCEPTED" && notification.Simulated
}

// Each write is a single bounded exchange. Clearing GetBody prevents Go's
// Transport from automatically replaying POSTs marked with an idempotency key.
// Source: https://pkg.go.dev/net/http#Transport
func (app *handler) call(ctx context.Context, incoming *http.Request, endpoint, key string, input any) (int, []byte, *outcome) {
	ctx, cancel := context.WithTimeout(ctx, app.timeout)
	defer cancel()
	payload, err := json.Marshal(input)
	if err != nil {
		return 0, nil, badGateway()
	}
	r, err := http.NewRequestWithContext(ctx, "POST", endpoint, bytes.NewReader(payload))
	if err != nil {
		return 0, nil, badGateway()
	}
	r.GetBody = nil
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Request-ID", httpapi.RequestID(incoming.Context()))
	r.Header.Set("Idempotency-Key", key)
	response, err := app.client.Do(r)
	if err != nil {
		return 0, nil, dependencyFailure(err)
	}
	defer response.Body.Close()
	mediaType, _, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || mediaType != "application/json" {
		return 0, nil, badGateway()
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, httpapi.MaxBodyBytes+1))
	if err != nil {
		return 0, nil, dependencyFailure(err)
	}
	if len(body) > httpapi.MaxBodyBytes {
		return 0, nil, badGateway()
	}
	return response.StatusCode, body, nil
}

func decode(body []byte, target any) error {
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) == 0 || trimmed[0] != '{' {
		return errors.New("expected one object")
	}
	decoder := json.NewDecoder(bytes.NewReader(trimmed))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	if decoder.Decode(new(any)) != io.EOF {
		return errors.New("expected one object")
	}
	return nil
}

func badGateway() *outcome {
	return &outcome{status: 502, code: "BAD_GATEWAY", message: "Dependency response is unavailable or invalid"}
}

func dependencyFailure(err error) *outcome {
	var networkError net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &networkError) && networkError.Timeout()) {
		return &outcome{status: 504, code: "GATEWAY_TIMEOUT", message: "Dependency deadline exceeded"}
	}
	return badGateway()
}
