package integration

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"helmsman/internal/service"
	gateway "helmsman/services/gateway/handler"
)

func newGatewayReadFixture(t *testing.T) (*httptest.Server, *atomic.Int64) {
	t.Helper()
	var calls atomic.Int64
	dependency := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/verify":
			var input struct{ Token string }
			if json.NewDecoder(r.Body).Decode(&input) != nil || input.Token != "read-fixture-token" {
				w.WriteHeader(http.StatusUnauthorized)
				fmt.Fprint(w, `{"error":{"code":"UNAUTHORIZED","message":"Invalid token"},"requestId":"read-body-test"}`)
				return
			}
			fmt.Fprint(w, `{"userId":"user-1","expiresAt":9999999999}`)
		case "/users/user-1":
			fmt.Fprint(w, `{"id":"user-1","name":"Demo User"}`)
		case "/orders/order-1":
			fmt.Fprint(w, `{"id":"order-1","userId":"user-1","sku":"widget-1","quantity":1,"status":"CREATED","notificationStatus":"SENT"}`)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(dependency.Close)
	handler, err := gateway.New(gateway.Config{AuthURL: dependency.URL, UsersURL: dependency.URL, OrdersURL: dependency.URL})
	if err != nil {
		t.Fatal(err)
	}
	public := httptest.NewServer(service.New("gateway", handler).Handler())
	t.Cleanup(func() {
		public.CloseClientConnections()
		public.Close()
	})
	return public, &calls
}

func TestGatewayReadRejectsBodyWithoutWaitingForCompletion(t *testing.T) {
	public, calls := newGatewayReadFixture(t)
	for _, path := range []string{"/api/users/user-1", "/api/orders/order-1"} {
		for _, method := range []string{http.MethodGet, http.MethodHead} {
			for _, body := range []struct{ name, framing, data string }{
				{"unfinished-fixed", "Content-Length: 100\r\n", "{"},
				{"unfinished-chunked", "Transfer-Encoding: chunked\r\n", "64\r\n{"},
				{"complete-fixed", "Content-Length: 2\r\n", "{}"},
				{"empty-chunked", "Transfer-Encoding: chunked\r\n", "0\r\n\r\n"},
			} {
				t.Run(method+path+"/"+body.name, func(t *testing.T) {
					before := calls.Load()
					connection, err := net.DialTimeout("tcp", strings.TrimPrefix(public.URL, "http://"), time.Second)
					if err != nil {
						t.Fatal(err)
					}
					defer connection.Close()
					// Bound the entire wire response well below the gateway's 5s
					// request deadline while leaving the request body unfinished.
					if err := connection.SetDeadline(time.Now().Add(time.Second)); err != nil {
						t.Fatal(err)
					}
					if _, err := fmt.Fprintf(connection, "%s %s HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer read-fixture-token\r\nX-Request-ID: read-body-test\r\n%s\r\n%s", method, path, body.framing, body.data); err != nil {
						t.Fatal(err)
					}
					reader := bufio.NewReader(connection)
					response, err := http.ReadResponse(reader, &http.Request{Method: method})
					if err != nil {
						t.Fatalf("body-bearing read did not reject within 1s: %v", err)
					}
					defer response.Body.Close()
					if response.StatusCode != http.StatusBadRequest || !response.Close || response.Header.Get("X-Request-ID") != "read-body-test" {
						t.Fatalf("rejection status=%d close=%v request ID=%q", response.StatusCode, response.Close, response.Header.Get("X-Request-ID"))
					}
					data, err := io.ReadAll(response.Body)
					if err != nil {
						t.Fatalf("rejection response body did not complete within 1s: %v", err)
					}
					if method == http.MethodHead {
						// Read the underlying connection as well: ReadResponse
						// suppresses HEAD bodies regardless of actual wire bytes.
						extra, err := io.ReadAll(reader)
						if err != nil || len(data) != 0 || len(extra) != 0 {
							t.Fatalf("HEAD response sent body bytes or failed to close: body=%q extra=%q error=%v", data, extra, err)
						}
					} else {
						var result struct {
							Error     struct{ Code, Message string }
							RequestID string
						}
						if json.Unmarshal(data, &result) != nil || result.Error.Code != "INVALID_REQUEST" || result.Error.Message == "" || result.RequestID != "read-body-test" {
							t.Fatalf("invalid rejection body: %s", data)
						}
					}
					if after := calls.Load(); after != before {
						t.Fatalf("body rejection reached downstream services: calls before=%d after=%d", before, after)
					}
				})
			}
		}
	}
}

func TestGatewayReadBodylessRequestsPreserveAuthentication(t *testing.T) {
	public, _ := newGatewayReadFixture(t)
	for _, path := range []string{"/api/users/user-1", "/api/orders/order-1"} {
		for _, method := range []string{http.MethodGet, http.MethodHead} {
			for _, framing := range []string{"", "Content-Length: 0\r\n"} {
				for _, auth := range []struct {
					name, header string
					status       int
				}{
					{"authenticated", "Authorization: Bearer read-fixture-token\r\n", http.StatusOK},
					{"missing-token", "", http.StatusUnauthorized},
					{"invalid-token", "Authorization: Bearer invalid-token\r\n", http.StatusUnauthorized},
				} {
					t.Run(method+path+"/"+framing+auth.name, func(t *testing.T) {
						connection, err := net.DialTimeout("tcp", strings.TrimPrefix(public.URL, "http://"), time.Second)
						if err != nil {
							t.Fatal(err)
						}
						defer connection.Close()
						if err := connection.SetDeadline(time.Now().Add(time.Second)); err != nil {
							t.Fatal(err)
						}
						if _, err := fmt.Fprintf(connection, "%s %s HTTP/1.1\r\nHost: localhost\r\nX-Request-ID: read-body-test\r\n%s%s\r\n", method, path, framing, auth.header); err != nil {
							t.Fatal(err)
						}
						response, err := http.ReadResponse(bufio.NewReader(connection), &http.Request{Method: method})
						if err != nil {
							t.Fatal(err)
						}
						defer response.Body.Close()
						if response.StatusCode != auth.status || response.Close || response.Header.Get("X-Request-ID") != "read-body-test" {
							t.Fatalf("bodyless read status=%d wanted=%d close=%v request ID=%q", response.StatusCode, auth.status, response.Close, response.Header.Get("X-Request-ID"))
						}
						if _, err := io.ReadAll(response.Body); err != nil {
							t.Fatal(err)
						}
					})
				}
			}
		}
	}
}
