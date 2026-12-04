package service

import (
	"testing"
	"time"
)

func TestConfigDefaults(t *testing.T) {
	cfg, err := LoadConfig(func(string) string { return "" })
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Address != ":8080" || cfg.ReadHeaderTimeout != 5*time.Second || cfg.ShutdownTimeout != 10*time.Second || cfg.DrainDelay != 0 {
		t.Fatalf("unexpected defaults: %+v", cfg)
	}
}

func TestConfigRejectsInvalidInput(t *testing.T) {
	for _, tc := range []struct{ name, value string }{
		{"HTTP_ADDR", "8080"},
		{"HTTP_ADDR", ":70000"},
		{"HTTP_ADDR", ":http"},
		{"READ_HEADER_TIMEOUT", "invalid"},
		{"READ_HEADER_TIMEOUT", "0s"},
		{"SHUTDOWN_TIMEOUT", "-1s"},
		{"DRAIN_DELAY", "-1s"},
		{"DRAIN_DELAY", "31s"},
	} {
		t.Run(tc.name+"="+tc.value, func(t *testing.T) {
			_, err := LoadConfig(func(key string) string {
				if key == tc.name {
					return tc.value
				}
				return ""
			})
			if err == nil {
				t.Fatal("invalid configuration accepted")
			}
		})
	}
}

func TestConfigAcceptsEphemeralPortAndDrainDelay(t *testing.T) {
	values := map[string]string{"HTTP_ADDR": "127.0.0.1:0", "DRAIN_DELAY": "1s"}
	cfg, err := LoadConfig(func(key string) string { return values[key] })
	if err != nil || cfg.Address != values["HTTP_ADDR"] || cfg.DrainDelay != time.Second {
		t.Fatalf("config=%+v error=%v", cfg, err)
	}
}
