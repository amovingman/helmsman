package httpapi

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestRequestDeadlineBoundsSlowJSONBody(t *testing.T) {
	testSlowBody(t, "application/json", 504)
}

func TestContentTypeRejectionDoesNotDrainAnUnboundedBody(t *testing.T) {
	testSlowBody(t, "text/plain", 400)
}

func TestErrorResponseDoesNotDrainAnUnboundedBody(t *testing.T) {
	server := httptest.NewServer(WithRequestID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		Error(w, r, 401, "UNAUTHORIZED", "A valid bearer token is required")
	})))
	defer server.Close()
	connection, err := net.DialTimeout("tcp", strings.TrimPrefix(server.URL, "http://"), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	_ = connection.SetDeadline(time.Now().Add(time.Second))
	_, _ = fmt.Fprint(connection, "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{")
	response, err := http.ReadResponse(bufio.NewReader(connection), nil)
	if err != nil {
		t.Fatalf("early auth/key rejection tried to drain an incomplete body: %v", err)
	}
	defer response.Body.Close()
	if response.StatusCode != 401 {
		t.Fatalf("early rejection status=%d", response.StatusCode)
	}
}

func testSlowBody(t *testing.T, contentType string, expected int) {
	t.Helper()
	server := httptest.NewServer(WithRequestID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 50*time.Millisecond)
		defer cancel()
		var input struct {
			Name string `json:"name"`
		}
		if DecodeJSON(w, r.WithContext(ctx), &input) {
			JSON(w, 200, input)
		}
	})))
	defer server.Close()
	connection, err := net.DialTimeout("tcp", strings.TrimPrefix(server.URL, "http://"), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	if err := connection.SetDeadline(time.Now().Add(2 * time.Second)); err != nil {
		t.Fatal(err)
	}
	_, err = fmt.Fprintf(connection, "POST / HTTP/1.1\r\nHost: localhost\r\nContent-Type: %s\r\nContent-Length: 100\r\n\r\n{\"name\":\"", contentType)
	if err != nil {
		t.Fatal(err)
	}
	response, err := http.ReadResponse(bufio.NewReader(connection), nil)
	if err != nil {
		t.Fatalf("slow request body escaped the request deadline: %v", err)
	}
	defer response.Body.Close()
	if response.StatusCode != expected {
		t.Fatalf("deadline response status=%d", response.StatusCode)
	}
}
