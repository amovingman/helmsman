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
	gateway "helmsman/services/gateway/handler"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	cfg, err := service.LoadConfig(os.Getenv)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "error", err.Error())
		os.Exit(1)
	}
	dependencies, err := gatewayConfiguration(os.Getenv)
	if err != nil {
		logger.Error("invalid gateway configuration", "event", "startup_failed", "error", err.Error())
		os.Exit(1)
	}
	handler, err := gateway.New(dependencies)
	if err != nil {
		logger.Error("invalid gateway configuration", "event", "startup_failed", "error", err.Error())
		os.Exit(1)
	}
	// Source: https://pkg.go.dev/os/signal#NotifyContext
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := service.New("gateway", handler, logger).Run(ctx, cfg, logger); err != nil {
		logger.Error("server failed", "event", "server_failed", "error", err.Error())
		os.Exit(1)
	}
}

func gatewayConfiguration(getenv func(string) string) (gateway.Config, error) {
	cfg := gateway.Config{AuthURL: "http://127.0.0.1:8081", UsersURL: "http://127.0.0.1:8082", OrdersURL: "http://127.0.0.1:8083", Timeout: 2 * time.Second}
	if value := getenv("AUTH_URL"); value != "" {
		cfg.AuthURL = value
	}
	if value := getenv("USERS_URL"); value != "" {
		cfg.UsersURL = value
	}
	if value := getenv("ORDERS_URL"); value != "" {
		cfg.OrdersURL = value
	}
	if value := getenv("DOWNSTREAM_TIMEOUT"); value != "" {
		duration, err := time.ParseDuration(value)
		if err != nil || duration <= 0 || duration > 5*time.Second {
			return gateway.Config{}, fmt.Errorf("DOWNSTREAM_TIMEOUT must be positive and at most 5s")
		}
		cfg.Timeout = duration
	}
	return cfg, nil
}
