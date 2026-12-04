// CueBack is a standalone HTTP client for the CueBack team service.
package main

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode/utf8"
)

const version = "0.1.0"
const schemaVersion = 1

//go:embed skill/SKILL.md
var skillText string

const help = `cueback — CueBack 团队服务的 Agent 客户端

cueback login --url URL [--token-stdin] [--allow-insecure-lan]
cueback logout
cueback status
cueback libraries
cueback search QUERY [--library ID]... [--limit 1..200]
cueback clip ID
cueback prepare ID [--wait]
cueback preview ID --output FILE
cueback trim ID --start-ms N --end-ms N
cueback skill show
cueback skill install [--dir SKILLS_DIRECTORY] [--force]
cueback --version

网络命令支持 --timeout SECONDS（默认 120）。查询与片段时间以原片毫秒为单位。
交互登录会隐藏令牌。自动化可从密钥管理器注入 CUEBACK_URL、CUEBACK_TOKEN。
可信私网 HTTP 需在登录时显式授权，环境变量模式使用 CUEBACK_ALLOW_INSECURE_LAN=1。
成功输出 JSON。skill show 输出 Markdown。查看调用及验证示例请运行 cueback skill show。
`

type object = map[string]any

type clientError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
	Status  int    `json:"http_status,omitempty"`
}

func (e *clientError) Error() string { return e.Message }

func failure(code, message string) error { return &clientError{Code: code, Message: message} }

func output(result object) error {
	result["schema_version"] = schemaVersion
	return json.NewEncoder(os.Stdout).Encode(result)
}

func flags(name string) *flag.FlagSet {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	return fs
}

// Permit flags on either side of the clip ID or query, and -- before a literal query.
func arguments(fs *flag.FlagSet, args []string, count int) ([]string, error) {
	var options, positional []string
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if arg == "--" {
			positional = append(positional, args[i+1:]...)
			break
		}
		if arg == "-" || !strings.HasPrefix(arg, "-") {
			positional = append(positional, arg)
			continue
		}
		name, _, inline := strings.Cut(strings.TrimPrefix(strings.TrimPrefix(arg, "-"), "-"), "=")
		if name == "help" || name == "h" {
			return nil, flag.ErrHelp
		}
		f := fs.Lookup(name)
		if f == nil {
			return nil, failure("usage", "Unknown option. Run cueback --help.")
		}
		options = append(options, arg)
		boolean, ok := f.Value.(interface{ IsBoolFlag() bool })
		if !inline && !(ok && boolean.IsBoolFlag()) {
			i++
			if i == len(args) {
				return nil, failure("usage", "Missing value for --"+name+".")
			}
			options = append(options, args[i])
		}
	}
	if err := fs.Parse(options); err != nil || len(positional) != count {
		return nil, failure("usage", "Invalid arguments for cueback "+fs.Name()+". Run cueback --help.")
	}
	return positional, nil
}

func skill(args []string) error {
	if len(args) == 1 && args[0] == "show" {
		_, err := io.WriteString(os.Stdout, skillText)
		return err
	}
	if len(args) > 0 && args[0] == "--help" {
		return flag.ErrHelp
	}
	if len(args) == 0 || args[0] != "install" {
		return failure("usage", "Use cueback skill show or cueback skill install [--dir SKILLS_DIRECTORY].")
	}
	fs := flags("skill install")
	dir := fs.String("dir", "", "parent skills directory")
	force := fs.Bool("force", false, "replace an edited skill")
	if _, err := arguments(fs, args[1:], 0); err != nil {
		return err
	}
	if *dir == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return err
		}
		*dir = filepath.Join(home, ".agents", "skills")
	}
	path, err := filepath.Abs(filepath.Join(*dir, "cueback", "SKILL.md"))
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return err
	}
	write := func(w io.Writer) error { _, err := io.WriteString(w, skillText); return err }
	err = writeFile(path, 0644, *force, write)
	if errors.Is(err, os.ErrExist) {
		old, readErr := os.ReadFile(path)
		if readErr != nil || string(old) != skillText {
			return failure("file_exists", "A different skill already exists. Review it before using --force.")
		}
		err = nil
	}
	if err != nil {
		return err
	}
	return output(object{"path": path})
}

func network(command string, args []string) error {
	fs := flags(command)
	timeout := fs.Int("timeout", 120, "total time in seconds")
	var address, out string
	var tokenStdin, allowLAN, wait bool
	var libraries []string
	var limit int
	var startMS, endMS int64
	count := 0
	switch command {
	case "login":
		fs.StringVar(&address, "url", "", "service origin")
		fs.BoolVar(&allowLAN, "allow-insecure-lan", false, "trust this private IP over HTTP")
		fs.BoolVar(&tokenStdin, "token-stdin", false, "read token from a pipe or file")
	case "status", "libraries":
	case "search":
		count = 1
		fs.IntVar(&limit, "limit", 20, "maximum results")
		fs.Func("library", "limit to this library ID (repeatable)", func(id string) error {
			if !validID(id) {
				return errors.New("invalid library ID")
			}
			libraries = append(libraries, id)
			return nil
		})
	case "clip":
		count = 1
	case "prepare":
		count = 1
		fs.BoolVar(&wait, "wait", false, "wait until the preview is ready")
	case "preview":
		count = 1
		fs.StringVar(&out, "output", "", "path to a new MP4 file")
	case "trim":
		count = 1
		fs.Int64Var(&startMS, "start-ms", -1, "inclusive source start in ms")
		fs.Int64Var(&endMS, "end-ms", -1, "exclusive source end in ms")
	default:
		return failure("usage", "Unknown command. Run cueback --help.")
	}
	pos, err := arguments(fs, args, count)
	if err != nil {
		return err
	}
	if *timeout < 1 || *timeout > 86400 {
		return failure("usage", "--timeout must be between 1 and 86400 seconds.")
	}
	if command == "login" {
		return login(address, allowLAN, tokenStdin, time.Duration(*timeout)*time.Second)
	}
	var value string
	if count > 0 {
		value = pos[0]
		if command == "search" {
			if strings.TrimSpace(value) == "" || utf8.RuneCountInString(value) > 2048 || limit < 1 || limit > 200 {
				return failure("usage", "Provide a query of 1–2048 characters and --limit between 1 and 200.")
			}
		} else if !validID(value) {
			return failure("usage", "Expected a clip ID returned by cueback search.")
		}
	}
	if command == "preview" && out == "" {
		return failure("usage", "Provide --output with a new file path.")
	}
	if command == "trim" && (startMS < 0 || endMS <= startMS) {
		return failure("usage", "Provide --start-ms and --end-ms with 0 <= start < end.")
	}
	p, err := activeProfile()
	if err != nil {
		return err
	}
	api := newAPI(p)
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(*timeout)*time.Second)
	defer cancel()
	switch command {
	case "status":
		caps, err := api.capabilities(ctx)
		if err != nil {
			return err
		}
		return output(object{"url": p.URL, "capabilities": caps})
	case "libraries":
		return api.libraries(ctx)
	case "search":
		return api.search(ctx, value, libraries, limit)
	case "clip", "trim":
		return api.clip(ctx, command, value, startMS, endMS)
	case "prepare":
		state, err := api.prepare(ctx, value, wait)
		if err != nil {
			return err
		}
		return output(object{"id": value, "state": state})
	default: // preview
		return api.preview(ctx, value, out)
	}
}

func run(args []string) error {
	if len(args) == 0 {
		return flag.ErrHelp
	}
	switch args[0] {
	case "--help", "-h", "help":
		return flag.ErrHelp
	case "--version", "version":
		fmt.Println("cueback", version)
		return nil
	case "skill":
		return skill(args[1:])
	case "logout":
		if _, err := arguments(flags("logout"), args[1:], 0); err != nil {
			return err
		}
		return logout()
	default:
		return network(args[0], args[1:])
	}
}

func main() {
	err := run(os.Args[1:])
	if errors.Is(err, flag.ErrHelp) {
		fmt.Print(help)
		return
	}
	if err == nil {
		return
	}
	var detail *clientError
	if !errors.As(err, &detail) {
		detail = &clientError{Code: "local_error", Message: err.Error()}
	}
	_ = json.NewEncoder(os.Stderr).Encode(object{"schema_version": schemaVersion, "error": detail})
	if detail.Code == "usage" {
		os.Exit(2)
	}
	os.Exit(1)
}
