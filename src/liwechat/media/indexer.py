"""Offline content indexer: macOS Vision OCR for images + PDF/DOCX/XLSX/TXT text extraction."""

from __future__ import annotations

import re
import sys
import threading
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

from ..vault import VaultStore

TEXT_EXTS = {
    "txt",
    "md",
    "markdown",
    "csv",
    "json",
    "log",
    "xml",
    "yaml",
    "yml",
    "ini",
    "cfg",
    "py",
    "js",
    "ts",
    "tsx",
    "jsx",
    "sql",
    "html",
    "htm",
}


def ocr_image_macos(path: Path | str) -> str:
    """Run offline OCR via Apple's native Vision framework (Apple Silicon Neural Engine)."""
    if sys.platform != "darwin":
        return ""
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        import Quartz  # type: ignore[import-not-found]
        import Vision  # type: ignore[import-not-found]
        from Foundation import NSURL  # type: ignore[import-not-found]
    except ImportError:
        return ""

    try:
        url = NSURL.fileURLWithPath_(str(p.resolve()))
        src = Quartz.CGImageSourceCreateWithURL(url, None)
        if src is None:
            return ""
        cg_image = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
        if cg_image is None:
            return ""

        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(True)
        request.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])

        handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_image, None)
        ok, err = handler.performRequests_error_([request], None)
        if not ok or err is not None:
            return ""

        lines: list[str] = []
        for obs in request.results() or []:
            cands = obs.topCandidates_(1)
            if cands:
                txt = str(cands[0].string()).strip()
                if txt:
                    lines.append(txt)
        return "\n".join(lines)
    except Exception:
        return ""


def _extract_pdf_text(path: Path, max_chars: int) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        reader = PdfReader(str(path))
        chunks: list[str] = []
        total = 0
        for page in reader.pages:
            t = (page.extract_text() or "").strip()
            if not t:
                continue
            chunks.append(t)
            total += len(t)
            if total >= max_chars:
                break
        return "\n".join(chunks)[:max_chars]
    except Exception:
        return ""


def _extract_docx_text(path: Path, max_chars: int) -> str:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        texts: list[str] = []
        total = 0
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1]
            if tag == "t" and elem.text:
                texts.append(elem.text)
                total += len(elem.text)
                if total >= max_chars:
                    break
            elif tag == "p":
                texts.append("\n")
        return re.sub(r"\n{3,}", "\n\n", "".join(texts)).strip()[:max_chars]
    except Exception:
        return ""


def _extract_xlsx_text(path: Path, max_chars: int) -> str:
    try:
        parts: list[str] = []
        total = 0
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for elem in root.iter():
                    if elem.tag.endswith("}t") and elem.text:
                        parts.append(elem.text)
                        total += len(elem.text)
                        if total >= max_chars:
                            break
            if total < max_chars:
                for n in sorted(names):
                    if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"):
                        root = ET.fromstring(zf.read(n))
                        for elem in root.iter():
                            if elem.tag.endswith("}v") and elem.text:
                                parts.append(elem.text)
                                total += len(elem.text)
                                if total >= max_chars:
                                    break
                        if total >= max_chars:
                            break
        return " ".join(parts)[:max_chars]
    except Exception:
        return ""


def _extract_plain_text(path: Path, max_chars: int) -> str:
    try:
        raw = path.read_bytes()[:262_144]
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                return raw.decode(enc).strip()[:max_chars]
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace").strip()[:max_chars]
    except OSError:
        return ""


def extract_document_text(path: Path | str, ext: str | None = None, max_chars: int = 50_000) -> str:
    """Extract searchable plain text from PDF, DOCX, XLSX, or text-like files."""
    p = Path(path)
    if not p.is_file():
        return ""
    norm_ext = (ext or p.suffix).lower().lstrip(".")
    if norm_ext == "pdf":
        return _extract_pdf_text(p, max_chars)
    if norm_ext == "docx":
        return _extract_docx_text(p, max_chars)
    if norm_ext == "xlsx":
        return _extract_xlsx_text(p, max_chars)
    if norm_ext in TEXT_EXTS:
        return _extract_plain_text(p, max_chars)
    return ""


def index_vault_content(
    store: VaultStore,
    *,
    index_images: bool = True,
    index_files: bool = True,
    limit: int = 200,
    progress_cb: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Index unindexed images (macOS Vision OCR) and documents (PDF/DOCX/XLSX/TXT) into FTS5."""
    kinds: list[str] = []
    if index_images:
        kinds.append("image")
    if index_files:
        kinds.append("file")
    if not kinds:
        return {
            "images_processed": 0,
            "images_with_text": 0,
            "files_processed": 0,
            "files_with_text": 0,
            "messages_reindexed": 0,
            "cancelled": False,
        }

    placeholders = ",".join("?" for _ in kinds)
    rows = store.conn.execute(
        f"""
        SELECT sha256, kind, ext, rel_path
          FROM media_assets
         WHERE extracted_at IS NULL AND kind IN ({placeholders})
         ORDER BY created_at DESC
         LIMIT ?
        """,
        [*kinds, int(limit)],
    ).fetchall()

    total = len(rows)
    if progress_cb is not None:
        progress_cb(
            stage="正在离线 OCR 与文档正文索引…",
            current=0,
            total=total,
            detail=f"本批待索引 {total} 项",
        )

    images_processed = 0
    images_with_text = 0
    files_processed = 0
    files_with_text = 0
    messages_reindexed = 0
    cancelled = False

    for idx, row in enumerate(rows, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if row["kind"] == "image":
            disp_path, _, _ = store.cas.get_displayable_file(
                row["sha256"], row["rel_path"], row["ext"]
            )
            text = ocr_image_macos(disp_path)
            images_processed += 1
            if text:
                images_with_text += 1
        else:
            abs_path = store.cas.resolve(row["rel_path"])
            text = extract_document_text(abs_path, ext=row["ext"])
            files_processed += 1
            if text:
                files_with_text += 1
        messages_reindexed += store.update_media_extracted_text(row["sha256"], text)
        if progress_cb is not None:
            progress_cb(
                stage="正在离线 OCR 与文档正文索引…",
                current=idx,
                total=total,
                detail=(
                    f"{idx}/{total} · 图片 {images_processed} 张(有字 {images_with_text}) · "
                    f"文档 {files_processed} 个(有字 {files_with_text})"
                ),
            )

    return {
        "images_processed": images_processed,
        "images_with_text": images_with_text,
        "files_processed": files_processed,
        "files_with_text": files_with_text,
        "messages_reindexed": messages_reindexed,
        "cancelled": cancelled,
    }
