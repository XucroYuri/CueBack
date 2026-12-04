package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type profile struct {
	URL      string `json:"url"`
	Token    string `json:"token"`
	AllowLAN bool   `json:"allow_insecure_lan"`
}

func validHostname(host string) bool {
	if len(host) > 253 || host == "" {
		return false
	}
	for _, label := range strings.Split(strings.TrimSuffix(host, "."), ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, c := range label {
			if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '-') {
				return false
			}
		}
	}
	return true
}

func serviceURL(raw string, allowLAN bool) (string, error) {
	bad := failure("invalid_url", "Provide a service origin with scheme, host and optional port. Enter credentials separately.")
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" || u.User != nil ||
		(u.EscapedPath() != "" && u.EscapedPath() != "/") || strings.ContainsAny(raw, "?#") || strings.HasSuffix(u.Host, ":") {
		return "", bad
	}
	host := strings.ToLower(u.Hostname())
	ip, err := netip.ParseAddr(host)
	if err != nil && !validHostname(host) {
		return "", bad
	}
	if (ip.Is6() != strings.HasPrefix(u.Host, "[")) || ip.Zone() != "" {
		return "", bad
	}
	if u.Scheme == "http" {
		address := ip.Unmap()
		local := host == "localhost" || address.IsLoopback()
		if !local && !(allowLAN && (address.IsPrivate() || address.IsLinkLocalUnicast())) {
			return "", failure("insecure_url", "Use HTTPS. A trusted private or link-local IP requires explicit LAN authorization for HTTP.")
		}
	}
	port := u.Port()
	if port != "" {
		n, err := strconv.Atoi(port)
		if err != nil || n < 1 || n > 65535 {
			return "", bad
		}
		port = strconv.Itoa(n)
	}
	if port != "" && !(u.Scheme == "https" && port == "443" || u.Scheme == "http" && port == "80") {
		host = net.JoinHostPort(host, port)
	} else if ip.Is6() {
		host = "[" + host + "]"
	}
	return u.Scheme + "://" + host, nil
}

func validToken(token string) bool {
	if len(token) == 0 || len(token) > 4096 {
		return false
	}
	for i := range len(token) {
		if token[i] < 0x21 || token[i] > 0x7e {
			return false
		}
	}
	return true
}

func profilePath() (string, error) {
	dir, err := os.UserConfigDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "cueback-client", "profile.json"), nil
}

func activeProfile() (profile, error) {
	var p profile
	u, t := os.Getenv("CUEBACK_URL"), os.Getenv("CUEBACK_TOKEN")
	if u != "" || t != "" {
		if u == "" || t == "" {
			return p, failure("config", "Environment mode requires both CUEBACK_URL and CUEBACK_TOKEN.")
		}
		p = profile{URL: u, Token: t, AllowLAN: os.Getenv("CUEBACK_ALLOW_INSECURE_LAN") == "1"}
	} else {
		path, err := profilePath()
		if err != nil {
			return p, err
		}
		info, err := os.Lstat(path)
		if errors.Is(err, os.ErrNotExist) {
			return p, failure("config", "Run cueback login or inject CUEBACK_URL and CUEBACK_TOKEN.")
		}
		if err != nil {
			return p, err
		}
		if !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > 32768 {
			return p, failure("config", "The saved profile must be a private, regular file (chmod 600).")
		}
		data, err := os.ReadFile(path)
		if err != nil || json.Unmarshal(data, &p) != nil {
			return p, failure("config", "Cannot read the saved profile. Run cueback login again.")
		}
	}
	url, err := serviceURL(p.URL, p.AllowLAN)
	if err != nil {
		return p, err
	}
	p.URL = url
	if !validToken(p.Token) {
		return p, failure("config", "The configured bearer token is invalid.")
	}
	return p, nil
}

// Write to a private file in the destination directory first. Link publishes a
// completed file only if the requested path is still free, including on retries.
func writeFile(path string, mode os.FileMode, replace bool, write func(io.Writer) error) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".cueback-*")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	if err := write(f); err != nil {
		return err
	}
	if err := f.Chmod(mode); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if replace {
		return os.Rename(f.Name(), path)
	}
	return os.Link(f.Name(), path)
}

func promptToken() (string, error) {
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	if err != nil {
		return "", failure("input", "Interactive login needs a terminal. Pipe a secret using --token-stdin.")
	}
	defer tty.Close()
	stty := func(args ...string) ([]byte, error) {
		cmd := exec.Command("/bin/stty", args...)
		cmd.Stdin = tty
		return cmd.Output()
	}
	state, err := stty("-g")
	if err != nil {
		return "", failure("input", "Cannot secure terminal input. Use --token-stdin with a file or pipe.")
	}
	interrupted := make(chan os.Signal, 1)
	signal.Notify(interrupted, os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	defer signal.Stop(interrupted)
	if _, err := stty("-echo"); err != nil {
		return "", failure("input", "Cannot hide terminal input. Use --token-stdin with a file or pipe.")
	}
	defer func() {
		_, _ = stty(strings.TrimSpace(string(state)))
		fmt.Fprintln(tty)
	}()
	fmt.Fprint(tty, "CueBack token: ")
	type line struct {
		text string
		err  error
	}
	done := make(chan line, 1)
	go func() {
		text, err := bufio.NewReader(io.LimitReader(tty, 4099)).ReadString('\n')
		done <- line{text, err}
	}()
	select {
	case value := <-done:
		if value.err != nil && !errors.Is(value.err, io.EOF) {
			return "", failure("input", "Could not read the token.")
		}
		return value.text, nil
	case <-interrupted:
		return "", failure("interrupted", "Login interrupted.")
	}
}

func login(address string, allowLAN, tokenStdin bool, timeout time.Duration) error {
	u, err := serviceURL(address, allowLAN)
	if err != nil {
		return err
	}
	var raw string
	if tokenStdin {
		info, err := os.Stdin.Stat()
		if err != nil || info.Mode()&os.ModeCharDevice != 0 {
			return failure("input", "Use --token-stdin with a pipe or file. Omit the flag for a hidden terminal prompt.")
		}
		data, err := io.ReadAll(io.LimitReader(os.Stdin, 4099))
		if err != nil {
			return failure("input", "Could not read the token.")
		}
		raw = string(data)
	} else {
		raw, err = promptToken()
		if err != nil {
			return err
		}
	}
	token := strings.TrimSuffix(strings.TrimSuffix(raw, "\n"), "\r")
	if !validToken(token) {
		return failure("input", "Expected one bearer token of up to 4096 printable characters.")
	}
	p := profile{URL: u, Token: token, AllowLAN: allowLAN}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	if _, err := newAPI(p).capabilities(ctx); err != nil {
		return err
	}
	path, err := profilePath()
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	if err := writeFile(path, 0600, true, func(w io.Writer) error { return json.NewEncoder(w).Encode(p) }); err != nil {
		return err
	}
	return output(object{"url": u, "profile": path})
}

func logout() error {
	path, err := profilePath()
	if err != nil {
		return err
	}
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return output(object{"profile_removed": true})
}
