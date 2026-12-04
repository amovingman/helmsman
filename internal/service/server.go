package service

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"sync/atomic"
	"time"

	"helmsman/internal/httpapi"
	"helmsman/internal/telemetry"
)

type Server struct {
	name    string
	ready   atomic.Bool
	handler http.Handler
}

func RequestID(ctx context.Context) string {
	return httpapi.RequestID(ctx)
}

func New(name string, business http.Handler, loggers ...*slog.Logger) *Server {
	app := &Server{name: name}
	var logger *slog.Logger
	if len(loggers) > 0 {
		logger = loggers[0]
	}
	metrics := telemetry.New(name, logger)
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		httpapi.JSON(w, http.StatusOK, map[string]string{"status": "ok"})
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		if !app.ready.Load() {
			httpapi.Error(w, r, 503, "NOT_READY", "Service is not ready")
			return
		}
		httpapi.JSON(w, http.StatusOK, map[string]string{"status": "ready"})
	})
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, r *http.Request) {
		metrics.ServeHTTP(w, r)
	})
	if business == nil {
		business = httpapi.NewRouter()
	}
	mux.Handle("/", business)
	app.handler = httpapi.WithRequestID(metrics.Instrument(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if (r.URL.Path == "/healthz" || r.URL.Path == "/readyz" || r.URL.Path == "/metrics") && r.Method != http.MethodGet && r.Method != http.MethodHead {
			r.Pattern = r.URL.Path
			w.Header().Set("Allow", "GET, HEAD")
			httpapi.Error(w, r, 405, "METHOD_NOT_ALLOWED", "Method not allowed")
			return
		}
		mux.ServeHTTP(w, r)
	})))
	return app
}

func (app *Server) Handler() http.Handler { return app.handler }

func (app *Server) Run(ctx context.Context, cfg Config, logger *slog.Logger) error {
	listener, err := net.Listen("tcp", cfg.Address)
	if err != nil {
		return fmt.Errorf("listen: %w", err)
	}
	return app.Serve(ctx, cfg, listener, logger)
}

// Serve owns the listener. Readiness drops before the drain delay, while the
// listener continues serving traffic from proxies that have not updated yet.
// Source: https://pkg.go.dev/net/http#Server.Shutdown
func (app *Server) Serve(ctx context.Context, cfg Config, listener net.Listener, logger *slog.Logger) error {
	server := &http.Server{
		Handler: app.Handler(), ReadHeaderTimeout: cfg.ReadHeaderTimeout,
		ReadTimeout: 10 * time.Second, WriteTimeout: 15 * time.Second,
		IdleTimeout: 60 * time.Second, MaxHeaderBytes: 16 << 10,
	}
	served := make(chan error, 1)
	app.ready.Store(true)
	go func() { served <- server.Serve(listener) }()
	logger.Info("server listening", "event", "listening", "service", app.name, "address", listener.Addr().String())
	select {
	case err := <-served:
		app.ready.Store(false)
		return fmt.Errorf("serve: %w", err)
	case <-ctx.Done():
	}
	app.ready.Store(false)
	logger.Info("server draining", "event", "draining", "service", app.name)
	if cfg.DrainDelay > 0 {
		timer := time.NewTimer(cfg.DrainDelay)
		<-timer.C
	}
	// The process context is canceled; shutdown needs an independent deadline.
	shutdownCtx, cancel := context.WithTimeout(context.Background(), cfg.ShutdownTimeout)
	defer cancel()
	if err := server.Shutdown(shutdownCtx); err != nil {
		_ = server.Close()
		<-served
		return fmt.Errorf("shutdown: %w", err)
	}
	if err := <-served; !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	logger.Info("server stopped", "event", "stopped", "service", app.name)
	return nil
}
