#!/bin/sh
# 回滚 LAN API 与共享检索模块。推荐：
# sudo install -m 0755 -o root -o root tools/rollback_lan.sh /usr/local/sbin/shujvku-rollback-lan
# sudo /usr/local/sbin/shujvku-rollback-lan [BACKUP_DIR]
set -eu

ROOT=/srv/shujvku
TOOLS="$ROOT/tools"
EMB="$ROOT/data/derived/embeddings"
ADMIN=/srv/shujvku-admin
BACKUP=${1:-}
[ "$(id -u)" -eq 0 ] || { echo "需要 root" >&2; exit 1; }
if [ -z "$BACKUP" ] && [ -s "$ADMIN/last-backup" ]; then
    BACKUP=$(cat "$ADMIN/last-backup")
fi
[ -n "$BACKUP" ] && [ -d "$BACKUP" ] && [ -f "$BACKUP/manifest" ] || {
    echo "未找到 root 备份" >&2; exit 2;
}

# root 只做 systemd 操作；应用进程由 debian 身份停止。
systemctl stop shujvku-lan >/dev/null 2>&1 || true
if [ -x "$TOOLS/stop_lan.sh" ]; then
    runuser -u debian -- "$TOOLS/stop_lan.sh"
fi

restore_key() {
    key=$1
    dest=$2
    state=$(awk -v k="$key" '$1 == k {print $2}' "$BACKUP/manifest")
    case "$state" in
        present)
            mkdir -p "$(dirname "$dest")"
            rm -rf "$dest"
            cp -a "$BACKUP/files/$key" "$dest"
            ;;
        missing)
            rm -rf "$dest"
            ;;
        *)
            echo "备份清单缺少 $key" >&2
            exit 1
            ;;
    esac
}

restore_key AGENTS.md "$ROOT/AGENTS.md"
restore_key tools/vdb "$ROOT/tools/vdb"
restore_key tools/reference_library_hybrid.py "$ROOT/tools/reference_library_hybrid.py"
restore_key tools/lan_api.py "$ROOT/tools/lan_api.py"
restore_key tools/install_lan.sh "$ROOT/tools/install_lan.sh"
restore_key tools/start_lan.sh "$ROOT/tools/start_lan.sh"
restore_key tools/stop_lan.sh "$ROOT/tools/stop_lan.sh"
restore_key tools/rollback_lan.sh "$ROOT/tools/rollback_lan.sh"
restore_key tools/shujvku-lan.service "$ROOT/tools/shujvku-lan.service"
restore_key tools/skills "$ROOT/tools/skills"
restore_key etc/systemd/system/shujvku-lan.service /etc/systemd/system/shujvku-lan.service
for name in lan.env lan-api.crt lan-api.key; do
    restore_key "lan-secrets/$name" "$EMB/$name"
done
chmod 600 "$EMB/lan.env" "$EMB/lan-api.key" 2>/dev/null || true
chmod 644 "$EMB/lan-api.crt" 2>/dev/null || true

systemctl daemon-reload || echo "警告：daemon-reload 失败，继续验证恢复结果" >&2
WAS_ACTIVE=$(cat "$BACKUP/service-active" 2>/dev/null || echo inactive)
WAS_ENABLED=$(cat "$BACKUP/service-enabled" 2>/dev/null || echo disabled)
WAS_FALLBACK=$(cat "$BACKUP/fallback-state" 2>/dev/null || echo missing)
HOST=$(ip -4 -o addr show dev wlan0 | awk '{split($4,a,"/"); print a[1]; exit}')
if { [ "$WAS_ACTIVE" = active ] || [ "$WAS_FALLBACK" = present ]; } && \
   [ -s "$EMB/lan-api.crt" ] && [ -s "$EMB/lan-api.key" ] && \
   ! openssl x509 -in "$EMB/lan-api.crt" -noout -checkip "$HOST" >/dev/null 2>&1; then
    echo "旧证书不含当前 IP，使用原私钥重签；客户端需重新分发 CA" >&2
    openssl req -new -x509 -key "$EMB/lan-api.key" -out "$EMB/lan-api.crt" \
        -days 3650 -subj "/CN=kebab-debian13.local" \
        -addext "subjectAltName=IP:$HOST,DNS:kebab-debian13.local" >/dev/null 2>&1
    chown debian:debian "$EMB/lan-api.crt"
    chmod 644 "$EMB/lan-api.crt"
fi
if [ -f /etc/systemd/system/shujvku-lan.service ] && [ "$WAS_ACTIVE" = active ]; then
    [ "$WAS_ENABLED" = enabled ] && systemctl enable shujvku-lan >/dev/null 2>&1 || true
    systemctl start shujvku-lan
    OK=0
    for _ in $(seq 1 30); do
        if curl -fsS --cacert "$EMB/lan-api.crt" "https://$HOST:8766/health" >/dev/null 2>&1; then
            OK=1; break
        fi
        sleep 1
    done
    [ "$OK" -eq 1 ] || { echo "旧 LAN 服务恢复后验收失败" >&2; exit 1; }
elif [ "$WAS_FALLBACK" = present ]; then
    systemctl stop shujvku-lan >/dev/null 2>&1 || true
    systemctl disable shujvku-lan >/dev/null 2>&1 || true
    runuser -u debian -- "$TOOLS/start_lan.sh"
elif [ -f /etc/systemd/system/shujvku-lan.service ]; then
    [ "$WAS_ENABLED" = enabled ] && systemctl enable shujvku-lan >/dev/null 2>&1 || true
else
    systemctl disable shujvku-lan >/dev/null 2>&1 || true
fi

# localhost FTS 回归以 debian 运行应用代码。
if [ -f "$TOOLS/reference_library_hybrid.py" ]; then
    runuser -u debian -- env PYTHONPATH="$ROOT/pylib" "$ROOT/venv/bin/python" \
        "$TOOLS/reference_library_hybrid.py" search "反切" --mode fts --limit 1 >/dev/null
else
    runuser -u debian -- env PYTHONPATH="$ROOT/pylib" "$ROOT/venv/bin/python" \
        "$ROOT/current/scripts/reference_library.py" search "反切" --limit 1 >/dev/null
fi

echo "回滚完成，root 备份：$BACKUP"
