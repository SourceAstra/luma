"""寻知 · Luma 端到端测试：验证物理分库隔离、三级角色 RBAC（普通用户/管理员/超级管理员）、ZIP 拆包、目录同步、批次审核与 MCP 协议。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from starlette.testclient import TestClient

from kb_app import create_kb_app


def _make_pdf_bytes(text: str) -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 96), text, fontsize=14)
    data = doc.tobytes()
    doc.close()
    return data


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _mcp_call(client: TestClient, tool_name: str, arguments: dict, *, headers: dict | None = None) -> dict:
    resp = client.post(
        "/api/v1/mcp",
        headers=headers or {},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200
    return resp.json()


def test_luma_three_tier_rbac_physical_isolation_and_mcp(tmp_path: Path) -> None:
    app = create_kb_app(data_root=tmp_path / "data", force_auth=True)
    super_c = TestClient(app)
    hr_admin_c = TestClient(app)
    hr_user_c = TestClient(app)

    # 1. 未登录被拦 & /logo.svg 正常返回
    assert super_c.get("/api/v1/kb/namespaces").status_code == 401
    assert super_c.get("/api/v1/health").json()["app"] == "luma"
    assert super_c.get("/logo.svg").status_code == 200

    # 2. 超级管理员登录并创建物理隔离空间：hr 与 finance
    r = super_c.post("/api/v1/auth/login", json={"username": "admin", "password": "luma123456"})
    assert r.status_code == 200 and r.json()["user"]["role"] == "superadmin"

    assert super_c.post("/api/v1/kb/namespaces", json={"id": "hr", "name": "人事管理"}).status_code == 200
    assert super_c.post("/api/v1/kb/namespaces", json={"id": "finance", "name": "财务管理"}).status_code == 200

    hr_dir = tmp_path / "data" / "spaces" / "hr"
    fin_dir = tmp_path / "data" / "spaces" / "finance"
    assert (hr_dir / "runtime.sqlite").is_file()
    assert (fin_dir / "runtime.sqlite").is_file()

    # 3. 超级管理员直接入库 + ZIP 自动拆包 + 本地目录增量同步
    hr_pdf = _make_pdf_bytes("HR Annual Leave Policy 2026: 15 days paid vacation.")
    r_hr = super_c.post(
        "/api/v1/kb/import",
        files={"file": ("hr_policy.pdf", hr_pdf, "application/pdf")},
        data={"namespace": "hr", "domain": "auto", "relative_path": "人事文档/考勤制度/hr_policy.pdf"},
    )
    assert r_hr.status_code == 200 and r_hr.json()["pending"] is False
    hr_doc = r_hr.json()["doc"]
    assert hr_doc["domain"] == "考勤制度"
    assert super_c.get(f"/api/v1/kb/docs/{hr_doc['id']}/pages/1/image?namespace=hr").status_code == 200
    assert list((hr_dir / "page_cache" / hr_doc["id"]).glob("*.jpg"))

    fin_zip = _make_zip_bytes({
        "财务制度/预算管理/q4_budget.md": "# 2026 Q4 研发预算\n研发预算总额 8500 万元，审批阈值 5000 元。".encode("utf-8"),
        "__MACOSX/._junk.md": b"ignore",
    })
    r_zip = super_c.post(
        "/api/v1/kb/import",
        files={"file": ("finance.zip", fin_zip, "application/zip")},
        data={"namespace": "finance", "domain": "auto"},
    )
    assert r_zip.status_code == 200 and r_zip.json()["imported"] == 1 and r_zip.json()["skipped"] == 1

    sync_src = tmp_path / "nas_hr"
    (sync_src / "入职指南").mkdir(parents=True)
    (sync_src / "入职指南" / "onboarding.md").write_text("# 新员工入职手册\n首周完成门禁卡领取。", encoding="utf-8")
    assert super_c.put("/api/v1/kb/spaces/hr/sync", json={"folder_path": str(sync_src), "enabled": True}).status_code == 200
    assert super_c.post("/api/v1/kb/spaces/hr/sync/run").json()["imported"] == 1
    assert super_c.post("/api/v1/kb/spaces/hr/sync/run").json()["duplicates"] == 1

    # 4. 超级管理员创建「管理员」(hr_mgr, 仅管辖 hr)
    r_mgr = super_c.post(
        "/api/v1/users",
        json={
            "username": "hr_mgr",
            "display_name": "人事管理员",
            "password": "mgr_password",
            "role": "admin",
            "spaces": [{"namespace_id": "hr", "can_write": True}],
        },
    )
    assert r_mgr.status_code == 200 and r_mgr.json()["user"]["role"] == "admin"

    # 5. 人事管理员登录验证权限：
    #    - 可看知识库文档列表、可看图谱并建边
    #    - 可创建「普通用户」并分配自己管辖的 hr（不可创建 admin，不可分配 finance）
    #    - 导入文件/ZIP 进入待审队列，不可自行批准（需超级管理员审核）
    assert hr_admin_c.post("/api/v1/auth/login", json={"username": "hr_mgr", "password": "mgr_password"}).status_code == 200
    assert hr_admin_c.get("/api/v1/kb/docs?namespace=hr").status_code == 200
    assert hr_admin_c.get("/api/v1/kg/graph?namespace=hr").status_code == 200

    # 管理员不能创建管理员、不能把未管辖的 finance 分给普通用户
    assert hr_admin_c.post("/api/v1/users", json={"username": "bad_adm", "password": "password1", "role": "admin"}).status_code == 403
    assert hr_admin_c.post(
        "/api/v1/users",
        json={"username": "bad_u", "password": "password1", "role": "user", "spaces": [{"namespace_id": "finance"}]},
    ).status_code == 403

    # 管理员正常创建「普通用户」hr_reader（仅 hr 只读）
    r_u = hr_admin_c.post(
        "/api/v1/users",
        json={"username": "hr_reader", "display_name": "普通员工", "password": "user_password", "role": "user", "spaces": [{"namespace_id": "hr"}]},
    )
    assert r_u.status_code == 200 and r_u.json()["user"]["role"] == "user"

    # 管理员批量上传 ZIP -> 进入待审队列，管理员自己尝试批准被 403 拦截
    mgr_zip = _make_zip_bytes({
        "福利/餐补.md": "# 餐补标准\n每日餐补 45 元。".encode("utf-8"),
        "福利/体检.md": "# 年度体检\n三甲医院全面体检。".encode("utf-8"),
    })
    r_sub = hr_admin_c.post(
        "/api/v1/kb/import",
        files={"file": ("benefits.zip", mgr_zip, "application/zip")},
        data={"namespace": "hr", "domain": "auto"},
    )
    assert r_sub.status_code == 202 and r_sub.json()["pending"] is True and r_sub.json()["submitted"] == 2
    sub_ids = [it["submission"]["id"] for it in r_sub.json()["items"]]
    assert hr_admin_c.post("/api/v1/kb/submissions/batch", json={"ids": sub_ids, "action": "approve"}).status_code == 403

    # 审核前通过 MCP 搜不到
    assert _mcp_call(hr_admin_c, "search_knowledge", {"query": "餐补", "namespace": "hr"})["result"]["structuredContent"]["hits"] == []

    # 超级管理员批量批准入库 -> 立即可检索
    br = super_c.post("/api/v1/kb/submissions/batch", json={"ids": sub_ids, "action": "approve", "override_domain": "员工福利"})
    assert br.status_code == 200 and br.json()["succeeded"] == 2

    # 6. 普通用户（只读）登录验证严格隔离：
    #    - 可通过 MCP 检索 & 问答 & 阅读 hr 文档与页图
    #    - 彻底禁止访问知识库列表、上传文件、语义图谱、用户管理（全部 403）
    assert hr_user_c.post("/api/v1/auth/login", json={"username": "hr_reader", "password": "user_password"}).status_code == 200
    hits = _mcp_call(hr_user_c, "search_knowledge", {"query": "餐补", "namespace": "hr"})["result"]["structuredContent"]["hits"]
    assert len(hits) >= 1 and hits[0]["domain"] == "员工福利"
    assert _mcp_call(hr_user_c, "get_knowledge", {"id": hits[0]["doc_id"], "namespace": "hr"})["result"]["structuredContent"]["title"] == "餐补标准"
    # 跨库搜 finance 0 泄漏
    assert _mcp_call(hr_user_c, "search_knowledge", {"query": "8500", "all_namespaces": True})["result"]["structuredContent"]["hits"] == []
    # 禁止访问知识库页、上传、图谱、MCP trace_relations、用户管理
    assert hr_user_c.get("/api/v1/kb/docs?namespace=hr").status_code == 403
    assert hr_user_c.post("/api/v1/kb/import", json={"namespace": "hr", "title": "x", "text": "y"}).status_code == 403
    assert hr_user_c.get("/api/v1/kg/graph?namespace=hr").status_code == 403
    assert _mcp_call(hr_user_c, "trace_relations", {"node_id": f"doc:{hr_doc['id']}", "namespace": "hr"})["error"]["code"] == -32003
    assert hr_user_c.get("/api/v1/users").status_code == 403

    # 7. 用户级 MCP Token（lma_）权限同样严格生效
    tok = hr_user_c.put("/api/v1/auth/me", json={"rotate_mcp_token": True}).json()["mcp_token"]
    assert tok.startswith("lma_")
    anon_c = TestClient(app)
    assert len(_mcp_call(anon_c, "search_knowledge", {"query": "餐补", "namespace": "hr"}, headers={"Authorization": f"Bearer {tok}"})["result"]["structuredContent"]["hits"]) >= 1
    assert _mcp_call(anon_c, "search_knowledge", {"query": "8500", "namespace": "finance"}, headers={"Authorization": f"Bearer {tok}"})["error"]["code"] == -32003

    # 8. 超级管理员删除物理空间 -> 目录彻底移除
    assert super_c.delete("/api/v1/kb/namespaces/hr").status_code == 200
    assert not hr_dir.exists()


def test_luma_v2_scale_and_smooth_upgrade(tmp_path: Path) -> None:
    """验证 5W+ 规模化能力与平滑升级保障：按需PDF页图LRU、服务端分页、受控图谱、异步队列、在线热备份与V1->V2自动迁移。"""
    import fitz
    import io
    import sqlite3
    import time
    import zipfile

    app = create_kb_app(data_root=tmp_path, force_auth=True)
    client = TestClient(app)

    # 1. 健康检查与版本契约
    h = client.get("/api/v1/health")
    assert h.status_code == 200
    hj = h.json()
    assert hj["app_version"] == "0.1.0"
    assert hj["meta_schema_version"] == 3
    assert hj["space_schema_version"] == 3
    assert hj["backends"]["lazy_pdf_render"] is True

    # 超级管理员登录
    assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "luma123456"}).status_code == 200

    # 2. PDF 按需页图渲染（入库不预渲染 PNG/JPG，阅读时按需渲染并写入 page_cache LRU）
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Luma V2 Smooth Upgrade Architecture & On-Demand Rendering Test")
    pdf_bytes = pdf.tobytes()
    pdf.close()

    r_pdf = client.post(
        "/api/v1/kb/import",
        data={"namespace": "default", "domain": "架构设计", "title": "平滑升级白皮书"},
        files={"file": ("upgrade_guide.pdf", pdf_bytes, "application/pdf")},
    )
    assert r_pdf.status_code == 200
    doc_id = r_pdf.json()["doc"]["id"]
    # 确认入库时未在 pages/ 预渲染页图
    assert not (tmp_path / "spaces" / "default" / "pages" / doc_id / "page_1.jpg").exists()
    # 首次访问页图时按需实时渲染并写入 page_cache/
    r_img = client.get(f"/api/v1/kb/docs/{doc_id}/pages/1/image?namespace=default")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"].startswith("image/jpeg")
    assert (tmp_path / "spaces" / "default" / "page_cache" / doc_id / "page_1.jpg").is_file()

    # 3. 异步 ZIP 批量入库队列（async=1 立即返回 202 + job_id，后台完成）
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        for idx in range(5):
            zf.writestr(f"研发规范/doc_{idx}.md", f"# 规范文档 {idx}\n寻知 Luma 5W篇规模化分页与异步测试内容 {idx}")
    r_async = client.post(
        "/api/v1/kb/import?async=1",
        data={"namespace": "default", "domain": "auto"},
        files={"file": ("batch_v2.zip", zbuf.getvalue(), "application/zip")},
    )
    assert r_async.status_code == 202
    assert r_async.json()["queued"] is True
    job_id = r_async.json()["job"]["id"]

    job_done = None
    for _ in range(40):
        jr = client.get(f"/api/v1/kb/jobs/{job_id}")
        assert jr.status_code == 200
        if jr.json()["job"]["status"] in ("done", "failed"):
            job_done = jr.json()["job"]
            break
        time.sleep(0.05)
    assert job_done is not None and job_done["status"] == "done"
    assert job_done["succeeded_files"] == 5

    # 4. 服务端分页与关键词/领域筛选（total=6，每页2篇 -> 3页）
    r_pg1 = client.get("/api/v1/kb/docs?namespace=default&page=1&page_size=2")
    assert r_pg1.status_code == 200
    pg1 = r_pg1.json()
    assert pg1["total"] == 6
    assert pg1["total_pages"] == 3
    assert len(pg1["docs"]) == 2
    assert len(pg1["domains"]) >= 2

    r_q = client.get("/api/v1/kb/docs?namespace=default&q=白皮书")
    assert r_q.status_code == 200
    assert r_q.json()["total"] == 1

    # 5. 受控知识图谱与 SQL 局部溯源（limit 生效，返回 total_nodes / truncated / strands）
    r_kg = client.get("/api/v1/kg/graph?namespace=default&limit=10")
    assert r_kg.status_code == 200
    kg = r_kg.json()
    assert kg["total_nodes"] >= 6
    assert len(kg["nodes"]) <= 10
    assert isinstance(kg["strands"], list)

    r_tr = client.get(f"/api/v1/kg/trace?namespace=default&node_id=doc:{doc_id}&depth=1&limit=20")
    assert r_tr.status_code == 200
    assert r_tr.json()["center"]["id"] == f"doc:{doc_id}"

    # 6. 升级前在线热备份（meta.sqlite + spaces/default/*.sqlite）
    r_bk = client.post("/api/v1/admin/backup", json={"tag": "pre_upgrade"})
    assert r_bk.status_code == 200
    bk = r_bk.json()["backup"]
    bk_dir = tmp_path / "backups" / bk["backup_name"]
    assert (bk_dir / "manifest.json").is_file()
    assert (bk_dir / "meta.sqlite").is_file()
    assert (bk_dir / "spaces" / "default" / "runtime.sqlite").is_file()

    # 7. 验证平滑迁移幂等性：模拟移除 schema_migrations 中的 V2 记录，重启实例仍可零损耗自动升级
    conn = sqlite3.connect(str(tmp_path / "meta.sqlite"))
    conn.execute("DELETE FROM schema_migrations WHERE version >= 2")
    conn.commit()
    conn.close()
    app2 = create_kb_app(data_root=tmp_path, force_auth=True)
    client2 = TestClient(app2)
    h2 = client2.get("/api/v1/health").json()
    assert h2["meta_schema_version"] == 3
    assert client2.post("/api/v1/auth/login", json={"username": "admin", "password": "luma123456"}).status_code == 200
    assert client2.get("/api/v1/kb/docs?namespace=default").json()["total"] == 6


def test_luma_v21_hybrid_gateway_and_remote_nodes(tmp_path: Path) -> None:
    """验证方案 A+B 统一混合架构：1 Gateway（含 local 空间）+ 1 远程物理 Node（HMAC鉴权 + 流式代理 + MCP RRF联邦 + 故障降级 + 只读冻结）。"""
    import fitz
    import httpx
    from backends import RuntimeSettings
    from cluster import ClusterClient

    node_secret = "luma_cluster_hmac_secret_2026"

    # 1. 启动远程物理节点 node_rd（纯数据面，拒绝绕过网关直连）
    node_app = create_kb_app(
        data_root=tmp_path / "node_rd_data",
        force_auth=True,
        settings=RuntimeSettings(role="node", node_secret=node_secret),
    )
    direct_node_client = TestClient(node_app)
    assert direct_node_client.get("/api/v1/health").status_code == 200
    assert direct_node_client.get("/api/v1/kb/docs?namespace=rd").status_code == 403

    # 2. 启动统一前端联邦网关（支持 local + 远程节点混合路由）
    def _transport_factory(base_url: str):
        if base_url == "http://node-rd.internal":
            return httpx.ASGITransport(app=node_app)
        return None

    gw_app = create_kb_app(
        data_root=tmp_path / "gw_data",
        force_auth=True,
        settings=RuntimeSettings(role="gateway", federation_timeout_sec=2.0),
        cluster_client=ClusterClient(transport_factory=_transport_factory),
    )
    gw = TestClient(gw_app)

    # 超级管理员登录网关
    assert gw.post("/api/v1/auth/login", json={"username": "admin", "password": "luma123456"}).status_code == 200

    # 3. 注册远程节点并探活
    r_reg = gw.post("/api/v1/cluster/nodes", json={
        "id": "node_rd",
        "name": "研发物理节点",
        "base_url": "http://node-rd.internal",
        "secret": node_secret,
    })
    assert r_reg.status_code == 200 and r_reg.json()["node"]["has_secret"] is True

    r_probe = gw.post("/api/v1/cluster/nodes/node_rd/probe")
    assert r_probe.status_code == 200
    assert r_probe.json()["online"] is True
    assert r_probe.json()["role"] == "node"

    # 4. 在网关创建空间 rd 并将其路由至远程节点 node_rd
    assert gw.post("/api/v1/kb/namespaces", json={"id": "rd", "name": "芯片研发库"}).status_code == 200
    r_rt = gw.patch("/api/v1/kb/namespaces/rd/routing", json={"node_id": "node_rd"})
    assert r_rt.status_code == 200 and r_rt.json()["namespace"]["node_id"] == "node_rd"

    # 5. 通过网关向本地 default 与远程 rd 分别上传文档
    r_local_up = gw.post(
        "/api/v1/kb/import",
        json={"namespace": "default", "title": "本地通用手册", "domain": "通用", "text": "寻知联邦检索架构本地文档：Switch Chip Architecture Guide"},
    )
    assert r_local_up.status_code == 200

    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((72, 72), "Remote Node RD Spec: Switch Chip SerDes 224G Architecture Guide")
    pdf_bytes = pdf.tobytes()
    pdf.close()

    r_rem_up = gw.post(
        "/api/v1/kb/import",
        data={"namespace": "rd", "domain": "硬件架构", "title": "224G SerDes 规格书"},
        files={"file": ("serdes_224g.pdf", pdf_bytes, "application/pdf")},
    )
    assert r_rem_up.status_code == 200
    rem_doc_id = r_rem_up.json()["doc"]["id"]

    # 物理隔离验证：文档真实落在 node_rd_data/spaces/rd/，网关本地不存在该文档
    assert (tmp_path / "node_rd_data" / "spaces" / "rd" / "runtime.sqlite").is_file()
    r_rem_img = gw.get(f"/api/v1/kb/docs/{rem_doc_id}/pages/1/image?namespace=rd")
    assert r_rem_img.status_code == 200
    assert r_rem_img.headers["content-type"].startswith("image/jpeg")

    # 6. 跨节点 MCP 联邦检索 + RRF 归并（同时命中本地 default 与远程 node_rd！）
    r_fed = gw.post("/api/v1/search/query", json={"query": "Switch Chip Architecture", "all_namespaces": True, "limit": 10})
    assert r_fed.status_code == 200
    fed_hits = r_fed.json()["hits"]
    hit_namespaces = {h["namespace"] for h in fed_hits}
    assert "default" in hit_namespaces and "rd" in hit_namespaces

    # 通过网关 MCP 端点同样支持跨节点联邦检索
    r_mcp = gw.post("/api/v1/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "search_knowledge", "arguments": {"query": "SerDes 224G", "all_namespaces": True}},
    })
    assert r_mcp.status_code == 200
    mcp_hits = r_mcp.json()["result"]["structuredContent"]["hits"]
    assert any(h["namespace"] == "rd" for h in mcp_hits)

    # 7. 只读冻结保护（拆机 rsync 迁移期间阻止写入，返回 423）
    assert gw.patch("/api/v1/kb/namespaces/rd/routing", json={"read_only": True}).status_code == 200
    r_frozen = gw.post("/api/v1/kb/import", json={"namespace": "rd", "title": "冻结测试", "text": "should fail"})
    assert r_frozen.status_code == 423
    assert gw.patch("/api/v1/kb/namespaces/rd/routing", json={"read_only": False}).status_code == 200

    # 8. 普通用户 RBAC 隔离：仅授权 default 的普通用户无法经网关越权访问远程 rd
    u_res = gw.post("/api/v1/users", json={
        "username": "readonly_bob", "display_name": "Bob", "password": "user123456",
        "role": "user", "spaces": [{"namespace_id": "default", "can_write": False}],
    })
    assert u_res.status_code == 200
    bob = TestClient(gw_app)
    assert bob.post("/api/v1/auth/login", json={"username": "readonly_bob", "password": "user123456"}).status_code == 200
    assert bob.post("/api/v1/search/query", json={"query": "SerDes", "namespace": "rd"}).status_code == 403
    bob_all = bob.post("/api/v1/search/query", json={"query": "Switch Chip", "all_namespaces": True}).json()["hits"]
    assert all(h["namespace"] == "default" for h in bob_all)


_NET_A = (
    "RoCEv2 PFC 与 SRv6 uSID 无损以太网",
    "# RoCEv2 PFC 与 SRv6 uSID 无损以太网\n\n"
    "传统 RoCEv2 无损网络依赖 PFC 优先级流控与 DCQCN 拥塞控制，在交换机上为每个队列预留缓存。\n"
    "当交换机出端口拥塞时，PFC 向上游网卡发送反压帧，网卡暂停发送报文。\n"
    "ECMP 哈希在多路径上把流量分发到不同链路，路径不一致会带来乱序问题。",
)
_NET_B = (
    "SRv6 uSID 替代 RoCEv2 PFC 的数据中心部署",
    "# SRv6 uSID 替代 RoCEv2 PFC 的数据中心部署\n\n"
    "SRv6 uSID 把段列表压缩进目的地址，交换机只需逐跳转发，无需维护逐流状态。\n"
    "与 ECMP 多路径配合实现路径钉死，避免乱序问题。\n"
    "相比依赖 PFC 反压，端到端重传成为新的选择。",
)
_HR_C = (
    "年度体检预约指南",
    "# 年度体检预约指南\n\n员工每年可在三甲医院预约一次全面体检，费用由公司承担。\n预约需提前三个工作日在人事系统提交。",
)


def _import_text(client: TestClient, doc: tuple[str, str], *, namespace: str = "default", domain: str = "") -> dict:
    title, text = doc
    r = client.post("/api/v1/kb/import", json={"namespace": namespace, "title": title, "domain": domain, "text": text})
    assert r.status_code == 200 and r.json()["pending"] is False, r.text
    return r.json()["doc"]


def _graph_signature(app, namespace: str = "default") -> tuple:
    g = app.state.store.get_space(namespace).get_kg_graph()
    return (
        sorted((n["id"], n["kind"]) for n in g["nodes"]),
        sorted((e["src"], e["dst"], e["rel"], e["source"]) for e in g["edges"]),
    )


def test_luma_v22_semantic_graph_projection_and_migration(tmp_path: Path) -> None:
    """图谱不再只有「领域 → 文档」：入库即投影文档强关联与桥接概念；退化领域不画；人工边不被覆盖；旧库启动补齐且幂等。"""
    from collections import Counter

    app = create_kb_app(data_root=tmp_path, force_auth=True)
    client = TestClient(app)
    assert client.post("/api/v1/auth/login", json={"username": "admin", "password": "luma123456"}).status_code == 200

    a = _import_text(client, _NET_A)
    b = _import_text(client, _NET_B)
    c = _import_text(client, _HR_C)

    g = client.get("/api/v1/kg/graph?namespace=default").json()
    kinds = Counter(n["kind"] for n in g["nodes"])
    assert kinds["doc"] == 3
    assert kinds["concept"] >= 2, "共享概念应投影为概念节点"
    assert "domain" not in kinds, "全部文档都是默认领域「未分类」时，这个节点区分不了任何东西，不应进图谱"
    assert g["total_nodes"] == len(g["nodes"]) and g["total_edges"] == len(g["edges"]) and g["truncated"] is False, "被隐藏的退化领域不计入总数"
    da, db_, dc = f"doc:{a['id']}", f"doc:{b['id']}", f"doc:{c['id']}"
    rels = Counter(e["rel"] for e in g["edges"])
    assert rels["RELATED"] == 2, "强关联对称存两行"
    assert {(e["src"], e["dst"]) for e in g["edges"] if e["rel"] == "RELATED"} == {(da, db_), (db_, da)}
    assert rels["MENTIONS"] >= 4 and all(e["src"].startswith("cpt:") and e["dst"] in (da, db_) for e in g["edges"] if e["rel"] == "MENTIONS")
    assert all(dc not in (e["src"], e["dst"]) for e in g["edges"]), "无关文档不被强行连边"

    # 溯源：上游不再是「未分类」，只剩概念与强关联
    tr = client.get(f"/api/v1/kg/trace?namespace=default&node_id={da}&depth=1").json()
    assert {e["rel"] for e in tr["edges"]} == {"RELATED", "MENTIONS"}
    assert {n["id"] for n in tr["upstream"] + tr["downstream"]} >= {db_}

    # 人工连的有向边：后续入库触发的增量投影不会动它
    r_edge = client.post("/api/v1/kg/edges", json={"namespace": "default", "src": da, "dst": dc, "rel": "PREREQ", "note": "先懂网络再谈体检"})
    assert r_edge.status_code == 200
    _import_text(client, ("网络运维清单", "# 网络运维清单\n\n每日巡检 ECMP 链路与 PFC 队列水位，记录乱序与乱码。"))
    g = client.get("/api/v1/kg/graph?namespace=default").json()
    assert any(e["rel"] == "PREREQ" and e["source"] == "user" and e["note"] == "先懂网络再谈体检" for e in g["edges"])
    d4 = [n for n in g["nodes"] if n["kind"] == "doc"]

    # 一旦出现真实领域，领域节点（含「未分类」这个桶）就有信息量，回到图谱
    _import_text(client, ("存储复制速查", "# 存储复制速查\n\n跨机房异步复制，RPO 五分钟。"), domain="存储")
    kinds = Counter(n["kind"] for n in client.get("/api/v1/kg/graph?namespace=default").json()["nodes"])
    assert kinds["domain"] == 2 and kinds["doc"] == len(d4) + 1

    # 删除文档：它的强关联边随之消失，只被它引用的概念节点被回收
    assert client.delete(f"/api/v1/kb/docs/{b['id']}?namespace=default").status_code == 200
    g = client.get("/api/v1/kg/graph?namespace=default").json()
    ids = {n["id"] for n in g["nodes"]}
    assert db_ not in ids and not any(db_ in (e["src"], e["dst"]) for e in g["edges"])
    assert all(any(e["src"] == n["id"] for e in g["edges"]) for n in g["nodes"] if n["kind"] == "concept")

    # 重启不重复投影；模拟 V2 旧库（无自动投影、无 V3 记录）启动后原样补齐，且迁移只记一次
    sig = _graph_signature(app)
    app2 = create_kb_app(data_root=tmp_path, force_auth=True)
    assert _graph_signature(app2) == sig
    with app2.state.store.get_space("default").connect(write=True) as db:
        db.execute("DELETE FROM kg_edges WHERE source='auto' AND rel IN ('RELATED', 'MENTIONS')")  # 归属边 V2 就有，不删
        db.execute("DELETE FROM kg_nodes WHERE kind='concept' AND id LIKE 'cpt:%'")
        db.execute("DELETE FROM schema_migrations WHERE version = 3")
    app3 = create_kb_app(data_root=tmp_path, force_auth=True)
    assert _graph_signature(app3) == sig
    with app3.state.store.get_space("default").connect() as db:
        assert db.execute("SELECT COUNT(*) FROM schema_migrations WHERE version = 3").fetchone()[0] == 1


def test_luma_v22_chat_sessions_isolation_revocation_and_cancel(tmp_path: Path) -> None:
    """会话式检索：按用户隔离、首问即标题、多轮历史有序；授权收回后引用按当前权限过滤；用户点停止 = 取消生成且不落库。"""
    import asyncio
    import json

    from auth import SESSION_COOKIE

    app = create_kb_app(data_root=tmp_path, force_auth=True)
    su = TestClient(app)
    assert su.post("/api/v1/auth/login", json={"username": "admin", "password": "luma123456"}).status_code == 200
    assert su.post("/api/v1/kb/namespaces", json={"id": "net", "name": "网络库"}).status_code == 200
    assert su.post("/api/v1/kb/namespaces", json={"id": "hr", "name": "人事库"}).status_code == 200
    _import_text(su, _NET_A, namespace="net")
    _import_text(su, _NET_B, namespace="net")
    _import_text(su, _HR_C, namespace="hr")
    assert su.post("/api/v1/users", json={"username": "alice", "password": "alice_password", "role": "user",
                                          "spaces": [{"namespace_id": "net"}, {"namespace_id": "hr"}]}).status_code == 200
    alice_id = su.get("/api/v1/users").json()["users"][-1]["id"]
    assert su.post("/api/v1/users", json={"username": "bob", "password": "bob_password", "role": "user",
                                          "spaces": [{"namespace_id": "net"}]}).status_code == 200
    alice = TestClient(app)
    bob = TestClient(app)
    assert alice.post("/api/v1/auth/login", json={"username": "alice", "password": "alice_password"}).status_code == 200
    assert bob.post("/api/v1/auth/login", json={"username": "bob", "password": "bob_password"}).status_code == 200

    # 首轮：向保留 id "new" 发消息即自动建会话，首问即标题，回答带可点击的 [n] 引用
    r = alice.post("/api/v1/chat/sessions/new/messages", json={"text": "SRv6 uSID 部署", "namespace": "net", "local_only": True, "limit": 5})
    assert r.status_code == 200 and r.json()["saved"] is True, r.text
    sid = r.json()["session"]["id"]
    assert sid.startswith("chat_") and r.json()["session"]["title"] == "SRv6 uSID 部署"
    am = r.json()["assistant_message"]
    assert am["mode"] == "local_search" and "[1]" in am["content"] and am["citations"][0]["cited"] is True
    assert am["citations"] and all(ci["namespace"] == "net" for ci in am["citations"])
    assert "未分类" not in am["content"], "默认领域对每条命中都一样，不写进回答"
    assert alice.post("/api/v1/chat/sessions/new/messages", json={"text": "   ", "namespace": "net"}).status_code == 400

    # 第二轮（全部已授权空间）：历史按先后顺序，标题不被改写
    r2 = alice.post(f"/api/v1/chat/sessions/{sid}/messages", json={"text": "体检预约", "all_namespaces": True, "limit": 5})
    assert r2.json()["session"]["message_count"] == 4 and r2.json()["session"]["title"] == "SRv6 uSID 部署"
    assert {ci["namespace"] for ci in r2.json()["assistant_message"]["citations"]} == {"hr"}
    msgs = alice.get(f"/api/v1/chat/sessions/{sid}/messages").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert [s["id"] for s in alice.get("/api/v1/chat/sessions").json()["sessions"]] == [sid]
    prompts = alice.get("/api/v1/chat/suggestions").json()["prompts"]
    assert prompts and any("SRv6" in pr for pr in prompts), "建议提问来自知识库里关联度最高的文档标题"

    # 用户隔离：bob 看不到、读不了、删不掉 alice 的会话；未知会话 404
    assert bob.get("/api/v1/chat/sessions").json()["sessions"] == []
    assert bob.get(f"/api/v1/chat/sessions/{sid}/messages").status_code == 404
    assert bob.delete(f"/api/v1/chat/sessions/{sid}").json()["ok"] is False

    # 用户点「停止」= 客户端断开：取消生成、返回 499、这一轮不落库（BaseHTTPMiddleware 下靠断连探针）
    cancelled: list[bool] = []
    chat = app.state.chat

    async def slow_search(user, *, query, **kw):
        try:
            await asyncio.sleep(0.4)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return {"hits": []}

    chat._search = slow_search  # 测试桩：模拟一次足够慢的检索
    token = alice.cookies[SESSION_COOKIE]
    body = json.dumps({"text": "停止按钮测试", "namespace": "net", "local_only": True}).encode()

    async def post_with_disconnect(disconnect_after: float) -> int:
        calls = 0
        sent: list[dict] = []

        async def receive():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(disconnect_after)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": "/api/v1/chat/sessions/new/messages", "raw_path": b"/api/v1/chat/sessions/new/messages",
            "query_string": b"", "root_path": "", "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                                                            (b"cookie", f"{SESSION_COOKIE}={token}".encode())],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        return next(m for m in sent if m["type"] == "http.response.start")["status"]

    assert asyncio.run(post_with_disconnect(0.05)) == 499 and cancelled == [True]
    assert all(s["id"] == sid for s in alice.get("/api/v1/chat/sessions").json()["sessions"]), "被取消的这一轮不应留下会话"
    assert asyncio.run(post_with_disconnect(5)) == 200, "没有断开时照常完成"
    assert len(alice.get("/api/v1/chat/sessions").json()["sessions"]) == 2

    # 收回 alice 对 net 的授权：历史消息仍在，但 net 的引用不再返回；只涉及 net 的会话标记为不可访问
    assert su.put(f"/api/v1/users/{alice_id}", json={"role": "user", "spaces": [{"namespace_id": "hr"}]}).status_code == 200
    msgs = alice.get(f"/api/v1/chat/sessions/{sid}/messages").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert msgs[1]["citations"] == [] and {ci["namespace"] for ci in msgs[3]["citations"]} == {"hr"}
    sessions = {s["id"]: s for s in alice.get("/api/v1/chat/sessions").json()["sessions"]}
    assert sessions[sid]["accessible"] is True and sessions[sid]["all_namespaces"] is True
    net_only = next(s for s in sessions.values() if s["id"] != sid)
    assert net_only["accessible"] is False

