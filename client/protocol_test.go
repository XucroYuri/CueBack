package main

import (
	"encoding/json"
	"net/url"
	"strconv"
	"strings"
	"testing"
)

func FuzzServiceURLKeepsAReadableProfile(f *testing.F) {
	f.Add("https://MEDIA.example.org:000443/", false)
	f.Add("HTTPS://[fd00:00::1]:004312", false)
	f.Add("http://192.168.0.17:00080", true)
	f.Add("http://public.example", true)
	f.Add("https://user@example.org/path?query=value", false)
	f.Add("HTTP://127.0.0.1:"+strings.Repeat("0", 33000)+"8312", false)

	// A canonical origin and the worst-case expandable token must still fit in the profile reader.
	token := strings.Repeat("&", 4096)
	f.Fuzz(func(t *testing.T, raw string, allowLAN bool) {
		origin, err := serviceURL(raw, allowLAN)
		if err != nil {
			return
		}
		before, _ := url.Parse(raw)
		after, err := url.Parse(origin)
		if err != nil || after.User != nil || after.Path != "" || after.RawQuery != "" || after.ForceQuery || after.Fragment != "" {
			t.Fatal("canonical result must be an origin")
		}
		if after.Scheme != before.Scheme || !strings.EqualFold(after.Hostname(), before.Hostname()) {
			t.Fatal("canonicalization changed the service host or protocol")
		}
		defaultPort := 80
		if before.Scheme == "https" {
			defaultPort = 443
		}
		wantPort := ""
		if before.Port() != "" {
			port, err := strconv.Atoi(before.Port())
			if err != nil {
				t.Fatal("accepted port has no numeric value")
			}
			if port != defaultPort {
				wantPort = strconv.Itoa(port)
			}
		}
		if after.Port() != wantPort {
			t.Fatal("canonical origin must preserve the port number and omit the default")
		}
		if again, err := serviceURL(origin, allowLAN); err != nil || again != origin {
			t.Fatal("canonicalization must be idempotent")
		}
		encoded, err := json.Marshal(profile{URL: origin, Token: token, AllowLAN: allowLAN})
		if err != nil || len(encoded)+1 > 32768 {
			t.Fatal("login must be able to write a profile that status can reload")
		}
	})
}

func FuzzClipPreviewPathAndTimeRange(f *testing.F) {
	f.Add("clip-1", "https://elsewhere.example/preview", int64(1200), int64(4200), int64(5700), int64(7000))
	f.Add("nested/clip", "/preview", int64(0), int64(0), int64(100), int64(100))
	f.Add("clip_2", "/old-preview", int64(0), int64(2), int64(2), int64(3))
	f.Fuzz(func(t *testing.T, id, preview string, playStart, start, end, duration int64) {
		candidate := clip{
			ID: id, LibraryID: "library", AssetID: "asset", Revision: "revision", Title: "fixture",
			PlayStartMS: &playStart, StartMS: &start, EndMS: &end, DurationMS: &duration, PreviewURL: preview,
		}
		valid := validID(id) && 0 <= playStart && playStart <= start && start < end && end <= duration
		result := candidate.validate()
		if (result == nil) != valid {
			t.Fatal("clip acceptance disagrees with identity and half-open interval requirements")
		}
		if !valid {
			return
		}
		path, err := url.Parse(candidate.PreviewURL)
		segments := strings.Split(candidate.PreviewURL, "/")
		if err != nil || path.IsAbs() || path.Host != "" || path.Path != "/api/clips/"+id+"/preview" ||
			path.RawQuery != "" || path.Fragment != "" || len(segments) != 5 {
			t.Fatal("preview path must be the same-origin API route for the validated clip ID")
		}
	})
}
