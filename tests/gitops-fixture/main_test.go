package main

import (
	"net/http/httptest"
	"testing"
)

func TestOnlyFixtureRepositoryAndHealthAreExposed(t *testing.T) {
	for _, test := range []struct {
		method, path string
		want         int
	}{
		{"GET", "/healthz", 200},
		{"GET", "/", 404},
		{"GET", "/other.git/info/refs", 404},
		{"GET", "/helmsman.git/../other.git/info/refs", 404},
		{"DELETE", "/helmsman.git/info/refs", 404},
	} {
		t.Run(test.method+test.path, func(t *testing.T) {
			response := httptest.NewRecorder()
			handler().ServeHTTP(response, httptest.NewRequest(test.method, test.path, nil))
			if response.Code != test.want {
				t.Fatalf("status = %d; want %d", response.Code, test.want)
			}
		})
	}
}
