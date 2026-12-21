"""Regression & feature tests for the second comprehensive audit fixes (P0 + P1)."""

from __future__ import annotations

import hashlib
import io
import math
import plistlib
import sqlite3
import struct
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from liwechat.connectors.ios_backup import IosWeChatImporter
from liwechat.connectors.wechat_db import parse_wechat_xml_message
from liwechat.exporters import ExportOptions, export_html, export_html_zip, export_txt, load_export_bundle
from liwechat.jobs import JobManager
from liwechat.mcp_server import McpServer
from liwechat.media.ios_zstd import is_zstd_garbled_text, sanitize_sender_name, sanitize_zstd_text
from liwechat.media.voice import decode_silk_to_wav
from liwechat.server import create_app
from liwechat.vault import MessageInput, VaultStore


def _make_sample_silk(tencent: bool = True, sample_rate: int = 24000, duration_s: float = 0.25) -> bytes:
    """Synthesize a short sine wave and encode it to SILK via pysilk."""
    import pysilk

    num_samples = int(sample_rate * duration_s)
    pcm = bytearray()
    for i in range(num_samples):
        val = int(12000 * math.sin(2 * math.pi * 440.0 * i / sample_rate))
        pcm.extend(struct.pack("<h", val))
    out = io.BytesIO()
    pysilk.encode(io.BytesIO(bytes(pcm)), out, sample_rate, 24000, tencent=tencent)
    return out.getvalue()


def test_silk_decode_and_api_wav_transcoding(tmp_path: Path) -> None:
    # WeChat 0x02-prefixed SILK
    wx_silk = _make_sample_silk(tencent=True)
    assert wx_silk.startswith(b"\x02#!SILK")
    wav_wx = decode_silk_to_wav(wx_silk, sample_rate=24000)
    assert wav_wx is not None
    assert wav_wx[:4] == b"RIFF" and wav_wx[8:12] == b"WAVE"

    # Raw SILK without 0x02 prefix
    raw_silk = _make_sample_silk(tencent=False)
    assert raw_silk.startswith(b"#!SILK")
    wav_raw = decode_silk_to_wav(raw_silk, sample_rate=24000)
    assert wav_raw is not None
    assert wav_raw[:4] == b"RIFF" and wav_raw[8:12] == b"WAVE"

    # Non-SILK blob returns None cleanly
    assert decode_silk_to_wav(b"#!OPUS_RAW_V1\x02\x01\x00") is None
    assert decode_silk_to_wav(b"") is None

    # End-to-end API /api/media/{sha} returns audio/wav with RIFF header
    vdir = tmp_path / "vault_voice"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        sha, _ = store.store_media_bytes(wx_silk, kind="voice", ext="aud", original_name="123.aud")
        store.ingest_messages(
            "a1",
            "c1",
            [MessageInput(timestamp=1700000000, msg_type="voice", server_id="v1", media_sha256=sha, media_name="123.aud")],
        )

    app = create_app(vdir, allowed_hosts=["testserver", "127.0.0.1", "localhost"])
    client = TestClient(app)
    resp = client.get(f"/api/media/{sha}")
    assert resp.status_code == 200
    assert "audio/wav" in resp.headers["content-type"]
    assert resp.content[:4] == b"RIFF" and resp.content[8:12] == b"WAVE"


def test_garble_sanitization_everywhere(tmp_path: Path) -> None:
    garbled_body = "(\ufffd/\ufffd\x01\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\ufffdabcdef"
    garbled_sender = "(\ufffd/\ufffd\ufffd\ufffd\ufffd\ufffd"
    assert is_zstd_garbled_text(garbled_body) is True
    assert is_zstd_garbled_text("你好，明天见") is False
    assert "\ufffd" not in (sanitize_zstd_text(garbled_body, "text") or "")
    assert sanitize_sender_name(garbled_sender, garbled_sender) == "未知群成员"

    vdir = tmp_path / "vault_garble"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        store.ingest_messages(
            "a1",
            "grp1@chatroom",
            [
                MessageInput(
                    timestamp=1700000100,
                    msg_type="text",
                    sender_id=garbled_sender,
                    server_id="g1",
                    text_content=garbled_body,
                ),
                MessageInput(
                    timestamp=1700000105,
                    msg_type="transfer",
                    sender_id=garbled_sender,
                    server_id="g2",
                    text_content=garbled_body,
                ),
            ],
        )

        # list_messages
        msgs, total = store.list_messages("a1", "grp1@chatroom")
        assert total == 2
        for m in msgs:
            assert "(\ufffd/\ufffd" not in (m["text_content"] or "")
            assert m["sender_name"] == "未知群成员"

        # list_conversations
        convs = store.list_conversations("a1")
        assert "(\ufffd/\ufffd" not in (convs[0]["last_preview"] or "")

        # search_messages (LIKE fallback on non-token punctuation or raw query)
        hits = store.search_messages("(\ufffd/\ufffd")
        for h in hits:
            assert "(\ufffd/\ufffd" not in (h["text_content"] or "")

        # digest
        digest = store.get_digest(1700000000, 1700001000)
        assert "(\ufffd/\ufffd" not in str(digest)

        # export_txt & export_html
        bundle = load_export_bundle(
            store, ExportOptions(account_id="a1", chat_id="grp1@chatroom"), stream=True
        )
        txt_p = export_txt(bundle, tmp_path / "g.txt")
        assert "(\ufffd/\ufffd" not in txt_p.read_text(encoding="utf-8")
        html_p = export_html(bundle, tmp_path / "g.html")
        assert "(\ufffd/\ufffd" not in html_p.read_text(encoding="utf-8")

    # MCP server
    mcp = McpServer(vdir)
    res_msgs = mcp.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_messages", "arguments": {"chat_id": "grp1@chatroom"}}}
    )
    assert res_msgs is not None
    payload_text = res_msgs["result"]["content"][0]["text"]
    assert "(\ufffd/\ufffd" not in payload_text
    assert "未知群成员" in payload_text


def test_parse_wechat_xml_message_types() -> None:
    t, txt, extra = parse_wechat_xml_message(
        "location",
        '<msg><location x="31.23" y="121.47" label="上海市黄浦区" poiname="外滩" /></msg>',
    )
    assert t == "location"
    assert txt == "[位置] 外滩"
    assert extra["lat"] == "31.23" and extra["lng"] == "121.47"

    t, txt, extra = parse_wechat_xml_message(
        "sticker",
        '<msg><emoji md5="ABCDEF" productid="p1" desc="大笑" /></msg>',
    )
    assert t == "sticker"
    assert txt == "[表情] 大笑"
    assert extra["md5"] == "abcdef"

    t, txt, extra = parse_wechat_xml_message(
        "card",
        '<msg username="wxid_alice" nickname="Alice" alias="alice_id" />',
    )
    assert t == "card"
    assert txt == "[名片] Alice"
    assert extra["username"] == "wxid_alice"

    t, txt, _ = parse_wechat_xml_message(
        "voip",
        "<voipmsg type='VoIPBubbleMsg'><VoIPBubbleMsg><msg>通话时长 01:23</msg></VoIPBubbleMsg></voipmsg>",
    )
    assert t == "voip"
    assert "音视频通话" in (txt or "")

    t, txt, extra = parse_wechat_xml_message(
        "recall",
        '<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>',
    )
    assert t == "recall"
    assert txt == '"张三" 撤回了一条消息'
    assert extra.get("recall") is True

    t, txt, _ = parse_wechat_xml_message(
        "system",
        '你邀请<_wc_custom_link_ href="weixin://x">李四</_wc_custom_link_>加入了群聊',
    )
    assert t == "system"
    assert txt == "你邀请李四加入了群聊"


def test_vacuum_disk_guard_and_thumbnail_backfill(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_maint"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        sha_small, _ = store.store_media_bytes(
            b"\xff\xd8\xff\xe0small", kind="image", ext="jpg", original_name="s.jpg", width=110, height=110
        )
        sha_big, _ = store.store_media_bytes(
            b"\xff\xd8\xff\xe0" + b"X" * 40000, kind="image", ext="jpg", original_name="b.jpg", width=1080, height=1920
        )
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(timestamp=1700000001, msg_type="image", server_id="i1", media_sha256=sha_small, media_status="stored"),
                MessageInput(timestamp=1700000002, msg_type="image", server_id="i2", media_sha256=sha_big, media_status="stored"),
            ],
        )

        info = store.get_db_maintenance_info()
        assert info["uses_rowid"] is True
        assert info["db_size_bytes"] > 0
        assert info["thumbnail_candidates"] == 1
        assert info["has_thumbnail_candidates"] is True

        # Backfill marks only tiny image as thumbnail
        res_tb = store.backfill_thumbnail_status()
        assert res_tb["updated_messages"] == 1
        msgs, _ = store.list_messages("a1", "c1")
        by_svr = {m["server_id"]: m["media_status"] for m in msgs}
        assert by_svr == {"i1": "thumbnail", "i2": "stored"}

        # Disk-space guard rejects impossible requirement
        with pytest.raises(RuntimeError, match="磁盘可用空间不足"):
            store.vacuum_database(min_free_bytes=10**18)

        # Normal VACUUM succeeds on small temp DB
        vres = store.vacuum_database()
        assert vres["after_size_bytes"] > 0
        assert "saved_bytes" in vres


def test_cancellable_job_manager_and_async_endpoints(tmp_path: Path) -> None:
    mgr = JobManager()
    started = threading.Event()

    def _slow_runner(update_progress, cancel_event):
        started.set()
        for i in range(50):
            if cancel_event.is_set():
                return {"cancelled": True, "step": i}
            update_progress(stage="工作中", current=i + 1, total=50, detail=f"{i+1}/50")
            time.sleep(0.02)
        return {"cancelled": False}

    job = mgr.start(kind="test_slow", title="慢任务", runner=_slow_runner)
    assert started.wait(timeout=2.0)
    assert mgr.cancel(job["id"]) is not None
    # Wait for cooperative exit
    for _ in range(50):
        snap = mgr.snapshot()
        if snap["active"] is None:
            break
        time.sleep(0.02)
    snap = mgr.snapshot()
    assert snap["active"] is None
    assert snap["recent"][0]["status"] == "cancelled"

    # Server async verify + index-content + cancel endpoints
    vdir = tmp_path / "vault_async"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        store.store_media_bytes(b"hello world", kind="file", ext="txt", original_name="note.txt")

    app = create_app(vdir, allowed_hosts=["testserver", "127.0.0.1", "localhost"])
    client = TestClient(app)

    r_verify = client.post("/api/verify-async")
    assert r_verify.status_code == 200
    for _ in range(100):
        js = client.get("/api/jobs").json()
        if js["active"] is None:
            break
        time.sleep(0.02)
    assert js["recent"][0]["kind"] == "verify_vault"
    assert js["recent"][0]["status"] == "ok"

    r_idx = client.post("/api/index-content-async", json={"index_images": False, "index_files": True, "limit": 10})
    assert r_idx.status_code == 200
    for _ in range(100):
        js = client.get("/api/jobs").json()
        if js["active"] is None:
            break
        time.sleep(0.02)
    assert js["recent"][0]["kind"] == "index_content"
    assert js["recent"][0]["status"] == "ok"
    assert js["recent"][0]["result"]["files_processed"] == 1

    # Invalid job cancel returns 404
    assert client.post("/api/jobs/nonexistent/cancel").status_code == 404


def test_media_cursor_pagination_and_bm25_search(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_perf"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        msgs: list[MessageInput] = []
        for i in range(7):
            sha, _ = store.store_media_bytes(
                f"blob-{i}".encode("utf-8") + b"X" * (i * 100),
                kind="file",
                ext="bin",
                original_name=f"f{i}.bin",
            )
            # Deliberately share timestamps to verify tie-breaker stability
            ts = 1700000000 + (i // 2)
            msgs.append(
                MessageInput(
                    timestamp=ts,
                    msg_type="file",
                    server_id=f"m{i}",
                    media_sha256=sha,
                    media_name=f"f{i}.bin",
                    text_content=f"合同 文件 编号 {i}" if i % 2 == 0 else f"普通 记录 {i}",
                )
            )
        store.ingest_messages("a1", "c1", msgs)

        # Full time order
        full_time = store.list_media(sort="time", limit=100)
        full_keys = [(m["message_id"], m["sha256"]) for m in full_time]

        # Paged time cursor order
        paged_time = []
        cursor = {}
        while True:
            page = store.list_media(sort="time", limit=2, **cursor)
            if not page:
                break
            paged_time.extend(page)
            last = page[-1]
            cursor = {"before_ts": last["timestamp"], "before_id": last["message_id"]}
        assert [(m["message_id"], m["sha256"]) for m in paged_time] == full_keys

        # Full size order
        full_size = store.list_media(sort="size", limit=100)
        full_size_keys = [(m["message_id"], m["sha256"]) for m in full_size]
        paged_size = []
        cursor = {}
        while True:
            page = store.list_media(sort="size", limit=2, **cursor)
            if not page:
                break
            paged_size.extend(page)
            last = page[-1]
            cursor = {"before_size": last["size_bytes"], "before_sha": last["sha256"]}
        assert [(m["message_id"], m["sha256"]) for m in paged_size] == full_size_keys

        # BM25 search with and without filters
        hits = store.search_messages("合同", limit=10)
        assert len(hits) == 4
        hits_filtered = store.search_messages("合同", chat_id="c1", limit=10)
        assert len(hits_filtered) == 4

        # Verify list_messages uses conversations.msg_count
        _, total = store.list_messages("a1", "c1", limit=2)
        assert total == 7


def test_streaming_html_export_transcodes_silk_and_caps_inline(tmp_path: Path) -> None:
    wx_silk = _make_sample_silk(tencent=True)
    vdir = tmp_path / "vault_exp"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        sha_v, _ = store.store_media_bytes(wx_silk, kind="voice", ext="aud", original_name="v1.aud")
        sha_i1, _ = store.store_media_bytes(b"\xff\xd8\xff\xe0" + b"A" * 500, kind="image", ext="jpg", original_name="1.jpg")
        sha_i2, _ = store.store_media_bytes(b"\xff\xd8\xff\xe0" + b"B" * 500, kind="image", ext="jpg", original_name="2.jpg")
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(timestamp=1700000001, msg_type="voice", server_id="s1", media_sha256=sha_v, media_name="v1.aud"),
                MessageInput(timestamp=1700000002, msg_type="image", server_id="s2", media_sha256=sha_i1, media_name="1.jpg"),
                MessageInput(timestamp=1700000003, msg_type="image", server_id="s3", media_sha256=sha_i2, media_name="2.jpg"),
            ],
        )

        # Single-file HTML with SILK->WAV transcoding and tight inline total budget
        bundle = load_export_bundle(
            store,
            ExportOptions(account_id="a1", chat_id="c1", inline_limit_bytes=10 * 1024 * 1024, max_inline_total_bytes=800),
            stream=True,
        )
        assert bundle.total_messages == 3
        html_out = export_html(bundle, tmp_path / "cap.html", self_contained=True)
        html_txt = html_out.read_text(encoding="utf-8")
        assert "超过单文件内嵌总上限" in html_txt

        # Full single-file HTML embeds audio/wav
        bundle_full = load_export_bundle(store, ExportOptions(account_id="a1", chat_id="c1"), stream=True)
        html_full = export_html(bundle_full, tmp_path / "full.html", self_contained=True).read_text(encoding="utf-8")
        assert "data:audio/wav;base64," in html_full

        # HTML ZIP stores transcoded .wav asset
        zip_out = export_html_zip(bundle_full, tmp_path / "out.zip")
        with zipfile.ZipFile(zip_out, "r") as zf:
            names = zf.namelist()
            assert "index.html" in names
            assert any(n.startswith("assets/") and n.endswith(".wav") for n in names)


def test_ios_incremental_import_skips_media_hashing(tmp_path: Path) -> None:
    """Second sync of an unchanged iPhone backup must NOT re-read/hash already-stored media."""
    backup_dir = tmp_path / "ios_bak"
    backup_dir.mkdir()
    acct_hash = "0" * 32
    friend = "wxid_friend1"
    chat_md5 = hashlib.md5(friend.encode("utf-8")).hexdigest().lower()

    # Create Info.plist
    (backup_dir / "Info.plist").write_bytes(plistlib.dumps({"Device Name": "TestPhone"}))

    # Build WCDB_Contact.sqlite & message_1.sqlite & sample image
    raw_files: dict[str, bytes] = {}
    cdb_path = tmp_path / "WCDB_Contact.sqlite"
    cconn = sqlite3.connect(str(cdb_path))
    cconn.execute('CREATE TABLE Friend (userName TEXT, dbContactRemark BLOB, dbContactChatRoom BLOB)')
    cconn.execute('INSERT INTO Friend VALUES (?, NULL, NULL)', (friend,))
    cconn.commit()
    cconn.close()
    raw_files[f"Documents/{acct_hash}/DB/WCDB_Contact.sqlite"] = cdb_path.read_bytes()

    mdb_path = tmp_path / "message_1.sqlite"
    mconn = sqlite3.connect(str(mdb_path))
    mconn.execute(
        f'CREATE TABLE "Chat_{chat_md5}" (MesLocalID INTEGER, MesSvrID INTEGER, CreateTime INTEGER, Message TEXT, Type INTEGER, Des INTEGER)'
    )
    mconn.execute(
        f'INSERT INTO "Chat_{chat_md5}" VALUES (1, 9001, 1700000001, "", 3, 1)'
    )
    mconn.commit()
    mconn.close()
    raw_files[f"Documents/{acct_hash}/DB/message_1.sqlite"] = mdb_path.read_bytes()
    raw_files[f"Documents/{acct_hash}/Img/{chat_md5}/1.pic"] = b"\xff\xd8\xff\xe0" + b"Z" * 1024

    # Write hashed backup layout + Manifest.db
    manifest_db = backup_dir / "Manifest.db"
    mf = sqlite3.connect(str(manifest_db))
    mf.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    for rel, content in raw_files.items():
        fid = hashlib.sha1(f"AppDomain-com.tencent.xin-{rel}".encode("utf-8")).hexdigest()
        sub = backup_dir / fid[:2]
        sub.mkdir(exist_ok=True)
        (sub / fid).write_bytes(content)
        mf.execute("INSERT INTO Files VALUES (?, ?, ?, 1, NULL)", (fid, "AppDomain-com.tencent.xin", rel))
    mf.commit()
    mf.close()

    vdir = tmp_path / "vault_inc"
    with VaultStore(vdir) as store:
        r1 = IosWeChatImporter(backup_dir, store).sync()
        assert r1["new_messages"] == 1
        assert r1["new_media"] == 1

        with patch.object(store, "store_media_file", wraps=store.store_media_file) as spy:
            r2 = IosWeChatImporter(backup_dir, store).sync()
            assert r2["new_messages"] == 0
            assert r2["skipped_messages"] == 1
            assert spy.call_count == 0


def test_filtered_search_completeness_no_premature_truncation(tmp_path: Path) -> None:
    """Filtered search (chat_id / msg_type / blocked AI policy) must not drop hits."""
    vdir = tmp_path / "vault_filtered_search"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        # 580 noise messages in chat_noise containing both "好的" and "合同"
        noise = [
            MessageInput(
                timestamp=1700001000 + i,
                msg_type="text",
                server_id=f"n{i}",
                text_content="好的 合同 详情 请查收",
            )
            for i in range(580)
        ]
        # 20 target messages in chat_target containing "好的" (older timestamps than noise)
        target = [
            MessageInput(
                timestamp=1700000000 + i,
                msg_type="text",
                server_id=f"t{i}",
                text_content="好的 收到",
            )
            for i in range(20)
        ]
        # 5 file messages containing "合同" (older timestamps than text noise)
        files = [
            MessageInput(
                timestamp=1699999000 + i,
                msg_type="file",
                server_id=f"f{i}",
                media_name=f"合同_{i}.pdf",
                text_content=f"合同_{i}.pdf",
            )
            for i in range(5)
        ]
        store.ingest_messages("a1", "chat_noise", noise)
        store.ingest_messages("a1", "chat_target", target)
        store.ingest_messages("a1", "chat_files", files)

        # Single-chat search must return all 20 matching rows
        hits_chat = store.search_messages("好的", chat_id="chat_target", limit=50)
        assert len(hits_chat) == 20
        assert all(h["chat_id"] == "chat_target" for h in hits_chat)

        # Type-filtered search must return all 5 file rows
        hits_file = store.search_messages("合同", msg_type="file", limit=50)
        assert len(hits_file) == 5
        assert all(h["msg_type"] == "file" for h in hits_file)

        # Global search respecting AI blacklist must exclude chat_noise BEFORE LIMIT
        store.set_ai_policy({"blocked_chats": ["chat_noise"]})
        hits_ai = store.search_messages("好的", limit=50, respect_ai_policy=True)
        assert len(hits_ai) == 20
        assert all(h["chat_id"] == "chat_target" for h in hits_ai)


def test_garbled_sender_tail_sanitized_everywhere(tmp_path: Path) -> None:
    """When sender_id is ZSTD garbled, text_content must also be masked even if U+FFFD ratio is low."""
    from liwechat.vault.schema import rebuild_fts_by_rowid

    garbled_sender = "(\ufffd/\ufffd!\x05ze\x03"
    tail_body = "这是一段很长的正常中文内容只有尾巴带一点压缩残留字节\x04\ufffd\ufffd"
    assert "\ufffd" in tail_body
    # Low U+FFFD ratio (< 15%), previously leaked!
    assert is_zstd_garbled_text(tail_body) is False
    assert is_zstd_garbled_text(garbled_sender) is True
    # Garbled sender + clean Chinese prefix before binary control-byte tail preserves readable prefix
    trimmed = sanitize_zstd_text(tail_body, "text", sender_id=garbled_sender)
    assert trimmed is not None
    assert trimmed.startswith("这是一段很长的正常中文内容只有尾巴带一点压缩残留字节")
    assert "\ufffd" not in trimmed
    assert "\x04" not in trimmed
    assert "尾部压缩数据未解压" in trimmed

    vdir = tmp_path / "vault_garbled_sender_tail"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        store.ingest_messages(
            "a1",
            "grp_tail@chatroom",
            [
                MessageInput(
                    timestamp=1700000100,
                    msg_type="text",
                    sender_id=garbled_sender,
                    server_id="gt1",
                    text_content=tail_body,
                )
            ],
        )

        # Conversation preview keeps clean prefix, strips control byte + U+FFFD
        conv = store.get_conversation("a1", "grp_tail@chatroom")
        assert "\ufffd" not in (conv["last_preview"] or "")
        assert "\x04" not in (conv["last_preview"] or "")
        assert "压缩残留" in (conv["last_preview"] or "")

        # list_messages keeps clean prefix, strips tail, masks sender
        msgs, _ = store.list_messages("a1", "grp_tail@chatroom")
        assert "\ufffd" not in (msgs[0]["text_content"] or "")
        assert "\x04" not in (msgs[0]["text_content"] or "")
        assert msgs[0]["sender_name"] == "未知群成员"
        assert "压缩残留" in (msgs[0]["text_content"] or "")

        # search_messages strips tail
        hits = store.search_messages("压缩残留")
        for h in hits:
            assert "\ufffd" not in (h["text_content"] or "")
            assert "\x04" not in (h["text_content"] or "")

        # digest strips tail
        digest = store.get_digest(1700000000, 1700000500)
        assert "\ufffd" not in str(digest)
        assert "\x04" not in str(digest)

        # export_txt strips tail
        bundle = load_export_bundle(
            store, ExportOptions(account_id="a1", chat_id="grp_tail@chatroom"), stream=True
        )
        txt_out = export_txt(bundle, tmp_path / "tail.txt").read_text(encoding="utf-8")
        assert "\ufffd" not in txt_out
        assert "\x04" not in txt_out

        # rebuild_fts_by_rowid skips garbled-sender row
        rep = rebuild_fts_by_rowid(store.conn)
        assert rep["skipped_garbled"] == 1
        assert store.search_messages("压缩残留") == []

    # MCP server strips tail
    mcp = McpServer(vdir)
    res = mcp.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_messages", "arguments": {"chat_id": "grp_tail@chatroom"}},
        }
    )
    assert res is not None
    payload = res["result"]["content"][0]["text"]
    assert "\ufffd" not in payload
    assert "\\u0004" not in payload


def test_group_title_excludes_wxid_and_recovers_chat_md5(tmp_path: Path) -> None:
    from liwechat.vault import ContactInput

    vdir = tmp_path / "vault_titles"
    self_hash = "deadbeef" * 4
    with VaultStore(vdir) as store:
        store.upsert_account("ios_self", "wechat_ios", wxid=self_hash)
        store.upsert_contacts(
            "ios_self",
            [
                ContactInput(username="wxid_alice", nickname="Alice"),
                ContactInput(username="wxid_bob", nickname="Bob"),
                ContactInput(username="wxid_unknown1", nickname=None),
                ContactInput(username="grp_mixed@chatroom", nickname="Alice、wxid_unknown1", is_group=True),
            ],
        )
        # Group with wxid_-polluted title + resolved Alice/Bob + unresolved wxid_unknown1
        store.ingest_messages(
            "ios_self",
            "grp_mixed@chatroom",
            [
                MessageInput(timestamp=1700000001, msg_type="text", sender_id="wxid_alice", server_id="m1", text_content="hi"),
                MessageInput(timestamp=1700000002, msg_type="text", sender_id="wxid_bob", server_id="m2", text_content="yo"),
                MessageInput(timestamp=1700000003, msg_type="text", sender_id="wxid_unknown1", server_id="m3", text_content="hey"),
            ],
        )
        # Group where ALL senders are unresolved wxid_
        store.ingest_messages(
            "ios_self",
            "grp_wxid_only@chatroom",
            [
                MessageInput(timestamp=1700000010, msg_type="text", sender_id="wxid_u1", server_id="u1", text_content="a"),
                MessageInput(timestamp=1700000011, msg_type="text", sender_id="wxid_u2", server_id="u2", text_content="b"),
            ],
        )
        # Private Chat_<md5> with system add-friend message
        store.ingest_messages(
            "ios_self",
            "Chat_1234567890abcdef1234567890abcdef",
            [
                MessageInput(
                    timestamp=1700000020,
                    msg_type="system",
                    sender_id="Chat_1234567890abcdef1234567890abcdef",
                    server_id="s1",
                    text_content="你已添加了小王-客服，现在可以开始聊天了。",
                )
            ],
        )
        # Private Chat_<self_hash>
        store.ingest_messages(
            "ios_self",
            f"Chat_{self_hash}",
            [
                MessageInput(timestamp=1700000030, msg_type="text", sender_id="ios_self", is_self=True, server_id="self1", text_content="备忘")
            ],
        )

        renamed = store.refresh_unnamed_group_titles("ios_self")
        assert renamed == 4

        g_mixed = store.get_conversation("ios_self", "grp_mixed@chatroom")
        assert "Alice" in g_mixed["title"] and "Bob" in g_mixed["title"]
        assert "wxid_" not in g_mixed["title"]

        g_only = store.get_conversation("ios_self", "grp_wxid_only@chatroom")
        assert g_only["title"] == "未命名群聊 (2人)"
        assert "wxid_" not in g_only["title"]

        c_md5 = store.get_conversation("ios_self", "Chat_1234567890abcdef1234567890abcdef")
        assert c_md5["title"] == "小王-客服"

        c_self = store.get_conversation("ios_self", f"Chat_{self_hash}")
        assert c_self["title"] == "自己（微信笔记）"


def test_search_cross_join_path_for_account_type_and_time(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_cross_join"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        store.upsert_account("a2", "wechat_ios")
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(timestamp=1700000010, msg_type="text", server_id="1", text_content="快递 到了"),
                MessageInput(timestamp=1700000100, msg_type="file", server_id="2", text_content="合同.pdf", media_name="合同.pdf"),
            ],
        )
        store.ingest_messages(
            "a2",
            "c2",
            [MessageInput(timestamp=1700000200, msg_type="text", server_id="3", text_content="快递 签收")],
        )

        # Account filter
        r_acc = store.search_messages("快递", account_id="a1")
        assert len(r_acc) == 1 and r_acc[0]["account_id"] == "a1"

        # msg_type filter
        r_type = store.search_messages("合同", msg_type="file")
        assert len(r_type) == 1 and r_type[0]["msg_type"] == "file"

        # Time filter
        r_ts = store.search_messages("快递", start_ts=1700000150)
        assert len(r_ts) == 1 and r_ts[0]["account_id"] == "a2"

        # Verify SQLite drives from messages_fts using CROSS JOIN
        plan = store.conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT m.id
              FROM messages_fts
              CROSS JOIN messages m ON m.id = messages_fts.rowid
             WHERE messages_fts MATCH ? AND m.msg_type = ? AND m.is_deleted = 0
             ORDER BY m.timestamp DESC, m.id DESC
             LIMIT 50
            """,
            ('"快递"', "text"),
        ).fetchall()
        plan_text = " ".join(str(tuple(r)) for r in plan)
        assert "messages_fts" in plan_text
        assert plan_text.index("messages_fts") < plan_text.index("INTEGER PRIMARY KEY")


def test_delete_last_message_zeroes_conversation_summary(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_del_last"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        sha, _ = store.store_media_bytes(b"abc", kind="file", ext="txt", original_name="a.txt")
        store.ingest_messages(
            "a1",
            "c_only",
            [MessageInput(timestamp=1700000000, msg_type="file", server_id="s1", text_content="最后一条", media_sha256=sha)],
        )
        store.toggle_conversation_flag("a1", "c_only", pinned=True)
        store.assign_tag("重要", "conversation", "a1:c_only")

        msgs, total = store.list_messages("a1", "c_only")
        assert total == 1
        assert store.set_message_deleted(msgs[0]["id"], True) is True

        conv = store.get_conversation("a1", "c_only")
        assert conv is not None
        assert conv["msg_count"] == 0
        assert conv["media_count"] == 0
        assert conv["first_ts"] is None
        assert conv["last_ts"] is None
        assert conv["last_preview"] == ""
        # Pinned and tag metadata preserved
        assert conv["pinned"] == 1
        assert [t["name"] for t in conv["tags"]] == ["重要"]


def test_list_media_sort_size_skips_deleted_largest_asset(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_media_del"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        sha_big, _ = store.store_media_bytes(b"A" * 5000, kind="file", ext="bin", original_name="big.bin")
        sha_mid, _ = store.store_media_bytes(b"B" * 3000, kind="file", ext="bin", original_name="mid.bin")
        sha_sml, _ = store.store_media_bytes(b"C" * 1000, kind="file", ext="bin", original_name="sml.bin")
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(timestamp=1700000001, msg_type="file", server_id="m1", media_sha256=sha_big, media_name="big.bin"),
                MessageInput(timestamp=1700000002, msg_type="file", server_id="m2", media_sha256=sha_mid, media_name="mid.bin"),
                MessageInput(timestamp=1700000003, msg_type="file", server_id="m3", media_sha256=sha_sml, media_name="sml.bin"),
            ],
        )
        msgs, _ = store.list_messages("a1", "c1")
        big_msg_id = next(m["id"] for m in msgs if m["media_sha256"] == sha_big)
        assert store.set_message_deleted(big_msg_id, True) is True

        top1 = store.list_media(sort="size", limit=1)
        assert len(top1) == 1
        assert top1[0]["sha256"] == sha_mid

        # Cursor next page returns smallest remaining file
        page2 = store.list_media(
            sort="size",
            limit=1,
            before_size=top1[0]["size_bytes"],
            before_sha=top1[0]["sha256"],
        )
        assert len(page2) == 1
        assert page2[0]["sha256"] == sha_sml


def test_upsert_contacts_updates_existing_conversation_titles(tmp_path: Path) -> None:
    from liwechat.vault import ContactInput

    vdir = tmp_path / "vault_contact_rename"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        store.ingest_messages(
            "a1",
            "wxid_alice",
            [MessageInput(timestamp=1700000001, msg_type="text", server_id="1", text_content="hello")],
        )
        assert store.get_conversation("a1", "wxid_alice")["title"] == "wxid_alice"

        store.upsert_contacts("a1", [ContactInput(username="wxid_alice", nickname="爱丽丝")])
        assert store.get_conversation("a1", "wxid_alice")["title"] == "爱丽丝"

        store.upsert_contacts("a1", [ContactInput(username="wxid_alice", remark="Alice 备注")])
        assert store.get_conversation("a1", "wxid_alice")["title"] == "Alice 备注"

        # Empty contact metadata must not wipe existing title
        store.upsert_contacts("a1", [ContactInput(username="wxid_alice")])
        assert store.get_conversation("a1", "wxid_alice")["title"] == "Alice 备注"


def test_real_cooperative_cancellation_across_jobs(tmp_path: Path) -> None:
    from liwechat.jobs import JobCancelledError
    from liwechat.vault.schema import rebuild_fts_by_rowid

    vdir = tmp_path / "vault_cancel"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        pre_cancelled = threading.Event()
        pre_cancelled.set()

        with pytest.raises(JobCancelledError):
            rebuild_fts_by_rowid(store.conn, cancel_event=pre_cancelled)
        with pytest.raises(JobCancelledError):
            store.vacuum_database(cancel_event=pre_cancelled)
        with pytest.raises(JobCancelledError):
            store.backfill_thumbnail_status(cancel_event=pre_cancelled)

    # JobManager marks cancelled ONLY when runner cooperatively cancels
    mgr = JobManager()
    ev_started = threading.Event()

    def _ignore_cancel_runner(update_progress, cancel_event):
        ev_started.set()
        time.sleep(0.08)
        return {"ok": True}

    job = mgr.start(kind="uncancellable", title="完成任务", runner=_ignore_cancel_runner)
    assert ev_started.wait(timeout=2.0)
    mgr.cancel(job["id"])
    for _ in range(50):
        if mgr.snapshot()["active"] is None:
            break
        time.sleep(0.02)
    assert mgr.snapshot()["recent"][0]["status"] == "ok"


def test_zip_import_security_guards(tmp_path: Path) -> None:
    import stat as _stat
    from liwechat.connectors.archive_import import import_liwechat_archive

    vdir = tmp_path / "vault_zip_sec"
    with VaultStore(vdir) as store:
        # 1. Symlink entry
        sym_zip = tmp_path / "symlink.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            zi = zipfile.ZipInfo("evil_link")
            zi.external_attr = (_stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with pytest.raises(ValueError, match="symlink"):
            import_liwechat_archive(sym_zip, store)

        # 2. Path traversal entry
        trav_zip = tmp_path / "trav.zip"
        with zipfile.ZipFile(trav_zip, "w") as zf:
            zf.writestr("../escape.txt", "boom")
        with pytest.raises(ValueError, match="traversal"):
            import_liwechat_archive(trav_zip, store)

        # 3. Exceed max_files
        many_zip = tmp_path / "many.zip"
        with zipfile.ZipFile(many_zip, "w") as zf:
            for i in range(5):
                zf.writestr(f"f{i}.txt", "x")
        with pytest.raises(ValueError, match="too many entries"):
            import_liwechat_archive(many_zip, store, max_files=3)

        # 4. Exceed max_file_bytes / max_total_bytes
        big_zip = tmp_path / "big.zip"
        with zipfile.ZipFile(big_zip, "w") as zf:
            zf.writestr("big.txt", "A" * 2048)
        with pytest.raises(ValueError, match="exceeds max allowed size"):
            import_liwechat_archive(big_zip, store, max_file_bytes=512)
        with pytest.raises(ValueError, match="total declared size"):
            import_liwechat_archive(big_zip, store, max_total_bytes=1024)


def test_auth_session_cookie_exchange(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_auth_sess"
    token = "frag-secret-xyz"
    app = create_app(vdir, access_token=token, allowed_hosts=["testserver", "127.0.0.1", "localhost"])
    client = TestClient(app)

    assert client.get("/api/stats").status_code == 401
    assert client.post("/api/auth/session", headers={"X-LiWeChat-Token": "wrong"}).status_code == 401

    ok = client.post("/api/auth/session", headers={"X-LiWeChat-Token": token})
    assert ok.status_code == 200
    assert "liwechat_token" in ok.cookies
    assert client.get("/api/stats").status_code == 200


def test_rebuild_fts_cancel_midway_preserves_old_index(tmp_path: Path) -> None:
    from liwechat.jobs import JobCancelledError
    from liwechat.vault.schema import rebuild_fts_by_rowid

    vdir = tmp_path / "vault_fts_atomic"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        words = ["alpha", "bravo", "charlie", "delta", "echo"]
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(
                    timestamp=1700000000 + i,
                    msg_type="text",
                    server_id=f"w{i}",
                    text_content=f"测试词 {w}",
                )
                for i, w in enumerate(words)
            ],
        )
        assert [len(store.search_messages(w)) for w in words] == [1, 1, 1, 1, 1]

        ev = threading.Event()

        def _cancel_after_first_chunk(**_kwargs):
            ev.set()

        with pytest.raises(JobCancelledError):
            rebuild_fts_by_rowid(
                store.conn,
                chunk_size=2,
                progress_cb=_cancel_after_first_chunk,
                cancel_event=ev,
            )

        # Temp table must be cleaned up and ALL 5 original searches must still succeed!
        leftover = store.conn.execute(
            "SELECT name FROM sqlite_master WHERE name = 'messages_fts_new'"
        ).fetchall()
        assert leftover == []
        assert [len(store.search_messages(w)) for w in words] == [1, 1, 1, 1, 1]

        # Completing rebuild without cancel swaps cleanly and preserves all 5 hits
        res = rebuild_fts_by_rowid(store.conn, chunk_size=2)
        assert res["indexed"] == 5
        assert [len(store.search_messages(w)) for w in words] == [1, 1, 1, 1, 1]


def test_filtered_search_probe_and_fallback_consistency(tmp_path: Path) -> None:
    vdir = tmp_path / "vault_probe_fb"
    with VaultStore(vdir) as store:
        store.upsert_account("a1", "wechat_ios")
        store.upsert_account("a2", "wechat_ios")
        msgs_a1 = [
            MessageInput(
                timestamp=1700000000 + i * 10,
                msg_type="file" if i % 5 == 0 else "text",
                server_id=f"a1_{i}",
                text_content="好的 收到 合同" if i % 2 == 0 else "好的 明白",
                media_name=f"合同_{i}.pdf" if i % 5 == 0 else None,
            )
            for i in range(40)
        ]
        msgs_a2 = [
            MessageInput(
                timestamp=1700000005 + i * 10,
                msg_type="text",
                server_id=f"a2_{i}",
                text_content="好的 谢谢",
            )
            for i in range(20)
        ]
        msgs_link = [
            MessageInput(timestamp=1700000500, msg_type="link", server_id="lk1", text_content="好的 链接文章"),
            MessageInput(timestamp=1700000510, msg_type="app", server_id="ap1", text_content="好的 未解析卡片"),
            MessageInput(timestamp=1700000520, msg_type="voice", server_id="vc1", text_content="好的 语音转写"),
            MessageInput(timestamp=1700000530, msg_type="system", server_id="sy1", text_content="好的 系统通知"),
        ]
        store.ingest_messages("a1", "c1", msgs_a1)
        store.ingest_messages("a2", "c2", msgs_a2)
        store.ingest_messages("a1", "c3", msgs_link)

        # Verify query plans:
        # 1) Pass 1 probe for common filters (account_id / text / time)
        plan_text_probe = " ".join(
            str(tuple(r))
            for r in store.conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT m.id FROM messages m
                 WHERE m.is_deleted = 0 AND +m.account_id = ? AND +m.msg_type = ?
                   AND EXISTS (SELECT 1 FROM messages_fts WHERE messages_fts.rowid = m.id AND messages_fts MATCH ?)
                 ORDER BY m.timestamp DESC, m.id DESC LIMIT 80
                """,
                ("a1", "text", '"好的"'),
            ).fetchall()
        )
        assert "idx_messages_timestamp" in plan_text_probe
        assert "idx_messages_type" not in plan_text_probe
        assert "idx_messages_chat_ts" not in plan_text_probe
        assert ":=M3" in plan_text_probe

        # 2) Non-text msg_type drives directly from idx_messages_type + IN FTS subquery (no timeout needed)
        plan_type_in = " ".join(
            str(tuple(r))
            for r in store.conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT m.id FROM messages m
                 WHERE m.is_deleted = 0 AND +m.account_id = ? AND m.msg_type = ?
                   AND m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)
                 ORDER BY m.timestamp DESC, m.id DESC LIMIT 80
                """,
                ("a1", "file", '"好的"'),
            ).fetchall()
        )
        assert "idx_messages_type" in plan_type_in
        assert "idx_messages_chat_ts" not in plan_type_in
        assert "SUBQUERY" in plan_type_in

        # "link" filter matches both parsed `link` and unparsed iOS `app` rows
        r_link = store.search_messages("好的", msg_type="link", limit=80)
        assert {r["msg_type"] for r in r_link} == {"link", "app"}
        assert len(r_link) == 2

        # Direct non-text types return complete exact matches
        assert len(store.search_messages("好的", msg_type="voice", limit=80)) == 1
        assert len(store.search_messages("好的", msg_type="system", limit=80)) == 1
        assert len(store.search_messages("合同", msg_type="file", limit=80)) == 8

        # Pass 1 (probe) and Pass 2 (forced fallback) must return identical IDs and exact order
        cases = [
            dict(query="好的", account_id="a1"),
            dict(query="好的", msg_type="text"),
            dict(query="好的", start_ts=1700000150),
        ]
        for kw in cases:
            r_probe = store.search_messages(**kw, limit=80, _probe_budget_s=0.50)
            r_fallback = store.search_messages(**kw, limit=80, _probe_budget_s=0.0)
            assert [r["id"] for r in r_probe] == [r["id"] for r in r_fallback]
            assert len(r_probe) > 0


def test_repair_ios_zstd_matches_multiple_server_id_zero_rows(tmp_path: Path) -> None:
    """Multiple local recall/system messages with server_id='0' must match via (local_id, timestamp)."""
    import zstandard as zstd
    from liwechat.connectors.ios_backup import repair_ios_zstd_messages
    from liwechat.media.ios_zstd import BUNDLED_IOS_DICT_PATH

    dict_bytes = BUNDLED_IOS_DICT_PATH.read_bytes()
    dict_path = tmp_path / "dict.zdict"
    dict_path.write_bytes(dict_bytes)
    comp = zstd.ZstdCompressor(dict_data=zstd.ZstdCompressionDict(dict_bytes))

    acct_hash = "1" * 32
    friend = "wxid_zero_test"
    chat_md5 = hashlib.md5(friend.encode("utf-8")).hexdigest().lower()

    backup_dir = tmp_path / "ios_bak_zero"
    backup_dir.mkdir()
    (backup_dir / "Info.plist").write_bytes(plistlib.dumps({"Device Name": "TestPhone"}))

    cdb = tmp_path / "WCDB_Contact.sqlite"
    cc = sqlite3.connect(str(cdb))
    cc.execute("CREATE TABLE Friend (userName TEXT, dbContactRemark BLOB, dbContactChatRoom BLOB)")
    cc.execute("INSERT INTO Friend VALUES (?, NULL, NULL)", (friend,))
    cc.commit()
    cc.close()

    z1 = comp.compress('<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["甲" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>'.encode())
    z2 = comp.compress("系统通知第一条".encode())
    z3 = comp.compress("系统通知第二条".encode())

    mdb = tmp_path / "message_1.sqlite"
    mc = sqlite3.connect(str(mdb))
    mc.execute(
        f'CREATE TABLE "Chat_{chat_md5}" (MesLocalID INTEGER, MesSvrID INTEGER, CreateTime INTEGER, Message BLOB, Type INTEGER, Des INTEGER)'
    )
    mc.executemany(
        f'INSERT INTO "Chat_{chat_md5}" VALUES (?, 0, ?, ?, ?, 1)',
        [
            (10, 1700000010, z1, 10002),
            (11, 1700000011, z2, 10000),
            (12, 1700000012, z3, 10000),
        ],
    )
    mc.commit()
    mc.close()

    raw_files = {
        f"Documents/{acct_hash}/DB/WCDB_Contact.sqlite": cdb.read_bytes(),
        f"Documents/{acct_hash}/DB/message_1.sqlite": mdb.read_bytes(),
    }
    mf = sqlite3.connect(str(backup_dir / "Manifest.db"))
    mf.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    for rel, content in raw_files.items():
        fid = hashlib.sha1(f"AppDomain-com.tencent.xin-{rel}".encode("utf-8")).hexdigest()
        sub = backup_dir / fid[:2]
        sub.mkdir(exist_ok=True)
        (sub / fid).write_bytes(content)
        mf.execute("INSERT INTO Files VALUES (?, ?, ?, 1, NULL)", (fid, "AppDomain-com.tencent.xin", rel))
    mf.commit()
    mf.close()

    vdir = tmp_path / "vault_zero"
    with VaultStore(vdir) as store:
        acc_id = f"ios_{acct_hash[:12]}"
        store.upsert_account(acc_id, "wechat_ios", wxid=acct_hash)
        garbled = "(\ufffd/\ufffd!\x05}U\x03"
        store.ingest_messages(
            acc_id,
            friend,
            [
                MessageInput(timestamp=1700000010, msg_type="recall", sender_id=friend, server_id="0", local_id=10, text_content=garbled),
                MessageInput(timestamp=1700000011, msg_type="system", sender_id=friend, server_id="0", local_id=11, text_content=garbled),
                MessageInput(timestamp=1700000012, msg_type="system", sender_id=friend, server_id="0", local_id=12, text_content=garbled),
            ],
        )

        res = repair_ios_zstd_messages(store, backup_dir, dict_path=dict_path)
        assert res["repaired_messages"] == 3

        msgs, _ = store.list_messages(acc_id, friend)
        texts = [m["text_content"] for m in msgs]
        assert texts == ['"甲" 撤回了一条消息', "系统通知第一条", "系统通知第二条"]



def test_refresh_conversation_keeps_synthesized_titles(tmp_path: Path) -> None:
    """Regression: repair/backfill refreshed conversations and reset synthesized titles to raw ids."""
    from liwechat.vault import ContactInput

    vdir = tmp_path / "vault_title_keep"
    with VaultStore(vdir) as store:
        store.upsert_account("ios_self", "wechat_ios", wxid="deadbeef" * 4)
        store.upsert_contacts(
            "ios_self",
            [
                ContactInput(username="wxid_alice", nickname="Alice"),
                ContactInput(username="wxid_bob", nickname="Bob"),
                ContactInput(username="grp_polluted@chatroom", nickname="Alice、wxid_x", is_group=True),
            ],
        )
        md5_chat = "Chat_1234567890abcdef1234567890abcdef"
        for cid in ("grp_noname@chatroom", "grp_polluted@chatroom"):
            store.ingest_messages(
                "ios_self",
                cid,
                [
                    MessageInput(timestamp=1700000001, msg_type="text", sender_id="wxid_alice", server_id=f"{cid}1", text_content="hi"),
                    MessageInput(timestamp=1700000002, msg_type="text", sender_id="wxid_bob", server_id=f"{cid}2", text_content="yo"),
                ],
            )
        store.ingest_messages(
            "ios_self",
            md5_chat,
            [
                MessageInput(
                    timestamp=1700000020,
                    msg_type="system",
                    sender_id=md5_chat,
                    server_id="s1",
                    text_content="你已添加了小王-客服，现在可以开始聊天了。",
                )
            ],
        )
        assert store.refresh_unnamed_group_titles("ios_self") == 3
        before = {
            cid: store.get_conversation("ios_self", cid)["title"]
            for cid in ("grp_noname@chatroom", "grp_polluted@chatroom", md5_chat)
        }
        assert before[md5_chat] == "小王-客服"
        assert all(t != cid and "wxid_" not in t for cid, t in before.items())

        # What repair_ios_zstd_messages / backfill_ios_opendata_files do for affected chats.
        for cid in before:
            store._refresh_conversation("ios_self", cid)
        store.conn.commit()
        after = {cid: store.get_conversation("ios_self", cid)["title"] for cid in before}
        assert after == before

        # A clean contact name still wins over a synthesized title.
        store.upsert_contacts(
            "ios_self", [ContactInput(username="grp_noname@chatroom", nickname="家庭群", is_group=True)]
        )
        store._refresh_conversation("ios_self", "grp_noname@chatroom")
        assert store.get_conversation("ios_self", "grp_noname@chatroom")["title"] == "家庭群"

        # New conversations without any name still start with the raw id.
        store.ingest_messages(
            "ios_self",
            "grp_new@chatroom",
            [MessageInput(timestamp=1700000100, msg_type="text", sender_id="wxid_zed", server_id="n1", text_content="x")],
        )
        assert store.get_conversation("ios_self", "grp_new@chatroom")["title"] == "grp_new@chatroom"
