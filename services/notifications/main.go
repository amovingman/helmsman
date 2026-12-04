package main

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"os/signal"
	"syscall"

	"helmsman/internal/service"
	notifications "helmsman/services/notifications/handler"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	cfg, err := service.LoadConfig(os.Getenv)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "notifications", "error", err.Error())
		os.Exit(1)
	}
	fail, err := notificationsFailure(os.Getenv)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "notifications", "error", err.Error())
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := service.New("notifications", notifications.New(fail), logger).Run(ctx, cfg, logger); err != nil {
		logger.Error("server failed", "event", "server_failed", "service", "notifications", "error", err.Error())
		os.Exit(1)
	}
}

func notificationsFailure(getenv func(string) string) (bool, error) {
	switch getenv("NOTIFICATIONS_FAIL") {
	case "", "false":
		return false, nil
	case "true":
		return true, nil
	default:
		return false, errors.New("NOTIFICATIONS_FAIL must be true or false")
	}
}
