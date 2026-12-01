#!/bin/bash
set -euo pipefail

# Linux-only window smoke. Run inside the desktop verification image or another
# environment with Xvfb, openbox, dbus-run-session, xdotool and the Tauri build.

app="${CUEBACK_APP:-$(cd "$(dirname "$0")/../src-tauri" && pwd)/target/debug/cueback-desktop}"
test -x "$app"

if [ "${CUEBACK_SMOKE_SESSION:-0}" != "1" ]; then
  script=$(readlink -f "$0")
  smoke="${SMOKE_DIR:-$(mktemp -d "${TMPDIR:-/tmp}/cueback-model-smoke.XXXXXX")}"
  export SMOKE_DIR="$smoke"
  export DISPLAY="${DISPLAY:-:99}"
  export XDG_DATA_HOME="${XDG_DATA_HOME:-$smoke/data}"
  export XDG_CACHE_HOME="${XDG_CACHE_HOME:-$smoke/cache}"
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-$smoke/runtime}"
  mkdir -p "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_RUNTIME_DIR"
  chmod 700 "$XDG_RUNTIME_DIR"
  Xvfb "$DISPLAY" -screen 0 1280x1000x24 -nolisten tcp -ac >"$smoke/xvfb.log" 2>&1 &
  xvfb=$!
  sleep 1
  openbox >"$smoke/openbox.log" 2>&1 &
  openbox_pid=$!
  trap 'kill "$openbox_pid" "$xvfb" 2>/dev/null || true' EXIT
  sleep 1
  CUEBACK_SMOKE_SESSION=1 CUEBACK_APP="$app" dbus-run-session -- bash "$script"
  exit
fi

smoke="$SMOKE_DIR"
config="$XDG_DATA_HOME/app.cueback.desktop/launcher.json"
model="$smoke/ui-smoke.litertlm"
app_pid=""

window_by_title() {
  local wanted="$1" window title
  for window in $(xdotool search --class cueback-desktop 2>/dev/null || true); do
    title=$(xdotool getwindowname "$window" 2>/dev/null || true)
    if [ "$title" = "$wanted" ]; then
      printf '%s\n' "$window"
      return 0
    fi
  done
  return 1
}

wait_for_title() {
  local title="$1" window
  for _ in $(seq 1 80); do
    if window=$(window_by_title "$title"); then
      printf '%s\n' "$window"
      return 0
    fi
    sleep .2
  done
  echo "window '$title' did not appear" >&2
  return 1
}

start_app() {
  local phase="$1" launcher
  "$app" >"$smoke/app-$phase.log" 2>&1 &
  app_pid=$!
  launcher=$(wait_for_title "CueBack 闪回")
  sleep 1.2
  printf '%s\n' "$launcher"
}

stop_app() {
  if [ -n "$app_pid" ] && kill -0 "$app_pid" 2>/dev/null; then
    kill "$app_pid"
    wait "$app_pid" || true
  fi
  app_pid=""
}

screenshot() {
  if command -v import >/dev/null 2>&1; then
    import -window root "$smoke/$1.png"
  fi
}

trap 'stop_app' EXIT
printf 'LITERTLM smoke fixture\n' >"$model"

launcher=$(start_app initial)
screenshot initial
xdotool windowactivate --sync "$launcher"
xdotool mousemove --window "$launcher" 126 293 click 1
for _ in $(seq 1 40); do
  focused=$(xdotool getwindowfocus 2>/dev/null || true)
  title=$(xdotool getwindowname "$focused" 2>/dev/null || true)
  [ "$title" = "选择本地 .litertlm 模型" ] && break
  sleep .1
done
test "$title" = "选择本地 .litertlm 模型"
xdotool key ctrl+l
sleep .2
xdotool key ctrl+a
xdotool type --delay 10 "$model"
sleep .2
xdotool key Return
for _ in $(seq 1 40); do
  [ -f "$config" ] && grep -Fq "\"model\":\"$model\"" "$config" && break
  sleep .1
done
grep -Fq "\"model\":\"$model\"" "$config"
screenshot bound
stop_app

launcher=$(start_app restart)
grep -Fq "\"model\":\"$model\"" "$config"
screenshot restart
stop_app

mv "$model" "$smoke/ui-smoke.hidden"
launcher=$(start_app missing)
xdotool windowactivate --sync "$launcher"
xdotool mousemove --window "$launcher" 126 413 click 1
sleep 1
if window_by_title "CueBack · 个人媒体库" >/dev/null; then
  echo "missing model unexpectedly opened the personal window" >&2
  exit 1
fi
helpers=$(ps -eo ppid=,args= | awk -v parent="$app_pid" '$1 == parent && ($0 ~ /-m cueback serve/ || $0 ~ /cueback-service serve/) { print }')
if [ -n "$helpers" ]; then
  echo "missing model unexpectedly launched the personal helper" >&2
  exit 1
fi
screenshot missing

xdotool mousemove --window "$launcher" 188 336 click 1
for _ in $(seq 1 30); do
  grep -Fq '"model":null' "$config" && break
  sleep .1
done
grep -Fq '"model":null' "$config"
screenshot cleared
stop_app

echo "Model binding smoke passed: $smoke"
