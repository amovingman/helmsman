package httpapi

import (
	"net/http"
	"strings"
)

// Router keeps ServeMux's path matching and templates while making its
// unmatched-route and unsupported-method responses follow the JSON contract.
type Router struct{ mux *http.ServeMux }

func NewRouter() *Router { return &Router{mux: http.NewServeMux()} }

func (router *Router) HandleFunc(pattern string, handler http.HandlerFunc) {
	router.mux.HandleFunc(pattern, handler)
}

func (router *Router) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if _, pattern := router.mux.Handler(r); pattern != "" {
		router.mux.ServeHTTP(w, r)
		return
	}
	var allowed []string
	for _, method := range []string{"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"} {
		candidate := *r
		candidate.Method = method
		if _, pattern := router.mux.Handler(&candidate); pattern != "" {
			allowed = append(allowed, method)
			r.Pattern = pattern
		}
	}
	if len(allowed) > 0 {
		w.Header().Set("Allow", strings.Join(allowed, ", "))
		Error(w, r, 405, "METHOD_NOT_ALLOWED", "Method not allowed")
		return
	}
	r.Pattern = ""
	Error(w, r, 404, "NOT_FOUND", "Route not found")
}
