"""Tests for Vault schema, CAS deduplication, FTS5 search, and integrity checks."""

from __future__ import annotations

from pathlib import Path

from liwechat.vault import ContactInput, MessageInput, VaultStore


def test_vault_ingest_idempotent_and_search(tmp_path: Path) -> None:
    with VaultStore(tmp_path / "vault") as store:
        store.upsert_account("acc1", "wechat_v4", wxid="wxid_me", nickname="Me")
        store.upsert_contacts(
            "acc1",
            [
                ContactInput(username="wxid_alice", nickname="Alice", remark="张三"),
                ContactInput(username="123@chatroom", nickname="项目讨论群", is_group=True),
            ],
        )

        run_id = store.begin_backup_run("wechat_v4_live", account_id="acc1")
        msgs = [
            MessageInput(
                timestamp=1700000001,
                msg_type="text",
                sender_id="wxid_alice",
                server_id="1001",
                text_content="明天下午开会讨论季度报告和 budget",
            ),
            MessageInput(
                timestamp=1700000002,
                msg_type="text",
                sender_id="wxid_me",
                is_self=True,
                server_id="1002",
                text_content="好的，我准备一下聊天记录导出方案",
            ),
            # Message without server_id (hash dedup fallback)
            MessageInput(
                timestamp=1700000003,
                msg_type="system",
                text_content="系统提示：已开启消息通知",
            ),
        ]

        ins, skp = store.ingest_messages("acc1", "wxid_alice", msgs, backup_run_id=run_id)
        assert (ins, skp) == (3, 0)

        # Re-ingesting the same batch must be idempotent.
        ins2, skp2 = store.ingest_messages("acc1", "wxid_alice", msgs, backup_run_id=run_id)
        assert (ins2, skp2) == (0, 3)

        store.finish_backup_run(run_id, "ok", new_messages=ins, skipped_messages=skp)

        # CJK substring FTS5 search
        hits_cn = store.search_messages("季度报告")
        assert len(hits_cn) == 1
        assert hits_cn[0]["chat_title"] == "张三"

        # English word search
        hits_en = store.search_messages("budget")
        assert len(hits_en) == 1

        # Special punctuation should not crash FTS5
        assert store.search_messages("!!!---***") == []

        stats = store.get_stats()
        assert stats.messages == 3
        assert stats.conversations == 1
        assert stats.backup_runs == 1


def test_media_cas_dedup_list_and_verify(tmp_path: Path) -> None:
    with VaultStore(tmp_path / "vault") as store:
        store.upsert_account("acc1", "wechat_v4")
        pdf_bytes = b"%PDF-1.4 sample contract content"
        img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01" + b"\x00" * 32 + b"\xff\xd9"

        sha_pdf_1, new1 = store.store_media_bytes(
            pdf_bytes, kind="file", ext="pdf", original_name="合同V1.pdf"
        )
        sha_pdf_2, new2 = store.store_media_bytes(
            pdf_bytes, kind="file", ext="pdf", original_name="合同副本.pdf"
        )
        sha_img, new_img = store.store_media_bytes(
            img_bytes, kind="image", ext="jpg", original_name="photo.jpg", width=10, height=10
        )

        assert sha_pdf_1 == sha_pdf_2
        assert new1 is True
        assert new2 is False
        assert new_img is True

        store.ingest_messages(
            "acc1",
            "wxid_bob",
            [
                MessageInput(
                    timestamp=1700001000,
                    msg_type="file",
                    server_id="2001",
                    media_sha256=sha_pdf_1,
                    media_name="合同V1.pdf",
                ),
                MessageInput(
                    timestamp=1700001001,
                    msg_type="image",
                    server_id="2002",
                    media_sha256=sha_img,
                    media_name="photo.jpg",
                ),
            ],
        )

        # Filename is indexed in FTS5
        assert len(store.search_messages("合同")) == 1

        files = store.list_media(kind="file", query="合同")
        assert len(files) == 1
        assert files[0]["sha256"] == sha_pdf_1

        images = store.list_media(kind="image")
        assert len(images) == 1
        assert images[0]["width"] == 10

        stats = store.get_stats()
        assert stats.media_assets == 2
        assert stats.total_media_bytes == len(pdf_bytes) + len(img_bytes)

        ok_res = store.verify_integrity()
        assert ok_res["ok"] is True
        assert ok_res["media_checked"] == 2

        # Tamper with stored blob and verify detection
        blob_path = store.cas.resolve(files[0]["rel_path"])
        blob_path.write_bytes(b"corrupted!")
        bad_res = store.verify_integrity()
        assert bad_res["ok"] is False
        assert bad_res["media_bad_count"] == 1


def test_like_escaping_for_percent_and_underscore(tmp_path: Path) -> None:
    vault_dir = tmp_path / "like_vault"
    with VaultStore(vault_dir) as store:
        store.upsert_account("acc1", "wechat_v4")
        store.upsert_contacts(
            "acc1",
            [
                ContactInput(username="chat_1", nickname="折扣_100%群"),
                ContactInput(username="chat_2", nickname="折扣X1000群"),
            ],
        )
        pdf_a, _ = store.store_media_bytes(b"a", kind="file", ext="pdf", original_name="report_100%.pdf")
        pdf_b, _ = store.store_media_bytes(b"b", kind="file", ext="pdf", original_name="reportX1000.pdf")
        store.ingest_messages(
            "acc1",
            "chat_1",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="1", text_content="%%%"),
                MessageInput(timestamp=1700000002, msg_type="file", server_id="2", media_sha256=pdf_a, media_name="report_100%.pdf"),
            ],
        )
        store.ingest_messages(
            "acc1",
            "chat_2",
            [
                MessageInput(timestamp=1700000003, msg_type="text", server_id="3", text_content="abcd"),
                MessageInput(timestamp=1700000004, msg_type="file", server_id="4", media_sha256=pdf_b, media_name="reportX1000.pdf"),
            ],
        )

        # Conversation title LIKE must escape % and _
        convs = store.list_conversations(query="折扣_100%")
        assert [c["chat_id"] for c in convs] == ["chat_1"]

        # Media query LIKE must escape % and _
        media = store.list_media(kind="file", query="_100%")
        assert [m["media_name"] for m in media] == ["report_100%.pdf"]

        # Punctuation-only fallback search_messages must escape %
        hits = store.search_messages("%%%")
        assert [h["text_content"] for h in hits] == ["%%%"]


def test_batch_tags_lookup_matches_single_lookup(tmp_path: Path) -> None:
    vault_dir = tmp_path / "batch_tags_vault"
    with VaultStore(vault_dir) as store:
        store.upsert_account("acc1", "wechat_v4")
        store.ingest_messages(
            "acc1",
            "wxid_t",
            [
                MessageInput(timestamp=1700000001 + i, msg_type="text", server_id=str(i), text_content=f"msg {i}")
                for i in range(5)
            ],
        )
        rows, total = store.list_messages("acc1", "wxid_t")
        assert total == 5
        store.assign_tag("待办", "message", str(rows[0]["id"]))
        store.assign_tag("财务", "message", str(rows[0]["id"]))
        store.assign_tag("归档", "message", str(rows[3]["id"]))

        refreshed, _ = store.list_messages("acc1", "wxid_t")
        assert [t["name"] for t in refreshed[0]["tags"]] == ["待办", "财务"]
        assert refreshed[1]["tags"] == []
        assert [t["name"] for t in refreshed[3]["tags"]] == ["归档"]
