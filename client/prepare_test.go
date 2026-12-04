package main

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

func TestPrepareCanObserveReadyBeforeTheOriginalPollInterval(t *testing.T) {
	for _, tc := range []struct {
		name  string
		wait  bool
		state string
		calls int32
	}{
		{"poll until ready", true, "ready", 2},
		{"one probe", false, "preparing", 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			svc := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/api/clips/fixture/prepare" {
					http.Error(w, "unexpected request", http.StatusNotFound)
					return
				}
				state := "preparing"
				if calls.Add(1) > 1 {
					state = "ready"
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"state":%q}`, state)
			}))
			defer svc.Close()
			ctx, cancel := context.WithTimeout(context.Background(), 850*time.Millisecond)
			defer cancel()
			client := newAPI(profile{URL: svc.URL, Token: "fixture"})
			state, err := client.prepare(ctx, "fixture", tc.wait)
			if err != nil || state != tc.state || calls.Load() != tc.calls {
				t.Fatalf("prepare returned %q, %v after %d requests; want %q after %d requests",
					state, err, calls.Load(), tc.state, tc.calls)
			}
		})
	}
}
