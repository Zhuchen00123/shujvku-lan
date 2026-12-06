#!/bin/sh
# 以 debian（或 root）身份执行，把工具链装进 /srv/shujvku。
# dsh 用户对 /srv/shujvku 无写权限，所以必须由有权限的账号跑这一份。
set -eu
[ "$(id -u)" -ne 0 ] || { echo "请用 debian 身份运行：sudo -u debian sh install.sh" >&2; exit 1; }

SRC="$(cd "$(dirname "$0")" && pwd)"
DST=/srv/shujvku

findmnt --mountpoint /srv >/dev/null || { echo "!! /srv 未挂载，中止"; exit 1; }
case "$(findmnt -no SOURCE --mountpoint /srv)" in
  /dev/sda28) : ;;
  *) echo "!! /srv 不是预期的 /dev/sda28，中止"; exit 1 ;;
esac

echo "== 1. 目录与覆盖前备份 =="
mkdir -p "$DST/tools" "$DST/data/derived/embeddings" "$DST/docs" \
    "$DST/data/backups" "$DST/data/run" "$DST/data/tmp" "$DST/data/cache"
BACKUP="$DST/data/backups/pre-lan-$(date +%Y%m%d%H%M%S)"
mkdir -p "$BACKUP/tools"
: > "$BACKUP/manifest"
for rel in AGENTS.md tools/vdb tools/reference_library_hybrid.py tools/lan_api.py \
           tools/skills tools/shujvku-lan.service; do
    if [ -e "$DST/$rel" ]; then
        mkdir -p "$(dirname "$BACKUP/$rel")"
        cp -a "$DST/$rel" "$BACKUP/$rel"
        printf '%s present\n' "$rel" >> "$BACKUP/manifest"
    else
        printf '%s missing\n' "$rel" >> "$BACKUP/manifest"
    fi
done
if [ -f /etc/systemd/system/shujvku-lan.service ]; then
    cp -p /etc/systemd/system/shujvku-lan.service "$BACKUP/shujvku-lan.service"
fi
printf '%s\n' "$BACKUP" > "$DST/data/run/lan-last-backup"
echo "   备份：$BACKUP"

echo "== 2. venv（只有 numpy）=="
if [ ! -x "$DST/venv/bin/python" ]; then
  python3 -m venv "$DST/venv"
  "$DST/venv/bin/python" -m ensurepip --upgrade >/dev/null
fi
export PIP_CACHE_DIR="$DST/data/cache/pip"
export TMPDIR="$DST/data/tmp"
"$DST/venv/bin/python" -m pip install -q numpy
"$DST/venv/bin/python" -c "import numpy; print('   numpy', numpy.__version__)"

echo "== 3. 覆盖前测试（不调 Cloudflare）=="
cd "$SRC/tools"
"$DST/venv/bin/python" -m vdb stats >/dev/null 2>&1 || echo "   (库还没建，stats 跳过)"
for test in test_vdb.py test_regressions.py test_hybrid_wrapper.py \
            test_lan_search.py test_lan_service.py test_lan_scope.py \
            test_localhost_http.py test_lan_api.py test_lan_cli.py test_skill_helper.py; do
    LOG="$DST/data/run/test-${test%.py}.log"
    if ! "$DST/venv/bin/python" "tests/$test" > "$LOG" 2>&1; then
        cat "$LOG"
        echo "!! 测试失败：$test；未覆盖线上工具链" >&2
        exit 1
    fi
    tail -1 "$LOG"
done

echo "== 4. 工具链 =="
rm -rf "$DST/tools/vdb"
cp -R "$SRC/tools/vdb" "$DST/tools/vdb"
cp -f "$SRC/tools/README.md" "$DST/tools/README.md"
cp -f "$SRC/tools/eval_queries.jsonl" "$DST/tools/eval_queries.jsonl"
cp -f "$SRC/tools/migrate_v1.py" "$DST/tools/migrate_v1.py"
cp -f "$SRC/tools/reference_library_hybrid.py" "$DST/tools/reference_library_hybrid.py"
cp -f "$SRC/tools/lan_api.py" "$DST/tools/lan_api.py"
cp -f "$SRC/tools/lan_api.env.example" "$DST/tools/lan_api.env.example"
cp -f "$SRC/tools/shujvku-lan.service" "$DST/tools/shujvku-lan.service"
cp -f "$SRC/tools/install_lan.sh" "$DST/tools/install_lan.sh"
cp -f "$SRC/tools/start_lan.sh" "$DST/tools/start_lan.sh"
cp -f "$SRC/tools/stop_lan.sh" "$DST/tools/stop_lan.sh"
cp -f "$SRC/tools/rollback_lan.sh" "$DST/tools/rollback_lan.sh"
rm -rf "$DST/tools/skills"
cp -R "$SRC/tools/skills" "$DST/tools/skills"
rm -rf "$DST/tools/tests"
cp -R "$SRC/tools/tests" "$DST/tools/tests"
find "$DST/tools" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
chmod +x "$DST/tools/install_lan.sh" "$DST/tools/start_lan.sh" \
    "$DST/tools/stop_lan.sh" "$DST/tools/rollback_lan.sh" \
    "$DST/tools/skills/shujvku-lan/scripts/shujvku.py"

echo "== 5. 文档 =="
cp -f "$SRC/docs/vector_db_plan.md" "$DST/docs/vector_db_plan.md"
cp -f "$SRC/AGENTS.md" "$DST/AGENTS.md"

echo "== 6. 安装后导入检查 =="
cd "$DST/tools"
"$DST/venv/bin/python" -c "
import sys; sys.path.insert(0,'.')
import vdb, vdb.service, lan_api
print('   模块导入 OK', vdb.__version__)
"

cat <<'EOF'

装好了。下一步：

  export CF_ACCOUNT_ID=...
  export CF_API_TOKEN=...
  cd /srv/shujvku/tools

  # 先看差异，不写库
  ../venv/bin/python -m vdb build --dry-run

  # 确认可以外发后再真跑
  ../venv/bin/python -m vdb build --allow-corpus-egress

  # 检索
  ../venv/bin/python -m vdb search "反切注音的原理" --limit 5

  # 安装局域网 HTTPS API（先把特权入口交给 root 管理）
  sudo install -m 0755 -o root -o root tools/install_lan.sh /usr/local/sbin/shujvku-install-lan
  sudo /usr/local/sbin/shujvku-install-lan

注意：--allow-corpus-egress 意味着馆藏正文会被发送到 Cloudflare；
LAN Skill 只分发 SHUJVKU_TOKEN 和公开证书，不分发 lan.env。
EOF
