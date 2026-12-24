"""L1 HTML 标题提取与标签清洗公共底座（全库唯一事实源）。"""

from __future__ import annotations

import html as html_lib
import re

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def strip_html_tags(raw_html: str) -> str:
    """剥离 HTML 标签、解码实体并规整空白。"""
    if not raw_html:
        return ""
    text = _TAG_RE.sub(" ", raw_html)
    return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()


def extract_html_title(raw_html: str, *, max_len: int = 300) -> str:
    """从原始 HTML 中提取规范化页面标题。"""
    m = _TITLE_RE.search(raw_html or "")
    if not m:
        return ""
    inner = _TAG_RE.sub("", m.group(1))
    return re.sub(r"\s+", " ", html_lib.unescape(inner)).strip()[:max_len]
