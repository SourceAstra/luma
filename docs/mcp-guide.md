# 寻知 Luma · MCP 接入说明

> 面向外部 Agent（Cursor / Claude / 自研客户端）与运维管理员的接入指南。
> 设计细节见 [mcp-design.md](mcp-design.md)。

Luma 通过 **MCP（Model Context Protocol，2024-11-05）** 对外提供 8 个**只读**知识库工具，与前端检索台共用同一套检索内核与权限边界。外部 Agent 一旦接入，即可在权限范围内检索、问答、取证、溯源。

---

## 1. 前置条件

| 条件 | 说明 |
|---|---|
| Luma 服务已运行 | 默认 `http://127.0.0.1:8787`，健康检查 `GET /api/v1/health` |
| 开启多用户登录 | **本机模式（默认）只允许 127.0.0.1 访问**。要让外部机器接入，须在「设置」开启多用户登录门禁 |
| 一个专用账号 | 建议为每个外部 Agent 建独立 `user` 角色账号，只绑定必要知识空间（最小权限） |
| 该账号的 MCP Token | 见下节，`lma_` 前缀，仅签发时明文返回一次 |

---

## 2. 获取 MCP Token

Token **按用户签发**，权限 = 该用户的全部空间 ACL（能看到哪些空间、是否管理员，都跟人走）。

**方式一：页面上自助签发（推荐）**

登录 Luma →「设置」→ 签发 / 轮换 MCP 协议 Token。页面同时会生成填好本机路径的 stdio 配置示例，可直接复制。

**方式二：API 签发**

```bash
# 本人轮换（旧 Token 立即失效）
curl -X PUT http://127.0.0.1:8787/api/v1/auth/me \
  -H 'Content-Type: application/json' -b <会话Cookie> \
  -d '{"rotate_mcp_token": true}'
# 响应: {"ok": true, "user": {...}, "mcp_token": "lma_xxxxxxxxxxxxxxxx"}

# 撤销
curl -X PUT .../api/v1/auth/me -d '{"revoke_mcp_token": true}'
```

管理员也可在 `PUT /api/v1/users/{uid}` 中代为 `rotate_mcp_token` / `revoke_mcp_token`。

> Token 只在签发响应里出现一次（库内只存哈希），请妥善保存；泄露后 rotate 即可作废旧值。

---

## 3. 两种接入方式

### 3.1 HTTP（JSON-RPC 2.0）

端点：`POST /api/v1/mcp`，鉴权头 `Authorization: Bearer lma_...`。

```bash
curl -s http://127.0.0.1:8787/api/v1/mcp \
  -H 'Authorization: Bearer lma_YOUR_TOKEN' \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

握手与调用示例：

```jsonc
// 1) initialize
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
// ← {"protocolVersion":"2024-11-05","serverInfo":{"name":"luma","version":"..."},"capabilities":{"tools":{}}}

// 2) tools/list
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
// ← {"tools":[ ...8 个工具的 name / description / inputSchema... ]}

// 3) tools/call
{"jsonrpc":"2.0","id":3,"method":"tools/call",
 "params":{"name":"search_knowledge",
           "arguments":{"query":"股权代持的效力","namespace":"legal","limit":5}}}
// ← {"result":{"content":[{"type":"text","text":"<JSON 字符串>"}],
//              "structuredContent":{ ...结构化结果... }}}
```

`tools/call` 的结果同时给出 `content`（text，供纯文本模型）与 `structuredContent`（结构化，供支持的客户端）。

### 3.2 stdio（Cursor / Claude Desktop 等）

以子进程方式启动，逐行读写 JSON-RPC：

```json
{
  "mcpServers": {
    "luma": {
      "command": "python3",
      "args": ["/path/to/luma/backend/kb_mcp.py"],
      "env": {
        "LUMA_DATA": "/path/to/luma/.data",
        "LUMA_MCP_TOKEN": "lma_在此填入对应用户的Token"
      }
    }
  }
}
```

| 环境变量 | 必填 | 说明 |
|---|---|---|
| `LUMA_DATA` | **强烈建议** | 数据根目录，**必须与 HTTP 服务的数据目录一致**，否则连到空库（stdio 缺省回落 `~/.luma`，与服务端默认 `./.data` 不同） |
| `LUMA_MCP_TOKEN` | 二选一 | 按用户 Token，身份与 HTTP Bearer 完全等价 |
| `LUMA_USER` | 二选一 | 按用户名匹配（未禁用的账号）；两者都不给时以默认管理员身份运行，仅适合本机自用 |

---

## 4. 工具总览（8 个，全部只读）

| 工具 | 用途 | 必填参数 | 多空间行为 |
|---|---|---|---|
| `search_knowledge` | 检索片段，带行号 / 页码 / 坐标 | `query` | `namespace` 单空间；`all_namespaces=true` 跨全部授权空间 |
| `ask_knowledge` | 有据问答（未配模型自动降级为引用聚合） | `query` | 同上 |
| `verify_statement` | 陈述核验 `supported` / `unknown` | `statement` | 同上 |
| `get_knowledge` | 读全文 + 元信息 + 历史版本 + 相似文档 + 图谱关系 | `id` | `namespace` 留空时按 `doc_id` 在全部授权空间中定位 |
| `get_evidence` | 页图索引、OCR 引擎状态、字符偏移 | `evidence_id` | 同上 |
| `list_changes` | 增量变更流（`seq` 游标递增，可轮询） | —（`namespace` 建议显式给） | 落到具体空间；留空取第一个授权空间 |
| `get_domain_brief` | 某领域最近更新的文档摘要 | `domain` | 同上 |
| `trace_relations` | 语义图谱双向溯源 | `node_id` | 同上；**仅 admin / superadmin** |

### namespace 参数的三种语义（重要）

1. **检索类**（search / ask / verify）：留空 → 第一个授权空间；`all_namespaces=true` → 跨空间联邦检索（结果里每条带 `namespace` 字段标明来源）。
2. **文档定位类**（get_knowledge / get_evidence）：留空 → 按 `doc_id` 遍历授权空间查找，跨空间检索后可不带 namespace 直接取详情。
3. **空间内类**（list_changes / get_domain_brief / trace_relations）：作用于单个空间，留空取第一个授权空间，越权返回 `-32003`。

---

## 5. 典型调用与响应

### 5.1 跨空间检索

```json
{"name":"search_knowledge",
 "arguments":{"query":"数据出境安全评估","all_namespaces":true,"limit":5}}
```

`structuredContent.hits[]` 单条结构：

| 字段 | 含义 |
|---|---|
| `doc_id` / `namespace` / `revision` | 文档定位三元组 |
| `title` / `domain` / `section_path` | 展示信息 |
| `excerpt` | 命中片段原文 |
| `score` | 相关性得分 |
| `start_line` / `end_line` | 原文行号 |
| `page_no` / `bbox` | 原件页码 + 页内归一化坐标 `[x0,y0,x1,y1]` |
| `page_image_url` | 页图**相对路径**（拼上服务地址即绝对 URL） |

### 5.2 取证据 → 取原图（证据闭环）

```jsonc
// ① 取页级证据索引
{"name":"get_evidence","arguments":{"evidence_id":"doc_ab12cd"}}
// ← pages[]: {page_no, ocr_engine, char_start, char_end, image_url, image_bboxes[]}

// ② 页图 / 高清裁剪（走 HTTP，同一 Bearer；box 为归一化坐标）
GET /api/v1/kb/docs/doc_ab12cd/pages/3/image?namespace=legal
GET /api/v1/kb/docs/doc_ab12cd/pages/3/crop?box=0.12,0.34,0.88,0.41&namespace=legal
```

> MCP 响应只含 JSON；页图 / 裁剪图必须经上述 HTTP 端点获取，与 Token 同身份、同权限。

### 5.3 增量同步

```jsonc
{"name":"list_changes","arguments":{"namespace":"legal","since_cursor":0,"limit":20}}
// ← {items:[{ ...文档摘要（doc_id/revision/seq/extraction_status/updated_at…） }],
//    next_cursor: 42}
// 下次从 next_cursor 续读（limit 上限 100）；用于外部缓存对齐 / 感知文档更新与 OCR 重跑
```

### 5.4 图谱溯源（管理员）

节点 ID 三种形态：`doc:<doc_id>`（文档）、`cpt:<id>`（概念）、`dom:<ns>:<领域名>`（领域）。

```json
{"name":"trace_relations","arguments":{"node_id":"doc:doc_ab12cd","depth":2}}
```

---

## 6. 错误码

| code | 含义 | 常见原因 |
|---|---|---|
| `-32601` | Method not found | method 拼错 |
| `-32003` | 权限拒绝 | Token 无效 / 未授权该空间 / 非 admin 用 trace_relations |
| `-32000` | 一般错误 | 参数无效、文档不存在等，`message` 带中文说明 |
| HTTP 401 | 未认证 | 未带 Bearer 且无有效会话 |
| HTTP 403 | 拒绝访问 | 本机模式下非 loopback 来源 |

---

## 7. 最佳实践

- **一 Agent 一账号一 Token**：给外部 Agent 建 `user` 角色专用账号，只绑必要空间；Token 泄露 rotate 即废。
- **显式传 `namespace`**：除检索类想跨空间外，都建议显式指定，避免"留空落到第一个授权空间"带来的歧义。
- **显式传 `limit`**：不同通道的缺省值不同（HTTP 端点 12，stdio 10），显式传最稳。
- **轮询用 `list_changes`**：不要靠反复全量 `search_knowledge` 探测更新，游标增量既省又准。
- **引用要落地**：回答用户时带上 `doc_id + page_no + bbox`，配合页图裁剪端点可复核到像素级。

---

## 8. 常见问题

**Q：Token 能限定"只能检索、不能读全文"吗？**
不能。Token 继承用户完整空间 ACL，工具面只读但含全文读取。需要更强隔离时，用独立空间 + 独立账号承载。

**Q：远程 / 集群空间怎么用？**
对调用方透明：`namespace` 被路由到远程物理节点时，`search_knowledge`（联邦聚合）与 `get_knowledge` / `get_evidence` / `trace_relations`（透传）自动走远程；但需**显式传 `namespace`** 才会触发路由判断。

**Q：为什么 stdio 连上后什么都搜不到？**
大概率 `LUMA_DATA` 指到了和服务端不一致的目录（连到空库），或该账号未绑定任何空间（`-32003` 提示"尚未分配任何可访问的知识库"）。

**Q：能通过 MCP 上传文档、重跑 OCR 吗？**
不能，MCP 面严格只读。导入 / OCR 重跑请走 HTTP 管理端点（`POST /api/v1/kb/import`、`POST /api/v1/kb/docs/{id}/ocr`，manager 权限）。
