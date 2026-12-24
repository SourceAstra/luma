"""离线高保真文档解析、本地双级 OCR 与逐页原图渲染（移植自 stem-graph/desktop/paper_ingest.py 并适配通用知识库）。"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

from ingest.doc_extract import extract_docx_text
from ingest.html_clean import strip_html_tags

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
TEXT_EXTS = {".md", ".txt", ".rst", ".adoc", ".csv", ".json", ".yaml", ".yml"}
HTML_EXTS = {".html", ".htm"}
SUPPORTED_EXTS = {".pdf", ".docx", *IMAGE_EXTS, *TEXT_EXTS, *HTML_EXTS}

_OCR_LOCK = threading.Lock()
_RAPID_ENGINE: Any = None
_RAPID_CHECKED: bool = False
_P2T_ENGINE: Any = None
_P2T_CHECKED: bool = False

_PUA_MATH_MAP = str.maketrans({
    "\uf020": " ", "\uf028": "(", "\uf029": ")", "\uf02a": "*", "\uf02b": "+",
    "\uf02c": ",", "\uf02d": "−", "\uf02e": ".", "\uf02f": "/", "\uf03a": ":",
    "\uf03b": ";", "\uf03c": "<", "\uf03d": "=", "\uf03e": ">", "\uf044": "△",
    "\uf05e": "⊥", "\uf061": "α", "\uf062": "β", "\uf067": "γ", "\uf064": "δ",
    "\uf070": "π", "\uf071": "θ", "\uf0a3": "≤", "\uf0b0": "°", "\uf0b1": "±",
    "\uf0b3": "≥", "\uf0b4": "×", "\uf0b8": "÷", "\uf0b9": "≠", "\uf0bb": "≈",
    "\uf0d0": "∠", "\uf0d6": "√", "\uf0de": "⇒", "\uf0db": "⇔", "\uf05b": "[",
    "\uf05d": "]", "\uf07b": "{", "\uf07d": "}", "\uf07c": "|", "\uf0d7": "×",
    "\uf022": "″", "\uf0a2": "′", "\u200b": "", "\ufeff": "",
})
_SUP_MAP = str.maketrans("0123456789+-()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁽⁾ⁿ")
_SUB_MAP = str.maketrans("0123456789+-()", "₀₁₂₃₄₅₆₇₈₉₊₋₍₎")
_FOOTER_RE = re.compile(r"^\s*(?:第\s*\d+\s*页\s*[（(]\s*共\s*\d+\s*页\s*[）)]|-\s*\d+\s*-|page\s+\d+(?:\s+of\s+\d+)?)\s*$", re.I)


def _get_p2t_engine() -> Any:
    global _P2T_ENGINE, _P2T_CHECKED
    if not _P2T_CHECKED:
        with _OCR_LOCK:
            if not _P2T_CHECKED:
                _P2T_CHECKED = True
                try:
                    from pix2text import Pix2Text  # type: ignore
                    _P2T_ENGINE = Pix2Text.from_config()
                except Exception:
                    _P2T_ENGINE = None
    return _P2T_ENGINE


def _get_rapid_engine() -> Any:
    global _RAPID_ENGINE, _RAPID_CHECKED
    if not _RAPID_CHECKED:
        with _OCR_LOCK:
            if not _RAPID_CHECKED:
                _RAPID_CHECKED = True
                try:
                    from rapidocr_onnxruntime import RapidOCR  # type: ignore
                    _RAPID_ENGINE = RapidOCR()
                except Exception:
                    try:
                        from rapidocr import RapidOCR  # type: ignore
                        _RAPID_ENGINE = RapidOCR()
                    except Exception:
                        _RAPID_ENGINE = None
    return _RAPID_ENGINE


def ocr_capabilities() -> dict[str, Any]:
    """返回当前环境可用的本地离线解析与 OCR 能力状态（懒探测，不强迫加载大模型）。"""
    import importlib.util
    has_fitz = importlib.util.find_spec("fitz") is not None or importlib.util.find_spec("pymupdf") is not None
    has_p2t = importlib.util.find_spec("pix2text") is not None
    has_rapid = (
        importlib.util.find_spec("rapidocr_onnxruntime") is not None
        or importlib.util.find_spec("rapidocr") is not None
    )
    has_office = bool(shutil.which("soffice") or shutil.which("libreoffice"))
    return {
        "pymupdf": has_fitz,
        "pix2text": has_p2t,
        "rapidocr": has_rapid,
        "libreoffice": has_office,
        "preferred_ocr": "pix2text" if has_p2t else ("rapidocr" if has_rapid else "none"),
    }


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


def _clean_math_text(s: str) -> tuple[str, int]:
    """还原 MathType/Symbol 私有区数学符号，返回 (清洗后文本, 未映射乱码计数)。"""
    if not s:
        return "", 0
    t = s.translate(_PUA_MATH_MAP)
    bad = 0
    out: list[str] = []
    for ch in t:
        code = ord(ch)
        if ch == "\ufffd" or (0xE000 <= code <= 0xF8FF):
            bad += 1
        elif code < 32 and ch not in ("\t", "\n"):
            continue
        else:
            out.append(ch)
    return "".join(out), bad


def _merge_spans_to_lines(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将按字符/公式碎片拆散的坐标 span 聚合成真实视觉行，自动处理上下标。"""
    if not spans:
        return []
    ordered = sorted(spans, key=lambda r: (r["yc"], r["x0"]))
    clusters: list[dict[str, Any]] = []
    for sp in ordered:
        best: dict[str, Any] | None = None
        best_dy = 999.0
        for cl in reversed(clusters[-12:]):
            tol = max(0.0085, min(0.022, max(cl["h"], sp["h"]) * 0.62))
            dy = abs(sp["yc"] - cl["yc"])
            if dy <= tol and dy < best_dy:
                best = cl
                best_dy = dy
        if best is None:
            clusters.append({"spans": [sp], "y0": sp["y0"], "y1": sp["y1"], "yc": sp["yc"], "h": sp["h"]})
        else:
            best["spans"].append(sp)
            best["y0"] = min(best["y0"], sp["y0"])
            best["y1"] = max(best["y1"], sp["y1"])
            main_sps = [x for x in best["spans"] if x["h"] >= best["h"] * 0.65] or best["spans"]
            best["yc"] = sum(x["yc"] for x in main_sps) / len(main_sps)
            best["h"] = max(best["h"], sp["h"])

    lines_out: list[dict[str, Any]] = []
    for cl in sorted(clusters, key=lambda c: c["y0"]):
        sps = sorted(cl["spans"], key=lambda x: x["x0"])
        sizes = sorted(x.get("size", 10.0) for x in sps if x.get("size", 0) > 0)
        med_size = sizes[len(sizes) // 2] if sizes else 10.0
        line_yc = cl["yc"]
        line_h = max(0.006, cl["h"])
        parts: list[str] = []
        for idx, sp in enumerate(sps):
            t = sp["text"]
            if not t:
                continue
            sz = sp.get("size", med_size)
            is_small = sz > 0 and sz < med_size * 0.82
            st = t.strip()
            if is_small and sp["yc"] < line_yc - line_h * 0.14 and len(st) <= 4 and all(c in "0123456789+-()n" for c in st):
                t = st.translate(_SUP_MAP)
            elif is_small and sp["yc"] > line_yc + line_h * 0.16 and len(st) <= 3 and all(c in "0123456789+-()" for c in st):
                t = st.translate(_SUB_MAP)
            if idx > 0 and parts:
                gap = sp["x0"] - sps[idx - 1]["x1"]
                if gap > 0.012 and not parts[-1].endswith(" ") and not t.startswith(" "):
                    parts.append(" ")
            parts.append(t)
        txt = re.sub(r"[ \t]{2,}", " ", "".join(parts)).strip()
        if not txt or _FOOTER_RE.match(txt):
            continue
        lines_out.append({
            "text": txt,
            "x0": round(min(x["x0"] for x in sps), 4),
            "y0": round(cl["y0"], 4),
            "x1": round(max(x["x1"] for x in sps), 4),
            "y1": round(cl["y1"], 4),
        })
    return lines_out


def _call_http_ocr(img_bytes: bytes) -> dict[str, Any] | None:
    """可选共享 GPU OCR 服务（LUMA_OCR_BACKEND=http_ocr + LUMA_OCR_URL），方案 A/B 通用。"""
    import os
    import httpx

    backend = (os.environ.get("LUMA_OCR_BACKEND", "local").strip().lower() or "local")
    url = os.environ.get("LUMA_OCR_URL", "").strip()
    if backend != "http_ocr" or not url:
        return None
    timeout = float(os.environ.get("LUMA_OCR_TIMEOUT_SEC", "15") or 15)
    try:
        resp = httpx.post(
            url,
            files={"file": ("page.jpg", img_bytes, "image/jpeg")},
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            txt = str(data.get("text") or "").strip()
            if txt:
                return {"engine": str(data.get("engine") or "http_ocr"), "text": txt}
    except Exception:
        pass
    return None


def ocr_single_image_bytes(img_bytes: bytes) -> dict[str, Any]:
    """单图识别：若配置外置 GPU HTTP OCR 则优先调用，否则免大模型本地 Pix2Text / RapidOCR 兜底。"""
    remote = _call_http_ocr(img_bytes)
    if remote is not None:
        return remote
    p2t = _get_p2t_engine()
    if p2t is not None:
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                out = p2t.recognize_text_formula(im.convert("RGB"), resized_shape=768, return_text=True)
            txt = str(out or "").strip()
            if txt:
                return {"engine": "pix2text", "text": txt}
        except Exception:
            pass
    rapid = _get_rapid_engine()
    if rapid is not None:
        try:
            res, _ = rapid(img_bytes)
            lines = [str(item[1]).strip() for item in (res or []) if item and len(item) >= 2 and str(item[1]).strip()]
            txt = "\n".join(lines).strip()
            if txt:
                return {"engine": "rapidocr", "text": txt}
        except Exception:
            pass
    return {"engine": "none", "text": ""}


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


def _guess_title(file_name: str, preview: str) -> str:
    for ln in (preview or "").splitlines():
        s = re.sub(r"^[#\s\-*]+", "", ln).strip()
        if 3 <= len(s) <= 80:
            return s
    return Path(file_name or "未命名文档").stem


def peek_document_header(file_name: str, data: bytes) -> dict[str, Any]:
    """上传前极速嗅探文档首部（PDF 文字层 <10ms，扫描件仅裁顶部 34% 跑本地 OCR）。"""
    ext = Path(file_name or "").suffix.lower()
    preview = ""
    page_count = 1
    needs_ocr = False

    if ext == ".pdf":
        import fitz
        with fitz.open(stream=data, filetype="pdf") as doc:
            page_count = len(doc)
            if page_count > 0:
                page = doc[0]
                rect = page.rect
                clip = fitz.Rect(0, 0, rect.width, rect.height * 0.34)
                txt = (page.get_text("text", clip=clip) or "").strip()
                txt, _ = _clean_math_text(txt)
                if len(re.sub(r"\s+", "", txt)) >= 6:
                    preview = txt[:400]
                else:
                    needs_ocr = True
                    pix = page.get_pixmap(matrix=fitz.Matrix(1.6, 1.6), clip=clip, alpha=False)
                    buf = io.BytesIO()
                    Image.frombytes("RGB", [pix.width, pix.height], pix.samples).save(buf, format="JPEG", quality=85)
                    preview = ocr_single_image_bytes(buf.getvalue())["text"][:400]
    elif ext == ".docx":
        txt = extract_docx_text(data)
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        preview = "\n".join(lines[:6])[:400]
    elif ext in HTML_EXTS:
        txt = strip_html_tags(data.decode("utf-8", errors="ignore"))
        preview = "\n".join(ln.strip() for ln in txt.splitlines() if ln.strip())[:400]
    elif ext in TEXT_EXTS:
        txt = data.decode("utf-8", errors="ignore")
        preview = "\n".join(ln.strip() for ln in txt.splitlines() if ln.strip())[:400]
    elif ext in IMAGE_EXTS:
        needs_ocr = True
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        w, h = img.size
        crop = img.crop((0, 0, w, max(120, int(h * 0.34))))
        if crop.width > 1200:
            crop = crop.resize((1200, max(1, int(crop.height * 1200 / crop.width))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=86)
        preview = ocr_single_image_bytes(buf.getvalue())["text"][:400]

    return {
        "file_name": file_name,
        "ext": ext,
        "page_count": page_count,
        "needs_ocr": needs_ocr,
        "preview": preview,
        "title_guess": _guess_title(file_name, preview),
    }


def _convert_docx_via_office(raw_docx: Path) -> bytes | None:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    with tempfile.TemporaryDirectory(prefix="luma_kb_lo_") as tmp:
        lo_profile = Path(tmp) / "profile"
        cmd = [
            soffice,
            f"-env:UserInstallation=file://{lo_profile}",
            "--headless",
            "--convert-to", "pdf",
            "--outdir", tmp,
            str(raw_docx),
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
        except subprocess.TimeoutExpired:
            return None
        pdfs = list(Path(tmp).glob("*.pdf"))
        if res.returncode == 0 and pdfs:
            return pdfs[0].read_bytes()
    return None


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
    pdf_bytes: bytes,
    out_dir: Path,
    *,
    run_ocr: bool = True,
    lazy_render: bool = True,
) -> dict[str, Any]:
    import fitz

    pages_meta: list[dict[str, Any]] = []
    page_texts: list[str] = []
    cursor = 0
    used_engines: set[str] = set()

    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        for idx, page in enumerate(doc, 1):
            pw = max(1.0, float(page.rect.width))
            ph = max(1.0, float(page.rect.height))
            scale = min(2.2, 1480.0 / max(pw, ph))
            iw, ih = max(1, int(round(pw * scale))), max(1, int(round(ph * scale)))
            img_path = out_dir / f"page_{idx}.jpg"
            rendered_bytes: bytes | None = None
            if not lazy_render:
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                iw, ih = _save_jpeg(img, img_path, max_side=1480)

            raw = page.get_text("dict")
            spans_out: list[dict[str, Any]] = []
            image_bboxes: list[list[float]] = []
            bad_total = 0
            char_total = 0

            for blk in raw.get("blocks", []):
                btype = blk.get("type")
                if btype == 1:
                    ix0, iy0, ix1, iy1 = blk.get("bbox", (0, 0, 0, 0))
                    nw, nh = (ix1 - ix0) / pw, (iy1 - iy0) / ph
                    if nw >= 0.04 and nh >= 0.025 and (iy0 / ph) < 0.94:
                        image_bboxes.append([
                            round(max(0.0, ix0 / pw), 4),
                            round(max(0.0, iy0 / ph), 4),
                            round(min(1.0, ix1 / pw), 4),
                            round(min(1.0, iy1 / ph), 4),
                        ])
                    continue
                if btype != 0:
                    continue
                for ln in blk.get("lines", []):
                    for sp in ln.get("spans", []):
                        raw_t = sp.get("text", "")
                        if not raw_t or not raw_t.strip():
                            continue
                        cleaned, bad = _clean_math_text(raw_t)
                        bad_total += bad
                        char_total += len(raw_t.strip())
                        if not cleaned.strip():
                            continue
                        bx0, by0, bx1, by1 = sp.get("bbox", ln.get("bbox", (0, 0, pw, ph)))
                        y0, y1 = max(0.0, by0 / ph), min(1.0, by1 / ph)
                        if y0 > 0.92 and _FOOTER_RE.match(cleaned.strip()):
                            continue
                        spans_out.append({
                            "text": cleaned,
                            "x0": max(0.0, bx0 / pw), "y0": y0,
                            "x1": min(1.0, bx1 / pw), "y1": y1,
                            "yc": (y0 + y1) / 2.0,
                            "h": max(0.005, y1 - y0),
                            "size": float(sp.get("size") or 10.0),
                        })

            merged_lines = _merge_spans_to_lines(spans_out)
            bad_ratio = bad_total / max(1, char_total)
            page_txt = "\n".join(ln["text"] for ln in merged_lines).strip()
            engine = "fitz"

            if run_ocr and (len(re.sub(r"\s+", "", page_txt)) < 12 or bad_ratio > 0.15):
                if img_path.exists():
                    rendered_bytes = img_path.read_bytes()
                else:
                    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
                    img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=86)
                    rendered_bytes = buf.getvalue()
                ocr_res = ocr_single_image_bytes(rendered_bytes)
                if ocr_res["text"]:
                    page_txt = ocr_res["text"]
                    engine = ocr_res["engine"]
                    merged_lines = [{"text": page_txt, "x0": 0.04, "y0": 0.04, "x1": 0.96, "y1": 0.96}]
                elif not page_txt:
                    engine = "needs_ocr"

            used_engines.add(engine)
            blocks: list[dict[str, Any]] = []
            page_start = cursor
            for ln in merged_lines:
                t = ln["text"]
                blocks.append({
                    "x0": ln["x0"], "y0": ln["y0"], "x1": ln["x1"], "y1": ln["y1"],
                    "char_start": cursor, "char_end": cursor + len(t),
                })
                cursor += len(t) + 1
            if merged_lines:
                cursor -= 1  # 最后一行末尾不加换行，与 "\n".join 对齐
            page_end = cursor
            page_texts.append(page_txt)
            cursor += 1  # 页间 "\f" 分隔符

            pages_meta.append({
                "page_no": idx,
                "image_rel": f"page_{idx}.jpg",
                "ocr_engine": engine,
                "width": iw,
                "height": ih,
                "char_start": page_start,
                "char_end": page_end,
                "blocks": blocks,
                "image_bboxes": image_bboxes,
            })

    return {
        "text": "\f".join(page_texts),
        "pages": pages_meta,
        "page_count": len(pages_meta),
        "engines": sorted(used_engines),
    }


def ingest_document_bytes(
    *,
    doc_id: str,
    file_name: str,
    data: bytes,
    pages_root: Path,
    run_ocr: bool = True,
    lazy_render: bool = True,
) -> dict[str, Any]:
    """统一高保真入库入口：文本提取 + 视觉行聚类 + 本地 OCR 兜底 + 逐页原图渲染。"""
    ext = Path(file_name or "").suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise ValueError(f"暂不支持的文件格式: {ext or '未知'}")

    doc_pages_dir = pages_root / doc_id
    if ext == ".pdf":
        res = _extract_pdf_pages_with_visual_lines(data, doc_pages_dir, run_ocr=run_ocr, lazy_render=lazy_render)
        return {"file_type": "pdf", **res}

    if ext == ".docx":
        docx_text = extract_docx_text(data)
        with tempfile.TemporaryDirectory(prefix="luma_kb_docx_") as tmp:
            raw_path = Path(tmp) / "input.docx"
            raw_path.write_bytes(data)
            pdf_bytes = _convert_docx_via_office(raw_path)
        if pdf_bytes:
            res = _extract_pdf_pages_with_visual_lines(pdf_bytes, doc_pages_dir, run_ocr=run_ocr, lazy_render=False)
            if not res["text"].strip():
                res["text"] = docx_text
            return {"file_type": "docx", **res}
        # 无 LibreOffice 时生成清晰文本预览页图
        canvas = Image.new("RGB", (1100, 1400), (250, 250, 248))
        draw = ImageDraw.Draw(canvas)
        y = 40
        for ln in (docx_text or file_name).splitlines()[:45]:
            draw.text((40, y), ln[:85], fill=(24, 38, 34))
            y += 28
        img_path = doc_pages_dir / "page_1.jpg"
        iw, ih = _save_jpeg(canvas, img_path)
        return {
            "file_type": "docx",
            "text": docx_text,
            "page_count": 1,
            "engines": ["docx_xml"],
            "pages": [{
                "page_no": 1, "image_rel": "page_1.jpg", "ocr_engine": "docx_xml",
                "width": iw, "height": ih, "char_start": 0, "char_end": len(docx_text),
                "blocks": [], "image_bboxes": [],
            }],
        }

    if ext in IMAGE_EXTS:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        img_path = doc_pages_dir / "page_1.jpg"
        iw, ih = _save_jpeg(img, img_path, max_side=1600)
        ocr_res = ocr_single_image_bytes(img_path.read_bytes()) if run_ocr else {"engine": "none", "text": ""}
        txt = ocr_res["text"]
        return {
            "file_type": "image",
            "text": txt,
            "page_count": 1,
            "engines": [ocr_res["engine"]],
            "pages": [{
                "page_no": 1, "image_rel": "page_1.jpg", "ocr_engine": ocr_res["engine"],
                "width": iw, "height": ih, "char_start": 0, "char_end": len(txt),
                "blocks": [{"x0": 0.04, "y0": 0.04, "x1": 0.96, "y1": 0.96, "char_start": 0, "char_end": len(txt)}] if txt else [],
                "image_bboxes": [],
            }],
        }

    raw_text = data.decode("utf-8", errors="ignore")
    text = strip_html_tags(raw_text) if ext in HTML_EXTS else raw_text
    return {
        "file_type": "html" if ext in HTML_EXTS else ext.lstrip("."),
        "text": text,
        "page_count": 0,
        "engines": ["text"],
        "pages": [],
    }
