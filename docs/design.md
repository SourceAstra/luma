# 寻知 Luma · 系统设计文档

> 对应版本：v0.1.0（`backend/` 全量代码）。姊妹文档：[mcp-design.md](mcp-design.md)（MCP 与证据子系统专项设计）、[mcp-guide.md](mcp-guide.md)（MCP 接入手册）。
> 本文面向维护者，描述系统的架构决策与实现事实；所有结论均以代码为准，关键处标注 `文件:行号`。

---

## 1. 产品定位与设计原则

**寻知 Luma 是一个纯粹本地优先的知识库检索平台**：把散落的 PDF / Office / 代码 / 日志 / Markdown / 网页 / 截图投喂进同一个入口，获得 0 Token 本地检索、自动语义图谱、对话式检索与高保真阅读，并可经 MCP 接入外部 Agent。

七条贯穿全局的设计原则：

| # | 原则 | 落点 |
|---|---|---|
| 1 | **本地优先，0 Token 检索** | 默认无任何外部模型依赖；问答模型可选，缺失时降级为原文引用聚合（qa.py:43-48） |
| 2 | **物理分库隔离** | 每个知识空间一个独立目录 + 独立 SQLite，跨空间零泄漏（kb_store.py:1191-1211） |
| 3 | **单一检索内核** | 前端 / HTTP API / MCP / 对话四类入口共用 `PureKBStore` 与同一套权限边界 |
| 4 | **插件化引擎** | 词法 / 向量 / 关联计算经工厂解耦（backends.py:118-134），替换引擎不改上层 |
| 5 | **证据可回溯** | 检索命中 → 字符偏移 → 页码 → 页内坐标 → 原件像素，五层锚定（§8） |
| 6 | **平滑升级** | 幂等 schema 迁移 + SQLite 在线热备份，替换代码重启即升级（§5.4） |
| 7 | **一套代码两种形态** | `LUMA_ROLE=standalone|gateway|node` 切换单机 / 联邦集群（§12） |

**非目标**：不做协同编辑；不在 MCP 面做写操作；默认不引入向量数据库与嵌入模型（插件位预留）。

---

## 2. 总体架构

```
┌───────────────────────────────────────────────────────────────────────────┐
│ frontend/  免构建静态单文件（index.html + kg.js 图谱画布 + md.js 阅读器）      │
└──────────────────────────────┬────────────────────────────────────────────┘
                               │ HTTP (Cookie 会话)
┌──────────────────────────────▼────────────────────────────────────────────┐
│ Starlette app (kb_app.create_kb_app)                                       │
│  UnifiedAccessMiddleware（身份注入）→ DisconnectProbeMiddleware（断连探针）   │
│  路由：认证/用户/空间/文档/页图/OCR/检索/问答/图谱/会话/任务/备份/集群/设置      │
│  POST /api/v1/mcp ──────────────┐                                          │
└──────────────┬──────────────────┼──────────────────────────────────────────┘
               │                  │
               ▼                  ▼
┌──────────────────────┐  ┌─────────────────┐   ┌──────────────────────────┐
│ PureKBStore (全局)    │  │ PureKBMCPService │   │ ChatService (kb_chat.py)  │
│ meta.sqlite          │  │ (kb_mcp.py)      │   │ 会话/消息持久化于 meta 库   │
│ · users / RBAC / ACL │  │ 8 只读工具        │   └───────────┬──────────────┘
│ · 空间目录/集群路由     │  └───────┬─────────┘               │
│ · 待审/任务/同步/备份   │          │                         │
│ · ThreadPoolExecutor  │          ▼                         ▼
│   (ingest_workers)    │  ┌──────────────────────────────────────────┐
└──────────┬───────────┘  │ search/ 五槽微内核（每空间一个实例）            │
           │              │ processor→lexical(+vector)→ranker→relation  │
           ▼              └──────────────────────────────────────────┘
┌─────────────────────────────────────────────────────────────────────────┐
│ spaces/<ns_id>/ 物理空间（每空间独立）                                     │
│  runtime.sqlite (kb_docs/doc_pages/kg_*/doc_history/doc_sources/space_kv)│
│  search_index.db (FTS5)  objects/<h[:2]>/ (CAS 正文/原件)  page_cache/ (LRU)│
└─────────────────────────────────────────────────────────────────────────┘
           │
           ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ ingest/ 提取管线：PDF(fitz) / Office XML / 图片+RapidOCR / HTML / 纯文本    │
└─────────────────────────────────────────────────────────────────────────┘
联邦（§12）：gateway ⇄ node 经 HMAC 信任头 + MCP JSON-RPC + RRF 归并 / 流式透传
```

模块清单与职责：

| 模块 | 行数 | 职责 |
|---|---|---|
| `backend/server.py` | 34 | CLI 启动：host/port/data-dir/trust-proxy；非 loopback 监听自动强制门禁 |
| `backend/backends.py` | 151 | 版本契约、`RuntimeSettings`（环境变量）、插件工厂、SQLite PRAGMA、热备份工具 |
| `backend/kb_app.py` | 1240 | 全部 HTTP 路由 + 前端静态托管 + MCP HTTP 端点 |
| `backend/kb_store.py` | 2783 | `SpaceStore`（空间内一切）+ `PureKBStore`（全局管理） |
| `backend/kb_mcp.py` | 311 | MCP 服务（HTTP/stdio 双入口，8 工具） |
| `backend/kb_chat.py` | 231 | 多轮检索对话（compute/save 两段式） |
| `backend/qa.py` | 118 | 有据问答（openai/anthropic/ollama 三协议 + 三级降级） |
| `backend/auth.py` | ~180 | 统一认证中间件、会话签名、节点 HMAC 校验 |
| `backend/cluster.py` | 234 | 联邦客户端：探活 / 远程 MCP / 流式透传 / RRF 归并 |
| `backend/search/` | ~2970 | 五槽检索微内核（§9） |
| `backend/ingest/` | ~680 | 格式分流提取、OCR、页图渲染（§7/§8） |
| `frontend/` | ~2740 | 免构建单页应用 + 图谱画布 + Markdown 阅读器（§15） |

---

## 3. 进程模型与运行形态

- **单进程 ASGI**：`uvicorn.run(app)`（server.py:29），无外部服务依赖（无 Redis / MQ / ES）；后台任务用进程内 `ThreadPoolExecutor(max_workers=ingest_workers)`（kb_store.py:1204）。
- **部署脚本** `deploy.sh`：后台部署 / status 健康检查 / stop（只杀本工作区 cwd 匹配的实例，防误杀）；支持 `PORT` 与 `--data-dir` 多实例调试。
- **三种角色**（`LUMA_ROLE`）：
  - `standalone`（默认）：单机全功能；
  - `gateway`：统一网关，持有 meta 库与路由表，数据空间可路由到远程节点；
  - `node`：物理数据节点，**拒绝一切直连**（auth.py:89-90 返回 403），只接受带有效 HMAC 信任头的网关请求。
- **安全默认**：监听 `0.0.0.0` 即自动 `force_auth=True`（server.py:21），初始账号 `admin / luma123456`。

### 3.1 运行时配置（RuntimeSettings，backends.py:28-100）

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `LUMA_DATA` | `./.data` | 数据根目录 |
| `LUMA_ROLE` / `LUMA_NODE_SECRET` | standalone / 空 | 集群角色与节点间 HMAC 密钥 |
| `LUMA_FEDERATION_TIMEOUT_SEC` | 3.0 | 联邦调用超时（0.5-30，熔断降级用） |
| `LUMA_LEXICAL_BACKEND` / `LUMA_VECTOR_BACKEND` | sqlite_fts5 / none | 检索引擎插件选择 |
| `LUMA_INGEST_WORKERS` | 4 | 异步入库线程池（1-16） |
| `LUMA_LAZY_PDF_RENDER` | 1 | PDF 页图懒渲染（省磁盘） |
| `LUMA_PAGE_CACHE_MB` | 2048 | 单空间页图 LRU 上限（64-102400） |
| `LUMA_SQLITE_*` | 65536KB 缓存 / 256MB mmap / 30s busy | SQLite 调优（100+ 并发读 / 5W+ 文档） |

所有值带上下限钳制，非法输入回落默认（防误配置打爆内存）。

---

## 4. 目录与存储布局

```
.data/
├── meta.sqlite                 # 全局：用户/ACL/空间登记/待审/任务/会话/集群路由/设置
├── spaces/<ns_id>/             # ★ 物理分库：每个知识空间一个目录
│   ├── runtime.sqlite          #   文档主档/页证据/图谱/版本历史（WAL）
│   ├── search_index.db         #   FTS5 检索索引（独立库，可整库重建）
│   ├── objects/<h[:2]>/<hash>.txt|.bin  # 内容寻址对象库（正文/原件字节）
│   ├── pages/<doc_id>/…        #   兼容旧库的预渲染页图
│   └── page_cache/<doc_id>/…   #   LRU 页图缓存（按需渲染产物）
├── staging/<sub_id>/           # 待审文件暂存（审核通过即清理）
├── backups/backup_<utc>[_tag]/ # 热备份快照（meta + 各空间双库 + manifest.json）
└── logs/                       # 运行日志
```

**关键决策**：

- **物理分库而非逻辑分表**：一个空间的库文件损坏 / 被复制 / 被迁移，不影响其他空间；空间即「拆机迁移单位」（只读冻结 → rsync → 切路由，§12.3）。
- **CAS 对象库**（kb_store.py:316-350）：正文与原件按 SHA-256 寻址存储，`text_hash` / `raw_hash` 进主档表——天然去重（`content_hash` 命中即秒回 duplicate，kb_store.py:522-524）、版本回放零拷贝（历史版本只存 hash 指针）。
- **检索索引独立成库**：`search_index.db` 可直接删除后 `rebuild_index()` 流式重建（每批 500 篇防 OOM，kb_store.py:935-941），主档永不因索引损坏丢失。
- **页图三级供给**：legacy 预渲染 → LRU 缓存（`utime` 触碰 + `_evict_page_cache_if_needed` 按 `page_cache_mb` 淘汰）→ CAS 原件实时渲染（锁内防重复渲染，kb_store.py:803-831）。

---

## 5. 数据模型与迁移

### 5.1 meta.sqlite（全局，kb_store.py:1254-1400）

| 表 | 要点 |
|---|---|
| `users` | `role CHECK(superadmin/admin/user)`、`disabled`、`auth_version`（单用户会话失效递增）、`mcp_token_hash`（只存哈希） |
| `user_space_acl` | `(user_id, namespace_id, can_write)`；superadmin 不查此表直接全空间 |
| `kb_namespaces` | 空间登记（id/name/sort_order），路由信息另存 |
| `auth_kv` / `settings_kv` | 门禁开关、`auth_secret`、`global_auth_version`；模型配置等 |
| `pending_submissions` | 待审队列：staged_path、状态机 `pending→approved/rejected`、批次 batch_id |
| `space_sync_sources` | NAS/本地目录同步配置与上次同步摘要 |
| `chat_sessions` / `chat_messages` | 多轮对话持久化（消息内嵌 `citations_json`） |
| `ingest_jobs` / `cluster_nodes` / 空间路由表 | 异步任务、联邦节点与 namespace→node 路由 |

### 5.2 空间 runtime.sqlite（kb_store.py:178-258）

| 表 | 要点 |
|---|---|
| `kb_docs` | 主档：三元 hash（content/text/raw）、`revision`（乐观锁）、`seq`（变更流游标）、`ocr_engines` |
| `doc_pages` | 页级证据：`UNIQUE(doc_id, page_no)`、`char_start/char_end`、`blocks_json`（bbox+偏移）、`image_bboxes` |
| `kg_nodes` / `kg_edges` | 图谱：节点三形态 `doc:` / `cpt:` / `dom:`；边 `UNIQUE(src,dst,rel)`，`source=auto|user`（人工边永不被覆盖） |
| `doc_history` | 版本快照；`archive_doc` 触发器在 revision 递增前自动归档旧行（kb_store.py:282-288） |
| `doc_sources` | 同步源路径 → doc_id 稳定映射（内容变化更新同 doc，删除源不删库内文档） |
| `space_kv` | `change_seq`（单调递增）、`storage_bytes`（O(1) 容量统计，不再扫盘） |

### 5.3 迁移机制

- 两级版本契约：`META_SCHEMA_VERSION=3` / `SPACE_SCHEMA_VERSION=4`（backends.py:22-23）；
- 空间迁移幂等非破坏（`_run_space_migrations`，kb_store.py:260-308）：V3 图谱投影回填在写事务外执行；V4 建 doc_history + 触发器；索引与统计字段增量补齐；
- 旧库零改造：首次启动自动补投影、补索引、初始化 `storage_bytes`。

### 5.4 在线热备份（backup_all，kb_store.py:2598-2631）

`sqlite3.Connection.backup()` 逐库备份 meta + 每空间 runtime/search_index（WAL 兼容、不停服），产出带版本号的 `manifest.json`——升级前的标准动作：备份 → 换代码 → 重启（幂等迁移自动补齐）。

---

## 6. 身份、权限与门禁

### 6.1 三级 RBAC

| 角色 | 能力 |
|---|---|
| `superadmin` | 全空间可见；唯一能审核入库、管理空间/用户/模型/集群路由/同步/备份/重建索引的角色 |
| `admin` | 授权空间内可写（导入走待审队列）、可维护图谱人工边、可重跑 OCR；普通空间列表 |
| `user` | 只读：检索、阅读、对话；不可见未授权空间（存在性都不泄漏） |

写权限双层判定：HTTP 层 `_require_manager/_require_superadmin` + 存储层 `require_space(write=True)`（user 角色写空间集合恒为空，kb_store.py:1577-1578）。

### 6.2 请求身份的四种来路（UnifiedAccessMiddleware，auth.py:62-118）

1. **节点 HMAC**：`x-luma-node-sig`（网关→节点内部信任，§12.2）；
2. **本机免登**：未开门禁时仅 loopback 直通默认 admin（非本机 IP 一律 403，防「忘了开门禁就裸奔」）；
3. **MCP Bearer**：仅 `/api/v1/mcp` 接受 `Authorization: Bearer lma_…`，按用户 token 哈希还原身份；
4. **Cookie 会话**：HMAC 签名 token，`exp` + 用户 `auth_version` + 全局 `global_auth_version` 三重失效维度（改密 / 全员踢下线均即时生效）。

### 6.3 空间可见性

`allowed_space_ids(user)` 是一切隔离的根（kb_store.py:1558-1580）：superadmin → 全部；user/admin → `user_space_acl`；网关可信上下文 → 本节点承载 + 已 rsync 到位未登记的空间（自动补登记，支持「先拷数据后登记」的迁移路径）。会话消息里的历史引用在读取时再次按当前 ACL 过滤（kb_chat.py:61）——授权事后收回不泄漏旧引用。

---

## 7. 文档摄取子系统

### 7.1 格式矩阵（ingest/doc_extract.py MEDIA_TYPES）

| 类别 | 格式 | 提取方式 |
|---|---|---|
| PDF | `.pdf` | PyMuPDF 文字层 + 坐标；扫描页 RapidOCR（§8） |
| Office | `.docx/.xlsx/.pptx` | 纯 Python 有界 OOXML 解析（office_extract.py） |
| 图片 | png/jpg/bmp/webp/tiff | EXIF 转正 + RapidOCR |
| 网页 | html/htm | 标签剥离（html_clean） |
| 文本/代码/日志 | md/txt/csv/json/yaml/py/js/… 40+ 扩展名 | UTF-8(-sig) 直读 + CRLF 归一 |

Office 解析的防护边界（office_extract.py）：解压规模上限（1 万条目 / 64MB）、单 XML 16MB、拒绝 DTD/ENTITY（防 XXE）、拒绝重复或加密条目、路径穿越校验、TSV 保空格表格输出、读取公式缓存值不执行宏。

### 7.2 入库事务（SpaceStore.import_document，kb_store.py:499-620）

```
content_hash 查重（命中即回 duplicate，秒级）
→ ingest_document_bytes 提取（text + pages 同版本产出，§8）
→ CAS 写 text/raw；标题/领域/标签推断（relpath 首段→领域；0 Token 概念抽取→标签）
→ 单写事务：主档 + doc_pages + kg 节点(域/文档) + CONTAINS 边 + seq++ + 索引 + 图谱投影
→ 替换版本：乐观锁 WHERE revision=?；触发器自动归档历史
```

### 7.3 四条摄取通道

| 通道 | 入口 | 权限 | 说明 |
|---|---|---|---|
| 直接导入 | `POST /api/v1/kb/import`（多文件/文件夹相对路径→领域） | superadmin 直入；admin 转待审 | 同步或异步（`async=1` 走任务队列） |
| ZIP 拆包 | 同上 zip | 同上 | 安全过滤：`..` 路径、`__MACOSX`、隐藏文件、>50MB、0 字节均跳过（kb_store.py:2107-2122） |
| 待审队列 | `pending_submissions` | superadmin 审批 | 暂存 staging；批量审；可覆盖领域；通过即导入并清理暂存 |
| NAS 目录同步 | `sync/run` | superadmin | `source_key=sha256(绝对路径)` 稳定映射；内容变化→更新同 doc（revision+1）；源删除不删库；rglob 跳符号链接并验证仍在根目录内（kb_store.py:2218-2219） |

### 7.4 异步任务队列（kb_store.py:2335-2596）

- `ingest_jobs` 表记录 `queued/running/done/failed` + 分档计数（succeeded/duplicate/skipped/failed），每处理 10 个文件刷新一次进度；
- 三类 job：`batch_files` / `zip_import` / `folder_sync`，HTTP 立即返回 202 + job_id，前端轮询 `/api/v1/kb/jobs`；
- 批量导入 `defer_relation=True`，全部完成后 `refresh_relations(work_keys)` 一次性重算图谱（避免 N 篇文档 N 次全量投影）。

---

## 8. OCR 与证据子系统

详细设计见 [mcp-design.md §7](mcp-design.md)。此处摘要关键契约：

- **引擎**：RapidOCR（onnxruntime）本地推理，模块级锁串行；缺引擎不失败，页标 `needs_ocr` 可后补（装 `.[ocr]` 重启后管理员手动重跑）。
- **扫描页判定**（三条件任一）：无字符 / 乱码率>15% / 字符<80 且有占页≥50% 大图——原生文本 PDF 永不白跑 OCR。
- **三层证据锚定**：全文 `\f` 分页；每页 `char_start/char_end`；块级 `blocks_json`（归一化 bbox + 页内偏移）；`image_bboxes` 记录嵌图区域。
- **核心不变式**：text、blocks、偏移三者**同版本产出**，任何重写整体替换并 `revision+1`——检索层与版面层永不错位。
- **页图**：默认懒渲染 + LRU 缓存（`page_cache_mb` 预算），支撑 5W+ 文档库磁盘可控。

---

## 9. 检索微内核（search/）

五槽插件架构：**processor（分块与概念抽取）→ lexical / vector（双路召回）→ ranker（融合精排）→ relation（图关联）**。luma 的装配点在 `SpaceStore._init_search_runtime`（kb_store.py:135-150）：直接实例化 `SqliteCatalogStore` + `DefaultTextProcessor` + 工厂构造的 lexical/vector + `[Bm25BusinessRanker, MmrDiversityRanker]` + relation 插件，组成 `RetrievalPipeline(text_loader=CAS 正文加载)`——**每空间一套，索引与过滤天然以空间为单位**。

### 9.1 槽位契约与注册（search/port.py）

| 槽 | Protocol | 核心方法 |
|---|---|---|
| processor | `DocumentProcessor` | `chunk` / `tokenize` / `build_query` / `extract_concepts` |
| lexical | `LexicalIndexPlugin` | `upsert_doc` / `delete_doc` / `search_docs` / `search_chunks` / `maintenance` |
| vector | `VectorIndexPlugin` | 同形双路召回 |
| ranker | `RankerPlugin` | `rank(pq, channels, flt, limit)` |
| relation | `RelationEnginePlugin` | `update_for_work` / `remove_work` / `related_works` / `expand_related` |

每个插件携带 `PluginCapabilities`（槽位、`requires_model`、`recommended_max_docs` 等）。注册是声明式的：插件模块底部 `DEFAULT_REGISTRY.register(...)`，`import search.plugins` 即完成全部内置注册；引擎选择经 `backends.py` 工厂（`LUMA_LEXICAL_BACKEND` / `LUMA_VECTOR_BACKEND`）。子系统还内置 entry_points（`luma.search_plugins` 组）与热目录插件发现（`SearchPluginManager.discover_plugins`）——**luma 当前装配未启用 manager**，属预留的第三方引擎接入通道。规模画像：lexical/relation 推荐上限 20 万篇，processor/ranker 千万级；catalog 注释估算 10 万篇约占 1.2-1.5GB。

### 9.2 分块（primitives.chunk_document）

参数：**目标 550 字符 / 重叠 100 / 原子块上限 1800**。

- **结构感知**：Markdown 标题栈驱动——遇标题先 flush、弹栈，`section_path = 标题栈 " > " 拼接`；代码围栏与表格行整体作为**原子块**（≤1800 字不合并不切分语义）。
- **切分**：超长普通块按**句子边界**切（缩写守卫防 "Fig. 3." 误切），切点在 `[target/2, target]` 区间找，块间回填 100 字重叠；原子块按行边界切。
- **分页边界**：正文含 `\f`（PDF 分页符）时构建页跨度索引；行尾 `\f` 即 flush、跨页禁止合并与重叠回填——块永不跨页，`page_start/page_end` 二分定位。
- **零正文副本**：`ChunkSpec` 只存偏移、`chunk_hash`（section_path+原文段 SHA-256 前 16 位）与预分词 tokens；catalog 的 chunks 表同样只存定位元数据。excerpt 一律查询时从 CAS 原文回切。

### 9.3 概念抽取（0 Token 统计式）

三级正则（primitives.py:267-312）：① 数字+字母标识符（`448g`、`iso9001`）；② 英文术语/缩写/连字符专词（去停用词）；③ 中文实词片段（功能虚词切分、剥「基于/通过…」前后缀、超长汉字串取首尾 6 字窗口）。三源融合加权：已入库概念 ×3.0 > 标题概念 ×2.5 > 摘要/正文首 600 字 ×1.2，取前 15。

**高 IDF 由下游统计决定**：catalog 维护 `concept_stats.df`（增删文档时 df ±1），relation 与查询侧据此计算 `idf = log((N+1.5)/(df+0.5))+1`，并以 **df 封顶 `max(50, min(800, 5%·N+20))`** 剔除万金油泛词（另有中英泛词黑名单）。

### 9.4 词法检索（sqlite_fts5 + sqlite_catalog）

- **索引结构**：独立 `search_index.db`，两张 **contentless FTS5 虚表**——`doc_fts(title, headings, summary, concepts)` 与 `chunk_fts(section_path, tokens)`，tokenizer 为 `unicode61`；schema 版本不符时整库派生表 DROP 重建。
- **中文分词不在 tokenizer**：写入与查询同源走 `tokenize_for_fts` 预处理——英文/数字整词小写（含 `-_.+` 再拆子部件），**连续中文 2-gram 平铺**（单字保留）。
- **查询构造**（`build_query`）：中文 2-3 字走相邻**短语匹配**，≥4 字未切分长串退 **2-gram OR** 防 0 命中；全被停用词过滤时回退原始词元；产出 `strict_expr`（前 3 词 AND）与 `relaxed_expr`（前 12 词 OR）双档。**工程标识符专用通道**：含分隔符/数字/驼峰的词作为刚性约束，且精排前用边界正则**回到原文复核完整拼写**——防止 FTS 分隔符归一化把不同型号误判同物。
- **执行策略**：按 df 升序选 2-3 个**稀缺词**构成高选择性 AND 查询；多表达式轮询 + per-work 动态排除（已满额文档 SQL 层 `NOT IN`）；候选不足时降级 doc 级命中再回查块。BM25 权重：chunk 级 `(2.0, 1.0)`，doc 级 `(title 5.0, headings 2.5, summary 1.5, concepts 3.0)`。
- **excerpt 生成不用 FTS5 snippet**：按 `char_start/char_end` 从 CAS 原文精确切片（`evidence_text`），向同 section 邻块扩展至 1200 字符（`excerpt`），块起于表格中部时回溯补表头两行，同时计算行号。

### 9.5 排序（builtin ranker 链）

- `Bm25BusinessRanker`：**RRF（k=60）融合多路召回通道**（词法块 + 向量块，单通道退化为 BM25 归一化）；业务乘数（`human_verified ×1.25`——luma 全部文档恒为该档、`knowledge_page ×1.08` 等）；标题命中每词 +12% 封顶 +35%；**per-work cap=2** 防单篇刷屏；同题折叠仅当标题规范化键相同**且**正文摘要 Jaccard ≥0.7（同名异文保留）。
- `MmrDiversityRanker`（二级）：贪心剔除标题 Jaccard ≥0.72 的近重复项。
- 链式执行：首级留 2×limit 余量，末级只出 limit。

### 9.6 图关联（sqlite_idf_graph）

`update_for_work`（单篇 <20ms，严禁 O(N²)）：

1. 概念 JOIN df 表 → 剔泛词与超封顶 → 按 `weight×idf` 取 **top 8**；
2. 反查共享邻居，候选截 200；
3. **硬门槛**：共享 ≥2 个高 IDF 概念，或 1 个超稀缺概念 + 标题 Jaccard ≥0.25；
4. `score = min(1, 概念向量 cos×0.78 + 标题相似×0.35 + min(0.15, 共享数×0.04))`，**<0.28 丢弃**；
5. 正向落库 top-12 边，**反向边仅增量维护 top-8**（UPSERT + 超尾弱边 DELETE，防写放大）。

`related_works` 单表 O(1) 读；`semantic_links` 只读投影供图谱画布（对称化文档对 + 桥接概念：df∈[2, 封顶]，每作品挂前 8）。删除文档后：work 有残余文档则重算，无则 `remove_work` 双向删边（kb_store.py:746-776 编排）。luma 中 `work_key = doc:<id>`（检索子系统原生的伴读报告 `report:%` 兄弟文档机制未被使用，`source_type` 恒为 `item`）。

### 9.7 查询主流程（pipeline.search_chunks）

```
build_query（无 LLM 改写，纯规则解析）
→ 双路召回：recall_limit = max(4×limit, 48)（词法策略梯次：稀缺词 AND → soft_and → strict → 小库补 relaxed；向量默认空通道）
→ 标识符硬过滤（原文边界复核）+ ranker 链精排
→ 仅对最终 Top-K 回读水合：store-backed 候选须与 revision/visibility/text_hash 全一致
   （不一致即丢弃——杜绝陈旧索引"幽灵命中"），切片 excerpt + 行号
→ ChunkHit[] + trace（插件名/各路命中数/耗时）
```

`RetrievalFilter` 维度：`namespace / domains / visibility / scope(active|core|archived|all) / doc_keys / exclude_work_keys / source_types / exclude_reports`（`acl_tags` 已声明未消费，商业化预留）。

### 9.8 向量槽与索引生命周期

- `NullVectorPlugin`：全 no-op，`requires_model=False`；catalog 预留 i8 量化向量表（`doc_vectors`/`chunk_vectors`，含 model_id/dim/scale）——**接入真实向量引擎零迁表**。
- luma 的索引写入路径：`_index_doc`（kb_store.py:386-426）= `chunk` + `extract_concepts` → `lexical.upsert_doc`（title/headings/summary/concepts 四路 token）→ `relation.update_for_work` → `_project_kg`；`IndexDocument` 固定 `trust_tier=human_verified / visibility=public_source / disposition=keep`。
- 子系统另含 `IndexCoordinator` 增量索引器（`search_changelog` 触发器 + generation 水位 + 300 篇/事务批量），luma 当前用直接 upsert + `rebuild_index()`（删库流式重建，500 篇/批）管理索引；存量文档换新分块规则需显式重建。

---

## 10. 语义图谱

- **节点三形态**：`doc:<id>`（文档，strand=领域）、`cpt:<id>`（概念，0 Token 统计抽取）、`dom:<ns>:<领域>`（领域聚合点）；入库自动建域→文档 `CONTAINS` 边（kb_store.py:595-613）。
- **自动边**：`RELATED`（文档↔文档，强关联）/ `MENTIONS`（文档↔桥接概念）；`_project_kg` 在导入事务后执行，删除时定位邻居重算（kb_store.py:746-776）。
- **人工边**：`kg_edges.source='user'`（`CUSTOM` 等关系 + 备注），管理员经 HTTP 增删；自动投影只写 `source='auto'` 的边。
- **消费面**：`get_kg_graph`（前端画布子图，按 kind/strand/查询过滤 + 节点配额挑选）、`trace_kg_node`（双向 BFS 溯源，MCP `trace_relations` 同源，admin+）、`related_works`（文档详情页相似推荐）。

---

## 11. 问答与对话

### 11.1 有据问答（qa.py）

- 流程：先检索（同 `search_knowledge` 内核）→ 无命中直接回「未找到」；有命中组装证据上下文（前 6 条，excerpt 截 700 字符）+ 严格 system prompt（只准依据证据、句末标 `[n]`、不足则说明）→ 调模型。
- **三协议适配**：`openai`（/chat/completions, temperature 0.1）/ `anthropic`（/messages, x-api-key）/ `ollama`（/api/chat，免 key）；`trust_env=False` 防代理干扰。
- **三级模式**：`llm_grounded`（正常）/ `retrieval_only`（未配模型，0 Token 引用聚合，明确标注）/ `retrieval_fallback`（模型调用异常，降级返回原文检索并注明原因）。
- **隐私边界**：外部模型只收到所选检索片段与问题（`history` 仅最近 8 条消息、各截 1200 字符，kb_chat.py:17,60），不收到库内其他内容。

### 11.2 多轮对话（kb_chat.py）

- **compute / save 两段式**（类注释 kb_chat.py:82）：compute 不落库不持锁（模型调用期间不占数据库写锁）；save 才写会话与消息——客户端中途取消即「这一轮不留痕」，会话在生成期间被删则 save 返回 None。
- 断连感知：`DisconnectProbeMiddleware` 把 http.disconnect 旁路给端点（auth.py:121+），「停止」按钮即刻取消生成。
- 首问即标题（28 字符），用户自命名保留；本地模式回答 `local_search`，有据问答模式沿 qa 三级；引用只落库定位字段（`_CITATION_FIELDS`），读取时按当前 ACL 再过滤。

---

## 12. 联邦集群

### 12.1 拓扑

1 统一网关（`gateway`，持 meta 与路由表）+ N 物理数据节点（`node`，只承载空间数据）。节点直连一律 403（auth.py:89-90），必须经网关。

### 12.2 节点间信任（cluster.py:35-97）

- 网关为每个请求生成 `X-Luma-Node-Sig = HMAC-SHA256(secret, "ts|METHOD|path|uid|uname|role")` + 用户身份头；
- 节点校验：签名比对（`compare_digest`）+ **5 分钟防重放窗口** + 角色合法；通过则注入 `trusted_from_gateway` 用户上下文（再走本节点空间 ACL）；
- 共享密钥 `LUMA_NODE_SECRET` 全集群一致。

### 12.3 两条数据通道

| 通道 | 用途 | 机制 |
|---|---|---|
| MCP 联邦检索 | search_knowledge 跨节点 | 并发调各远程节点 `/api/v1/mcp`，超时熔断（`federation_timeout_sec`）+ **RRF 倒数排名融合**（k=60，消除多节点 BM25 分数尺度差异，cluster.py:100-121），故障节点降级标记不阻塞本地结果 |
| 流式 HTTP 透传 | 上传/页图/图谱子图/任务 | `proxy_http` 转发（剥逐跳头与 x-luma-* 头，重签 HMAC） |

### 12.4 空间路由

meta 库维护 namespace→node 路由 + `read_only` 冻结位。**拆机迁移**：路由置 read_only（冻结写）→ `rsync spaces/<id>/` → 切换路由 → 解冻；节点侧 `allowed_space_ids` 对「已拷贝未登记」的目录自动补登记（kb_store.py:1567-1571），保证顺序无关。节点探活 `/api/v1/cluster/nodes/{id}/probe` 周期性更新健康状态。

---

## 13. HTTP API 总览（kb_app.py routes，1171-1225）

| 分组 | 端点（均 `/api/v1` 前缀） |
|---|---|
| 系统 | `GET health`（版本/schema/OCR 能力/门禁模式） |
| 认证 | `auth/status` `auth/login` `auth/logout` `auth/me`（me 可轮换 MCP Token） |
| 用户/空间 | `users` `users/{uid}` `kb/namespaces` `kb/namespaces/{ns}` |
| 摄取 | `kb/peek`（预览不触发 OCR）`kb/import` `kb/import_url` `kb/submissions`(+`/batch`,`/{id}/approve|reject`) `kb/spaces/{ns}/sync`(+`/run`) `kb/jobs`(+`/{id}`) |
| 文档 | `kb/docs` `kb/docs/{id}`(GET/PATCH/DELETE) `kb/docs/{id}/pages/{n}/image` `…/crop` `POST kb/docs/{id}/ocr` |
| 检索/问答 | `search/query` `search/plugins`(+`/reindex`) `qa/ask` |
| 图谱 | `kg/graph` `kg/trace` `kg/nodes`(POST) `kg/edges`(POST, `/{id}` DELETE) |
| 对话 | `chat/sessions`(+`/{id}`,`/{id}/messages`) `chat/suggestions` |
| MCP | `POST mcp`（§14） |
| 管理 | `admin/backup` `cluster/nodes`(+`/{id}`,`/probe`) `kb/namespaces/{ns}/routing` `settings/auth|models|storage` |

远程空间的路由转发在端点内先行判断（`_maybe_proxy_space`）：读操作与上传/页图/任务走 `proxy_http`，写操作尊重 `read_only` 冻结。

---

## 14. MCP 对外接口

8 个只读工具（search/ask/get_knowledge/get_evidence/list_changes/get_domain_brief/verify_statement/trace_relations），三通道暴露（HTTP Bearer / stdio / 联邦透传），「Token 即人」继承空间 ACL。完整设计见 **[mcp-design.md](mcp-design.md)**，接入手册见 **[mcp-guide.md](mcp-guide.md)**。

---

## 15. 前端设计

- **免构建单文件**：`index.html`（约 1870 行）承载全部界面逻辑，`kg.js`（图谱画布，SVG 力导/子图交互）与 `md.js`（Markdown 块级渲染 + 命中高亮定位）拆分资产；无 npm / 打包环节，`deploy.sh` 无前端步骤。
- **第三方本地化**：KaTeX 随包分发于 `frontend/vendor/`，不走 CDN（内网可用）。
- **三栏对话式检索**：左会话历史 · 中对话流（`[n]` 角标点击定位原文）· 右参考来源；「停止」触发断连取消（§11.2）。
- **高保真阅读**：PDF 按页图 + 坐标绘制命中框（`doc_pages.blocks_json`）；Markdown 块级渲染 + 公式；页图/裁剪直接走 §13 端点。

---

## 16. 性能与容量设计

| 关注点 | 手段 |
|---|---|
| 100+ 并发读 | WAL + `synchronous=NORMAL` + 64MB cache + mmap + 30s busy_timeout（backends.py:103-115）；读连接即开即用，写连接全局 RLock 串行 |
| 5W+ 文档库 | 索引独立库可整库重建；流式分批（500/批）防 OOM；CAS 去重；页图懒渲染 + LRU（默认 2GB/空间） |
| 批量导入 | 异步任务队列（4 worker 默认）+ 进度分档 + 延迟图谱重算；HTTP 立即 202 |
| 联邦长尾 | 节点探活 + 3s 超时熔断 + RRF 归并 + 降级标记，远程慢不拖死网关 |
| O(1) 容量统计 | `storage_bytes` 增量维护于 space_kv，不再递归扫盘（kb_store.py:310-314） |

---

## 17. 安全设计汇总

| 层面 | 措施 |
|---|---|
| 门禁 | 非 loopback 监听自动强制登录；默认密码提示修改；`is_default_creds` 状态上报 |
| 会话 | HMAC 签名 + exp + 双 auth_version 失效维度；Cookie HttpOnly/SameSite=Lax/HTTPS 自动 Secure |
| MCP | Token 只存哈希、轮换即废、按人继承 ACL；面严格只读 |
| 集群 | 节点拒绝直连；HMAC + 时间窗防重放；转发剥内部头 |
| 文件解析 | Office：解压上限/DTD 禁用/路径校验；ZIP：穿越/隐藏/超大过滤；同步：符号链接与根目录逃逸校验 |
| 隔离 | 物理分库；检索过滤器以空间为单位；历史引用按当前 ACL 过滤；越权返回统一「不存在或无权限」 |
| 隐私 | 外部模型只见所选片段；问答 trust_env=False；0 Token 模式全程不出网 |

---

## 18. 测试策略（tests/test_e2e_kb.py）

五个端到端场景覆盖主链路（`PYTHONPATH=backend pytest -v tests/`）：

1. 三级 RBAC + 物理分库隔离 + MCP 工具权限；
2. 规模与平滑升级（迁移幂等 / 旧库兼容）；
3. 混合网关与远程节点（HMAC 鉴权与故障降级）；
4. 语义图谱投影与迁移；
5. 会话隔离、授权回收与断连取消。

---

## 19. 已知边界与演进方向

- 概念名是 0 Token 统计抽取，可能是原文片段而非规范术语；
- 默认向量后端 `none`：语义召回需插件化接入（Qdrant/Milvus 工厂位已留）；
- OCR 全局串行锁限制扫描件批量吞吐；混排版页（原生文本+局部扫描图）无区域级补识别；
- MCP 面只读且联邦代理仅覆盖 4 工具（详见 mcp-design §11）；
- mermaid 代码块不渲染；旧版二进制 Office（.doc/.xls/.ppt）与嵌入图片文字不提取；
- 多实例共享同一数据目录未设计（deploy.sh 以端口+独立 data-dir 隔离调试实例）。
