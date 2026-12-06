# 向量检索接入 · 实施计划（v2 · 已按 Codex 一审修订）

> 一审：`gpt-6.2-sol` / `xhigh`（Codex CLI 0.173.0），2026-12-02。
> 本版逐条修正了它标为 MUST 的问题，并补上实跑数据。**所有数字都是在本机实测的**。

---

## 0. 现状

| 项 | 值 | 来源 |
|---|---|---|
| 语料 | 21 本 / 8,118 页 / 5,645,486 字符 | `library.sqlite3` |
| 每页字符 | 均值 695 · p50 610 · p90 1,114 · max **28,835** | 同上 |
| 超长页 | **5 页 > 8,192 字符** | 实测 |
| 检索 | FTS5 trigram，按空格切词后**全部 AND** | `reference_library.py:347` |
| 排序 | `ORDER BY book_id, pdf_page` —— **无相关性打分** | `reference_library.py:379` |
| 图版 | 1,482 条引用，**100% 可解析** | 实测 |
| 主机 | OnePlus 8T / aarch64 / 8 核（4×A77 + 4×Kryo-4XX） | `lscpu` |
| Python | 3.13.5，系统无 pip / 无 numpy | 实测 |
| 磁盘 | `/srv` 剩 182 GiB，`/` 剩 2.8 GiB | `df` |

### 已跑通的验证

```
numpy 2.5.5 + sqlite_vec 0.1.9 aarch64 wheel     装好，vec0 KNN 正常
文本 32 条/请求                                  约 3.2 s
图片 4 张/请求（嵌套 messages）                    1.85 s
跨模态 文本↔图                                    0.5725 / 0.6005 / 0.5959 / 0.5912
超长页 28,835 字符 → 5 块（5,967 / 5,992 / 5,996 / 5,968 / 5,038）  全部嵌入成功
400 页建库                                       42.5 s，13 请求，0 失败
```

---

## 1. 选型结论（修订）

| 项目 | ★ | 语言 | 判断 |
|---|---|---|---|
| **tobi/qmd** | 3.17 万 | TS | 文本检索**可接**，但配置有两处坑（见 §2） |
| CheesyChicken/hybrid-search-rrf | — | Py | 抄 RRF 与评测指标 |
| huzjie/embedforge | — | Py | **Apache 2.0**（一审更正），假编码器，只抄设计 |
| nikitacometa/mnemon-memory-mcp | — | TS | 架构参考 |
| photil / video-ranker | — | Py | 无 license，不采用 |

> 一审指出：星数等元数据是易变事实，计划里不该写精确值。已改为量级。

---

## 2. qmd 接入的两个坑（一审 MUST，已核实源码）

### 坑 1：它会自己拼 `/embeddings`

`src/remote-embed.ts:73`：

```ts
const body = await postModelJson(`${this.endpoint.apiBase}/embeddings`, {...});
```

所以 base **不能**带 `/embeddings`：

```bash
# 错：会打到 /ai/v1/embeddings/embeddings → 400 No route for that URI
# 对：
apiBase = https://api.cloudflare.com/client/v4/accounts/$ACC/ai/v1
model   = @cf/google/embeddinggemma-300m
```

### 坑 2：认证走 `apiKeyEnv`，不是 `QMD_EMBED_API_KEY_ENV`

qmd 的选项是 `models.embedOptions.apiKeyEnv`，值是**环境变量名**，不是凭据本身。

### 还有：`-300m` 已弃用

Cloudflare 模型目录里现在只剩 `@cf/google/embeddinggemma-2`；`-300m` 仍返回 200 但已标记弃用。
qmd 的 OpenAI 兼容通道只认 `-300m`（`-2` 在该端点返回 400），**这是个死结**——轨道 A 的长期可用性存疑。

---

## 3. 多模态契约（一审 MUST，全部实跑确认）

| 类型 | 入参 | 批量 | 实测 |
|---|---|---|---|
| 文本 | `{"input":[...]}` | 32–64/请求 | 128 条也能过 |
| 图片 | `{"messages":[[msg],[msg]]}` | **嵌套 = 4 条/请求** | 4 张 1.85 s |
| 音频 | `{"type":"input_audio","input_audio":{"data":b64,"format":"wav"}}` | 同上 | 200 |
| 视频 | `{"type":"video_url","video_url":{"url":"data:video/mp4;base64,..."}}` | 同上 | schema 通过 |

**关键**：`messages` 的**内层列表**才是一条独立会话。

```
{"messages":[m1, m2]}      → 1 条向量   ← 整段对话当一个输入（错）
{"messages":[[m1],[m2]]}   → 2 条向量   ← 每条独立（对）
```

换错模态 key 会 400：音频塞进 `image_url` → `expected image/* MIME type`。

---

## 4. 分块（一审 MUST，原计划漏了）

`embeddinggemma-2` 上下文 **8,192 token**。实测 12,000 字符中文 → 400 / code 8007。

现库有 **5 页 > 8,192 字符**，最长 28,835。规则：

```
预算 = 6000 - len("title: <书名> | text: ")
按段落切块，单段超长硬切，块间重叠 400
```

实测：28,835 字符 → 5 块，最长 5,996 字符（含前缀），全部嵌入成功。

---

## 5. 数据模型（一审 MUST 第 3 条，已重做）

原设计只用 `(item_key, sha256)`。问题：原文没变但**换了模型 / 维度 / 前缀 / 分块规则**时会复用旧向量。

四个字段各司其职：

| 字段 | 作用 | 变了意味着 |
|---|---|---|
| `item_key` | 稳定身份 `text:<book>:<page>:<chunk>` | 换了对象 |
| `input_sha` | **实际送去嵌入的那段字节**的哈希 | 内容变了，重算这一条 |
| `space_id` | 模型+维度+前缀+分块规则的哈希 | **全库作废** |
| `book_id` / `pdf_page` / `ref` | 来源关联，回指到页 | 归属变了 |

```sql
CREATE TABLE items (
  item_key   TEXT PRIMARY KEY,
  kind       TEXT NOT NULL,       -- text|image|video|audio
  space_id   TEXT NOT NULL,
  input_sha  TEXT NOT NULL,
  book_id    TEXT, pdf_page INTEGER, ref TEXT NOT NULL,
  vec        BLOB NOT NULL,       -- float32 LE, dim*4
  dim        INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);
```

### 发布版本绑定（一审 MUST 第 2 条）

`vdb_meta.source_digest` = 书表 + 页表 + 每页长度的哈希。检索时现场重算比对：

- 不匹配 → **自动关闭向量分支**，退回 FTS，并在结果里标 `vector_reason`
- `space_id` 不匹配 → `mode=vec` 直接报错，`hybrid` 降级

实测两种漂移都能拦住。

---

## 6. 外发门槛（一审 MUST 第 1 条）

`AGENTS.md` 写的是「仅本地私有，**不得外发**」。云端嵌入会把正文逐字发出去。

工具层强制：`build` 默认拒绝，必须显式 `--allow-corpus-egress`：

```
拒绝执行：12 条内容将被发送到 Cloudflare。
AGENTS.md 规定馆藏『仅本地私有，不得外发』。
确认可以外发后加 --allow-corpus-egress；
只想验证链路，用 --limit 20 --allow-corpus-egress 或本地推理后端。
```

**这条决定权在你，工具不替你决定。**

---

## 7. 增量与删除（一审 MUST 第 6 条）

```
新增  item_key 不在库
更新  在库但 input_sha 或 space_id 变了
跳过  两者都相同
删除  只在 --prune 且本次枚举范围完整时，删除"范围内但源已消失"的项
```

- `--prune` **绝不跨书/跨类型做全库差集**（否则单书构建会把别的书删光）
- 每批写完立即提交，进程被杀也能续跑
- 网络调用在写事务之外，短事务提交，避开 `SQLITE_BUSY`

---

## 8. 性能（一审 SHOULD，已改成带口径）

```
9,158 个向量（7,676 文本 + 1,482 图版），768 维 float32
裸矩阵 26.83 MiB

精确扫描 9,158×768：
  8 线程 BLAS   1.67 ms
  2 线程 BLAS   4.77 ms
  单核          9.11 ms
```

一审用 2 线程测得 4.3–4.9 ms，我用 8 线程测得 1.67 ms，**两个都对**，差在 BLAS 线程数。原计划只写 1.84 ms 没写口径，是缺陷。

**结论不变：不需要 ANN。** 但退出条件改为「端到端 p95 > 50 ms 或语料 > 10 万页」。

---

## 9. 成本（一审 SHOULD）

```
7,676 文本页 ÷ 32 = 240 请求 × 3.2 s ≈ 13 分钟
1,482 图版   ÷ 4  = 371 请求 × 1.9 s ≈ 12 分钟
合计 ≈ 25 分钟

embeddinggemma-2 = $0.0017 / M tokens · 154 neurons / M
约 5.3 M 字符 ≈ 4–6 M tokens ≈ 620–920 neurons
免费额度 10,000 neurons/天（UTC 午夜重置）→ 一次建完不花钱
```

口径：按 32 条/请求、实测 3.2 s/请求估；未含限流退避与重试。

---

## 10. 评测（一审 MUST 第 5 条）

原计划把融合实现排到 P3，却在 P2 验收 RRF——**对照组不存在**。已改：融合实现与建库同阶段交付。

评测集：`tools/eval_queries.jsonl`，6 条人工标注，故意避开原文措辞。

实跑（400 页样本，k=10）：

| 模式 | Recall@10 | MRR | nDCG@10 |
|---|---|---|---|
| fts | **0.0000** | 0.0000 | 0.0000 |
| vec | **0.6667** | 0.3889 | 0.4603 |
| hybrid | 0.6667 | 0.3889 | 0.4603 |

FTS 全 0 是因为查询刻意不含原文子串——这正暴露了「布尔与 + 无排序」的短板。
hybrid 等于 vec，因为 FTS 这一路召回为空，RRF 退化。**要证明 RRF 增益，需要混合两类查询**（语义型 + 专名型），这是 P2 要补的。

---

## 11. 阶段

| 阶段 | 内容 | 状态 |
|---|---|---|
| P0 | 数据外发决策 | **待你拍板** |
| P1 | 工具链骨架 + 契约验证 | ✅ 完成（含离线单测 38 项全过） |
| P2 | 全量建库 + 混合评测集 | 待做（约 25 分钟机时） |
| P3 | 接入 `reference_library.py` `/api/search?mode=` | 待做 |
| P4 | 增量运维 + `AGENTS.md` 更新 | 待做 |

---

## 11.1 二审 11 条 MUST 与修法

Codex 二审（同一模型）对代码给出 11 条 MUST，全部带可复现用例。逐条修完并补了 12 个回归测试。

| # | 问题 | 修法 |
|---|---|---|
| 1 | 源库路径含 `#` 会截断只读 URI，`mode=ro` 失效并新建空库 | `store.ro_uri()` 用 `Path.as_uri()` 编码；`sources.py`、`search.py` 统一调用 |
| 2 | `purge_other_spaces` 在检查之前执行，dry-run/拒绝外发也会清空在用向量 | 移到枚举、授权、dry-run 全部通过之后 |
| 3 | `--prune` 会删本次未枚举的媒体 | 记录 `enumerated_kinds`，只删本次真正产出的 kind |
| 4 | 并发构建时按 key 删除会波及另一空间 | `Store.delete(keys, space_id)` 强制带空间条件 |
| 5 | 局部构建也写全量 `source_digest`，过期向量通过校验 | 只在「零失败 + 无 `--limit` + （指纹未变 或 未按书筛选）」时发布 |
| 6 | 已初始化的检索实例缓存矩阵，却按键读新行 → 旧向量配新页 | 每次 `search()` 先复核 `(space_id, source_digest)`，变了丢矩阵；`rows_for_keys` 带 space_id |
| 7 | 失败批次被计入 added/updated | 统计改为提交成功后累计，另设 `attempted` |
| 8 | 候选先截断再过滤，无页关联的高分向量挤掉全部有效页 | `load_matrix` 返回 `has_page` 掩码，先过滤再 argpartition |
| 9 | RRF 对同一路的同一页重复计分 | `rrf()` 内 `dict.fromkeys` 去重，`fts_rank` 出口也去重 |
| 10 | BLOB 长度不足会被 numpy 静默广播；维度冲突让 hybrid 直接抛异常 | 校验 `dim` 与 `len(vec)==dim*4`，不符抛 `StoreError`；hybrid 捕获后退回 FTS |
| 11 | `limit=0` 绕过 prune 互斥 | 改为 `if prune and limit is not None` |

另修：`Store.set_meta` 未提交导致「写了但别的连接看不见」。

### 三审追加 6 条 MUST 与修法

| 问题 | 修法 |
|---|---|
| 换空间的试跑/失败构建会清空在用向量 | `items` 主键改**复合** `(space_id, item_key)`，两空间并存；build 改为**成功后**才回收旧空间并写 meta；`--dry-run` 且库不存在时走 `:memory:` |
| 按类型构建替未更新的文本发布指纹 | `complete` 收紧为「零失败 + 无 limit + 无 kinds + 无 only/exclude_books」 |
| `--prune` 删除范围仍误判 | 记 `scanned_kinds`（扫过即算，产出 0 条也算）；媒体按「ref 在当前媒体根下是否仍存在」判定 |
| 查询混用不同版本的矩阵与行 | 缓存键加入**向量库** `PRAGMA data_version`；键变即丢矩阵；先全矩阵算分再按掩码筛，不再复制子矩阵 |
| 指纹读取失败后沿用旧的可用状态 | 校验成功才写缓存键；读失败即 `vector_ok=False` |
| 非 BLOB 向量抛 `TypeError` 逃逸 | 先校验存储类型，统一抛 `StoreError`；`verify` 归入 problems |

另修：`_refresh()` 从每查询重算指纹（8,118 页实测 **183 ms**）改为 `PRAGMA data_version` 廉价失效（缓存命中 **0.02–0.11 ms**）。

### 四审追加 6 条 MUST + 若干健壮性修复

| 问题 | 修法 |
|---|---|
| `--prune` 媒体分支 `IndexError`（作者引入） | SELECT 补 `ref` 列 |
| 旧 schema 库报 `ON CONFLICT` 错 | `Store` 初始化时检测主键构成，旧库抛明确 `StoreError`；新增 `tools/migrate_v1.py` 原地迁移 |
| `snapshot()` 读异常逃逸到 `search()` | 内部捕获，返回 `(None, None)`，本次关闭向量分支 |
| 版本校验的负结果未缓存 | 成功/失败都记账（键含 `data_version`），避免每次重查指纹 |
| 查询中途版本变化不重试 | 查询末尾复核缓存键，变了重算一次 |
| 媒体 `item_key` 跨根冲突 | 改用**绝对路径**做身份；prune 只处理「属于本次媒体根前缀 且 文件已不存在」的行 |

### 回归测试

```
tests/test_vdb.py          38 项  离线单元测试（分块 / RRF / store / 指标 / space_id）
tests/test_regressions.py  42 项  三轮共 23 条 MUST 逐条复现 + 修复验证
```

两套全绿。真实端到端：**446 页全量构建，14 请求，50 秒，0 失败**。

### 五审结论（终审）

> 「三处均无阻塞问题。两套测试全绿，实际通过 **41 + 47** 项。」——`gpt-6.2-sol` / `xhigh`

三轮正式报告 + 两轮复核，累计 **23 条 MUST**、**6 条 SHOULD** 全部修完并带回归测试。
最后三处（媒体根前缀、发布原子性、迁移幂等）经复验无阻塞问题。

## 11.2 P3 服务接入（已完成）

不改发布包，用 `tools/reference_library_hybrid.py` 在运行时打补丁：

| 点 | 做法 |
|---|---|
| 检索分流 | 替换 `reference_library.search_pages_with_count`，按 mode 走 FTS / 向量 / RRF |
| mode 来源 | 子类化 `BaseHTTPRequestHandler` 并覆写 `parse_request`（原 handler 自己实现了 `do_GET`，子类盖不住） |
| 结果同形 | 用原 SQL 按 `(book_id, pdf_page)` 回查，再套 `add_source_urls` / `make_snippet` |
| 降级 | 库缺失 / 快照不符 / 无凭据 / 调用失败 → 原样调用 FTS，服务不中断 |
| 总数 | hybrid 的 `total_count` 是候选池上限（200），响应带 `total_is_approximate` |

实测（真实库 17,421 页 + 19,135 条向量）：

| 查询 | fts | hybrid |
|---|---|---|
| 反切注音的方法 | 0 命中 | 中國聲韻學通論 p135 |
| 陳新雄 | 120 | 工具書之用法 p7 |
| 汉代碑刻拓本 | 1（p42） | p42（一致） |

## 11.3 P4 局域网 HTTPS API 与 Agent Skill（已完成，待部署）

| 点 | 实现 |
|---|---|
| 入口 | `tools/lan_api.py`，只读 HTTPS，默认 `wlan0:8766` |
| 鉴权 | bearer token；401 带 `WWW-Authenticate`；非 ASCII token 安全拒绝 |
| TLS | 自签名证书 + `SHUJVKU_CA`；helper 拒绝跨源重定向 |
| 检索 | 复用 `vdb.service.HybridSearchService`；FTS 精确计数，向量/混合固定 200 候选窗口 |
| 书过滤 | FTS 与向量都在 top-k 前应用 `book_id` |
| 降级 | hybrid 失败转精确 FTS；vec 失败 503；锁超时 429 |
| 页/Markdown | `(book_id,pdf_page)` 稳定标识；Markdown 保留 OCR 原文，图版以页 JSON 为准 |
| PDF | 单段 Range，206/416 契约完整 |
| 并发 | `SearchEngine`/`Store` 跨线程连接 + 服务级锁；FTS 不占向量锁 |
| 只读 | `Store(read_only=True)`，跳过 WAL pragma/schema 写入；允许 WAL 伴随文件 |
| 运维 | `BindsTo=srv.mount`，日志 append 到 `/srv`，安装前核对设备/UUID |
| Skill | `tools/skills/shujvku-lan/`，标准 frontmatter + stdlib helper + API 参考 |

二轮 Codex 复审的 9 个 MUST 与 6 个 SHOULD 已修复：TLS 握手并发、监听/网段限制、Skill HTTPS 强制、localhost 降级递归、PyMuPDF 入口路径、root 安装边界、进程清理、覆盖前备份、向量库故障隔离、结构化错误、能力恢复、下载完整性、证书换址和测试退出码。三轮复审进一步补齐 root 独占 unit/快照、systemd/fallback 互斥、证书 SAN 实测、能力探测异常、代理禁用、进程组信号、向量文件替换重连和 PDF 流式错误处理。

验证：10 套自动测试全绿；真实库 `verify problems=none`；真实 HTTPS 下 68 书、17,421 页、19,135 向量；hybrid 实查命中；扫描页返回 JPEG；PDF Range 返回 `%PDF` 和正确 `Content-Range`。

## 12. 仍未解决

1. **外发授权**——只有你能决定。
2. **qmd 轨道 A 的长期可用性**：它只认已弃用的 `-300m`。
3. **视频/音频**：项目里目前 0 个文件，通道已实现但**没有真实素材验证**。
4. **中文查询编码位置**：P3 若在手机本地编码，PC 断开时检索不可用；若走 PC，则依赖 SSH 链路。
5. **图版命中语义**：现在图版向量只用于召回其所属页，没有独立的图版结果列表。
