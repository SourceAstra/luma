# 寻知 Luma · MCP 服务与证据子系统设计文档

> 版本：v0.1.0 对应代码 `backend/kb_mcp.py` / `backend/auth.py` / `backend/kb_store.py` / `backend/ingest/`。
> 面向外部使用者的操作手册见 [mcp-guide.md](mcp-guide.md)。

---

## 1. 概述

### 1.1 定位

MCP 服务是 Luma 检索内核的**只读协议化外壳**：把「检索、问答、取证、溯源、增量流」五类能力以 8 个标准工具对外暴露，供前端检索台与任意外部 Agent 无差别调用。设计上不引入第二套业务逻辑——所有工具都直接落在 `PureKBStore` 的既有方法上，权限边界与 HTTP API 完全一致。

### 1.2 目标

- 外部 Agent 接入零特判：同一套工具、同一套权限、同一套数据；
- 证据链完整：检索命中 → 字符偏移 → 页码 → 页内坐标 → 原件像素，五层可回溯；
- 多空间（知识库）物理隔离下的统一寻址；
- 集群联邦下对调用方透明。

### 1.3 非目标

- MCP 面不做写操作（导入 / 删除 / OCR 重跑仍走 HTTP 管理端点）；
- 不在 MCP 协议内回传图片字节（`content` 仅 text JSON，页图走 HTTP）；
- 不实现 `resources` / `prompts` capabilities（当前只声明 `tools`）。

---

## 2. 总体架构

```
                          ┌─────────────────────────────────────────────┐
  Cursor / Claude Desktop │  stdio 通道  backend/kb_mcp.py main()        │
  （子进程，逐行 JSON-RPC）│  LUMA_MCP_TOKEN / LUMA_USER → 解析身份        │
                          └──────────────────┬──────────────────────────┘
                                             │ PureKBMCPService
  外部 Agent / 前端检索台 ── HTTP POST /api/v1/mcp ──→ kb_app.mcp_endpoint
  （Bearer lma_… / Cookie 会话）                    │        │
                                                   │        │ search_knowledge → _federated_search
                                                   │        │ get_knowledge/get_evidence/trace_relations
                                                   │        │   └─namespace 路由远程 → call_remote_mcp_tool
                                                   │        ▼（本地）
                                                   └─→ PureKBMCPService.async_handle_jsonrpc
                                                          │ tools/list → MCP_TOOLS 静态清单
                                                          │ tools/call → call_tool / answer_with_citations
                                                          ▼
                                                 PureKBStore（meta.sqlite + 每空间 SpaceStore）
                                                          │
                                     ┌────────────────────┼────────────────────┐
                                     ▼                    ▼                    ▼
                               user_space_acl        kb_docs/doc_pages     search/ 五槽微内核
                               （用户↔空间 ACL）      + CAS 原件/页图 LRU    （FTS5/向量/排序/关联）
```

三个对外通道汇入同一服务对象 `PureKBMCPService`，身份先行、工具随后。

---

## 3. 对外通道设计

### 3.1 HTTP 通道（`POST /api/v1/mcp`）

- 路由注册：`kb_app.py` routes 表；处理函数 `mcp_endpoint`。
- 协议：MCP 2024-11-05 / JSON-RPC 2.0；支持 `initialize` / `tools/list` / `tools/call`，其余返回 `-32601`；`notifications/initialized` 静默忽略。
- 响应统一双轨：`content`（text，JSON 字符串）+ `structuredContent`（原对象），兼容纯文本模型与结构化客户端。
- 通道内特判（联邦，见 §5.4）：`search_knowledge` 走 `_federated_search`；`get_knowledge` / `get_evidence` / `trace_relations` 在 namespace 路由到远程节点时透传。
- 其余工具落入 `async_handle_jsonrpc`：`ask_knowledge` 直接 `await`（天然异步），其余经 `asyncio.to_thread(call_tool, …)` 避免阻塞事件循环。

### 3.2 stdio 通道（`backend/kb_mcp.py::main`）

- 逐行读取 JSON-RPC，逐行写响应并 flush；进程常驻。
- 身份解析顺序（`_resolve_stdio_user`）：
  1. `LUMA_MCP_TOKEN` → `verify_mcp_bearer`（与 HTTP Bearer 同一校验）；
  2. `LUMA_USER` → 按用户名匹配未禁用账号；
  3. 都缺省 → 默认管理员（仅适合本机自用）。
- 数据目录 `LUMA_DATA`：stdio 缺省回落 `~/.luma`，与服务端默认 `./.data` 不同——**接入配置必须显式指定**，文档已强调。

### 3.3 联邦通道（节点间）

- 网关调用远程节点 `/api/v1/mcp` 时携带 HMAC 签名头（`x-luma-node-sig`，`LUMA_NODE_SECRET` 派生），远程节点 `UnifiedAccessMiddleware` 校验后注入可信用户上下文（auth.py:77-90）。
- 对终端调用方完全透明：远程空间的使用方式与本地一致，只是需显式传 `namespace`。

---

## 4. 身份与鉴权设计

### 4.1 原则：Token 即人

MCP Token（`lma_` + `token_urlsafe(24)`）按用户签发，库内只存 SHA-256 哈希（`users.mcp_token_hash`）。校验通过即还原为完整用户对象，此后一切权限判断与 HTTP 会话用户完全同源——不存在独立的"MCP 权限"概念。

### 4.2 请求方身份的四种来路

| 来路 | 校验方式 | 适用 |
|---|---|---|
| Bearer Token | `verify_mcp_bearer`，仅 `/api/v1/mcp` 路径接受（auth.py:104-111） | 外部 Agent |
| Cookie 会话 | `verify_session_token`（HMAC 签名 + auth_version 双版本失效） | 前端检索台 |
| 本机直通 | 未开启登录门禁时仅 loopback，默认 admin | 本机自用 |
| 网关 HMAC | 节点间 `x-luma-node-sig` 可信头 | 联邦 |

### 4.3 Token 生命周期

- 签发 / 轮换：`PUT /api/v1/auth/me`（自助）或 `PUT /api/v1/users/{uid}`（管理员），`rotate_mcp_token` / `revoke_mcp_token`；
- 明文仅签发响应出现一次；轮换即作废旧值；
- 用户禁用 / 删除即刻失效（校验时查 `disabled=0`）。

---

## 5. 多空间路由与隔离设计

### 5.1 空间可见性（一切的根）

`PureKBStore.allowed_space_ids(user)`：

| 身份 | 可见空间 |
|---|---|
| superadmin | `kb_namespaces` 全表 |
| user | `user_space_acl` 中该用户绑定的空间 |
| 网关可信上下文 | 本节点承载 + 已 rsync 到位但未登记的空间（自动补登记） |

### 5.2 寻址原语

- `require_space(user, ns, write)`：ns 留空 → 第一个授权空间；不在授权集 → `PermissionDenied`。
- `resolve_doc_space(user, doc_id, namespace)`：给了 namespace 先在该空间找；否则**遍历授权空间**按 `doc_id` 定位（doc_id 全局唯一，跨空间检索结果可直接取详情而无需再传空间）。

### 5.3 工具层的 namespace 三类语义

| 类别 | 工具 | 留空行为 | 跨空间 |
|---|---|---|---|
| 检索类 | search / ask / verify | 第一个授权空间 | `all_namespaces=true` 联邦检索，hits 按 score 全局排序、逐条带 `namespace` |
| 文档定位类 | get_knowledge / get_evidence | 遍历授权空间按 doc_id 定位 | 单次只命中一个空间 |
| 空间内类 | list_changes / get_domain_brief / trace_relations | 第一个授权空间 | 不支持，越权 `-32003` |

### 5.4 联邦路由矩阵

namespace 被路由到远程节点（`get_namespace_route`）时，HTTP 通道内：

| 工具 | 远程空间行为 |
|---|---|
| `search_knowledge` | `_federated_search` 本地 + 远程聚合（含故障降级标记） |
| `get_knowledge` / `get_evidence` / `trace_relations` | 透传 `call_remote_mcp_tool`（远程先做 ACL 复核） |
| 其余（ask / verify / list_changes / get_domain_brief） | **不联邦**，按本地空间处理（通常报无权访问）——已知边界，见 §11 |

`trace_relations` 无论本地远程都要求 admin / superadmin 角色。

---

## 6. 工具设计（8 个）

| # | 工具 | 入参要点 | 数据来源 | 权限 |
|---|---|---|---|---|
| 1 | `search_knowledge` | `query*`, `namespace`, `all_namespaces`, `domain`/`domains`, `limit`(缺省 HTTP 12 / stdio 10) | `store.search` → 各空间 `search_hits` | 空间 ACL |
| 2 | `ask_knowledge` | `query*`, `namespace`, `all_namespaces`, `limit`(8) | `qa.answer_with_citations`（无模型配置降级为 0 Token 引用聚合） | 空间 ACL |
| 3 | `get_knowledge` | `id*`, `revision`(读 `doc_history` 快照), `namespace` | `SpaceStore.get_document`（全文 + history + pages + related_docs + kg_trace） | 空间 ACL |
| 4 | `get_evidence` | `evidence_id*`, `namespace` | 同上但 `include_text=False`，输出页级证据索引 | 空间 ACL |
| 5 | `list_changes` | `since_cursor`(0), `namespace`, `limit`(20) | `SpaceStore.list_changes`（seq 单调递增游标） | 空间 ACL |
| 6 | `get_domain_brief` | `domain*`, `namespace`, `max_items`(8) | `SpaceStore.list_documents` | 空间 ACL |
| 7 | `verify_statement` | `statement*`, `namespace`, `all_namespaces` | 复用 `store.search`（limit 固定 5），top1 `score ≥ 0.25` → `supported`，否则 `unknown`，附 top3 证据 | 空间 ACL |
| 8 | `trace_relations` | `node_id*`（`doc:` / `cpt:` / `dom:` 三形态）, `depth`(2) | `SpaceStore.trace_kg_node` 双向 BFS | **admin+** |

### 6.1 search 命中结构（证据链的起点）

`search_hits`（kb_store.py:908-933）逐条输出：`doc_id / namespace / revision / title / domain / section_path / excerpt / score / char_start / char_end / start_line / end_line / page_no / bbox / page_image_url / updated_at`。

其中 `page_no / bbox` 由 `_locate_page_and_bbox` 用字符偏移在 `doc_pages.blocks_json` 中反查得到——**检索层与版面层的对齐是证据子系统的核心契约**。

### 6.2 get_evidence 输出契约

```jsonc
{
  "doc_id": "doc_…", "namespace": "…", "title": "…", "file_name": "…",
  "content_hash": "…", "page_count": 12, "revision": 3,
  "extraction_status": "ready",          // ready / needs_ocr / ocr_failed / empty
  "ocr_engines": ["fitz", "rapidocr"],   // 全文用到的引擎集合
  "pages": [{
      "page_no": 3, "ocr_engine": "rapidocr",
      "width": 1480, "height": 2099,     // 渲染像素尺寸（坐标换算基准）
      "char_start": 1204, "char_end": 2601,
      "image_url": "/api/v1/kb/docs/doc_…/pages/3/image?namespace=…",
      "image_bboxes": [[0.1, 0.2, 0.9, 0.8]]   // 页内嵌图区域（归一化）
  }]
}
```

外部 Agent 拿到此索引后，用同一 Bearer 调 HTTP 页图 / 裁剪端点取得像素级凭据。

---

## 7. 证据子系统设计（get_evidence 的底座）

### 7.1 提取管线（`ingest.ocr_and_render.ingest_document_bytes`）

按扩展名分流：

| 类型 | 路径 | 页图 | OCR |
|---|---|---|---|
| PDF | `_extract_pdf_pages_with_visual_lines` | 默认懒渲染（LRU 按需） | 扫描页才跑 |
| 图片（png/jpg/bmp/webp/tiff） | EXIF 转正 → 1600px JPEG | 即页图 | 必跑 |
| docx/xlsx/pptx | `ingest.office_extract`（有界 OOXML 解析） | 无 | 不需要 |
| 文本 / HTML / 代码 | 直接解码（HTML 剥标签） | 无 | 不需要 |

### 7.2 扫描件判定（PDF 逐页，ocr_and_render.py:205-210）

满足任一即判 `needs_ocr`：

1. 整页无可提取字符；
2. 乱码率 > 15%（U+FFFD 或私用区字符占非空白字符比）；
3. 字符数 < 80 且存在占页面 ≥ 50% 的内嵌大图（"带封面的扫描件"）。

判定通过才渲染页面（缩放 ≤ 2.2、最长边 1480px）送 RapidOCR——**原生文本 PDF 永不白跑 OCR**，坐标始终取自 PDF 原生行（`get_text("dict", sort=True)`）。

### 7.3 三层证据锚定（同版本对齐）

全文以 `\f` 分页拼接，每页在 `doc_pages` 落一行：

```
页级  page_no, char_start/char_end（全文偏移）, width/height, ocr_engine
块级  blocks[]: {x0,y0,x1,y1 归一化 bbox, char_start/char_end 页内偏移}
图级  image_bboxes[]: 页内嵌图归一化区域
```

关键不变式：**text、blocks、char 偏移三者同版本产出**；任何重写（重跑 OCR、替换版本）都整体替换并 `revision+1`，杜绝"新文本配旧坐标"。

### 7.4 OCR 引擎

- RapidOCR（onnxruntime）本地推理，懒加载单例 + 模块级 `_OCR_LOCK` 串行（正确性优先，吞吐让位）；
- 每页引擎状态：`fitz` / `rapidocr` / `needs_ocr`（缺引擎待识别）/ `ocr_failed` / `none`；
- 文档级 `extraction_status` 聚合：`ocr_failed` > `needs_ocr`（或图片类 `none`）> `empty` > `ready`（kb_store.py:357-365）。

### 7.5 页图三级供给（`get_page_image_path`，kb_store.py:803-831）

```
legacy 预渲染页图（旧库兼容） → LRU 页图缓存（utime 触碰，超额淘汰）
  → CAS 原件 PDF 实时渲染（render_single_pdf_page，锁内防并发重复渲染）
```

`LUMA_PAGE_CACHE_MB` 控制单空间缓存上限，支撑 5W+ 文档库的磁盘预算。

### 7.6 手动重跑 OCR（HTTP，manager+）

`POST /api/v1/kb/docs/{id}/ocr`（body 可指定 `page_no`）：只补 `needs_ocr` / `ocr_failed` / 空白页，成功后 `revision+1`、重写分页偏移并重索引；前置校验"原文分页数 = 页图数"，不一致则拒绝（防脏写）。历史识别结果不自动重跑。

---

## 8. 数据模型（与 MCP 相关的关键表）

| 表 | 库 | 关键字段 | 作用 |
|---|---|---|---|
| `users` | meta | `mcp_token_hash`, `role`, `disabled`, `auth_version` | Token 校验与角色 |
| `user_space_acl` | meta | `user_id`, `namespace_id` | user 的空间可见域 |
| `kb_namespaces` | meta | `id`, 路由信息 | 空间登记与联邦路由 |
| `kb_docs` | 各空间 | `content_hash`, `text_hash`(CAS), `raw_hash`(CAS), `ocr_engines`, `revision`, `seq` | 文档主档；seq 供 `list_changes` |
| `doc_pages` | 各空间 | `page_no`, `char_start/char_end`, `blocks_json`, `image_bboxes`, `ocr_engine` | 证据锚定 |
| `doc_history` | 各空间 | `revision`, `text_hash` | 版本快照（get_knowledge 带 revision 读） |
| `kg_nodes` / `kg_edges` | 各空间 | `doc:` / `cpt:` / `dom:` 节点，自动+人工边 | `trace_relations` 数据面 |

正文与原件均走 CAS（内容寻址，`text_hash` / `raw_hash`），天然去重且版本可回放。

---

## 9. 关键时序

### 9.1 HTTP Bearer 检索取证

```
Agent            Middleware            mcp_endpoint           Store/Space
 │ POST /api/v1/mcp                     │                        │
 │ Authorization: Bearer lma_…          │                        │
 │ ──────────────→ verify_mcp_bearer ──→ user 对象               │
 │                                      │ tools/call search      │
 │                                      │ ──→ _federated_search ─→ search_hits（本地/远程）
 │                                      │ ←─ hits（含 namespace/page_no/bbox）
 │ tools/call get_evidence(doc_id)      │                        │
 │ ────────────────────────────────────→ resolve_doc_space ─────→ 遍历授权空间定位
 │ ←─ pages[] 证据索引                  │                        │
 │ GET /pages/{n}/crop?box=…（同一 Bearer）→ crop_page_image_bytes
 │ ←─ image/jpeg 像素凭据
```

### 9.2 stdio 常驻调用

```
客户端 ── spawn ──→ kb_mcp.py main()
                     LUMA_MCP_TOKEN → _resolve_stdio_user（一次）
                     循环: 读行 → handle_jsonrpc(asyncio.run) → 写行 flush
                     tools/call(非 ask) → asyncio.to_thread(call_tool)
```

### 9.3 联邦透传（get_knowledge 为例）

```
Agent → 网关 /api/v1/mcp (Bearer)
      → namespace 路由 = 远程节点 & 空间在授权集
      → call_remote_mcp_tool(base_url, secret, user, …)
        → 远程节点 /api/v1/mcp + x-luma-node-sig(HMAC)
          → 远程 UnifiedAccessMiddleware 验签注入可信用户 → 远程 ACL 复核 → 执行
      ← 结构化原样回传（调用方无感知）
```

### 9.4 入库 → 证据可查

```
import(异步 worker) → ingest_document_bytes →（扫描页判定 → RapidOCR）
 → text + blocks 同版本产出 → CAS(text/raw) + kb_docs/doc_pages 落库
 → 索引(search pipeline) + 图谱投影(kg_edges) → seq++
外部: search 命中 → char 区间 → _locate_page_and_bbox → page_no + bbox → crop
```

---

## 10. 错误处理与降级

| 层 | 策略 |
|---|---|
| JSON-RPC | `-32601` method / `-32003` PermissionDenied / `-32000` 其它（中文 message） |
| ask_knowledge | 未配置模型 → 降级为 0 Token 引用聚合，响应中明确标注 |
| 联邦 search | 远程故障 → 本地结果照常返回 + `degraded` 标记 |
| OCR 缺引擎 | 不失败：页标 `needs_ocr`，原件与已有文字保留，装 `.[ocr]` 后可手动重跑 |
| 历史版本缺失 | `get_knowledge(revision)` 报"历史版本正文缺失"而非回退当前版 |
| 并发写冲突 | revision 乐观锁（`WHERE revision=?`），冲突报"文档已变更" |

---

## 11. 已知边界与演进方向

1. **MCP 严格只读**——无 ingest / OCR 重跑工具；外部 Agent 完整生命周期需混合 MCP + HTTP。
2. **联邦工具覆盖不全**——远程空间下仅 4 个工具走联邦（§5.4），ask / verify / list_changes / get_domain_brief 不透传。
3. **图片不在协议内**——`content` 仅 text；可考虑 MCP image content 或 resource 形态回传页图。
4. **verify_statement 两态**——阈值 0.25 硬编码，无 `contradicted`；可引入矛盾检测。
5. **stdio 缺省数据目录与服务端不一致**（`~/.luma` vs `./.data`）——已文档化，可考虑统一。
6. **OCR 全局串行**（`_OCR_LOCK`）——批量扫描件吞吐受限；可演进为进程池 / 队列。
7. **混排版页无局部 OCR**——"原生文本 + 局部扫描图"页不触发页级 OCR，图内文字不可检索；可按 `image_bboxes` 做区域级补识别。
8. **capabilities 仅 tools**——未暴露 `resources`（文档树浏览）/ `prompts`。
