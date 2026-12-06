#!/bin/sh
# 安装/更新 LAN API。推荐先：
# sudo install -m 0755 -o root -o root tools/install_lan.sh /usr/local/sbin/shujvku-install-lan
# sudo /usr/local/sbin/shujvku-install-lan
set -eu

ROOT=/srv/shujvku
TOOLS="$ROOT/tools"
EMB="$ROOT/data/derived/embeddings"
RUNDIR="$ROOT/data/run"
ADMIN=/srv/shujvku-admin
LOGDIR="$ADMIN/logs"
EXPECTED_DEV=/dev/sda28
EXPECTED_UUID=104ce3a2-a5a2-463d-8844-6c293cce6089
ROTATE=0

fail() { echo "安装中止：$*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || fail "需要 root"

if [ "$0" != "/usr/local/sbin/shujvku-install-lan" ]; then
    install -m 0755 -o root -o root "$0" /usr/local/sbin/shujvku-install-lan
    exec /usr/local/sbin/shujvku-install-lan "$@"
fi

for arg in "$@"; do
    case "$arg" in
        --rotate-token) ROTATE=1 ;;
        *) fail "未知参数：$arg" ;;
    esac
done

mountpoint -q /srv || fail "/srv 不是挂载点"
DEV=$(findmnt -n -o SOURCE --target /srv | head -1)
UUID=$(findmnt -n -o UUID --target /srv | head -1)
[ "$DEV" = "$EXPECTED_DEV" ] || fail "/srv 设备是 $DEV，预期 $EXPECTED_DEV"
[ "$UUID" = "$EXPECTED_UUID" ] || fail "/srv UUID 是 $UUID，预期 $EXPECTED_UUID"
command -v openssl >/dev/null || fail "缺少 openssl"
[ -x "$ROOT/venv/bin/python" ] || fail "缺少 $ROOT/venv/bin/python"
[ -f "$TOOLS/lan_api.py" ] || fail "缺少 $TOOLS/lan_api.py"
[ -d "$EMB" ] && [ ! -L "$EMB" ] || fail "$EMB 必须是真实目录"
[ "$(readlink -f "$EMB")" = "$ROOT/data/derived/embeddings" ] || fail "$EMB 路径异常"

mkdir -p "$RUNDIR" "$ADMIN/backups" "$ADMIN/staging" "$LOGDIR"
chown debian:debian "$RUNDIR"
chmod 700 "$ADMIN" "$ADMIN/backups" "$ADMIN/staging"
chown root:debian "$LOGDIR"
chmod 775 "$LOGDIR"

# 失败时用 root 独占的回滚入口恢复快照。
BACKUP=""
SUCCESS=0
if [ -f "$TOOLS/rollback_lan.sh" ]; then
    install -m 0755 -o root -o root "$TOOLS/rollback_lan.sh" /usr/local/sbin/shujvku-rollback-lan
fi
cleanup_on_failure() {
    rc=$?
    if [ "$rc" -ne 0 ] && [ "$SUCCESS" -ne 1 ] && [ -n "$BACKUP" ] && \
       [ -f "$BACKUP/manifest" ] && [ -x /usr/local/sbin/shujvku-rollback-lan ]; then
        echo "安装失败，自动回滚到 $BACKUP" >&2
        /usr/local/sbin/shujvku-rollback-lan "$BACKUP" || true
    fi
}
trap cleanup_on_failure EXIT

# 记录变更前服务状态，再停止旧实例。
PRE_ENABLED=disabled
PRE_ACTIVE=inactive
PRE_FALLBACK=missing
[ -s "$RUNDIR/lan-api.pid" ] && PRE_FALLBACK=present || true
if command -v systemctl >/dev/null 2>&1; then
    systemctl is-enabled shujvku-lan >/dev/null 2>&1 && PRE_ENABLED=enabled || true
    systemctl is-active shujvku-lan >/dev/null 2>&1 && PRE_ACTIVE=active || true
fi

# 每次变更都做 root 独占的完整快照，并记录缺失项和服务状态。
# 若 install.sh 刚做过覆盖前备份，工具链以该基线为准，避免快照到新版。
BASE=""
if [ -s "$RUNDIR/lan-last-backup" ]; then
    CANDIDATE=$(cat "$RUNDIR/lan-last-backup")
    if [ -d "$CANDIDATE" ] && [ -f "$CANDIDATE/manifest" ]; then BASE=$CANDIDATE; fi
fi
BACKUP=$(mktemp -d "$ADMIN/backups/lan-$(date +%Y%m%d%H%M%S)-XXXXXX")
mkdir -p "$BACKUP/files" "$BACKUP/lan-secrets"
: > "$BACKUP/manifest"
snapshot() {
    key=$1
    src=$2
    if [ -n "$BASE" ] && awk -v k="$key" '$1 == k {found=1} END {exit !found}' "$BASE/manifest"; then
        if [ -e "$BASE/$key" ]; then
            printf '%s present\n' "$key" >> "$BACKUP/manifest"
            mkdir -p "$(dirname "$BACKUP/files/$key")"
            cp -a "$BASE/$key" "$BACKUP/files/$key"
        else
            printf '%s missing\n' "$key" >> "$BACKUP/manifest"
        fi
        return
    fi
    if [ -e "$src" ]; then
        printf '%s present\n' "$key" >> "$BACKUP/manifest"
        mkdir -p "$(dirname "$BACKUP/files/$key")"
        cp -a "$src" "$BACKUP/files/$key"
    else
        printf '%s missing\n' "$key" >> "$BACKUP/manifest"
    fi
}
snapshot AGENTS.md "$ROOT/AGENTS.md"
snapshot tools/vdb "$ROOT/tools/vdb"
snapshot tools/reference_library_hybrid.py "$ROOT/tools/reference_library_hybrid.py"
snapshot tools/lan_api.py "$ROOT/tools/lan_api.py"
snapshot tools/install_lan.sh "$ROOT/tools/install_lan.sh"
snapshot tools/start_lan.sh "$ROOT/tools/start_lan.sh"
snapshot tools/stop_lan.sh "$ROOT/tools/stop_lan.sh"
snapshot tools/rollback_lan.sh "$ROOT/tools/rollback_lan.sh"
snapshot tools/shujvku-lan.service "$ROOT/tools/shujvku-lan.service"
snapshot tools/skills "$ROOT/tools/skills"
snapshot etc/systemd/system/shujvku-lan.service /etc/systemd/system/shujvku-lan.service
for name in lan.env lan-api.crt lan-api.key; do
    snapshot "lan-secrets/$name" "$EMB/$name"
done
printf '%s\n' "$PRE_ENABLED" > "$BACKUP/service-enabled"
printf '%s\n' "$PRE_ACTIVE" > "$BACKUP/service-active"
printf '%s\n' "$PRE_FALLBACK" > "$BACKUP/fallback-state"
printf '%s\n' "$BACKUP" > "$ADMIN/last-backup"
chmod 600 "$ADMIN/last-backup"

# 快照成功后才停旧实例，健康检查才不会命中旧进程。
if command -v systemctl >/dev/null 2>&1; then
    systemctl stop shujvku-lan >/dev/null 2>&1 || true
    systemctl disable shujvku-lan >/dev/null 2>&1 || true
fi
if [ -x "$TOOLS/stop_lan.sh" ]; then
    runuser -u debian -- "$TOOLS/stop_lan.sh"
fi
if command -v ss >/dev/null 2>&1 && ss -lnt | grep -q ':8766 '; then
    fail "旧实例仍在监听 8766"
fi

HOST=$(ip -4 -o addr show dev wlan0 | awk '{split($4,a,"/"); print a[1]; exit}')
[ -n "$HOST" ] || fail "wlan0 没有 IPv4 地址"

# 用数据解析生成 env；root 不执行 debian 可写的 shell 凭据文件。
python3 - "$EMB" "$ADMIN/staging" "$HOST" "$ROTATE" <<'PY'
import os
import secrets
import sys
from pathlib import Path

emb, staging, host, rotate = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "1"

def read_env(path):
    data = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data

data = read_env(emb / "lan.env")
data.update(read_env(emb / "cf.env"))
if rotate or not data.get("SHUJVKU_TOKEN"):
    data["SHUJVKU_TOKEN"] = secrets.token_urlsafe(32)
data.update({
    "SHUJVKU_HOST": host,
    "SHUJVKU_INTERFACE": "wlan0",
    "SHUJVKU_PORT": "8766",
})
order = ["CF_ACCOUNT_ID", "CF_API_TOKEN", "SHUJVKU_TOKEN", "SHUJVKU_HOST",
         "SHUJVKU_INTERFACE", "SHUJVKU_PORT"]
tmp = staging / "lan.env"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as out:
    for key in order:
        out.write(f"{key}={data.get(key, '')}\n")
os.replace(tmp, emb / "lan.env")
PY
chown debian:debian "$EMB/lan.env"
chmod 600 "$EMB/lan.env"

# 直接检查现有证书的 IP SAN，避免“先写新地址再比较”的循环漏洞。
CERT_OK=0
if [ -s "$EMB/lan-api.crt" ] && [ -s "$EMB/lan-api.key" ] && \
   openssl x509 -in "$EMB/lan-api.crt" -noout -checkip "$HOST" >/dev/null 2>&1 && \
   openssl x509 -in "$EMB/lan-api.crt" -noout -checkend 604800 >/dev/null 2>&1; then
    CERT_PUB=$(openssl x509 -in "$EMB/lan-api.crt" -pubkey -noout 2>/dev/null | \
        openssl pkey -pubin -outform DER 2>/dev/null | sha256sum | awk '{print $1}')
    KEY_PUB=$(openssl pkey -in "$EMB/lan-api.key" -pubout -outform DER 2>/dev/null | \
        sha256sum | awk '{print $1}')
    if [ -n "$CERT_PUB" ] && [ "$CERT_PUB" = "$KEY_PUB" ]; then CERT_OK=1; fi
fi
if [ "$CERT_OK" -ne 1 ]; then
    umask 077
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$ADMIN/staging/lan-api.key" -out "$ADMIN/staging/lan-api.crt" \
        -days 3650 -subj "/CN=kebab-debian13.local" \
        -addext "subjectAltName=IP:$HOST,DNS:kebab-debian13.local" \
        >/dev/null 2>&1
    python3 - "$ADMIN/staging" "$EMB" <<'PY'
import os
import sys
from pathlib import Path
staging, emb = Path(sys.argv[1]), Path(sys.argv[2])
for name in ("lan-api.key", "lan-api.crt"):
    os.replace(staging / name, emb / name)
PY
    echo "已生成 HTTPS 证书（IP $HOST）；客户端需重新分发 CA"
fi
chown debian:debian "$EMB/lan-api.crt" "$EMB/lan-api.key"
chmod 600 "$EMB/lan-api.key"
chmod 644 "$EMB/lan-api.crt"
# unit 内容嵌在 root 独占安装器中，不从 debian 可写目录加载。
cat > "$ADMIN/shujvku-lan.service" <<'UNIT'
[Unit]
Description=Shujvku LAN read-only HTTPS API
RequiresMountsFor=/srv
ConditionPathIsMountPoint=/srv
BindsTo=srv.mount
After=srv.mount

[Service]
Type=simple
User=debian
Group=debian
WorkingDirectory=/srv/shujvku
EnvironmentFile=/srv/shujvku/data/derived/embeddings/lan.env
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONPATH=/srv/shujvku/pylib
ExecStart=/srv/shujvku/venv/bin/python /srv/shujvku/tools/lan_api.py --interface wlan0 --bind-device wlan0 --port 8766 --cert /srv/shujvku/data/derived/embeddings/lan-api.crt --key /srv/shujvku/data/derived/embeddings/lan-api.key --token-env SHUJVKU_TOKEN
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/srv/shujvku/data/derived/embeddings /srv/shujvku-admin/logs
StandardOutput=append:/srv/shujvku-admin/logs/lan-api.log
StandardError=append:/srv/shujvku-admin/logs/lan-api.log
CapabilityBoundingSet=
LockPersonality=true
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
UNIT
chmod 644 "$ADMIN/shujvku-lan.service"
install -m 0644 -o root -o root "$ADMIN/shujvku-lan.service" /etc/systemd/system/shujvku-lan.service

STARTED=0
if command -v systemctl >/dev/null 2>&1; then
    if systemctl daemon-reload && systemctl enable shujvku-lan >/dev/null; then
        if systemctl restart shujvku-lan; then
            for _ in $(seq 1 30); do
                if curl -fsS --cacert "$EMB/lan-api.crt" "https://$HOST:8766/health" >/dev/null 2>&1; then
                    STARTED=1; break
                fi
                sleep 1
            done
        fi
    fi
fi
if [ "$STARTED" -ne 1 ]; then
    # fallback 前再次确保 systemd 路径已停且端口释放。
    systemctl stop shujvku-lan >/dev/null 2>&1 || true
    systemctl disable shujvku-lan >/dev/null 2>&1 || true
    systemctl reset-failed shujvku-lan >/dev/null 2>&1 || true
    if command -v ss >/dev/null 2>&1 && ss -lnt | grep -q ':8766 '; then
        fail "systemd 未通过验收且 8766 仍被占用，未启动 fallback"
    fi
    echo "systemd 未就绪，切换到 debian 的 setsid 入口"
    runuser -u debian -- "$TOOLS/start_lan.sh"
fi

# 验收以 debian 运行；token 从文件读，不出现在进程参数。
runuser -u debian -- python3 - "$EMB" "$HOST" <<'PY'
import json
import ssl
import sys
import urllib.request
from pathlib import Path

emb, host = Path(sys.argv[1]), sys.argv[2]
data = {}
for line in (emb / "lan.env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.startswith("#"):
        key, value = line.split("=", 1)
        data[key] = value
ctx = ssl.create_default_context(cafile=str(emb / "lan-api.crt"))
req = urllib.request.Request(
    f"https://{host}:8766/v1/capabilities",
    headers={"Authorization": "Bearer " + data["SHUJVKU_TOKEN"]})
with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
    cap = json.load(resp)
print(f"验收：release={cap['release']} books={cap['books']} pages={cap['pages']} "
      f"vectors={cap['vectors']} index_ready={cap['index_ready']}")
PY

SUCCESS=1
trap - EXIT

echo
echo "LAN API 已安装：https://$HOST:8766"
echo "证书：$EMB/lan-api.crt"
echo "root 备份：$BACKUP"
echo "agent 只分发 SHUJVKU_TOKEN 和公开证书，不要分发 lan.env。"
