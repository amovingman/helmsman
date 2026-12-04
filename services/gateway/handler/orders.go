package gateway

import (
	"context"
	"net/http"
	"net/url"
	"strings"
	"time"

	"helmsman/internal/httpapi"
)

type order struct {
	ID                 string `json:"id"`
	UserID             string `json:"userId"`
	SKU                string `json:"sku"`
	Quantity           int    `json:"quantity"`
	Status             string `json:"status"`
	NotificationStatus string `json:"notificationStatus"`
}

func validOrder(value order) bool {
	return httpapi.ValidID(value.ID) && httpapi.ValidID(value.UserID) && httpapi.ValidID(value.SKU) && value.Quantity >= 1 && value.Quantity <= 100 && value.Status == "CREATED" && (value.NotificationStatus == "SENT" || value.NotificationStatus == "FAILED")
}

func (app *gateway) verifyIdentity(ctx context.Context, r *http.Request) (identity, error) {
	headers := r.Header.Values("Authorization")
	var bearer []string
	if len(headers) == 1 {
		bearer = strings.Fields(headers[0])
	}
	if len(bearer) != 2 || !strings.EqualFold(bearer[0], "Bearer") {
		return identity{}, &apiError{status: 401, code: "UNAUTHORIZED", message: "A valid bearer token is required"}
	}
	body, err := app.call(ctx, r, "POST", app.authURL+"/verify", struct {
		Token string `json:"token"`
	}{bearer[1]}, map[int]string{401: "UNAUTHORIZED"})
	if err != nil {
		return identity{}, err
	}
	var verified identity
	if decode(body, &verified) != nil || !httpapi.ValidID(verified.UserID) || verified.ExpiresAt <= time.Now().Unix() {
		return identity{}, badGateway()
	}
	return verified, nil
}

func orderErrors() map[int][]string {
	return map[int][]string{
		400: {"INVALID_REQUEST"}, 401: {"UNAUTHORIZED"}, 403: {"FORBIDDEN"}, 404: {"NOT_FOUND"},
		409: {"CONFLICT", "IN_PROGRESS"}, 502: {"BAD_GATEWAY"}, 504: {"GATEWAY_TIMEOUT"},
	}
}

func (app *gateway) createOrder(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	r = r.WithContext(ctx)
	verified, err := app.verifyIdentity(ctx, r)
	if err != nil {
		writeError(w, r, err)
		return
	}
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || !httpapi.ValidID(keys[0]) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "A single valid Idempotency-Key is required")
		return
	}
	var input struct {
		SKU      string `json:"sku"`
		Quantity int    `json:"quantity"`
	}
	if !httpapi.DecodeJSON(w, r, &input) {
		return
	}
	if !httpapi.ValidID(input.SKU) || input.Quantity < 1 || input.Quantity > 100 {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "A valid SKU and quantity from 1 through 100 are required")
		return
	}
	internal := struct {
		UserID   string `json:"userId"`
		SKU      string `json:"sku"`
		Quantity int    `json:"quantity"`
	}{verified.UserID, input.SKU, input.Quantity}
	body, err := app.exchange(ctx, r, "POST", app.ordersURL+"/orders", internal, 201, keys[0], orderErrors())
	if err != nil {
		writeError(w, r, err)
		return
	}
	var result order
	if decode(body, &result) != nil || !validOrder(result) || result.UserID != verified.UserID || result.SKU != input.SKU || result.Quantity != input.Quantity {
		writeError(w, r, badGateway())
		return
	}
	httpapi.JSON(w, 201, result)
}

func (app *gateway) readOrder(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()
	r = r.WithContext(ctx)
	verified, err := app.verifyIdentity(ctx, r)
	if err != nil {
		writeError(w, r, err)
		return
	}
	id := r.PathValue("id")
	if !httpapi.ValidID(id) {
		httpapi.Error(w, r, 400, "INVALID_REQUEST", "Invalid order identifier")
		return
	}
	body, err := app.exchange(ctx, r, "GET", app.ordersURL+"/orders/"+url.PathEscape(id), nil, 200, "", orderErrors())
	if err != nil {
		writeError(w, r, err)
		return
	}
	var result order
	if decode(body, &result) != nil || !validOrder(result) || result.ID != id {
		writeError(w, r, badGateway())
		return
	}
	if result.UserID != verified.UserID {
		httpapi.Error(w, r, 403, "FORBIDDEN", "Access to this order is forbidden")
		return
	}
	httpapi.JSON(w, 200, result)
}
