# 文科自建数据库 · 手机端维护项目

> 本文件供 DSH 在本目录工作时阅读。数据在手机上，**建库在 PC 上**，两边职责不要混。

## 1. 这是什么

一套"页级可回溯"的中文文科参考资料库，跑在 OnePlus 8T（KB2000）的 Debian 13 上。

- **68 本书 / 17,421 页 / 约 3,094 万字符**，全文检索 + 每页可回到原 PDF 扫描页
- 覆盖声韵学、文字学/构形、训诂、方言、语音学
- 来源：用户自备扫描本，经 MinerU / VLM OCR 转写
- **两层索引**：
  - **字面层**：FTS5 trigram，在发布包的 `library.sqlite3` 里，随发布包走
  - **语义层**：向量索引，独立库 `data/derived/embeddings/vectors.sqlite3`，**不在发布包里**
    （19,135 条 = 16,929 文本 + 2,206 图版，768 维，78 MB）

### 1.1 数据边界

正文与图版**仅本地私有**。允许的外发路径只有两类：

1. **向量化嵌入**：固定 `api.cloudflare.com/.../ai/run/@cf/google/embeddinggemma-2`，逐页逐张分条发送；`vdb build` 默认拒绝，必须显式 `--allow-corpus-egress`。
2. **可信局域网 agent 读取**：仅限用户登记的设备和 agent，通过 HTTPS + bearer token 访问只读 API。agent 不得把馆藏转发到其他外部服务；若 agent 会把正文送入外部模型上下文，安装 Skill 前须用户单独确认。

| 项 | 规定 |
|---|---|
| LAN 监听 | 只绑指定网卡（默认 `wlan0`），不绑 `0.0.0.0`，不做端口映射 |
| LAN 传输 | HTTPS，自签名证书 + token；私钥 600、证书 644 |
| LAN 凭据 | `/srv/shujvku/data/derived/embeddings/lan.env`（600），含 `SHUJVKU_TOKEN` 和 CF 凭据 |
| agent 凭据 | 只拿 `SHUJVKU_TOKEN` 与公开 CA 证书，不拿 CF 凭据 |
| 关闭后 | 检索自动退回 FTS，服务不中断 |

除上述路径外，**不得**上传、分发、用于训练。VLM OCR 路线属于额外外发，用前须用户确认。

## 2. 目录布局

```
/srv/shujvku/
├── AGENTS.md               # 本文件
├── README.md               # 人类读的快速上手
├── current -> releases/2026-12-03    # 服务实际读取的发布版本
├── releases/2026-12-03/    # 发布包（只读，勿改）
│   ├── scripts/reference_library.py  # 服务与检索实现
│   ├── data/derived/reference_library/library.sqlite3   # 397 MB
│   ├── data/raw/user-provided/books/  # 68 份 source.pdf
│   ├── assets/             # 图版文件（另有 crops/ 与 raw 下的 MinerU 图）
│   ├── evidence/local_books_manifest.json
│   └── MANIFEST.sha256     # 1,529 个文件的 SHA-256
├── data/derived/embeddings/          # ★ 向量层（新增，与发布包解耦）
│   ├── vectors.sqlite3     # 19,135 条向量，78 MB
│   ├── cf.env              # Cloudflare 凭据，权限 600
│   ├── lan.env             # LAN token + CF 凭据，权限 600
│   ├── lan-api.crt         # HTTPS 公开证书，644
│   └── lan-api.key         # HTTPS 私钥，600
├── tools/                  # ★ 向量工具链（不进发布包，切版本时保留）
│   ├── vdb/                # build / search / eval / verify / stats
│   ├── service.py          # 共享检索服务（线程安全、书过滤、降级）
│   ├── reference_library_hybrid.py   # localhost 服务接入层
│   ├── lan_api.py          # LAN HTTPS 只读 API
│   ├── install_lan.sh / start_lan.sh / stop_lan.sh / rollback_lan.sh
│   ├── shujvku-lan.service
│   ├── migrate_v1.py       # 旧向量库 schema 迁移
│   ├── skills/shujvku-lan/ # 可复制到其他 agent 的 Skill
│   └── tests/              # 离线 + HTTP + 回归测试
├── venv/                   # numpy 等依赖（Python 3.13）
├── pylib/                  # PyMuPDF（wheel 解包，走 PYTHONPATH，不用 pip）
├── pipeline/               # 建库/OCR 脚本源码（从 PC 的 gouxingxue 搬来，供参考）
└── docs/                   # 计划、审核、书单等文档
```

`data/`、`tools/`、`venv/` 在 `releases/` 之外，**切换发布版本不会动它们**。

> 容量：手机整盘 235 GiB。`/`（`sda15`）= 6.9 GiB，只放系统；`/srv`（`sda28`）= 220 GiB，剩 181 GiB。
> 见到"根盘 6.9 GiB"指的是 `/`，别当成手机总容量。

## 3. 硬约束（违反会出事）

| 约束 | 说明 |
|---|---|
| **有外网**（2026-12-02 起） | `deb.debian.org` / `pypi.org` / `api.cloudflare.com` 都通。但装包一律装到 `/srv/shujvku/venv`，**不要动系统 pip/apt**，根盘经不起 |
| **系统盘 `/` 只有 6.9 GiB** | 现剩 2.6 GiB。手机整盘 235 GiB，但安卓式分区把大头给了 `/dev/sda28`（220 GiB，挂 `/srv`，剩 181 GiB）。**任何新数据、venv、缓存、日志一律写 `/srv`**，不要写 `/` |
| `/srv` 是 `nofail` 挂载 | 缺盘时 `/srv` 是根盘上的空目录，写入会被挂载遮住。**动手前先 `findmnt --mountpoint /srv`**，预期 `/dev/sda28 ext4`，UUID `104ce3a2-a5a2-463d-8844-6c293cce6089` |
| **RTC 无效** | RTC 读到 1970。有网后 `systemd-timesyncd` 能校时，但**重启到同步完成之间时间可能不准**；发现时间不对先 `timedatectl` 看 `System clock synchronized` |
| 访问边界 | localhost 网页仍只绑 `127.0.0.1`；LAN API 只绑 `wlan0`，HTTPS + token，仅可信设备，**不得暴露到 WAN** |
| **写权限分家** | `/srv/shujvku` 属 `debian:debian 775`，DSH 以 `dsh` 身份跑时**写不进去**。部署要 `sudo -u debian` |

## 4. 日常操作

### 4.1 启动服务

**混合检索（推荐）**

```bash
cd /srv/shujvku
PYTHONPATH=/srv/shujvku/pylib ./venv/bin/python tools/reference_library_hybrid.py \
    serve --port 8765
```

**纯字面检索（不带语义，行为与原来完全一致）**

```bash
cd /srv/shujvku/current
PYTHONPATH=/srv/shujvku/pylib python3 scripts/reference_library.py serve --port 8765
```

两者都只绑 `127.0.0.1`。SSH 会话断开时进程可能被 logind 收掉，不适合长期常驻。

**局域网只读 API（HTTPS，systemd）**

```bash
sudo systemctl restart shujvku-lan
sudo systemctl status shujvku-lan --no-pager
curl --cacert /srv/shujvku/data/derived/embeddings/lan-api.crt \
     -H "Authorization: Bearer $SHUJVKU_TOKEN" \
     https://192.168.1.122:8766/v1/capabilities
```

地址以 `wlan0` 当前 IPv4 为准；DHCP 变化后重启服务。日志写 `/srv/shujvku-admin/logs/lan-api.log`。

### 4.2 检索

```bash
cd /srv/shujvku
# 混合
PYTHONPATH=/srv/shujvku/pylib ./venv/bin/python tools/reference_library_hybrid.py \
    search "反切注音的方法" --mode hybrid --limit 5
# 纯字面
PYTHONPATH=/srv/shujvku/pylib ./venv/bin/python tools/reference_library_hybrid.py \
    search "陳新雄" --mode fts --limit 5
```

### 4.3 向量库维护

```bash
cd /srv/shujvku
export $(grep -v '^#' data/derived/embeddings/cf.env | xargs)
export PYTHONPATH=/srv/shujvku/tools

./venv/bin/python -m vdb stats                      # 条目数、空间、快照
./venv/bin/python -m vdb build --allow-corpus-egress # 增量建库（只算变了的）
./venv/bin/python -m vdb verify                     # 一致性校验
./venv/bin/python -m vdb eval tools/eval_queries.jsonl   # 三模式评测
```

`build` 是**增量**的：源库没变时 0 请求。加书之后跑一次全量（不带 `--only-book` / `--limit`）即可。

### 4.4 HTTP 接口

| 路径 | 用途 |
|---|---|
| `/` | 检索页 |
| `/api/books` | 书目列表 JSON |
| `/api/search?q=...&mode=hybrid\|vec\|fts` | localhost 检索 JSON（`mode` 默认 `hybrid`） |
| `/v1/capabilities` | LAN 索引状态、release、书/页/向量数 |
| `/v1/search?q=...&mode=...&book_id=...` | LAN 检索，hybrid 失败明确标记降级 |
| `/v1/books/{book_id}/pages/{pdf_page}` | LAN 页级正文 + Markdown + 图版 URL |
| `/v1/books/{book_id}/markdown?from=&to=` | LAN 原始 OCR Markdown（闭区间） |
| `/v1/books/{book_id}/pdf` | LAN 原版 PDF，支持单段 Range |
| `/read?book=<id>&page=<pdf页>` | 跳到某书某页（303 到 `/page/<id>`） |
| `/page/<id>` | 页详情（文字 + 解析图 + 扫描页） |
| `/scan/<book_id>/<pdf_page>.jpg` | 扫描页渲染（需 PyMuPDF） |
| `/image/<page_id>/<index>` | 页内解析图 |
| `/pdf/<book_id>` | 下载整本 PDF |

> FTS5 用 **trigram** 分词，**查询必须 ≥3 字符**；1–2 字走 `LIKE` 全表扫描，慢但能出结果。
> `hybrid` / `vec` 的 `total_count` 是候选池上限（200），响应里 `total_is_approximate` 标了这一点。

## 5. 新增一本书（完整流程，**在 PC 上做，不在手机上**）

1. **登记**：把 `source.pdf` 放进 `gouxingxue/shuowen-structure-research/data/raw/user-provided/books/<book_id>/`，在 `evidence/local_books_manifest.json` 补条目（含版权页、版次、SHA-256）
2. **OCR**：MinerU 本地流水线（繁体竖排用 `vertical_text`）；或 VLM 路线 `api_vlm_ocr_books.py`
   - ⚠️ VLM 路线会把页图发给外部 API，与 1.1 的边界冲突，用前想清楚
3. **入库**：`ingest_local_books.py` / `ingest_phonology_books.py` → `build_vlm_books_library.py` → `reference_library.py build`
4. **打发布包**：`build_release.py`（在 `F:\codexprojects\shujvku\`），它会把 DB 引用的图版全部解析出来并复制到发布包根目录的 `assets/`
5. **传**：`tar` → `scp` 到 `/srv/shujvku/incoming/` → 解包到 `/srv/shujvku/releases/<date>/`
6. **验**：见 §6
7. **切**：`ln -sfn releases/<date> current`，重启 localhost 与 `shujvku-lan` 服务
8. **补向量**：`PYTHONPATH=/srv/shujvku/tools ./venv/bin/python -m vdb build --allow-corpus-egress`
   （文本约 400 页/分钟；全量 17,421 页约 45 分钟，增量只算变了的）
9. **复核**：`vdb verify` + `/v1/capabilities` 的 release/向量状态；LAN 服务启动时固定发布目录，切版后必须重启

第 8 步之前，检索会自动退回 FTS——不会出错，只是少了语义召回。

## 6. 发布门槛（缺一不可，全部通过才能切 `current`）

```bash
cd /srv/shujvku/releases/<date>
sha256sum -c MANIFEST.sha256            # 必须 0 失败
python3 /tmp/verify_release.py          # integrity_check / foreign_key_check / 页数 / 图版引用 / PDF
```

硬指标：

- `PRAGMA integrity_check` = ok，`PRAGMA foreign_key_check` 为空
- `pages` = `pages_fts` 行数，且 `books` 数对
- **图版引用 100% 可解析**（历史教训：曾有 603 条 `assets/` 引用在项目根解析不到，涉及 499 页，而"行数对+哈希对+检索对"全绿放行）
- 抽样 `/scan/` 能出 JPEG、`/image/` 能出图、`/pdf/` 能下载

切换后另跑一次 `vdb verify`。发布包换了 `library.sqlite3`，`source_digest` 就对不上，
检索会自动退回 FTS 并给出原因——这是设计好的行为，不是故障。

## 7. 已知问题

| 问题 | 状态 |
|---|---|
| LAN systemd 单元 | `shujvku-lan.service`：`RequiresMountsFor=/srv` + `ConditionPathIsMountPoint=/srv` + `BindsTo=srv.mount`；日志 append 到 `/srv` |
| RTC 无效 | 读到 1970。有网后 timesyncd 可校，但重启后到同步完成前时间不准 |
| `systemctl is-system-running` 停在 `starting` | portal-keeper / qqbot 等 5 个 job 长期挂起，非本项目引入 |
| `kebab-cnb-domain.service` failed | 需要外网访问 CNB，属预期 |
| `/page/<id>` 用的是重建时分配的行号 | **不要用它做永久引用**；永久引用只用 `(book_id, pdf_page)` |
| 向量库与发布包版本绑定 | `source_digest` 一变就降级到 FTS，需重跑 `vdb build` |
| 图版 key 跨版本稳定 | 库根下用相对路径、库根外用绝对路径；改动这条会让全部图版重嵌 |
| 图片嵌入慢 | 每请求 4 张 base64 上传，约 70 张/分钟；全量 2,206 张约 30 分钟 |
| 免费额度 | 10,000 neurons/天，UTC 零点重置。全量重建约 2,600 neurons（实测 470 次请求/19,135 条） |

## 8. 禁止

- ❌ 直接改 `current/` 里的 DB 或文件（下次发布会被整体替换）
- ❌ 把人工校订、印刷页映射写进 `library.sqlite3`（`build` 会整库重建，这些表会消失）→ 标注存 PC 侧独立库
- ❌ 往根盘 `/` 写数据
- ❌ 用系统 pip/apt 装包（根盘小；一律用 `/srv/shujvku/venv`）
- ❌ 把库内容或扫描页用于 §1.1 允许路径之外的外发、上传、训练
- ❌ 把 LAN 服务暴露到 WAN，或绑定 `0.0.0.0`
- ❌ 把 `cf.env` / `lan.env` / `lan-api.key` 提交进仓库，或改成 644
- ❌ 在未确认 agent 模型上下文外发边界前安装 Skill
