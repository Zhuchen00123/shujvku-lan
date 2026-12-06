#!/bin/sh
# systemd 不可用时的 LAN API 启动回退。以 debian 身份运行。
set -eu

ROOT=/srv/shujvku
TOOLS="$ROOT/tools"
EMB="$ROOT/data/derived/embeddings"
LOGDIR=/srv/shujvku-admin/logs
RUNDIR="$ROOT/data/run"
PIDFILE="$RUNDIR/lan-api.pid"
LOG="$LOGDIR/lan-api.log"
EXPECTED_DEV=/dev/sda28
EXPECTED_UUID=104ce3a2-a5a2-463d-8844-6c293cce6089

fail() { echo "启动中止：$*" >&2; exit 1; }
mountpoint -q /srv || fail "/srv 不是挂载点"
DEV=$(findmnt -n -o SOURCE --target /srv | head -1)
UUID=$(findmnt -n -o UUID --target /srv | head -1)
[ "$DEV" = "$EXPECTED_DEV" ] || fail "/srv 设备不匹配"
[ "$UUID" = "$EXPECTED_UUID" ] || fail "/srv UUID 不匹配"
[ -s "$EMB/lan.env" ] || fail "缺少 $EMB/lan.env"
[ -s "$EMB/lan-api.crt" ] && [ -s "$EMB/lan-api.key" ] || fail "缺少 HTTPS 证书或私钥"

set -a
. "$EMB/lan.env"
set +a
mkdir -p "$LOGDIR" "$RUNDIR"
touch "$LOG"

if [ -s "$PIDFILE" ]; then
    set -- $(cat "$PIDFILE")
    OLD=${1:-}
    OLD_START=${2:-}
    if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
        NOW_START=$(awk '{print $22}' "/proc/$OLD/stat" 2>/dev/null || true)
        CMD=$(tr '\000' ' ' < "/proc/$OLD/cmdline" 2>/dev/null || true)
        case "$CMD" in
            *"$TOOLS/lan_api.py"*)
                if [ -z "$OLD_START" ] || [ "$OLD_START" = "$NOW_START" ]; then
                    echo "已在运行 pid=$OLD"
                    exit 0
                fi
                ;;
        esac
    fi
    rm -f "$PIDFILE"
fi

HOST=$(ip -4 -o addr show dev "${SHUJVKU_INTERFACE:-wlan0}" | awk '{split($4,a,"/"); print a[1]; exit}')
[ -n "$HOST" ] || fail "网卡没有 IPv4"
PORT="${SHUJVKU_PORT:-8766}"

PYTHONPATH="$ROOT/pylib" PYTHONDONTWRITEBYTECODE=1 \
setsid "$ROOT/venv/bin/python" "$TOOLS/lan_api.py" \
    --interface "${SHUJVKU_INTERFACE:-wlan0}" \
    --bind-device "${SHUJVKU_INTERFACE:-wlan0}" --port "$PORT" \
    --cert "$EMB/lan-api.crt" --key "$EMB/lan-api.key" \
    --token-env SHUJVKU_TOKEN >> "$LOG" 2>&1 &
PID=$!
START=$(awk '{print $22}' "/proc/$PID/stat")
printf '%s %s\n' "$PID" "$START" > "$PIDFILE"

for _ in $(seq 1 30); do
    if curl -fsS --cacert "$EMB/lan-api.crt" "https://$HOST:$PORT/health" >/dev/null 2>&1; then
        echo "LAN API 已启动 pid=$PID https://$HOST:$PORT"
        exit 0
    fi
    if ! kill -0 "$PID" 2>/dev/null; then
        fail "进程退出，见 $LOG"
    fi
    sleep 1
done
fail "健康检查超时，见 $LOG"
