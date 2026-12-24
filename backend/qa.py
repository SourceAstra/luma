"""按需有据问答服务：严格基于当前用户有权访问的知识空间检索片段生成带引用回答，零模型配置时优雅降级。"""

from __future__ import annotations

from typing import Any

import httpx

from kb_store import PureKBStore


async def answer_with_citations(
    store: PureKBStore,
    user: dict[str, Any],
    *,
    query: str,
    namespace: str = "",
    all_namespaces: bool = False,
    domains: list[str] | None = None,
    limit: int = 8,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """history 为多轮对话的先前消息（[{role, content}]），仅供模型理解追问语境；检索仍只针对当前问题。"""
    res = store.search(
        user,
        query,
        namespace=namespace,
        all_namespaces=all_namespaces,
        domains=domains,
        limit=limit,
    )
    hits = res["hits"]
    if not hits:
        return {"mode": "retrieval_only", "answer": "当前有权限检索的知识库中未找到与该问题直接相关的片段。", "citations": []}

    model_cfg = store.get_model_config()
    can_call_llm = bool(
        model_cfg["enabled"]
        and model_cfg["base_url"]
        and model_cfg["model_id"]
        and (model_cfg["protocol"] == "ollama" or model_cfg["api_key"])
    )
    if not can_call_llm:
        lines = ["未配置外部模型（0 Token 纯检索模式），为你定位到最相关的原文证据："]
        for i, h in enumerate(hits[:5], 1):
            loc = f"第 {h['page_no']} 页" if h.get("page_no") else f"L{h['start_line']}-L{h['end_line']}"
            lines.append(f"[{i}] 《{h['title']}》（{h['namespace']} / {h['domain']} · {loc}）：{h['excerpt'][:180].replace(chr(10), ' ')}")
        return {"mode": "retrieval_only", "answer": "\n".join(lines), "citations": hits}

    ctx_blocks = []
    for i, h in enumerate(hits[:6], 1):
        loc = f"第{h['page_no']}页" if h.get("page_no") else f"L{h['start_line']}-L{h['end_line']}"
        ctx_blocks.append(f"[{i}] 空间：{h['namespace']} | 文档：《{h['title']}》 | 领域：{h['domain']} | 位置：{loc}\n{h['excerpt'][:700]}")

    system_prompt = (
        "你是一个严谨的知识库检索助手。只能依据给定的证据片段回答问题，"
        "并在每个事实句末用 [1]、[2] 标注对应证据编号；证据不足时直接说明，严禁编造。"
    )
    user_prompt = f"问题：{query}\n\n已检索到的证据片段：\n" + "\n\n".join(ctx_blocks)
    prior = [{"role": m["role"], "content": str(m.get("content") or "")[:1200]} for m in (history or []) if m.get("role") in ("user", "assistant")]

    proto = model_cfg["protocol"]
    base_url = model_cfg["base_url"].rstrip("/")
    headers = {"Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
            if proto == "anthropic":
                endpoint = base_url if base_url.endswith("/messages") else f"{base_url}/messages"
                headers.update({"x-api-key": model_cfg["api_key"], "anthropic-version": "2023-06-01"})
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": model_cfg["model_id"],
                        "max_tokens": 1500,
                        "system": system_prompt,
                        "messages": [*prior, {"role": "user", "content": user_prompt}],
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                answer = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            elif proto == "ollama":
                endpoint = base_url if base_url.endswith("/api/chat") else f"{base_url}/api/chat"
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": model_cfg["model_id"],
                        "stream": False,
                        "messages": [{"role": "system", "content": system_prompt}, *prior, {"role": "user", "content": user_prompt}],
                    },
                )
                resp.raise_for_status()
                answer = str((resp.json().get("message") or {}).get("content") or "")
            else:
                endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
                if model_cfg["api_key"]:
                    headers["Authorization"] = f"Bearer {model_cfg['api_key']}"
                resp = await client.post(
                    endpoint,
                    headers=headers,
                    json={
                        "model": model_cfg["model_id"],
                        "temperature": 0.1,
                        "messages": [{"role": "system", "content": system_prompt}, *prior, {"role": "user", "content": user_prompt}],
                    },
                )
                resp.raise_for_status()
                choices = resp.json().get("choices") or []
                answer = str(((choices[0] if choices else {}).get("message") or {}).get("content") or "")
        return {"mode": "llm_grounded", "answer": answer.strip(), "citations": hits}
    except Exception as exc:
        return {
            "mode": "retrieval_fallback",
            "answer": f"模型调用失败（{type(exc).__name__}），已降级返回原文检索结果。",
            "citations": hits,
        }
