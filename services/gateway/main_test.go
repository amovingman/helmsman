package main

import (
	"testing"
	"time"
)

func TestGatewayDependencyConfiguration(t *testing.T) {
	cfg, err := gatewayConfiguration(func(string) string { return "" })
	if err != nil || cfg.AuthURL != "http://127.0.0.1:8081" || cfg.UsersURL != "http://127.0.0.1:8082" || cfg.OrdersURL != "http://127.0.0.1:8083" || cfg.Timeout != 2*time.Second {
		t.Fatalf("unexpected gateway defaults: %+v %v", cfg, err)
	}
	values := map[string]string{"AUTH_URL": "http://auth:8080", "USERS_URL": "http://users:8080", "ORDERS_URL": "http://orders:8080", "DOWNSTREAM_TIMEOUT": "500ms"}
	cfg, err = gatewayConfiguration(func(key string) string { return values[key] })
	if err != nil || cfg.AuthURL != values["AUTH_URL"] || cfg.UsersURL != values["USERS_URL"] || cfg.OrdersURL != values["ORDERS_URL"] || cfg.Timeout != 500*time.Millisecond {
		t.Fatalf("gateway overrides not applied: %+v %v", cfg, err)
	}
	for _, value := range []string{"bad", "0s", "-1s", "6s"} {
		_, err := gatewayConfiguration(func(key string) string {
			if key == "DOWNSTREAM_TIMEOUT" {
				return value
			}
			return ""
		})
		if err == nil {
			t.Fatal("invalid gateway deadline accepted")
		}
	}
}
