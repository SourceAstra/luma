"""统一文档媒体类型映射与纯 Python PDF/DOCX 文本提取（原倒挂于 api/workspace.py）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from collections.abc import Iterable
import io
import xml.etree.ElementTree as ET
import zipfile

from core.primitives import WorkspaceError

MAX_TEXT_BYTES = 2 * 1024 * 1024
PDF_EXTRACTOR_VERSION = "pdf-v2"

MEDIA_TYPES: dict[str, str] = {
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".rst": "text/plain",
    ".adoc": "text/plain",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".html": "text/html",
    ".htm": "text/html",
}


@dataclass(frozen=True, slots=True)
class PdfExtractResult:
    """PDF 正文及与该正文同版本的抽取位置和状态。"""

    text: str
    page_offsets: list[tuple[int, int, int]]
    truncated: bool
    needs_ocr: bool
    extractor_version: str
    page_count: int
    blocks: list[dict] = field(default_factory=list)
    tables: list[dict] = field(default_factory=list)
    error: str = ""

    @property
    def metadata(self) -> dict:
        data = asdict(self)
        data.pop("text")
        return dict(data, schema=1, status=("failed" if self.error else "truncated" if self.truncated
                    else "needs_ocr" if self.needs_ocr else "ready"))


def _collect_pdf_pages(raw_pages: Iterable[str], max_text_bytes: int, extractor_version: str,
                       *, page_count: int | None = None) -> PdfExtractResult:
    pages: list[str] = []
    offsets: list[tuple[int, int, int]] = []
    total_bytes = cursor = seen = 0
    truncated = False
    for idx, txt in enumerate(raw_pages):
        seen = idx + 1
        encoded = txt.encode("utf-8", errors="ignore")
        sep_cost = int(bool(pages))
        budget = max_text_bytes - total_bytes - sep_cost
        if budget < 0:
            truncated = True
            break
        clipped = encoded[:budget].decode("utf-8", errors="ignore")
        start = cursor + sep_cost
        pages.append(clipped)
        offsets.append((idx + 1, start, start + len(clipped)))
        cursor = start + len(clipped)
        total_bytes += sep_cost + len(clipped.encode("utf-8"))
        if len(encoded) > budget:
            truncated = True
            break
    joined = "\f".join(pages)
    count = page_count if page_count is not None else len(raw_pages) if hasattr(raw_pages, "__len__") else seen
    return PdfExtractResult(joined, offsets, truncated, count > 0 and len(joined.strip()) < max(32, count * 12),
                            extractor_version, count)


def extract_pdf_structured(source: bytes, *, max_text_bytes: int = MAX_TEXT_BYTES) -> PdfExtractResult:
    """逐页读取，抽取失败和正文截断作为修订状态传给消费者。"""
    blocks: list[dict] = []
    tables: list[dict] = []
    error = "PDF 原件为空"
    if source:
        try:
            import fitz
        except ImportError:
            fitz = None
        if fitz is not None:
            try:
                with fitz.open(stream=source, filetype="pdf") as doc:
                    def pages():
                        cursor = 0
                        for number, page in enumerate(doc, 1):
                            parts = []
                            for block in page.get_text("blocks", sort=True):
                                if len(block) > 6 and block[6] != 0:
                                    continue
                                text = str(block[4])
                                blocks.append(dict(page=number, char_start=cursor, char_end=cursor + len(text), bbox=list(block[:4])))
                                parts.append(text)
                                cursor += len(text)
                            yield "".join(parts)
                            cursor += 1
                    result = _collect_pdf_pages(pages(), max_text_bytes, f"{PDF_EXTRACTOR_VERSION}:fitz", page_count=len(doc))
                end = len(result.text)
                return replace(result, blocks=[dict(b, char_end=min(b["char_end"], end)) for b in blocks if b["char_start"] < end],
                               tables=[t for t in tables if t["page"] <= len(result.page_offsets)])
            except Exception as exc:
                error = type(exc).__name__
        for mod_name in ("pypdf", "PyPDF2"):
            try:
                reader = __import__(mod_name).PdfReader(io.BytesIO(source))
                return _collect_pdf_pages((page.extract_text() or "" for page in reader.pages), max_text_bytes,
                                          f"{PDF_EXTRACTOR_VERSION}:{mod_name}", page_count=len(reader.pages))
            except Exception as exc:
                error = type(exc).__name__
    return PdfExtractResult("", [], False, False, f"{PDF_EXTRACTOR_VERSION}:none", 0, error=error)


def extract_pdf_text(source: bytes, *, max_text_bytes: int = MAX_TEXT_BYTES) -> str:
    """保留仅需正文的兼容入口；入库使用结构化结果。"""
    return extract_pdf_structured(source, max_text_bytes=max_text_bytes).text


def extract_docx_text(source: bytes, *, max_text_bytes: int = MAX_TEXT_BYTES) -> str:
    """安全提取 Word .docx 正文（防 XXE 实体注入与超大解压炸弹）。"""
    if not source.startswith(b"PK"):
        raise WorkspaceError("文件内容不是有效的 Word .docx 文档", 422)
    try:
        with zipfile.ZipFile(io.BytesIO(source)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > max_text_bytes or len(archive.infolist()) > 10000:
                raise WorkspaceError("Word 文档正文超过提取上限", 413)
            xml = archive.read(info)
    except WorkspaceError:
        raise
    except (KeyError, OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise WorkspaceError("无法读取 Word .docx 文档", 422) from exc
    if b"<!DOCTYPE" in xml.upper() or b"<!ENTITY" in xml.upper():
        raise WorkspaceError("Word 文档含不支持的 XML 声明", 422)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise WorkspaceError("Word 文档正文结构无效", 422) from exc
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs: list[str] = []
    size = 0
    for paragraph in root.iter(f"{ns}p"):
        parts: list[str] = []
        for node in paragraph.iter():
            if node.tag == f"{ns}t":
                parts.append(node.text or "")
            elif node.tag == f"{ns}tab":
                parts.append("\t")
            elif node.tag == f"{ns}br":
                parts.append("\n")
        text = "".join(parts)
        if text:
            size += len(text.encode("utf-8", errors="ignore")) + 1
            if size > max_text_bytes:
                raise WorkspaceError("提取的 Word 正文超过 2 MiB", 413)
            paragraphs.append(text)
    return "\n".join(paragraphs)
