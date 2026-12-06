# Shujvku 向量检索与局域网 Agent API

面向中文文科参考资料库的本地工具链：FTS5 + Cloudflare EmbeddingGemma 混合检索、页级正文/Markdown/PDF 回溯、增量向量构建，以及可供局域网其他 agent 使用的只读 HTTPS API 和 Agent Skill。

**公开仓只包含代码、测试和文档，不包含任何书籍、扫描页、向量库、凭据或证书。**

## 功能

- 68 本书 / 17,421 页的页级检索与回溯（数据由使用者自行提供）
- FTS5 trigram、768 维向量、RRF 混合检索
- 文本与图版增量嵌入，内容哈希跳过未变条目
- 稳定的 `(book_id, pdf_page)` 标识
- localhost 网页包装层，兼容原有 `/api/search`
- LAN HTTPS API：书目、检索、页 JSON、Markdown 区间、原版 PDF Range、扫描页、图版
- 可信 LAN 的 bearer token + 自签名 CA
- 可复制到 Agent Skills 兼容宿主的 `shujvku-lan` Skill

## 目录

```text
tools/
├── vdb/                 构建、存储、检索、评测、共享服务
├── lan_api.py           LAN HTTPS 只读 API
├── reference_library_hybrid.py  localhost 兼容包装层
├── install_lan.sh       LAN 服务安装
├── start_lan.sh / stop_lan.sh / rollback_lan.sh
├── shujvku-lan.service
├── skills/shujvku-lan/  Agent Skill + stdlib helper
└── tests/               10 套离线/HTTP/回归测试
docs/vector_db_plan.md  设计与审核记录
AGENTS.md               部署与数据边界
```

## 快速开始

```bash
sudo -u debian sh install.sh
sudo install -m 0755 -o root -o root tools/install_lan.sh \
    /usr/local/sbin/shujvku-install-lan
sudo /usr/local/sbin/shujvku-install-lan
```

`install.sh` 把工具链安装到 `/srv/shujvku`；`install_lan.sh` 核对 `/srv` 挂载、生成 token/证书、安装 systemd 单元并启动 API。

详细说明见 [tools/README.md](tools/README.md)。

## LAN Agent Skill

把 `tools/skills/shujvku-lan/` 复制到目标 agent 的 skill root，例如：

```text
~/.agents/skills/shujvku-lan/
```

配置：

```bash
export SHUJVKU_URL='https://192.168.1.122:8766'
export SHUJVKU_TOKEN='...'
export SHUJVKU_CA='/path/to/lan-api.crt'
```

Skill 不会携带 Cloudflare 凭据，也不包含 token。

## 测试

```bash
for t in tools/tests/test_*.py; do
  python3 "$t"
done
```

测试覆盖：向量存储、增量构建、跨线程检索、书过滤、降级语义、localhost HTTP 兼容、LAN TLS/鉴权、PDF Range、Markdown、Skill helper 与重定向安全。

## 安全与数据边界

- LAN 服务只绑定指定网卡，不提供 WAN 入口。
- 书库、扫描页和向量库不进入本仓库。
- `lan.env`、`lan-api.key`、`cf.env`、任何 `*.sqlite3*` 均被 `.gitignore` 排除。
- agent 不得把馆藏转发到其他外部服务；外部模型上下文需所有者单独批准。
