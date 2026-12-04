package main

import "testing"

func TestNotificationFailureConfigurationIsExplicit(t *testing.T) {
	for _, tc := range []struct {
		value       string
		fail, valid bool
	}{
		{"", false, true}, {"false", false, true}, {"true", true, true},
		{"TRUE", false, false}, {"1", false, false}, {"yes", false, false},
	} {
		fail, err := notificationsFailure(func(string) string { return tc.value })
		if (err == nil) != tc.valid || fail != tc.fail {
			t.Fatalf("value=%q fail=%t error=%v", tc.value, fail, err)
		}
	}
}
