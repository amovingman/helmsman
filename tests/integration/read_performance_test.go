package integration

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"helmsman/internal/service"
	auth "helmsman/services/auth/handler"
	gateway "helmsman/services/gateway/handler"
	orders "helmsman/services/orders/handler"
)

// These metrics add diagnostic overhead. This localhost benchmark isolates the
// normal HTTP/auth/telemetry path; it does not establish cluster capacity or p99.
type benchmarkLog struct {
	file   *os.File
	bytes  atomic.Int64
	writes atomic.Int64
	failed atomic.Bool
}

func (log *benchmarkLog) Write(data []byte) (int, error) {
	n, err := log.file.Write(data)
	log.bytes.Add(int64(n))
	log.writes.Add(1)
	if err != nil || n != len(data) {
		log.failed.Store(true)
	}
	return n, err
}

type benchmarkHop struct {
	calls       atomic.Int64
	nanoseconds atomic.Int64
}

type benchmarkHopBody struct {
	io.ReadCloser
	hop     *benchmarkHop
	started time.Time
	once    sync.Once
}

func (body *benchmarkHopBody) Close() error {
	err := body.ReadCloser.Close()
	body.once.Do(func() {
		body.hop.nanoseconds.Add(time.Since(body.started).Nanoseconds())
		body.hop.calls.Add(1)
	})
	return err
}

type benchmarkHopTransport struct {
	base                 http.RoundTripper
	authHost, ordersHost string
	auth, orders         benchmarkHop
}

func (transport *benchmarkHopTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	var hop *benchmarkHop
	switch request.URL.Host {
	case transport.authHost:
		hop = &transport.auth
	case transport.ordersHost:
		hop = &transport.orders
	default:
		return nil, fmt.Errorf("unexpected benchmark dependency host")
	}
	started := time.Now()
	response, err := transport.base.RoundTrip(request)
	if err != nil {
		hop.nanoseconds.Add(time.Since(started).Nanoseconds())
		hop.calls.Add(1)
		return response, err
	}
	// RoundTrip ends at response headers. Count through the gateway's normal
	// full body consumption and Close, including transport waiting and logging.
	response.Body = &benchmarkHopBody{ReadCloser: response.Body, hop: hop, started: started}
	return response, nil
}

func BenchmarkAuthenticatedOrderRead(b *testing.B) {
	b.StopTimer()
	b.ReportAllocs()
	logDirectory := b.TempDir()
	logs := make(map[string]*benchmarkLog)
	start := func(name string, handler http.Handler) *httptest.Server {
		file, err := os.OpenFile(filepath.Join(logDirectory, name+".jsonl"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
		if err != nil {
			b.Fatal("create benchmark log:", err)
		}
		log := &benchmarkLog{file: file}
		logs[name] = log
		b.Cleanup(func() {
			if err := file.Close(); err != nil {
				b.Error("close benchmark log:", err)
			}
		})
		logger := slog.New(slog.NewJSONHandler(log, nil))
		server := httptest.NewServer(service.New(name, handler, logger).Handler())
		b.Cleanup(server.Close)
		return server
	}
	pooledTransport := func() *http.Transport {
		standard, ok := http.DefaultTransport.(*http.Transport)
		if !ok || standard == nil {
			b.Fatal("benchmark requires the standard default HTTP transport")
		}
		transport := standard.Clone()
		transport.MaxIdleConns = 256
		transport.MaxIdleConnsPerHost = 128
		b.Cleanup(transport.CloseIdleConnections)
		return transport
	}
	authHandler, err := auth.New(strings.Repeat("benchmark-fixture-key-", 2), "benchmark-fixture-password")
	if err != nil {
		b.Fatal(err)
	}
	authServer := start("auth", authHandler)
	orderHandler, err := orders.New(orders.Config{InventoryURL: "http://127.0.0.1:1", NotificationsURL: "http://127.0.0.1:1"})
	if err != nil {
		b.Fatal(err)
	}
	ordersServer := start("orders", orderHandler)
	authURL, _ := url.Parse(authServer.URL)
	ordersURL, _ := url.Parse(ordersServer.URL)
	hops := &benchmarkHopTransport{base: pooledTransport(), authHost: authURL.Host, ordersHost: ordersURL.Host}
	publicHandler, err := gateway.New(gateway.Config{AuthURL: authServer.URL, UsersURL: ordersServer.URL,
		OrdersURL: ordersServer.URL, Client: &http.Client{Transport: hops}})
	if err != nil {
		b.Fatal(err)
	}
	public := start("gateway", publicHandler)
	client := &http.Client{Transport: pooledTransport(), Timeout: 6 * time.Second}
	login, err := http.NewRequest("POST", public.URL+"/api/login", strings.NewReader(`{"username":"demo","password":"benchmark-fixture-password"}`))
	if err != nil {
		b.Fatal(err)
	}
	login.Header.Set("Content-Type", "application/json")
	login.Header.Set("X-Request-ID", "benchmark-login")
	response, err := client.Do(login)
	if err != nil {
		b.Fatal("benchmark login request failed:", err)
	}
	data, readErr := io.ReadAll(response.Body)
	closeErr := response.Body.Close()
	var credentials struct {
		Token string `json:"token"`
	}
	if response.StatusCode != 200 || readErr != nil || closeErr != nil || json.Unmarshal(data, &credentials) != nil || credentials.Token == "" {
		b.Fatal("benchmark login did not return a usable token")
	}
	hops.auth.calls.Store(0)
	hops.auth.nanoseconds.Store(0)
	initialBytes, initialWrites := make(map[string]int64), make(map[string]int64)
	for name, log := range logs {
		initialBytes[name], initialWrites[name] = log.bytes.Load(), log.writes.Load()
	}
	expected := []byte("{\"id\":\"order-demo\",\"userId\":\"user-1\",\"sku\":\"widget-1\",\"quantity\":1,\"status\":\"CREATED\",\"notificationStatus\":\"SENT\"}\n")
	b.ResetTimer()
	b.StartTimer()
	b.RunParallel(func(iterations *testing.PB) {
		for iterations.Next() {
			request, err := http.NewRequest("GET", public.URL+"/api/orders/order-demo", nil)
			if err != nil {
				b.Error(err)
				return
			}
			request.Header.Set("Authorization", "Bearer "+credentials.Token)
			request.Header.Set("X-Request-ID", "benchmark-order-read")
			response, err := client.Do(request)
			if err != nil {
				b.Error("authenticated order request failed:", err)
				return
			}
			data, readErr := io.ReadAll(response.Body)
			closeErr := response.Body.Close()
			if response.StatusCode != 200 || readErr != nil || closeErr != nil || !bytes.Equal(data, expected) || response.Header.Get("X-Request-ID") != "benchmark-order-read" {
				b.Errorf("authenticated order response failed validation: status=%d read=%v close=%v", response.StatusCode, readErr, closeErr)
				return
			}
		}
	})
	b.StopTimer()
	for name, hop := range map[string]*benchmarkHop{"auth": &hops.auth, "orders": &hops.orders} {
		calls := hop.calls.Load()
		if calls != int64(b.N) {
			b.Errorf("%s exchanges=%d; want %d", name, calls, b.N)
		}
		if calls > 0 {
			b.ReportMetric(float64(hop.nanoseconds.Load())/float64(calls), name+"-ns/hop")
		}
		b.ReportMetric(float64(calls)/float64(b.N), name+"-hops/op")
	}
	for name, log := range logs {
		writes := log.writes.Load() - initialWrites[name]
		if log.failed.Load() || writes != int64(b.N) {
			b.Errorf("%s logging failed or record count differs: writes=%d want=%d", name, writes, b.N)
		}
		b.ReportMetric(float64(log.bytes.Load()-initialBytes[name])/float64(b.N), name+"-log-bytes/op")
		b.ReportMetric(float64(writes)/float64(b.N), name+"-log-writes/op")
	}
}
