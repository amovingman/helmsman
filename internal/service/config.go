package service

import (
	"fmt"
	"net"
	"strconv"
	"time"
)

// Config bounds startup, HTTP header reads, and termination independently.
type Config struct {
	Address           string
	ReadHeaderTimeout time.Duration
	ShutdownTimeout   time.Duration
	DrainDelay        time.Duration
}

func LoadConfig(getenv func(string) string) (Config, error) {
	cfg := Config{Address: ":8080", ReadHeaderTimeout: 5 * time.Second, ShutdownTimeout: 10 * time.Second}
	if value := getenv("HTTP_ADDR"); value != "" {
		cfg.Address = value
	}
	_, port, err := net.SplitHostPort(cfg.Address)
	if err != nil {
		return Config{}, fmt.Errorf("HTTP_ADDR must be host:port: %w", err)
	}
	number, err := strconv.Atoi(port)
	if err != nil || number < 0 || number > 65535 {
		return Config{}, fmt.Errorf("HTTP_ADDR port must be between 0 and 65535")
	}
	for _, item := range []struct {
		key    string
		target *time.Duration
		min    time.Duration
		max    time.Duration
	}{
		{"READ_HEADER_TIMEOUT", &cfg.ReadHeaderTimeout, time.Millisecond, 30 * time.Second},
		{"SHUTDOWN_TIMEOUT", &cfg.ShutdownTimeout, time.Millisecond, 120 * time.Second},
		{"DRAIN_DELAY", &cfg.DrainDelay, 0, 30 * time.Second},
	} {
		if raw := getenv(item.key); raw != "" {
			value, err := time.ParseDuration(raw)
			if err != nil || value < item.min || value > item.max {
				return Config{}, fmt.Errorf("%s must be a duration between %s and %s", item.key, item.min, item.max)
			}
			*item.target = value
		}
	}
	return cfg, nil
}
