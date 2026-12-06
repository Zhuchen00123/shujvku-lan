#!/bin/sh
# 停止 systemd 与 setsid 两种 LAN API 进程。
set -eu

ROOT=/srv/shujvku
RUNDIR="$ROOT/data/run"
PIDFILE="$RUNDIR/lan-api.pid"

if [ "$(id -u)" -eq 0 ] && command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet shujvku-lan; then
        systemctl stop shujvku-lan
    fi
    systemctl disable shujvku-lan >/dev/null 2>&1 || true
fi

if [ -s "$PIDFILE" ]; then
    set -- $(cat "$PIDFILE")
    PID=${1:-}
    EXPECTED_START=${2:-}
    case "$PID" in
        ''|*[!0-9]*) echo "PID 文件内容无效" >&2; exit 1 ;;
    esac
    if kill -0 "$PID" 2>/dev/null; then
        NOW_START=$(awk '{print $22}' "/proc/$PID/stat")
        CMD=$(tr '\000' ' ' < "/proc/$PID/cmdline")
        case "$CMD" in
            *"$ROOT/tools/lan_api.py"*) : ;;
            *) echo "PID $PID 不是 lan_api.py，停止中止" >&2; exit 1 ;;
        esac
        if [ -n "$EXPECTED_START" ] && [ "$EXPECTED_START" != "$NOW_START" ]; then
            echo "PID $PID 已复用，停止中止" >&2
            exit 1
        fi
        PGRP=$(awk '{print $5}' "/proc/$PID/stat")
        if [ "$PGRP" = "$PID" ] && [ -x /bin/kill ]; then
            /bin/kill -TERM -- "-$PID"
        else
            kill -TERM "$PID"
        fi
        for _ in $(seq 1 40); do
            kill -0 "$PID" 2>/dev/null || break
            sleep 0.25
        done
        if kill -0 "$PID" 2>/dev/null; then
            if [ "$PGRP" = "$PID" ] && [ -x /bin/kill ]; then
                /bin/kill -KILL -- "-$PID"
            else
                kill -KILL "$PID"
            fi
        fi
        for _ in $(seq 1 20); do
            kill -0 "$PID" 2>/dev/null || break
            sleep 0.1
        done
        if kill -0 "$PID" 2>/dev/null; then
            echo "进程 $PID 未退出" >&2
            exit 1
        fi
    fi
    rm -f "$PIDFILE"
fi

if command -v ss >/dev/null 2>&1 && ss -lnt | grep -q ':8766 '; then
    echo "8766 仍在监听" >&2
    exit 1
fi

echo "LAN API 已停止"
