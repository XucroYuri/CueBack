package main

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
)

func FuzzInterspersedCommandArguments(f *testing.F) {
	f.Add("窗边", "library", uint8(0))
	f.Add("--help", "--", uint8(2))
	f.Add("", "-h", uint8(3))
	f.Add("-", "", uint8(1))
	f.Fuzz(func(t *testing.T, query, label string, position uint8) {
		groups := [][]string{{"-wait"}, {"--label", label}, {"--limit=2"}}
		options := []string{"-wait", "--label", label, "--limit=2"}
		check := func(args []string, count int, want string, valid bool) {
			t.Helper()
			fs := flags("fixture")
			wait := fs.Bool("wait", false, "")
			name := fs.String("label", "", "")
			limit := fs.Int("limit", 0, "")
			value, err := arguments(fs, args, count)
			if !valid {
				var detail *clientError
				if !errors.As(err, &detail) || detail.Code != "usage" {
					t.Fatalf("wrong arity returned %v", err)
				}
				return
			}
			if err != nil || value != want || !*wait || *name != label || *limit != 2 {
				t.Fatalf("args %q returned %q, %v with wait=%v, label=%q, limit=%d", args, value, err, *wait, *name, *limit)
			}
		}
		check(options, 0, "", true)
		check(append(options, "--", query), 1, query, true)
		check(append(options, "--", query, "--help"), 1, "", false)
		if query == "-" || !strings.HasPrefix(query, "-") {
			var args []string
			at := int(position) % (len(groups) + 1)
			for _, group := range groups[:at] {
				args = append(args, group...)
			}
			args = append(args, query)
			for _, group := range groups[at:] {
				args = append(args, group...)
			}
			check(args, 1, query, true)
			check(args, 0, "", false)
		}
	})
}

type responseTransport struct{ response *http.Response }

func (r responseTransport) RoundTrip(*http.Request) (*http.Response, error) { return r.response, nil }

type countedBody struct {
	io.Reader
	closes int
}

func (b *countedBody) Close() error { b.closes++; return nil }

func TestHTTPStatusAndResponseBodyOwnership(t *testing.T) {
	service := newAPI(profile{URL: "http://127.0.0.1", Token: "fixture"})
	codes := map[int]string{401: "unauthorized", 403: "forbidden", 404: "not_found", 429: "busy", 503: "busy"}
	for status := 100; status < 600; status++ {
		for _, mime := range []string{"application/json; charset=utf-8", "video/mp4"} {
			body := &countedBody{Reader: strings.NewReader("")}
			response := &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {mime}}, Body: body}
			service.http.Transport = responseTransport{response}
			got, err := service.request(context.Background(), http.MethodGet, "/fixture", nil, "application/json")
			if status/100 == 2 && strings.HasPrefix(mime, "application/json") {
				if got != response || err != nil || body.closes != 0 {
					t.Fatalf("HTTP %d %s must return its open body", status, mime)
				}
				got.Body.Close()
				continue
			}
			code, wireStatus := codes[status], status
			switch status / 100 {
			case 2:
				code, wireStatus = "protocol", 0
			case 3:
				code = "redirect"
			}
			if code == "" {
				code = "http_error"
			}
			var detail *clientError
			if got != nil || !errors.As(err, &detail) || detail.Code != code || detail.Status != wireStatus || body.closes != 1 {
				t.Fatalf("HTTP %d %s returned %v with closes=%d, want %s and status %d", status, mime, err, body.closes, code, wireStatus)
			}
		}
	}
}
