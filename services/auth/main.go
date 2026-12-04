package main

import (
	"context"
	"log/slog"
	"os"
	"os/signal"
	"syscall"

	"helmsman/internal/service"
	auth "helmsman/services/auth/handler"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stdout, nil))
	cfg, err := service.LoadConfig(os.Getenv)
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "auth", "error", err.Error())
		os.Exit(1)
	}
	handler, err := auth.New(os.Getenv("AUTH_SIGNING_KEY"), os.Getenv("DEMO_PASSWORD"))
	if err != nil {
		logger.Error("invalid configuration", "event", "startup_failed", "service", "auth", "error", err.Error())
		os.Exit(1)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := service.New("auth", handler, logger).Run(ctx, cfg, logger); err != nil {
		logger.Error("server failed", "event", "server_failed", "service", "auth", "error", err.Error())
		os.Exit(1)
	}
}
