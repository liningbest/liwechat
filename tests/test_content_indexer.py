"""Tests for offline macOS Vision OCR and PDF/DOCX/XLSX/TXT content indexing."""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from liwechat.media.indexer import extract_document_text, index_vault_content, ocr_image_macos
from liwechat.vault import MessageInput, VaultStore


def _make_docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def _make_xlsx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<si><t>{text}</t></si></sst>",
        )
    return buf.getvalue()


def _make_simple_pdf_bytes(text: str) -> bytes:
    # Minimal valid PDF 1.4 with a Helvetica text object containing ASCII text.
    stream = f"BT /F1 18 Tf 50 700 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n",
        b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n",
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>endobj\n",
        b"4 0 obj<< /Length " + str(len(stream)).encode() + b" >>stream\n" + stream + b"\nendstream endobj\n",
        b"5 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return bytes(out)


def _make_text_image(text: str) -> bytes:
    img = Image.new("RGB", (520, 160), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 52)
    except Exception:
        font = ImageFont.load_default()
    draw.text((36, 48), text, fill=(0, 0, 0), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_document_extractors_and_vault_indexing(tmp_path: Path) -> None:
    docx_file = tmp_path / "memo.docx"
    docx_file.write_bytes(_make_docx_bytes("违约金条款说明"))
    assert "违约金条款" in extract_document_text(docx_file)

    xlsx_file = tmp_path / "sheet.xlsx"
    xlsx_file.write_bytes(_make_xlsx_bytes("年度预算总计"))
    assert "年度预算" in extract_document_text(xlsx_file)

    pdf_file = tmp_path / "inv.pdf"
    pdf_file.write_bytes(_make_simple_pdf_bytes("CONTRACT-2026-ALPHA"))
    assert "CONTRACT-2026-ALPHA" in extract_document_text(pdf_file)

    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("项目上线计划 checklist", encoding="utf-8")
    assert "checklist" in extract_document_text(txt_file)

    with VaultStore(tmp_path / "vault") as store:
        store.upsert_account("a1", "wechat_v4")
        sha_docx, _ = store.store_media_bytes(
            _make_docx_bytes("保密协议条款"), kind="file", ext="docx", original_name="doc1.docx"
        )
        sha_pdf, _ = store.store_media_bytes(
            _make_simple_pdf_bytes("UNIQUEPDF99"), kind="file", ext="pdf", original_name="file1.pdf"
        )
        sha_img, _ = store.store_media_bytes(
            _make_text_image("INVOICE 2026"), kind="image", ext="png", original_name="receipt.png"
        )
        store.ingest_messages(
            "a1",
            "wxid_partner",
            [
                MessageInput(timestamp=1700000001, msg_type="file", server_id="1", media_sha256=sha_docx, media_name="doc1.docx"),
                MessageInput(timestamp=1700000002, msg_type="file", server_id="2", media_sha256=sha_pdf, media_name="file1.pdf"),
                MessageInput(timestamp=1700000003, msg_type="image", server_id="3", media_sha256=sha_img, media_name="receipt.png"),
            ],
        )

        # Before indexing, internal content is not searchable
        assert store.search_messages("保密协议") == []

        res1 = index_vault_content(store, index_images=True, index_files=True)
        assert res1["files_processed"] == 2
        assert res1["files_with_text"] == 2
        assert res1["images_processed"] == 1

        # Internal document text is now searchable via FTS5!
        assert len(store.search_messages("保密协议")) == 1
        assert len(store.search_messages("UNIQUEPDF99")) == 1

        if sys.platform == "darwin":
            ocr_txt = ocr_image_macos(store.cas.resolve(store.get_media_asset(sha_img)["rel_path"]))
            if ocr_txt:
                assert "INVOICE" in ocr_txt.upper()
                assert len(store.search_messages("INVOICE")) == 1

        # Re-running skips already-indexed assets
        res2 = index_vault_content(store, index_images=True, index_files=True)
        assert res2["files_processed"] == 0
        assert res2["images_processed"] == 0
