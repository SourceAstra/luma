"""全仓共用文本原语：结构感知分块、双语 2-gram 分词、长问句拆解、跨学科概念提取与标题归一化。

零数据库、零 LLM、零外部依赖，供检索底座、智库关联、简报聚簇与品味学习共同复用。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from search.port import (
    ChunkSpec,
    IndexDocument,
    ParsedQuery,
    WeightedConcept,
)

_EN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "under",
    "about", "using", "via", "new", "how", "why", "what", "when", "where", "are",
    "was", "were", "has", "have", "had", "not", "but", "can", "will", "its", "our",
    "your", "their", "more", "most", "less", "than", "also", "just", "only", "very",
    "based", "study", "analysis", "report", "paper", "system", "model", "data",
    "method", "approach", "result", "results", "review", "update", "news", "post",
    "article", "blog", "guide", "overview", "introduction", "summary", "towards",
    "http", "https", "www", "com", "org", "net", "html", "pdf",
})

_ZH_STOPWORDS = frozenset({
    "一个", "一种", "一些", "如何", "什么", "为什么", "哪些", "怎样", "怎么", "请问",
    "一下", "最近", "目前", "现在", "今天", "今年", "可以", "能够", "已经", "正在",
    "进行", "实现", "通过", "基于", "关于", "针对", "相关", "主要", "重要", "核心",
    "问题", "研究", "分析", "方法", "技术", "系统", "模型", "数据", "结果", "报告",
    "文章", "内容", "介绍", "综述", "解析", "解读", "动态", "消息", "进展", "趋势",
    "比较", "对比", "评估", "影响", "应用", "发展", "工作", "以及", "但是", "因为",
    "所以", "如果", "虽然", "同时", "此外", "其中", "包括", "提供", "支持", "使用",
})

GENERIC_CONCEPTS = frozenset({
    "ai", "llm", "model", "models", "data", "system", "systems", "design", "paper",
    "report", "analysis", "study", "research", "new", "update", "performance",
    "大模型", "人工智能", "技术", "系统", "架构", "模型", "数据", "分析", "研究", "报告",
})

# 查询侧中文功能虚词切分（避免自然语言长问句被拼成过长刚性短语导致 0 命中）
_ZH_QUERY_SPLIT_RE = re.compile(
    r"(?:是什么|是怎么|是如何|为什么|有哪些|怎么样|如何|怎么|什么|哪些|请问|帮我|一下|最近|目前|以及|还是|或者|是否|"
    r"[的了是在有和与及或把被将从向对为中上吗呢啊吧呀嘛么])+"
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_ALNUM_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,31}")
_IDENTIFIER_RE = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_./:+\-]*(?:\[[0-9:]+\])?")
_CJK_SPAN_RE = re.compile(r"[\u4e00-\u9fff]+")
_SENTENCE_BREAK_RE = re.compile(r"(?<=[。！？!?；;])|\n\s*\n|(?<=\.)\s+")
_ABBREV_TAIL_RE = re.compile(r"(?:^|[\s(\[])(?:fig|tab|table|eq|ref|sec|no|vol|dr|mr|ms|prof|vs|etc|al|e\.g|i\.e|[a-z]|\d+)\.$", re.I)
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


def norm_title_key(title: str) -> str:
    """标题归一化键（用于同题去重与原件/知识页合并）。"""
    return re.sub(r"[\s\-_—–·•:：,，.。!！?？()（）\[\]【】\"'“”‘’/\\]+", "", (title or "").lower())


def title_tokens(text: str) -> set[str]:
    """轻量标题词元集合（中文字 2-gram + 英文/数字词元），供 Jaccard 去重共用。"""
    low = (text or "").lower()
    tokens: set[str] = set()
    for m in _ALNUM_TOKEN_RE.findall(low):
        clean = m.strip("._+-")
        if len(clean) >= 2:
            tokens.add(clean)
    for span in _CJK_SPAN_RE.findall(low):
        if len(span) == 1:
            tokens.add(span)
        else:
            for i in range(len(span) - 1):
                tokens.add(span[i : i + 2])
    return tokens


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


# 同题通稿的正文佐证阈值，由真实库校准：同域异文摘要 Jaccard 最高 0.475；同篇转载变体（电头/署名/译名差异）中位 0.74-1.00。
# 宁可多留一篇转载，也不误杀同名异文，故取偏保守的一侧。
SAME_STORY_SIMILARITY = 0.7


def same_story(a: dict[str, Any], b: dict[str, Any], cache: dict[str, set[str]]) -> bool:
    """两候选正文摘要是否高度重合；词元按 doc_key 记忆化，只在标题近似时调用，不给普通候选加切分开销。"""
    def tokens(meta: dict[str, Any]) -> set[str]:
        key = str(meta.get("doc_key") or id(meta))
        if key not in cache:
            cache[key] = title_tokens(str(meta.get("summary") or ""))
        return cache[key]

    return jaccard(tokens(a), tokens(b)) >= SAME_STORY_SIMILARITY


def tokenize_for_fts(text: str) -> str:
    """零依赖双语 FTS5 预处理：英文/数字完整词元 + 连续中文 2-gram。"""
    if not text:
        return ""
    out: list[str] = []
    # 先移除 URL 噪音，保留路径中有意义的词元即可
    cleaned = re.sub(r"https?://\S+", " ", text)
    for m in re.finditer(r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,31}|[\u4e00-\u9fff]+", cleaned):
        seg = m.group(0)
        if "\u4e00" <= seg[0] <= "\u9fff":
            n = len(seg)
            if n == 1:
                out.append(seg)
            else:
                for i in range(n - 1):
                    out.append(seg[i : i + 2])
        else:
            low = seg.strip("._+-").lower()
            if not low:
                continue
            out.append(low)
            if any(ch in low for ch in ("-", "_", ".", "+")):
                for part in re.split(r"[-_.+]+", low):
                    if len(part) >= 2 and part != low:
                        out.append(part)
    return " ".join(out)


def _fts_quote(token: str) -> str:
    clean = re.sub(r'["\'\*\(\):^]+', "", token).strip()
    if not clean:
        return ""
    return f'"{clean}"' if any(ch in clean for ch in (" ", "-", ".", "+")) else clean


def query_identifiers(query: str) -> tuple[str, ...]:
    """保留工程标识符的完整拼写；不将普通自然语言单词视为刚性约束。"""
    return tuple(dict.fromkeys(
        token.lower() for match in _IDENTIFIER_RE.finditer(query or "")
        if (token := match.group().rstrip(".:/"))
        and (any(c in token for c in "_./:+-[]") or any(c.isdigit() for c in token)
             or (len(token) > 1 and token.isupper())
             or re.search(r"[a-z][A-Z]", token))
    ))


def identifier_matches(identifier: str, text: str) -> bool:
    """原文边界校验，防止 FTS 分隔符归一化把不同字段或型号当作同一标识符。"""
    return re.search(
        r"(?<![a-zA-Z0-9_])(?<![a-zA-Z0-9_][./:+-])" + re.escape(identifier)
        + r"(?![a-zA-Z0-9_]|[./:+-][a-zA-Z0-9_])", text, re.I,
    ) is not None


def build_fts_query(query: str) -> ParsedQuery:
    """将自然语言问句或关键词拆解为 FTS5 查询表达式，兼顾 2 字词精确命中与长问句防 0 命中。"""
    raw = (query or "").strip()
    if not raw:
        return ParsedQuery(raw="", terms=(), fts_tokens=(), strict_expr="", relaxed_expr="")

    terms: list[str] = []
    fts_tokens: list[str] = []
    term_exprs: list[str] = []
    seen_terms: set[str] = set()
    seen_tokens: set[str] = set()

    # 1. 提取英文/数字/型号词元
    for m in _ALNUM_TOKEN_RE.findall(raw):
        low = m.strip("._+-").lower()
        if len(low) < 2 or low in _EN_STOPWORDS:
            continue
        if low not in seen_terms:
            seen_terms.add(low)
            terms.append(low)
            q = _fts_quote(low)
            if q:
                term_exprs.append(q)
        if low not in seen_tokens:
            seen_tokens.add(low)
            fts_tokens.append(low)

    # 2. 中文段按虚词切分：2-4 字走相邻短语匹配，>4 字未切分长串走 2-gram OR 防 0 命中
    for span in _CJK_SPAN_RE.findall(raw):
        pieces = [p.strip() for p in _ZH_QUERY_SPLIT_RE.split(span) if p.strip()]
        if not pieces:
            pieces = [span]
        for piece in pieces:
            if len(piece) == 1:
                continue
            if piece in _ZH_STOPWORDS:
                continue
            if piece not in seen_terms:
                seen_terms.add(piece)
                terms.append(piece)
                bigrams = [piece[i : i + 2] for i in range(len(piece) - 1)]
                for bg in bigrams:
                    if bg not in seen_tokens:
                        seen_tokens.add(bg)
                        fts_tokens.append(bg)
                if len(piece) <= 3:
                    # 2-3 字中文词走精确相邻短语；≥4 字复合词走 2-gram OR 避免中间插字导致 0 命中
                    term_exprs.append('"' + " ".join(bigrams) + '"' if len(bigrams) > 1 else bigrams[0])
                else:
                    # >4 字未切分长串（如 光模块功耗墙）走 2-gram OR，由 BM25 按命中密度自然置顶
                    term_exprs.append("(" + " OR ".join(dict.fromkeys(bigrams)) + ")")

    # 兜底：若全被停用词过滤（如极短查询），保留原始 2-gram/词元
    if not term_exprs:
        fallback = [t for t in tokenize_for_fts(raw).split() if t][:8]
        fts_tokens = fallback
        term_exprs = [_fts_quote(t) for t in fallback if _fts_quote(t)]

    # 工程标识符沿用旧索引的预处理词元召回，完整拼写由候选原文校验。
    # 不依赖索引升级，亦不让稀缺词剪枝或 OR 放宽丢失必需字段。
    identifiers = query_identifiers(raw)
    if identifiers:
        anchors = list(dict.fromkeys(
            part for identifier in identifiers
            for part in re.findall(r"[^\W_]+", tokenize_for_fts(identifier), re.UNICODE)
        ))
        identifier_expr = " AND ".join('"' + part + '"' for part in anchors)
        if identifier_expr:
            return ParsedQuery(raw=raw, terms=tuple(dict.fromkeys((*identifiers, *terms))),
                               fts_tokens=tuple(anchors), strict_expr=identifier_expr,
                               relaxed_expr=identifier_expr)

    # strict_expr 优先前 4 个核心词 AND（用于极少词的精准匹配），relaxed_expr 为全词 OR
    relaxed_expr = " OR ".join(term_exprs[:12])
    strict_expr = " AND ".join(term_exprs[:3]) if 1 < len(term_exprs) <= 3 else relaxed_expr
    return ParsedQuery(
        raw=raw,
        terms=tuple(terms[:16]),
        fts_tokens=tuple(fts_tokens[:24]),
        strict_expr=strict_expr,
        relaxed_expr=relaxed_expr,
    )


def query_token_coverage(pq: ParsedQuery, text: str) -> tuple[float, float]:
    """计算查询在目标文本上的 (ASCII 锚点覆盖率, 中文 2-gram 覆盖率)。"""
    if not pq.fts_tokens:
        return (0.0, 0.0)
    doc_toks = set(tokenize_for_fts(text).split())
    anchors = [t for t in pq.fts_tokens if t.isascii()]
    cjk = [t for t in pq.fts_tokens if not t.isascii()]

    def _hit_anchor(tok: str) -> bool:
        if tok in doc_toks:
            return True
        if any(ch in tok for ch in ("-", "_", ".", "+")):
            parts = [p for p in re.split(r"[-_.+]+", tok) if len(p) >= 2]
            return bool(parts) and all(p in doc_toks for p in parts)
        return False

    anchor_cov = sum(1 for t in anchors if _hit_anchor(t)) / len(anchors) if anchors else 1.0
    cjk_cov = sum(1 for t in cjk if t in doc_toks) / len(cjk) if cjk else 1.0
    return (anchor_cov, cjk_cov)


def extract_concepts(text: str, *, limit: int | None = 12) -> list[str]:
    """跨学科通用概念提取（无硬件/行业硬编码，不粗暴截断长中文术语）。"""
    if not text:
        return []
    cleaned = re.sub(r"https?://\S+", " ", text)
    cleaned = re.sub(r"\]\([^)]+\)", " ", cleaned)
    cleaned = re.sub(r"\b\d{4}\.\d{4,6}(?:v\d+)?\b", " ", cleaned)
    seen: set[str] = set()
    out: list[str] = []

    def _add(tok: str) -> bool:
        if tok and tok not in seen:
            seen.add(tok)
            out.append(tok)
            if limit is not None and len(out) >= limit:
                return True
        return False

    # 1. 数字+字母组合标识符（如 448g、224g、5g、iso9001、q4、t+1 等，通用无行业硬编码）
    for raw in re.findall(r"(?<![a-zA-Z0-9.])\d+(?:\.\d+)?[a-zA-Z][a-zA-Z0-9_-]{0,11}(?![a-zA-Z0-9])", cleaned):
        if _add(raw.lower()):
            return out

    # 2. 英文术语/缩写/连字符专词
    for raw in re.findall(r"[a-zA-Z][a-zA-Z0-9_+-]{1,24}", cleaned):
        token = raw.strip("+-_").lower()
        if len(token) < 2 or token.isdigit() or token in _EN_STOPWORDS:
            continue
        if _add(token):
            return out

    # 3. 中文实词片段（按功能虚词拆分，保留完整法律/财经/科研专有名词，最长 12 字不截断为 6 字）
    for span in _CJK_SPAN_RE.findall(cleaned):
        for piece in _ZH_QUERY_SPLIT_RE.split(span):
            term = re.sub(r"^(?:基于|针对|通过|使用|利用|采用|关于|对于|根据|依据)+", "", piece.strip())
            term = re.sub(r"(?:进行|实现|得到|取得|带来|产生|导致)+$", "", term)
            if len(term) < 2 or term in _ZH_STOPWORDS:
                continue
            if len(term) <= 12:
                if _add(term):
                    return out
            else:
                # 极长连续无标点汉字串拆取首尾 6 字窗口，保留两端核心实词
                if _add(term[:6]) or _add(term[-6:]):
                    return out
    return out


def _passage_spans(text: str) -> list[tuple[int, int, str]]:
    """与 reading_reports.all_passages 严格对齐的 (char_start, char_end, passage_id) 索引。"""
    spans: list[tuple[int, int, str]] = []
    idx = 0
    for match in re.finditer(r"\S[\s\S]*?(?=\n\s*\n|\Z)", text):
        body = match.group()
        for offset in range(0, len(body), 1800):
            seg = body[offset : offset + 1800]
            quote = seg.strip()
            if not quote:
                continue
            idx += 1
            start = match.start() + offset + len(seg) - len(seg.lstrip())
            end = start + len(quote)
            spans.append((start, end, f"p{idx}"))
    return spans


def _lookup_span(spans: list[tuple[int, int, Any]], char_pos: int, default: Any) -> Any:
    if not spans:
        return default
    lo, hi = 0, len(spans) - 1
    best = spans[0][2]
    while lo <= hi:
        mid = (lo + hi) // 2
        s, e, val = spans[mid]
        if s <= char_pos < e:
            return val
        if char_pos < s:
            hi = mid - 1
        else:
            best = val
            lo = mid + 1
    return best


def _page_spans(text: str) -> list[tuple[int, int, int]]:
    """仅当正文含 PDF 分页符 (\\f) 时构建 (char_start, char_end, page_num) 索引。"""
    if "\f" not in text:
        return []
    spans: list[tuple[int, int, int]] = []
    pos = 0
    for idx, seg in enumerate(text.split("\f"), 1):
        end = pos + len(seg)
        spans.append((pos, end, idx))
        pos = end + 1
    return spans


def _lookup_passage_id(spans: list[tuple[int, int, str]], char_start: int) -> str:
    return str(_lookup_span(spans, char_start, ""))


def _split_long_block(
    text: str, base_offset: int, *, target: int, overlap: int, by_line: bool = False
) -> list[tuple[int, int]]:
    """对超长段落按句末边界（或表格/代码块行边界）切分，返回原文 (char_start, char_end) 列表。"""
    n = len(text)
    if n <= target + 120:
        return [(base_offset, base_offset + n)]
    if by_line and "\n" in text:
        out: list[tuple[int, int]] = []
        seg_s, cur = 0, 0
        for line in text.splitlines(keepends=True):
            if cur > seg_s and (cur - seg_s + len(line)) > target:
                out.append((base_offset + seg_s, base_offset + cur))
                seg_s = cur
            cur += len(line)
        if cur > seg_s:
            out.append((base_offset + seg_s, base_offset + cur))
        return out or [(base_offset, base_offset + n)]
    breaks = [0]
    for m in _SENTENCE_BREAK_RE.finditer(text):
        pos_b = m.end()
        if not (0 < pos_b < n):
            continue
        if m.group(0).strip() == "" and m.start() > 0 and text[m.start() - 1] == "." and _ABBREV_TAIL_RE.search(text[max(0, m.start() - 14) : m.start()]):
            continue
        breaks.append(pos_b)
    breaks.append(n)
    out: list[tuple[int, int]] = []
    pos = 0
    while pos < n:
        end_limit = min(n, pos + target)
        # 在 [pos + target*0.5, end_limit] 之间优先找句子边界
        cut = end_limit
        for b in breaks:
            if pos + target // 2 <= b <= end_limit:
                cut = b
        if cut <= pos:
            cut = end_limit
        out.append((base_offset + pos, base_offset + cut))
        if cut >= n:
            break
        next_pos = max(pos + 1, cut - overlap)
        pos = next_pos
    return out


def chunk_document(
    text: str,
    title: str = "",
    *,
    target_chars: int = 550,
    overlap_chars: int = 100,
    max_atomic_chars: int = 1800,
    pdf_page_count: int = 0,
    markdown: bool = True,
) -> list[ChunkSpec]:
    """结构感知分块：追踪 Markdown 标题栈，保护表格/代码块，仅产出偏移与分词，不存正文副本。"""
    if not (text or "").strip():
        return []

    p_spans = _passage_spans(text)
    pg_spans = [(0, len(text), 1)] if pdf_page_count and "\f" not in text else _page_spans(text)
    heading_stack: list[tuple[int, str]] = []
    # 解析为结构块列表：(section_path, char_start, char_end, is_atomic)
    blocks: list[tuple[str, int, int, bool]] = []
    lines = text.splitlines(keepends=True)
    offset = 0
    in_fence = False
    buf_start: int | None = None
    buf_end = 0
    buf_atomic = False
    buf_section = ""

    def _flush() -> None:
        nonlocal buf_start, buf_end, buf_atomic
        if buf_start is not None and buf_end > buf_start:
            if text[buf_start:buf_end].strip():
                blocks.append((buf_section, buf_start, buf_end, buf_atomic))
        buf_start = None
        buf_atomic = False

    for line_index, line in enumerate(lines):
        line_start = offset
        line_end = offset + len(line)
        offset = line_end
        stripped = line.strip()
        if line_index and lines[line_index - 1].endswith("\f"):
            _flush()

        if markdown and _FENCE_RE.match(line):
            if not in_fence:
                _flush()
                in_fence = True
                buf_start = line_start
                buf_end = line_end
                buf_atomic = True
                buf_section = " > ".join(h for _, h in heading_stack)
            else:
                buf_end = line_end
                _flush()
                in_fence = False
            continue

        if in_fence:
            buf_end = line_end
            continue

        hm = _HEADING_RE.match(stripped) if markdown else None
        if hm:
            _flush()
            level = len(hm.group(1))
            htext = hm.group(2).strip()[:120]
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, htext))
            buf_section = " > ".join(h for _, h in heading_stack)
            continue

        if not stripped:
            _flush()
            continue

        next_is_separator = line_index + 1 < len(lines) and _TABLE_SEP_RE.match(lines[line_index + 1]) is not None
        is_table_line = "\t" in line or (stripped.startswith("|") and stripped.endswith("|")) or (
            "|" in stripped and (next_is_separator or _TABLE_SEP_RE.match(stripped) is not None or (buf_atomic and buf_start is not None))
        )
        cur_section = " > ".join(h for _, h in heading_stack)
        if buf_start is None:
            buf_start = line_start
            buf_end = line_end
            buf_atomic = is_table_line
            buf_section = cur_section
        elif is_table_line != buf_atomic or cur_section != buf_section:
            _flush()
            buf_start = line_start
            buf_end = line_end
            buf_atomic = is_table_line
            buf_section = cur_section
        else:
            buf_end = line_end

    _flush()

    # 将相邻短块在同一 section 下聚合至 target_chars，超长块切分
    chunks: list[ChunkSpec] = []
    acc_sec = ""
    acc_start: int | None = None
    acc_end = 0

    def _emit(sec: str, s: int, e: int) -> None:
        raw_seg = text[s:e].strip()
        if not raw_seg:
            return
        real_s = s + len(text[s:e]) - len(text[s:e].lstrip())
        real_e = real_s + len(raw_seg)
        pid = _lookup_passage_id(p_spans, real_s)
        pend = _lookup_passage_id(p_spans, max(real_s, real_e - 1)) or pid
        pg_s = _lookup_span(pg_spans, real_s, None)
        pg_e = _lookup_span(pg_spans, max(real_s, real_e - 1), pg_s)
        chash = hashlib.sha256(f"{sec}\x00{raw_seg}".encode("utf-8")).hexdigest()[:16]
        chunks.append(
            ChunkSpec(
                chunk_index=len(chunks),
                section_path=sec,
                char_start=real_s,
                char_end=real_e,
                passage_id=pid,
                chunk_hash=chash,
                tokens=tokenize_for_fts(raw_seg),
                passage_end_id=pend,
                page_start=pg_s,
                page_end=pg_e,
            )
        )

    def _flush_acc() -> None:
        nonlocal acc_start, acc_end
        if acc_start is not None:
            _emit(acc_sec, acc_start, acc_end)
            acc_start = None

    for sec, s, e, is_atomic in blocks:
        length = e - s
        if is_atomic and length <= max_atomic_chars:
            _flush_acc()
            _emit(sec, s, e)
            continue
        if length > target_chars + 150:
            _flush_acc()
            for sub_s, sub_e in _split_long_block(
                text[s:e], s, target=max_atomic_chars if is_atomic else target_chars, overlap=overlap_chars, by_line=is_atomic
            ):
                _emit(sec, sub_s, sub_e)
            continue
        if acc_start is None:
            acc_sec, acc_start, acc_end = sec, s, e
        elif sec == acc_sec and (e - acc_start) <= target_chars + 120 and "\f" not in text[acc_start:s]:
            acc_end = e
        else:
            prev_s, prev_e, prev_sec = acc_start, acc_end, acc_sec
            _flush_acc()
            if prev_sec == sec and overlap_chars > 0 and prev_e - prev_s > overlap_chars + 40 and "\f" not in text[prev_e - 1:s]:
                tail_s = max(prev_s + 1, prev_e - overlap_chars)
                acc_sec, acc_start, acc_end = sec, (tail_s if (e - tail_s) <= target_chars + 180 else s), e
            else:
                acc_sec, acc_start, acc_end = sec, s, e
    _flush_acc()
    return chunks
