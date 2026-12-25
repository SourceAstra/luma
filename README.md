<p align="center">
  <img src="frontend/logo.svg" width="72" alt="寻知 · Luma">
</p>

# 寻知 · Luma

> 以微光，寻真知 · *Where light meets knowledge.*

**纯粹本地知识库检索平台**：把散落的 PDF / Office / 代码 / 日志 / Markdown / 网页 / 截图投喂进同一个入口，获得 0 Token 本地检索、自动语义图谱、对话式检索与高保真阅读，并可通过 MCP 接入 Cursor / Claude。默认本地提取与检索，外部问答模型会收到所选检索片段。

## ✨ 特性

- **物理分库隔离**：每个知识空间一个独立目录（runtime.sqlite + FTS5 全文索引 + CAS 原件 + 页图缓存），跨空间零泄漏
- **三级权限 RBAC**：普通用户（只读检索）/ 管理员（导入审核、图谱维护）/ 超级管理员（空间、用户、模型、门禁）
- **智能投喂**：拖拽多文件、整文件夹上传（子目录 → 领域标签）、ZIP 安全拆包、剪贴板截图 OCR、网页抓取、NAS 目录增量同步；SHA-256 秒级去重
- **对话式检索**：左会话历史 · 中对话流 · 右参考来源；回答里的 `[n]` 角标一键定位原文；「停止」即取消生成且这一轮不落库
- **语义图谱自动投影**：入库即生成文档强关联（`RELATED`）与桥接概念（`MENTIONS`）边，删除自动重算；人工维护的边永不被覆盖
- **高保真阅读**：PDF 保留原件页图并按坐标绘制命中框；Markdown 块级渲染 + KaTeX 公式（本地随包分发，不走 CDN）+ 命中片段高亮定位
- **MCP 协议**：8 个标准工具与前端共用同一检索内核与权限边界，外部 Agent 无差别接入
- **平滑升级与联邦集群**：schema 幂等自动迁移 + 在线热备份；支持 1 统一网关 + N 物理数据节点

## 研发资料导入与升级

- DOCX、XLSX、PPTX 直接解析 Office XML。工作表、幻灯片按原顺序提取，表格按行和制表符保留空列。读取已有公式缓存值，缺少缓存时显示公式，不执行宏或重算公式。旧版二进制 Office 文件和嵌入图片中的文字不在提取范围。
- 源码、配置、日志按 UTF-8 文本读取。检索工程标识符会在候选原文中核对拼写、分隔符和边界，忽略英文大小写。普通文本仍支持中英文全文检索。
- PDF 优先读取文字层。截图、扫描页和异常文字层使用可选的本地 RapidOCR。安装 `python3 -m pip install -e ".[ocr]"` 后重启服务，管理员可在阅读器重试未识别页。未安装时保留原件和已有文字。历史识别结果不自动重跑。Markdown 的 KaTeX 展示独立保留。
- 空间库启动时迁移至 v4。超级管理员可在阅读器上传新版本。NAS 手动同步按已绑定的绝对路径识别同一文件，内容变化后更新当前版本，源文件删除不会删除库内文档。旧库没有可靠的来源路径，首次扫描仅按内容去重，不能据文件名自动覆盖旧文档。
- 版本快照从升级后第一次修改开始保留。当前版本参与检索，历史版本可只读查看正文，删除文档会一并删除历史记录。旧索引可以继续使用，重建索引后存量文档才会采用新的分页和分块规则。

## 🚀 快速启动

依赖：Python ≥ 3.11（扫描件 OCR 为可选附加）。

```bash
git clone https://github.com/SourceAstra/luma.git
cd luma
python3 -m pip install -e .            # 启用扫描件 OCR：pip install -e ".[ocr]"
bash run.sh                            # 前台运行，默认 http://127.0.0.1:8787，Ctrl+C 停止
```

首次启动自动建库建账号。**本机模式（127.0.0.1）默认免登录**为本机管理员；`bash run.sh --host 0.0.0.0` 对外开放时自动强制多用户登录门禁，初始账号 `admin / luma123456`——公网部署请第一时间在「设置 → 用户管理」修改密码。

### deploy.sh：后台部署 / 调试

```bash
./deploy.sh                 # 部署或重启后台服务（默认 127.0.0.1:8787），日志 logs/luma.log
./deploy.sh status          # 健康检查
./deploy.sh stop            # 停止本工作区实例
./deploy.sh 8798            # 指定端口，多实例调试
./deploy.sh 8798 --data-dir /tmp/luma-test   # 指定数据目录（建议绝对路径），不碰真实 .data
```

只停止**本工作区**（cwd 在项目根或 `backend/`）启动的 `python3 backend/server.py` 实例，不会误杀其他服务。

## 🔌 MCP 接入

前端检索与外部 Agent 共用同一套检索内核与权限边界，两种接入方式。完整参数、报文示例与常见问题见 [docs/mcp-guide.md](docs/mcp-guide.md)，架构与权限设计见 [docs/mcp-design.md](docs/mcp-design.md)：

**HTTP（JSON-RPC 2.0）**：`POST http://127.0.0.1:8787/api/v1/mcp`，鉴权头 `Authorization: Bearer lma_...`（每位用户在「设置」签发独立 Token）。

**stdio（Cursor / Claude Desktop）**：登录后在「设置 → MCP 协议接入示例」会生成填好本机路径的配置，形如：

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

| 工具 | 说明 |
|---|---|
| `search_knowledge` | 检索有权空间的原文片段，返回行号与页码 |
| `ask_knowledge` | 基于检索片段的有据问答（未配置模型自动降级） |
| `get_knowledge` | 读取当前正文、历史版本列表与关联资料，传入 revision 可读取对应版本正文 |
| `get_evidence` | 页图索引、OCR 状态与字符偏移 |
| `verify_statement` | 基于证据核验陈述（supported / unknown） |
| `trace_relations` | 语义图谱双向溯源 |
| `get_domain_brief` | 空间 / 领域最新文档摘要 |
| `list_changes` | 增量变更流（游标递增） |

## ⚙️ 环境变量（均可选，开箱即有合理默认值）

| 变量 | 默认 | 说明 |
|---|---|---|
| `LUMA_DATA` | `<项目>/.data` | 数据根目录 |
| `LUMA_ROLE` | `standalone` | `standalone` / `gateway` / `node` |
| `LUMA_NODE_SECRET` | 空 | 联邦集群节点间 HMAC 共享密钥 |
| `LUMA_LAZY_PDF_RENDER` | `1` | PDF 提取文字层与坐标，必要时在内存中识别扫描页，阅读时按需缓存页图 |
| `LUMA_PAGE_CACHE_MB` | `2048` | 单空间页图缓存上限（MB） |
| `LUMA_INGEST_WORKERS` | `4` | 异步入库线程池并发度 |
| `LUMA_LEXICAL_BACKEND` | `sqlite_fts5` | 词汇检索引擎（插件化可替换） |
| `LUMA_VECTOR_BACKEND` | `none` | 向量引擎（插件化，可接 Qdrant 等） |

## 🧠 架构一览

完整系统设计（存储模型、摄取管线、检索微内核、联邦集群等）见 [docs/design.md](docs/design.md)。

```
frontend/            免构建静态单文件（index.html + kg.js + md.js + KaTeX 本地 vendor）
backend/server.py    Starlette 启动入口
backend/kb_store.py  空间存储：物理分库、RBAC、图谱投影、会话持久化
backend/kb_app.py    全部 HTTP 路由 + 前端托管
backend/kb_mcp.py    MCP 服务（HTTP 端点 + stdio 入口）
backend/search/      五槽检索微内核：processor / lexical / vector / ranker / relation（插件可替换）
backend/ingest/      PDF / Office XML / HTML / 代码与日志 / RapidOCR 抽取与按需页图渲染
```

- **图谱自动投影**：入库即由 relation 插件计算文档间强关联（共享 ≥2 个高 IDF 概念）与桥接概念（df ≥ 2 的非泛词），投影为 `RELATED` / `MENTIONS` 自动边；人工边不受影响；旧库启动时自动补齐（幂等迁移）。
- **按需页图**：PDF 入库不预渲染，阅读时实时渲染并写入 LRU 缓存。

## ⬆️ 平滑升级与联邦集群

- **升级**：替换代码重启即可；启动时自动执行幂等的 `schema_migrations`。「设置」里可一键在线热备份（SQLite Online Backup，不中断检索）。
- **集群**：数据节点 `LUMA_ROLE=node LUMA_NODE_SECRET=... python3 backend/server.py --host 0.0.0.0`，网关 `LUMA_ROLE=gateway ...`；超级管理员在网关「设置 → 物理分库与集群节点路由」添加节点并把空间路由过去即可。拆机迁移 = 空间只读冻结 → `rsync` 数据目录 → 切换路由节点。

## 🧪 测试

```bash
PYTHONPATH=backend pytest -v tests/
```

覆盖：物理分库隔离与三级 RBAC、ZIP 拆包与审核流、图谱自动投影与迁移幂等、按需页图、异步入库队列、联邦集群 HMAC 鉴权与故障降级、多轮会话隔离与断连取消。

## 📏 已知边界

- 概念名由 0 Token 统计式抽取产出，可能是原文片段而非规范术语
- mermaid 等图表代码块按原样显示，不渲染
- 默认向量后端为 `none`（纯倒排 + IDF 图关联），需要语义向量召回时插件化接入
- 有据问答需在「设置」配置外部模型；未配置时自动降级为原文检索并明确标注

## 🙏 致谢

图谱画布与部分入库流程的设计实践源自 [stem-graph](https://github.com/SourceAstra/stem-graph)；[KaTeX](https://katex.org/)（MIT）本地随包分发于 `frontend/vendor/`。

## 📄 许可证

[MIT](LICENSE) © 2026 何志川 (SourceAstra)
