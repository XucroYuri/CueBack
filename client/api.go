package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

var identifier = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,128}$`)

func validID(s string) bool { return identifier.MatchString(s) }

type apiClient struct {
	profile profile
	http    *http.Client
}

func newAPI(p profile) *apiClient {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	if strings.HasPrefix(p.URL, "http://") {
		transport.Proxy = nil // Explicit local/LAN HTTP goes directly to its configured address.
		connect := transport.DialContext
		transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
			host, port, err := net.SplitHostPort(address)
			if err != nil || host != "localhost" {
				return connect(ctx, network, address)
			}
			conn, err := connect(ctx, network, net.JoinHostPort("127.0.0.1", port))
			if err == nil {
				return conn, nil
			}
			return connect(ctx, network, net.JoinHostPort("::1", port))
		}
	}
	return &apiClient{p, &http.Client{
		Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}}
}

func (a *apiClient) request(ctx context.Context, method, path string, body object, accept string) (*http.Response, error) {
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, a.profile.URL+path, reader)
	if err != nil {
		return nil, failure("config", "Cannot construct the service request.")
	}
	req.Header.Set("Authorization", "Bearer "+a.profile.Token)
	req.Header.Set("Accept", accept)
	req.Header.Set("User-Agent", "cueback-client/"+version)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := a.http.Do(req)
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return nil, failure("timeout", "The service did not respond before --timeout elapsed.")
		}
		return nil, failure("connection", "Cannot connect to the service. Check its address, reachability and TLS certificate.")
	}
	if resp.StatusCode >= 300 && resp.StatusCode <= 399 {
		resp.Body.Close()
		return nil, &clientError{"redirect", "The service redirected the request. Configure its final trusted origin.", resp.StatusCode}
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		resp.Body.Close()
		code, message := "http_error", "The service rejected the request."
		switch resp.StatusCode {
		case 401:
			code, message = "unauthorized", "The service did not accept this credential."
		case 403:
			code, message = "forbidden", "The service denied access. Check the account scope and service origin."
		case 404:
			code, message = "not_found", "The item is unavailable or outside the account scope."
		case 429, 503:
			code, message = "busy", "The service is busy or the media is temporarily unavailable."
		}
		return nil, &clientError{code, message, resp.StatusCode}
	}
	typeName, _, err := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	if err != nil || typeName != accept {
		resp.Body.Close()
		return nil, failure("protocol", "Unexpected response content type.")
	}
	return resp, nil
}

func (a *apiClient) json(ctx context.Context, method, path string, body object, dest any) error {
	resp, err := a.request(ctx, method, path, body, "application/json")
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	const maxBytes = 16 << 20
	data, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if errors.Is(err, context.DeadlineExceeded) {
		return failure("timeout", "The response exceeded --timeout.")
	}
	if err != nil || len(data) > maxBytes || json.Unmarshal(data, dest) != nil {
		return failure("protocol", "Expected a complete CueBack JSON response.")
	}
	return nil
}

type capabilities struct {
	Protocol         int     `json:"protocol"`
	Version          string  `json:"version"`
	Mode             string  `json:"mode"`
	ModelEnabled     bool    `json:"model_enabled"`
	ModelFingerprint *string `json:"model_fingerprint"`
	CanManage        bool    `json:"can_manage"`
}

func (a *apiClient) capabilities(ctx context.Context) (capabilities, error) {
	var caps capabilities
	err := a.json(ctx, "GET", "/api/capabilities", nil, &caps)
	if err == nil && (caps.Protocol != 1 || caps.Mode != "team" || caps.Version == "") {
		err = failure("protocol", "Expected a CueBack team service supporting protocol 1.")
	}
	return caps, err
}

type library struct {
	ID         string `json:"id"`
	Name       string `json:"name"`
	Status     string `json:"status"`
	AssetCount *int64 `json:"asset_count"`
	ClipCount  *int64 `json:"clip_count"`
}

func (a *apiClient) libraries(ctx context.Context) error {
	var result struct {
		Libraries []library `json:"libraries"`
	}
	if err := a.json(ctx, "GET", "/api/libraries", nil, &result); err != nil {
		return err
	}
	if result.Libraries == nil {
		return failure("protocol", "Missing libraries array.")
	}
	for _, lib := range result.Libraries {
		if !validID(lib.ID) || lib.Name == "" || lib.Status == "" || lib.AssetCount == nil || lib.ClipCount == nil {
			return failure("protocol", "Incomplete library metadata.")
		}
	}
	return output(object{"libraries": result.Libraries})
}

type clip struct {
	ID          string `json:"id"`
	LibraryID   string `json:"library_id"`
	AssetID     string `json:"asset_id"`
	Revision    string `json:"revision"`
	Title       string `json:"title"`
	StartMS     *int64 `json:"start_ms"`
	EndMS       *int64 `json:"end_ms"`
	PlayStartMS *int64 `json:"play_start_ms"`
	DurationMS  *int64 `json:"duration_ms"`
	Kind        string `json:"kind"`
	Evidence    string `json:"evidence"`
	PreviewURL  string `json:"preview_url"`
}

func (c *clip) validate() error {
	if !validID(c.ID) || !validID(c.LibraryID) || !validID(c.AssetID) || c.Revision == "" || c.Title == "" ||
		c.StartMS == nil || c.EndMS == nil || c.PlayStartMS == nil || c.DurationMS == nil ||
		*c.PlayStartMS < 0 || *c.StartMS < *c.PlayStartMS || *c.EndMS <= *c.StartMS || *c.EndMS > *c.DurationMS {
		return failure("protocol", "Invalid clip identity or source time range.")
	}
	// Keep even a malformed upstream media URL from becoming a bearer-token destination.
	c.PreviewURL = "/api/clips/" + c.ID + "/preview"
	return nil
}

func (a *apiClient) search(ctx context.Context, query string, libraries []string, limit int) error {
	if libraries == nil {
		libraries = []string{} // The service distinguishes an empty array from null.
	}
	var reply struct {
		Results []clip `json:"results"`
	}
	body := object{"query": query, "library_ids": libraries, "limit": limit}
	if err := a.json(ctx, "POST", "/api/search", body, &reply); err != nil {
		return err
	}
	if reply.Results == nil {
		return failure("protocol", "Missing search results array.")
	}
	for i := range reply.Results {
		if err := reply.Results[i].validate(); err != nil {
			return err
		}
	}
	return output(object{"query": query, "results": reply.Results})
}

func (a *apiClient) clip(ctx context.Context, command, id string, start, end int64) error {
	path := "/api/clips/" + id
	var result clip
	if command == "trim" {
		var reply struct {
			Clip clip `json:"clip"`
		}
		body := object{"start_ms": start, "end_ms": end}
		if err := a.json(ctx, "POST", path+"/trim", body, &reply); err != nil {
			return err
		}
		result = reply.Clip
	} else {
		if err := a.json(ctx, "GET", path, nil, &result); err != nil {
			return err
		}
	}
	if err := result.validate(); err != nil {
		return err
	}
	if command == "clip" && result.ID != id || command == "trim" && (*result.StartMS != start || *result.EndMS != end) {
		return failure("protocol", "The returned clip differs from the request.")
	}
	return output(object{"clip": result})
}

func (a *apiClient) prepare(ctx context.Context, id string, wait bool) (string, error) {
	// Check twice within the original first second, then resume polling once per second.
	initialChecks := [...]time.Duration{100 * time.Millisecond, 300 * time.Millisecond, time.Second}
	var pendingSince time.Time
	for attempt := 0; ; attempt++ {
		var reply struct {
			State string `json:"state"`
		}
		if err := a.json(ctx, "POST", "/api/clips/"+id+"/prepare", object{}, &reply); err != nil {
			return "", err
		}
		switch reply.State {
		case "ready":
			return reply.State, nil
		case "error":
			return "", failure("prepare_failed", "The service could not prepare this preview.")
		case "preparing":
			if !wait {
				return reply.State, nil
			}
		default:
			return "", failure("protocol", "Unknown preview preparation state.")
		}
		delay := time.Second
		if attempt < len(initialChecks) {
			if attempt == 0 {
				pendingSince = time.Now()
			}
			delay = time.Until(pendingSince.Add(initialChecks[attempt]))
		}
		select {
		case <-time.After(delay):
		case <-ctx.Done():
			return "", failure("timeout", "Preview preparation exceeded --timeout.")
		}
	}
}

func (a *apiClient) preview(ctx context.Context, id, path string) error {
	path, err := filepath.Abs(path)
	if err != nil {
		return err
	}
	if _, err := os.Lstat(path); err == nil {
		return failure("file_exists", "Choose a new output file.")
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if _, err := a.prepare(ctx, id, true); err != nil {
		return err
	}
	resp, err := a.request(ctx, "GET", "/api/clips/"+id+"/preview", nil, "video/mp4")
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return failure("protocol", "Expected the complete MP4 response.")
	}
	var size int64
	hash := sha256.New()
	err = writeFile(path, 0600, false, func(w io.Writer) error {
		var err error
		size, err = io.Copy(io.MultiWriter(w, hash), resp.Body)
		if err == nil && size == 0 {
			return failure("protocol", "Empty media response.")
		}
		return err
	})
	if errors.Is(err, os.ErrExist) {
		return failure("file_exists", "Choose a new output file.")
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return failure("timeout", "Preview download exceeded --timeout.")
	}
	if err != nil {
		return err
	}
	return output(object{"id": id, "path": path, "bytes": size, "sha256": hex.EncodeToString(hash.Sum(nil))})
}
