package users

import (
	"net/http"

	"helmsman/internal/httpapi"
)

// New serves immutable fixture data; no customer records or persistence exist.
func New() http.Handler {
	router := httpapi.NewRouter()
	router.HandleFunc("GET /users/{id}", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		if !httpapi.ValidID(id) {
			httpapi.Error(w, r, 400, "INVALID_REQUEST", "Invalid user identifier")
			return
		}
		if id != "user-1" {
			httpapi.Error(w, r, 404, "NOT_FOUND", "User not found")
			return
		}
		httpapi.JSON(w, 200, struct {
			ID   string `json:"id"`
			Name string `json:"name"`
		}{ID: "user-1", Name: "Demo User"})
	})
	return router
}
