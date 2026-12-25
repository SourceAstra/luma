"""原件文本提取、PDF 原生定位与本地 RapidOCR。"""

from __future__ import annotations

import io
import re
import threading
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from core.primitives import WorkspaceError
from ingest.doc_extract import MEDIA_TYPES, extract_docx_text, extract_pptx_text, extract_xlsx_text
from ingest.html_clean import strip_html_tags

IMAGE_EXTS = {ext for ext, mime in MEDIA_TYPES.items() if mime.startswith("image/")}
HTML_EXTS = {".html", ".htm"}
OFFICE_EXTS = {".docx", ".xlsx", ".pptx"}
SUPPORTED_EXTS = set(MEDIA_TYPES)
TEXT_EXTS = SUPPORTED_EXTS - IMAGE_EXTS - HTML_EXTS - OFFICE_EXTS - {".pdf"}
_OFFICE_EXTRACTORS = {".docx": extract_docx_text, ".xlsx": extract_xlsx_text, ".pptx": extract_pptx_text}

_OCR_LOCK = threading.Lock()
_RAPID_ENGINE: Any = None
_RAPID_CHECKED = False
_RAPID_FAILED = False


def _get_rapid_engine() -> Any:
    global _RAPID_ENGINE, _RAPID_CHECKED, _RAPID_FAILED
    with _OCR_LOCK:
        if not _RAPID_CHECKED:
            _RAPID_CHECKED = True
            try:
                from rapidocr_onnxruntime import RapidOCR
                _RAPID_ENGINE = RapidOCR()
            except ImportError:
                _RAPID_ENGINE = None
            except Exception:
                _RAPID_FAILED = True
                _RAPID_ENGINE = None
    return _RAPID_ENGINE


def ocr_capabilities() -> dict[str, Any]:
    import importlib.util
    has_rapid = importlib.util.find_spec("rapidocr_onnxruntime") is not None
    return {"pymupdf": importlib.util.find_spec("fitz") is not None,
            "rapidocr": has_rapid, "preferred_ocr": "rapidocr" if has_rapid else "none"}


def _save_jpeg(img: Image.Image, dst: Path, max_side: int = 1480) -> tuple[int, int]:
    if img.mode not in ("RGB", "L"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode in ("RGBA", "LA") or "transparency" in img.info:
            rgba = img.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[-1])
        else:
            bg.paste(img.convert("RGB"))
        img = bg
    elif img.mode == "L":
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        sc = max_side / max(w, h)
        img = img.resize((max(1, int(w * sc)), max(1, int(h * sc))), Image.Resampling.LANCZOS)
    dst.parent.mkdir(parents=True, exist_ok=True)
    img.save(dst, format="JPEG", quality=86, optimize=True)
    return img.size


def ocr_single_image_bytes(img_bytes: bytes) -> dict[str, Any]:
    """识别一页；位置为归一化坐标，字符区间为页内半开区间。"""
    engine = _get_rapid_engine()
    if engine is None:
        return {"engine": "ocr_failed" if _RAPID_FAILED else "needs_ocr", "text": "", "blocks": []}
    try:
        with Image.open(io.BytesIO(img_bytes)) as image:
            width, height = image.size
        with _OCR_LOCK:
            result, _ = engine(img_bytes)
        texts: list[str] = []
        blocks: list[dict[str, Any]] = []
        cursor = 0
        for points, text, *_ in result or []:
            text = str(text).strip()
            if not text:
                continue
            xs, ys = zip(*points)
            blocks.append({"x0": max(0.0, min(xs) / width), "y0": max(0.0, min(ys) / height),
                           "x1": min(1.0, max(xs) / width), "y1": min(1.0, max(ys) / height),
                           "char_start": cursor, "char_end": cursor + len(text)})
            texts.append(text)
            cursor += len(text) + 1
        text = "\n".join(texts)
        return {"engine": "rapidocr" if text else "ocr_failed", "text": text, "blocks": blocks}
    except Exception:
        return {"engine": "ocr_failed", "text": "", "blocks": []}


def crop_page_image_bytes(image_path: Path, box: list[float]) -> bytes:
    """按归一化坐标 [x0, y0, x1, y1] 从原件页图裁出高清 JPEG 字节。"""
    with Image.open(image_path) as im:
        w, h = im.size
        x0 = max(0, min(w - 2, int(round(box[0] * w))))
        y0 = max(0, min(h - 2, int(round(box[1] * h))))
        x1 = max(x0 + 2, min(w, int(round(box[2] * w))))
        y1 = max(y0 + 2, min(h, int(round(box[3] * h))))
        buf = io.BytesIO()
        im.crop((x0, y0, x1, y1)).convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
        return buf.getvalue()


def _extract_office_text(data: bytes, ext: str) -> str:
    try:
        return _OFFICE_EXTRACTORS[ext](data)
    except WorkspaceError as exc:
        raise ValueError(str(exc)) from exc


def _guess_title(file_name: str, preview: str) -> str:
    for line in preview.splitlines():
        title = re.sub(r"^[#\s\-*]+", "", line).strip()
        if 3 <= len(title) <= 80:
            return title
    return Path(file_name or "未命名文档").stem


def peek_document_header(file_name: str, data: bytes) -> dict[str, Any]:
    """仅读取已有文本，上传预览不触发 OCR 或生成模拟页面。"""
    ext = Path(file_name or "").suffix.lower()
    preview = ""
    page_count = 0
    needs_ocr = ext in IMAGE_EXTS
    if ext == ".pdf":
        import fitz
        with fitz.open(stream=data, filetype="pdf") as doc:
            page_count = len(doc)
            preview = doc[0].get_text("text")[:400] if page_count else ""
            needs_ocr = page_count > 0 and not preview.strip()
    elif ext in OFFICE_EXTS:
        preview = _extract_office_text(data, ext)[:400]
    elif ext in TEXT_EXTS | HTML_EXTS:
        text = data.decode("utf-8", errors="replace")
        preview = (strip_html_tags(text) if ext in HTML_EXTS else text)[:400]
    elif ext in IMAGE_EXTS:
        page_count = 1
    return {"file_name": file_name, "ext": ext, "page_count": page_count,
            "needs_ocr": needs_ocr, "preview": preview,
            "title_guess": _guess_title(file_name, preview)}


def render_single_pdf_page(pdf_bytes: bytes, page_no: int, out_path: Path, *, max_side: int = 1480) -> tuple[int, int]:
    """按需单页渲染 PDF 为 JPEG（用于 5W+ 文档库省磁盘 LRU 页图缓存）。"""
    import fitz

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if page_no < 1 or page_no > len(doc):
            raise ValueError(f"页码越界: {page_no}/{len(doc)}")
        page = doc[page_no - 1]
        pw = max(1.0, float(page.rect.width))
        ph = max(1.0, float(page.rect.height))
        scale = min(2.2, float(max_side) / max(pw, ph))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        return _save_jpeg(img, out_path, max_side=max_side)


def _extract_pdf_pages_with_visual_lines(
    pdf_bytes: bytes, out_dir: Path, *, run_ocr: bool = True, lazy_render: bool = True,
) -> dict[str, Any]:
    """使用 PDF 原生行序和坐标，页间仅插入一个换页符。"""
    import fitz
    pages: list[dict[str, Any]] = []
    texts: list[str] = []
    cursor = 0
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for number, page in enumerate(doc, 1):
            pw, ph = max(1.0, page.rect.width), max(1.0, page.rect.height)
            scale = min(2.2, 1480.0 / max(pw, ph))
            width, height = max(1, round(pw * scale)), max(1, round(ph * scale))
            image_path = out_dir / f"page_{number}.jpg"
            blocks: list[dict[str, Any]] = []
            images: list[list[float]] = []
            lines: list[str] = []
            local_cursor = 0
            for block in page.get_text("dict", sort=True).get("blocks", []):
                if block.get("type") == 1:
                    x0, y0, x1, y1 = block["bbox"]
                    images.append([max(0.0, x0 / pw), max(0.0, y0 / ph), min(1.0, x1 / pw), min(1.0, y1 / ph)])
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    text = "".join(str(span.get("text", "")) for span in line.get("spans", []))
                    if not text.strip():
                        continue
                    x0, y0, x1, y1 = line["bbox"]
                    blocks.append({"x0": max(0.0, x0 / pw), "y0": max(0.0, y0 / ph),
                                   "x1": min(1.0, x1 / pw), "y1": min(1.0, y1 / ph),
                                   "char_start": local_cursor, "char_end": local_cursor + len(text)})
                    lines.append(text)
                    local_cursor += len(text) + 1
            text = "\n".join(lines)
            characters = [char for char in text if not char.isspace()]
            bad_ratio = sum(char == "\ufffd" or 0xE000 <= ord(char) <= 0xF8FF
                            for char in characters) / max(1, len(characters))
            scan_with_header = (len(characters) < 80 and any(
                (box[2] - box[0]) * (box[3] - box[1]) >= 0.5 for box in images))
            needs_ocr = not characters or bad_ratio > 0.15 or scan_with_header
            engine = "needs_ocr" if needs_ocr else "fitz"
            recognize = run_ocr and needs_ocr and _get_rapid_engine() is not None
            if run_ocr and needs_ocr and _RAPID_FAILED:
                engine = "ocr_failed"
            if not lazy_render or recognize:
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                if not lazy_render:
                    width, height = _save_jpeg(image, image_path)
                if recognize:
                    buf = io.BytesIO()
                    image.save(buf, format="JPEG", quality=86)
                    result = ocr_single_image_bytes(buf.getvalue())
                    engine = result["engine"]
                    if result["text"]:
                        text, blocks = result["text"], result["blocks"]
            pages.append({"page_no": number, "image_rel": f"page_{number}.jpg", "ocr_engine": engine,
                          "width": width, "height": height, "char_start": cursor, "char_end": cursor + len(text),
                          "blocks": [dict(block, char_start=cursor + block["char_start"],
                                          char_end=cursor + block["char_end"]) for block in blocks],
                          "image_bboxes": images})
            texts.append(text)
            cursor += len(text) + 1
    return {"text": "\f".join(texts), "pages": pages, "page_count": len(pages),
            "engines": sorted({page["ocr_engine"] for page in pages})}


def ingest_document_bytes(
    *, doc_id: str, file_name: str, data: bytes, pages_root: Path,
    run_ocr: bool = True, lazy_render: bool = True,
) -> dict[str, Any]:
    ext = Path(file_name or "").suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise ValueError(f"暂不支持的文件格式: {ext or '未知'}")
    directory = pages_root / doc_id
    if ext == ".pdf":
        return {"file_type": "pdf", **_extract_pdf_pages_with_visual_lines(
            data, directory, run_ocr=run_ocr, lazy_render=lazy_render)}
    if ext in OFFICE_EXTS:
        return {"file_type": ext[1:], "text": _extract_office_text(data, ext),
                "page_count": 0, "pages": [], "engines": [ext[1:] + "_xml"]}
    if ext in IMAGE_EXTS:
        with Image.open(io.BytesIO(data)) as original:
            image = ImageOps.exif_transpose(original)
            image_path = directory / "page_1.jpg"
            width, height = _save_jpeg(image, image_path, max_side=1600)
        result = (ocr_single_image_bytes(image_path.read_bytes()) if run_ocr
                  else {"engine": "needs_ocr", "text": "", "blocks": []})
        return {"file_type": "image", "text": result["text"], "page_count": 1, "engines": [result["engine"]],
                "pages": [{"page_no": 1, "image_rel": "page_1.jpg", "ocr_engine": result["engine"],
                           "width": width, "height": height, "char_start": 0, "char_end": len(result["text"]),
                           "blocks": result["blocks"], "image_bboxes": []}]}
    raw = data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    text = strip_html_tags(raw) if ext in HTML_EXTS else raw
    return {"file_type": "html" if ext in HTML_EXTS else ext[1:], "text": text,
            "page_count": 0, "engines": ["text"], "pages": []}
