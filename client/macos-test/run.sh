#!/bin/sh
# Run from a Mac terminal. The CLI reads its secret directly from /dev/tty.
set +x
set -eu
umask u=rwx,go=
unset CDPATH CUEBACK_URL CUEBACK_TOKEN CUEBACK_ALLOW_INSECURE_LAN

usage() {
    printf '%s\n' '用法: /bin/sh run.sh --server URL [--allow-insecure-lan] [--library 库名或ID] [--query 查询]' \
        '       [--packages ZIP目录] [--cli 已有CLI绝对路径 [--cli-sha256 可信摘要]] [--reuse-login]' \
        '也可用 CUEBACK_TEST_SERVER 指定服务。默认库为 cinema-sample，默认查询为“电影镜头”。'
}
fail() { printf '%s\n' "$1" >&2; exit "${2:-1}"; }

server=${CUEBACK_TEST_SERVER:-}
library=cinema-sample
query=电影镜头
packages=''
cli=''
custom_hash=''
allow_lan=no
reuse=no
while [ "$#" -gt 0 ]; do
    case $1 in
        --server|--library|--query|--packages|--cli|--cli-sha256)
            [ "$#" -ge 2 ] && [ -n "$2" ] || fail '选项缺少值。' 2
            case $1 in
                --server) server=$2 ;; --library) library=$2 ;; --query) query=$2 ;;
                --packages) packages=$2 ;; --cli) cli=$2 ;; --cli-sha256) custom_hash=$2 ;;
            esac
            shift 2 ;;
        --allow-insecure-lan) allow_lan=yes; shift ;;
        --reuse-login) reuse=yes; shift ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[ -n "$server" ] || fail '请用 --server 或 CUEBACK_TEST_SERVER 指定服务源。' 2
case $server in *'@'*|*'?'*|*'#'*) fail '服务地址仅接受协议、主机和可选端口。' 2 ;; esac
if [ -n "$custom_hash" ]; then
    [ -n "$cli" ] && [ "${#custom_hash}" -eq 64 ] || fail '--cli-sha256 需要 --cli 和 64 位小写十六进制摘要。' 2
    case $custom_hash in *[!0123456789abcdef]*) fail 'CLI 摘要格式错误。' 2 ;; esac
fi
case $cli in ''|/*) ;; *) fail '--cli 需要已安装可执行文件的绝对路径。' 2 ;; esac
[ "$(uname -s)" = Darwin ] || fail '此启动器需要在 macOS 终端运行。' 2
command -v node >/dev/null 2>&1 || fail '请在能运行 DSH 及其 Node.js 运行时的终端启动。' 127
command -v dsh >/dev/null 2>&1 || fail '当前终端找不到 dsh。' 127
kit=$(CDPATH='' cd -P "$(dirname "$0")" && pwd -P)

# /tmp is local on macOS even if the kit, HOME or TMPDIR is on SMB.
root=$(mktemp -d /tmp/cueback-mac.XXXXXXXX)
case $root in /tmp/cueback-mac.????????) ;; *) fail '无法确认临时目录。' ;; esac
stage=setup
dsh_exit=''
install_dir=''
staging=''
finisher=$kit/check.mjs
# shellcheck disable=SC2329 # Called by the exit trap.
finish() {
    saved_exit=$?
    trap - 0 HUP INT TERM
    set +e
    node "$finisher" finish "$root" "$stage" "$saved_exit" "$dsh_exit"
    result=$?
    case $staging in "$install_dir"/.install.????????) rm -rf "$staging" ;; esac
    rm -rf "${root:?}/.private" "$root/task"
    if [ -f "$root/report.json" ]; then printf '可回传报告  %s/report.json\n' "$root"; fi
    exit "$result"
}
trap finish 0
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$root/.private" "$root/task"
cp "$kit/check.mjs" "$kit/prompt.zh-CN.md" "$root/task/"
finisher=$root/task/check.mjs

stage=architecture
arch=$(uname -m)
if [ "$arch" = x86_64 ] && [ "$(sysctl -in sysctl.proc_translated 2>/dev/null || :)" = 1 ]; then arch=arm64; fi
case $arch in
    arm64|aarch64)
        arch=arm64
        archive=CueBack-CLI-macOS-Apple-Silicon.zip
        zip_hash=bb95aac9a4b4459e605056b0ecf1a792a584582a3c6888335f94b67b8aca5b3f
        cli_hash=4075615e6c56f2537b02c308c4233a9f7a450aaf0294a1f61484d01309d9a7e6 ;;
    x86_64)
        arch=amd64
        archive=CueBack-CLI-macOS-Intel.zip
        zip_hash=92627d516f36a83cad01e79eeaeafd6d33bd38fd70d24293aabc4d452f45faf3
        cli_hash=081f8126bbda3accd473cde7068c51d0036bfb4584786a8b41937c9d5f1436c1 ;;
    *) fail '只支持 Apple Silicon 和 Intel Mac。' ;;
esac
# Read via stdin so shasum never has to encode a pathname in its output.
has_hash() {
    [ -f "$1" ] || return 1
    sum=$(shasum -a 256 < "$1") || return 1
    [ "${sum%% *}" = "$2" ]
}
if [ -n "$cli" ]; then
    cli_hash=${custom_hash:-$cli_hash}
else
    install_dir="$HOME/Library/Application Support/CueBack DSH/cli/$arch-$cli_hash"
    installed=$install_dir/cueback
    path_cli=$(command -v cueback 2>/dev/null || :)
    for candidate in "$installed" "$path_cli" "$HOME/.local/bin/cueback" '/Applications/CueBack Team.app/Contents/MacOS/cueback'; do
        case $candidate in /*) ;; *) continue ;; esac
        if [ -x "$candidate" ] && has_hash "$candidate" "$cli_hash"; then cli=$candidate; break; fi
    done
    if [ -z "$cli" ]; then
        stage=archive
        if [ -z "$packages" ]; then
            packages=$kit
            if [ ! -f "$packages/$archive" ]; then packages=$kit/..; fi
        fi
        case $packages in /*) ;; *) packages=$(pwd -P)/$packages ;; esac
        [ -f "$packages/$archive" ] || fail "缺少 $archive，请核对共享目录或指定 --packages。"
        if [ -e "$installed" ] || [ -L "$installed" ]; then fail '用户级安装位置已有其他文件，请核实或用 --cli 选择安装。'; fi
        # ditto carries quarantine from the source archive to the local copy and extraction.
        ditto --qtn "$packages/$archive" "$root/.private/cli.zip"
        stage=archive_sha256
        has_hash "$root/.private/cli.zip" "$zip_hash" || fail 'ZIP 与发布时的 SHA-256 不符。'
        stage=install
        mkdir -p "$install_dir"
        staging=$(mktemp -d "$install_dir/.install.XXXXXXXX")
        ditto -x -k --qtn "$root/.private/cli.zip" "$staging"
        stage=binary_sha256
        if [ -L "$staging/cueback" ] || [ ! -x "$staging/cueback" ] || ! has_hash "$staging/cueback" "$cli_hash"; then
            fail '解包后的 CLI 或其 SHA-256 不符。'
        fi
        # link(2) publishes only to a free path and preserves quarantine and mode.
        # If another run won the race, check its published file.
        node -e 'try { require("node:fs").linkSync(process.argv[1], process.argv[2]) } catch { process.exit(1) }' \
            "$staging/cueback" "$installed" || has_hash "$installed" "$cli_hash" || fail '无法发布用户级 CLI。'
        cli=$installed
    fi
fi
stage=binary_sha256
if [ ! -x "$cli" ] || ! has_hash "$cli" "$cli_hash"; then fail '已有 CLI 不可执行或与可信 SHA-256 不符。'; fi

stage=auth
cd "$root"
node ./task/check.mjs auth "$cli" "$cli_hash" "$arch" "$server" "$library" "$query" "$allow_lan" "$reuse"
stage=dsh
dsh_exit=0
dsh headless - < ./task/prompt.zh-CN.md || dsh_exit=$?
exit "$dsh_exit"
