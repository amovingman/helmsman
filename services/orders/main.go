package main

import (
	"context"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"syscall"
	"time"

	"helmsman/internal/service"
	orders "helmsman/services/orders/handler"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	cfg, err := service.LoadConfig(os.Getenv)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "orders", "error", err.Error())
		os.Exit(1)
	}
	dependencies, err := ordersConfiguration(os.Getenv)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "orders", "error", err.Error())
		os.Exit(1)
	}
	handler, err := orders.New(dependencies)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "orders", "error", err.Error())
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := service.New("orders", handler, logger).Run(ctx, cfg, logger); err != nil {
		logger.Error("server failed", "event", "server_failed", "service", "orders", "error", err.Error())
		os.Exit(1)
	}
}

func ordersConfiguration(getenv func(string) string) (orders.Config, error) {
	cfg := orders.Config{InventoryURL: "http://127.0.0.1:8084", NotificationsURL: "http://127.0.0.1:8085", Timeout: 2 * time.Second}
	if value := getenv("INVENTORY_URL"); value != "" {
		cfg.InventoryURL = value
	}
	if value := getenv("NOTIFICATIONS_URL"); value != "" {
		cfg.NotificationsURL = value
	}
	if value := getenv("DOWNSTREAM_TIMEOUT"); value != "" {
		duration, err := time.ParseDuration(value)
		if err != nil || duration <= 0 || duration > 5*time.Second {
			return orders.Config{}, fmt.Errorf("DOWNSTREAM_TIMEOUT must be positive and at most 5s")
		}
		cfg.Timeout = duration
	}
	return cfg, nil
}
