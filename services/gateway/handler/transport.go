package gateway

import "net/http"

func gatewayDefaultTransport() http.RoundTripper {
	standard, ok := http.DefaultTransport.(*http.Transport)
	if !ok || standard == nil {
		// Preserve a process-supplied transport's behavior without assuming it
		// supports cloning or changing global configuration.
		return http.DefaultTransport
	}
	transport := standard.Clone()
	// Retain completed concurrent downstream connections between bursts. These
	// are idle-cache bounds; the cloned active-connection policy is unchanged.
	// https://pkg.go.dev/net/http#Transport.Clone
	// https://pkg.go.dev/net/http#Transport
	transport.MaxIdleConns = 256
	transport.MaxIdleConnsPerHost = 128
	return transport
}
