"""Tests for multi-format exporters, lossless JSON ZIP archive, and Vault merge."""

from __future__ import annotations

import zipfile
from pathlib import Path

from liwechat.connectors.archive_import import import_liwechat_archive
from liwechat.demo import seed_demo_vault
from liwechat.exporters import (
    ExportOptions,
    export_csv,
    export_html,
    export_html_zip,
    export_json_archive,
    export_markdown,
    export_txt,
    load_export_bundle,
)
from liwechat.vault import VaultStore


def test_all_exporters_and_lossless_roundtrip(tmp_path: Path) -> None:
    vault_a = tmp_path / "vault_a"
    seed_demo_vault(vault_a)

    with VaultStore(vault_a) as store:
        bundle = load_export_bundle(
            store,
            ExportOptions(account_id="demo_acc", chat_id="99887766@chatroom"),
        )
        assert len(bundle.messages) == 4

        # Single-file HTML embeds base64 JPEG
        html_out = export_html(bundle, tmp_path / "chat.html", self_contained=True)
        html_text = html_out.read_text(encoding="utf-8")
        assert "data:image/jpeg;base64," in html_text
        assert "报销明细_2026Q4.csv" in html_text
        assert "liwechat 研发交流群" in html_text

        # HTML ZIP separates index.html and assets/
        zip_html = export_html_zip(bundle, tmp_path / "chat_html.zip")
        with zipfile.ZipFile(zip_html, "r") as zf:
            names = zf.namelist()
            assert "index.html" in names
            assert any(n.startswith("assets/") for n in names)

        # Markdown, CSV (UTF-8 BOM), TXT
        md_out = export_markdown(bundle, tmp_path / "chat.md")
        assert "## " in md_out.read_text(encoding="utf-8")

        csv_out = export_csv(bundle, tmp_path / "chat.csv")
        csv_raw = csv_out.read_bytes()
        assert csv_raw.startswith(b"\xef\xbb\xbf")
        assert "报销明细_2026Q4.csv" in csv_raw.decode("utf-8-sig")

        txt_out = export_txt(bundle, tmp_path / "chat.txt")
        assert "liwechat 研发交流群" in txt_out.read_text(encoding="utf-8")

        # Lossless JSON ZIP export
        archive_zip = export_json_archive(store, tmp_path / "archive.zip", include_media=True)
        with zipfile.ZipFile(archive_zip, "r") as zf:
            anames = zf.namelist()
            assert "manifest.json" in anames
            assert "messages.jsonl" in anames
            assert any(n.startswith("media/") for n in anames)

    # Import archive into fresh Vault B
    vault_b = tmp_path / "vault_b"
    with VaultStore(vault_b) as store_b:
        res1 = import_liwechat_archive(archive_zip, store_b)
        assert res1["new_messages"] == 11
        assert res1["new_media"] == 4
        assert len(store_b.search_messages("年度合作合同")) == 1
        assert store_b.verify_integrity()["ok"] is True

        # Second import must be idempotent
        res2 = import_liwechat_archive(archive_zip, store_b)
        assert res2["new_messages"] == 0
        assert res2["skipped_messages"] == 11
        assert res2["new_media"] == 0

    # Direct Vault-to-Vault merge into fresh Vault C
    vault_c = tmp_path / "vault_c"
    with VaultStore(vault_c) as store_c:
        merge_res = import_liwechat_archive(vault_a, store_c)
        assert merge_res["source_type"] == "vault_merge"
        assert merge_res["new_messages"] == 11
        assert merge_res["new_media"] == 4
        assert store_c.verify_integrity()["ok"] is True


def test_html_export_escapes_xss_payloads(tmp_path: Path) -> None:
    vault_dir = tmp_path / "xss_vault"
    with VaultStore(vault_dir) as store:
        from liwechat.vault import MessageInput

        store.upsert_account("a1", "wechat_v4")
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(
                    timestamp=1700000000,
                    msg_type="text",
                    server_id="1",
                    text_content='<script>alert("xss")</script>',
                )
            ],
        )
        bundle = load_export_bundle(store, ExportOptions(account_id="a1", chat_id="c1"))
        html_out = export_html(bundle, tmp_path / "safe.html")
        text = html_out.read_text(encoding="utf-8")
        assert '<script>alert("xss")</script>' not in text
        assert "&lt;script&gt;alert" in text
