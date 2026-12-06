#!/bin/sh
# 部署混合检索：把向量库挪进项目、写凭据、装工具链。
# 以 debian 身份执行：sudo -u debian sh /srv/dsh/home/shujvku-build/deploy_hybrid.sh
set -eu

SRC=/srv/dsh/home/shujvku-build
DST=/srv/shujvku
EMB="$DST/data/derived/embeddings"

echo "== 1. 目录 =="
mkdir -p "$EMB"
echo "   $EMB"

echo "== 2. 向量库 =="
if [ -f "$SRC/data/vectors.sqlite3" ]; then
    cp -f "$SRC/data/vectors.sqlite3" "$EMB/vectors.sqlite3"
    chown debian:debian "$EMB/vectors.sqlite3"
    chmod 644 "$EMB/vectors.sqlite3"
    echo "   已复制 $(du -h "$EMB/vectors.sqlite3" | cut -f1)"
else
    echo "   跳过：$SRC/data/vectors.sqlite3 不存在"
fi

echo "== 3. 凭据 =="
if [ -n "${CF_ACCOUNT_ID:-}" ] && [ -n "${CF_API_TOKEN:-}" ]; then
    umask 077
    printf 'CF_ACCOUNT_ID=%s\nCF_API_TOKEN=%s\n' "$CF_ACCOUNT_ID" "$CF_API_TOKEN" > "$EMB/cf.env"
    chown debian:debian "$EMB/cf.env"
    echo "   已写入 $EMB/cf.env（600）"
else
    echo "   跳过：未设置 CF_ACCOUNT_ID / CF_API_TOKEN"
    echo "   手动创建：printf 'CF_ACCOUNT_ID=...\\nCF_API_TOKEN=...\\n' > $EMB/cf.env && chmod 600 $EMB/cf.env"
fi

echo "== 4. 工具链 =="
if [ -f "$SRC/install.sh" ]; then
    sh "$SRC/install.sh"
else
    echo "   跳过：找不到 $SRC/install.sh"
fi

echo "== 5. AGENTS.md =="
if [ -f "$SRC/AGENTS.md" ]; then
    if [ -f "$DST/AGENTS.md" ]; then
        cp -f "$DST/AGENTS.md" "$DST/AGENTS.md.bak.$(date +%Y%m%d%H%M%S)"
        echo "   旧版已备份"
    fi
    cp -f "$SRC/AGENTS.md" "$DST/AGENTS.md"
    chown debian:debian "$DST/AGENTS.md"
    echo "   已更新（$(wc -l < "$DST/AGENTS.md") 行）"
else
    echo "   跳过：找不到 $SRC/AGENTS.md"
fi

echo "== 6. 自检 =="
if [ -x "$DST/venv/bin/python" ] && [ -f "$DST/data/derived/embeddings/vectors.sqlite3" ]; then
    cd "$DST"
    PYTHONPATH="$DST/pylib" "$DST/venv/bin/python" tools/reference_library_hybrid.py \
        --embeddings "$EMB/vectors.sqlite3" search "反切注音的方法" --mode hybrid --limit 1
else
    echo "   跳过：venv 或向量库缺失"
fi

echo
echo "完成。启动服务："
echo "  cd $DST"
echo "  PYTHONPATH=$DST/pylib ./venv/bin/python tools/reference_library_hybrid.py serve --port 8765"
