# vdb · 文科语料向量检索工具链

给 `/srv/shujvku` 的 8,118 页语料加语义检索，与现有 FTS5 融合。
支持文本 / 图片 / 视频 / 音频，支持增量。

依赖只有 `numpy`。Python 3.10+。

---

## 安装

```bash
# 在 /srv 下建 venv（根盘只有 6.9G，别装到系统）
cd /srv/shujvku
python3 -m venv venv
./venv/bin/python -m ensurepip --upgrade
./venv/bin/python -m pip install numpy
```

已实测：`numpy 2.5.5` 有 aarch64 轮子，装得动。

## 环境变量

```bash
export CF_ACCOUNT_ID=<your-account-id>
export CF_API_TOKEN=<你的 token>
```

可选：

| 变量 | 默认 |
|---|---|
| `CF_MODEL` | `@cf/google/embeddinggemma-2` |
| `VDB_DIM` | `768`（Matryoshka 可设 256 等） |
| `VDB_ROOT` | `/srv/shujvku` |
| `VDB_LIBRARY_DB` | `$VDB_ROOT/current/data/derived/reference_library/library.sqlite3` |
| `VDB_VECTORS_DB` | `$VDB_ROOT/data/derived/embeddings/vectors.sqlite3` |

---

## 用法

### 建库

```bash
cd /srv/shujvku/tools
../venv/bin/python -m vdb build --allow-corpus-egress
```

**`--allow-corpus-egress` 是必须显式加的。** 不加会被拦：

```
拒绝执行：N 条内容将被发送到 Cloudflare。
AGENTS.md 规定馆藏『仅本地私有，不得外发』。
```

常用参数：

| 参数 | 作用 |
|---|---|
| `--limit N` | 只处理前 N 条（试跑） |
| `--kind text\|image\|video\|audio` | 只处理某类，可重复 |
| `--only-book ID` | 只处理某本书，可重复 |
| `--exclude-book ID` | 排除某本书（**正在转的书用这个**） |
| `--media-root DIR` | 扫描视频/音频的目录 |
| `--prune` | 删除"范围内但源已消失"的向量 |
| `--dry-run` | 只算差异，不写库不调 API |

### 检索

```bash
../venv/bin/python -m vdb search "反切注音的原理" --mode hybrid --limit 10
../venv/bin/python -m vdb search "陳新雄" --mode fts --json
```

`--mode`：`hybrid`（默认）/ `fts` / `vec`。

### 评测

```bash
../venv/bin/python -m vdb eval eval_queries.jsonl --k 10
```

`eval_queries.jsonl` 格式：

```jsonl
{"q": "汉代碑刻原始资料的搜集与拓本整理", "relevant": [["chenshumei_donghan_beili", 33]]}
```

### 运维

```bash
../venv/bin/python -m vdb stats     # 库状态、空间版本、各类条数
../venv/bin/python -m vdb verify    # 一致性校验：空间/快照/维度/归一化
```

---

## 设计要点

### 三层身份，缺一不可

| 字段 | 变了意味着 |
|---|---|
| `item_key` | 换了对象（`text:<book>:<page>:<chunk>`） |
| `input_sha` | 内容变了，只重算这一条 |
| `space_id` | 模型/维度/前缀/分块规则变了，**全库作废** |

只比内容哈希会在"原文没变但换了模型"时复用旧向量，所以 `space_id` 是独立的一层。

### 版本漂移保护

`vdb_meta.source_digest` 记录建库时的源库快照。检索时现场重算比对：

- 不匹配 → 向量分支**自动关闭**，退回 FTS，结果里带 `vector_reason`
- 不会出现"旧向量配新页面"这种静默错位

### 增量与删除

```
新增 / 更新 / 跳过 / 删除 四态，靠 (item_key, input_sha, space_id) 判定
```

`--prune` 只删除**本次枚举范围内**且源已消失的项，绝不跨书做全库差集。
每批写完立即提交，进程被杀可以重跑续上。

### 什么时候会发布新指纹

`source_digest` 只有同时满足以下条件才更新：

- 零失败
- 没有 `--limit`
- 源库指纹没变，**或**本次没有用 `--only-book` / `--exclude-book`

不满足时**不发布**，检索会自动退回 FTS，直到你跑一次不带书筛选的构建。
这是刻意的：宁可少召回，也不让"半套向量"冒充全量。

所以加完新书后的正确做法是**跑一次全量构建**（不带 `--only-book`）——
它本来就是增量的，只会算新书那部分。

### 正在转的书

`build` 只读发布包里的 `library.sqlite3`，**没入库的书天然不出现**。
已经入库但页数不全的，用 `--exclude-book` 挡掉，等转完再单独跑一次增量。

---

## API 契约（实测，2026-12-02）

```python
# 文本
POST /ai/run/@cf/google/embeddinggemma-2
{"input": ["a", "b"]}                    → data[i].embedding

# 图片 / 视频 / 音频：嵌套 messages，内层一条 = 一个向量
{"messages": [
   [{"role":"user","content":[{"type":"image_url",
     "image_url":{"url":"data:image/png;base64,..."}}]}],
   [{"role":"user","content":[{"type":"input_audio",
     "input_audio":{"data":"<b64>","format":"wav"}}]}]
]}
```

坑：

- `messages` **平铺**（不嵌套）= 整段对话一个向量
- 音频塞 `image_url` → 400 `expected image/* MIME type`
- 超过 8,192 token → 400 `code 8007`
- `/ai/v1/embeddings`（OpenAI 兼容）对 `embeddinggemma-2` 返回 400，只有 `/ai/run/` 可用

---

## 文件

```
tools/
├── vdb/
│   ├── config.py    配置、常量、space_id
│   ├── cf.py        Cloudflare 客户端（文本/图片/视频/音频）
│   ├── store.py     向量库 schema 与读写
│   ├── sources.py   从发布包枚举待嵌入单元、分块
│   ├── build.py     增量构建
│   ├── search.py    FTS5 + 向量 + RRF（线程安全、书过滤先于 top-k）
│   ├── service.py   共享检索服务（精确降级、锁、能力探测）
│   ├── eval.py      Recall@k / MRR / nDCG@10
│   └── cli.py       命令行
├── reference_library_hybrid.py  localhost 包装层
├── lan_api.py                   LAN HTTPS 只读 API
├── install_lan.sh / start_lan.sh / stop_lan.sh / rollback_lan.sh
├── shujvku-lan.service
├── lan_api.env.example
├── skills/shujvku-lan/          可复制到其他 agent 的 Skill
├── tests/                       10 套测试
├── eval_queries.jsonl
└── README.md
```

数据落在 `$VDB_ROOT/data/derived/embeddings/vectors.sqlite3`，
**不进发布包、不进 `current/`**——`reference_library.py build` 会整库重建，派生数据写进去必丢。


---

## 混合检索接入服务（P3）

不改发布包里的 `reference_library.py`，用运行时补丁在外面加一层。

### 启动

```bash
cd /srv/shujvku
PYTHONPATH=/srv/shujvku/pylib ./venv/bin/python tools/reference_library_hybrid.py \
    serve --port 8765 \
    --embeddings /srv/shujvku/data/derived/embeddings/vectors.sqlite3
```

参数与 `reference_library.py` 完全兼容，多两个：

| 参数 | 说明 |
|---|---|
| `--embeddings PATH` | 向量库路径（默认 `/srv/shujvku/data/derived/embeddings/vectors.sqlite3`） |
| `--scripts-dir PATH` | 发布包 scripts 目录（默认 `/srv/shujvku/current/scripts`） |

### 检索模式

`/api/search` 和 `/` 都接受 `mode`：

| mode | 行为 |
|---|---|
| `hybrid`（默认） | FTS5 + 向量，RRF 融合 |
| `vec` | 纯语义 |
| `fts` | 纯字面，与原来完全一致 |

```bash
curl 'http://127.0.0.1:8765/api/search?q=反切注音&mode=hybrid'
```

### 降级

向量不可用时（库缺失 / 快照不符 / 无凭据 / 网络断 / 调用失败）**自动退回 FTS**，
服务不中断。命令行同理。

### 凭据

`CF_ACCOUNT_ID` / `CF_API_TOKEN` 环境变量，或
`/srv/shujvku/data/derived/embeddings/cf.env`（`KEY=VALUE` 每行一条，建议 600）：

```bash
printf 'CF_ACCOUNT_ID=%s\nCF_API_TOKEN=%s\n' "$ACC" "$TOK" > cf.env
chmod 600 cf.env
```

### 已知限制

- `hybrid` / `vec` 的 `total_count` 是**候选池上限（200）**，不是全库匹配数；
  响应里 `total_is_approximate` 标了这一点。`fts` 的 `total_count` 仍是精确值。
- 索引页带 `q` 时默认走 hybrid，每次会多一次查询嵌入调用（约 1 秒）。
  想更快可在链接上加 `&mode=fts`。
- 包装层通过 `parse_request` 读取 `mode`，因为发布包里的 handler 自己实现了
  `do_GET`，子类盖不住。

---

## 局域网 HTTPS API（P4）

### 安装

```bash
sudo install -m 0755 -o root -o root /srv/shujvku/tools/install_lan.sh \
    /usr/local/sbin/shujvku-install-lan
sudo /usr/local/sbin/shujvku-install-lan
```

脚本会：

1. 核对 `/srv` 是 `/dev/sda28` 且 UUID 正确；
2. 停止旧 systemd/setsid 实例并确认 8766 释放；
3. 复用覆盖前备份，另存旧 unit、证书与凭据；
4. 用数据解析生成/保留 `lan.env`、HTTPS 证书和 token；
5. 安装 `shujvku-lan.service` 并启动，systemd 不可用时以 `debian` 回退到 `setsid`；
6. 用文件中的 token 做鉴权验收，token 不进进程参数。

### 访问

```bash
export SHUJVKU_URL='https://192.168.1.122:8766'
export SHUJVKU_TOKEN='...'          # 从 lan.env 中取出，只分给可信 agent
export SHUJVKU_CA='/srv/shujvku/data/derived/embeddings/lan-api.crt'

python /srv/shujvku/tools/skills/shujvku-lan/scripts/shujvku.py health
python /srv/shujvku/tools/skills/shujvku-lan/scripts/shujvku.py capabilities --json
python /srv/shujvku/tools/skills/shujvku-lan/scripts/shujvku.py \
    search "反切注音的方法" --mode hybrid --limit 10
```

### API

| 路径 | 作用 |
|---|---|
| `/health` | 免 token 探活 |
| `/v1/capabilities` | release、书/页/向量数、索引状态 |
| `/v1/books` | 书目列表 |
| `/v1/search` | `fts` / `vec` / `hybrid` |
| `/v1/books/{id}/pages/{page}` | 正文 + Markdown + 图版 URL |
| `/v1/books/{id}/markdown?from=&to=` | 原始 OCR Markdown，闭区间 |
| `/v1/books/{id}/pdf` | 原版 PDF，单段 Range |
| `/v1/books/{id}/pages/{page}/scan.jpg` | 扫描页 |
| `/v1/books/{id}/pages/{page}/images/{index}` | 页内图版 |

完整契约见 `skills/shujvku-lan/references/api.md`。

### 语义

- `fts.total_count` 精确；`vec/hybrid` 是固定 200 候选窗口，`total_is_approximate=true`。
- `vec/hybrid` 的 `offset+limit` 不得超过 200。
- hybrid 向量失败会转精确 FTS，并返回 `requested_mode/mode/vector_used/degraded`。
- vec 向量失败返回 503；向量锁等待超时返回 429 + `Retry-After`。
- 401 带 `WWW-Authenticate: Bearer`；PDF 越界/多段 Range 返回 416。

### 运维

```bash
sudo systemctl status shujvku-lan --no-pager
sudo systemctl restart shujvku-lan
sudo systemctl stop shujvku-lan
sudo -u debian /srv/shujvku/tools/stop_lan.sh

sudo install -m 0755 -o root -o root /srv/shujvku/tools/rollback_lan.sh \
    /usr/local/sbin/shujvku-rollback-lan
sudo /usr/local/sbin/shujvku-rollback-lan
```

- 服务只接受 loopback 或监听地址派生 `/24` 网段；可用 `--allow-subnet` 显式调整。
- systemd/fallback 使用 `SO_BINDTODEVICE` 绑定 `wlan0`，限制实际入站网卡。
- TLS 握手在并发工作线程执行，慢连接不阻塞 accept；握手 10 秒、请求头总时限 15 秒。
- DHCP 地址变化后重跑 root 安装脚本；脚本会按新 IP 重建证书，客户端必须重新分发 `SHUJVKU_CA`。
- 日志：`/srv/shujvku-admin/logs/lan-api.log`。
- root 完整快照：`/srv/shujvku-admin/backups/`；回滚默认读 `/srv/shujvku-admin/last-backup`。
- 私钥 `lan-api.key`、`lan.env` 必须 600；公开证书可分发给 agent。
- 不在 LAN 提供写库、build、原始 SQLite 下载或目录列表。
