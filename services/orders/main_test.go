package main

import (
	"testing"
	"time"
)

func TestOrdersConfigurationDefaultsAndOverrides(t *testing.T) {
	cfg, err := ordersConfiguration(func(string) string { return "" })
	if err != nil || cfg.InventoryURL != "http://127.0.0.1:8084" || cfg.NotificationsURL != "http://127.0.0.1:8085" || cfg.Timeout != 2*time.Second {
		t.Fatalf("invalid defaults: %+v %v", cfg, err)
	}
	values := map[string]string{"INVENTORY_URL": "http://inventory:8080", "NOTIFICATIONS_URL": "http://notifications:8080", "DOWNSTREAM_TIMEOUT": "500ms"}
	cfg, err = ordersConfiguration(func(key string) string { return values[key] })
	if err != nil || cfg.InventoryURL != values["INVENTORY_URL"] || cfg.NotificationsURL != values["NOTIFICATIONS_URL"] || cfg.Timeout != 500*time.Millisecond {
		t.Fatalf("overrides ignored: %+v %v", cfg, err)
	}
}

func TestOrdersConfigurationRejectsInvalidTimeout(t *testing.T) {
	for _, value := range []string{"invalid", "0s", "-1s", "6s"} {
		_, err := ordersConfiguration(func(key string) string {
			if key == "DOWNSTREAM_TIMEOUT" {
				return value
			}
			return ""
		})
		if err == nil {
			t.Fatal("invalid timeout accepted")
		}
	}
}
