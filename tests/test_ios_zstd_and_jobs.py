"""Tests for iOS WeChat ZSTD dictionary extraction/repair, APFS clonefile, WAL read concurrency, and JobManager."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import zipfile
from pathlib import Path

import zstandard as zstd
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from fastapi.testclient import TestClient

from liwechat.connectors.ios_backup import (
    IosWeChatImporter,
    backfill_ios_opendata_files,
    repair_ios_zstd_messages,
)
from liwechat.media.ios_zstd import (
    IosZstdDecoder,
    decode_ios_zstd_dict_bytes,
    extract_ios_zstd_dict_from_file,
    install_ios_zstd_dict,
)
from liwechat.server import create_app
from liwechat.vault import VaultStore


def _train_sample_dict() -> bytes:
    samples = [
        (
            f"<msg><appmsg><title>季度财务报告_{i}.pdf</title><type>6</type>"
            f"<appattach><fileext>pdf</fileext><totallen>12345</totallen></appattach></appmsg></msg>"
        ).encode("utf-8")
        for i in range(60)
    ] + [
        f"今天下午三点开会讨论项目进度和预算审批方案，请提前准备好资料。编号{i}".encode("utf-8")
        for i in range(60)
    ]
    return zstd.train_dictionary(8192, samples, dict_id=5).as_bytes()


def _wrap_encrypted_msg_dict(raw_dict: bytes) -> bytes:
    frame = zstd.ZstdCompressor().compress(raw_dict)
    key = hashlib.md5(b"WCKey").hexdigest().encode("ascii")
    iv = b"\x00" * 16
    return AES.new(key, AES.MODE_CBC, iv).encrypt(pad(frame, 16))


def _build_zstd_ios_backup(root: Path, raw_dict: bytes) -> Path:
    acct_hash = "0123456789abcdef0123456789abcdef"
    db_dir = root / "Documents" / acct_hash / "DB"
    db_dir.mkdir(parents=True)

    # Contacts DB
    cconn = sqlite3.connect(str(db_dir / "WCDB_Contact.sqlite"))
    cconn.execute("CREATE TABLE Friend (userName TEXT, dbContactRemark BLOB)")
    cconn.execute("INSERT INTO Friend VALUES ('wxid_zstd_friend', NULL)")
    cconn.commit()
    cconn.close()

    cctx = zstd.ZstdCompressor(dict_data=zstd.ZstdCompressionDict(raw_dict))
    text_plain = "这是一条被 iOS 微信字典压缩的超长中文消息，请完整解压恢复！"
    appmsg_plain = (
        "<msg><appmsg><title>2026合作协议.pdf</title><type>6</type>"
        "<appattach><fileext>pdf</fileext><totallen>9999</totallen></appattach></appmsg></msg>"
    )
    text_blob = cctx.compress(text_plain.encode("utf-8"))
    appmsg_blob = cctx.compress(appmsg_plain.encode("utf-8"))

    chat_md5 = hashlib.md5(b"wxid_zstd_friend").hexdigest()
    mconn = sqlite3.connect(str(db_dir / "message_1.sqlite"))
    mconn.execute(
        f"""
        CREATE TABLE Chat_{chat_md5} (
            MesLocalID INTEGER,
            MesSvrID INTEGER,
            CreateTime INTEGER,
            Message BLOB,
            Type INTEGER,
            Des INTEGER
        )
        """
    )
    mconn.execute(f"INSERT INTO Chat_{chat_md5} VALUES (1, 1001, 1700000001, ?, 1, 1)", (text_blob,))
    mconn.execute(f"INSERT INTO Chat_{chat_md5} VALUES (2, 1002, 1700000002, ?, 49, 1)", (appmsg_blob,))
    mconn.execute(f"INSERT INTO Chat_{chat_md5} VALUES (3, 1003, 1700000003, '普通明文消息', 1, 0)")
    mconn.commit()
    mconn.close()
    return root


def test_msg_dict_decrypt_and_ipa_extract(tmp_path: Path) -> None:
    raw_dict = _train_sample_dict()
    enc = _wrap_encrypted_msg_dict(raw_dict)
    assert decode_ios_zstd_dict_bytes(enc) == raw_dict

    enc_file = tmp_path / "MsgDict.zstd"
    enc_file.write_bytes(enc)
    assert extract_ios_zstd_dict_from_file(enc_file) == raw_dict

    ipa = tmp_path / "WeChat.ipa"
    with zipfile.ZipFile(ipa, "w") as zf:
        zf.writestr("Payload/WeChat.app/MsgDict.zstd", enc)
    assert extract_ios_zstd_dict_from_file(ipa) == raw_dict

    saved = tmp_path / "installed_dict.zstd"
    info = install_ios_zstd_dict(ipa, dest_path=saved)
    assert info["installed"] is True
    assert info["dict_id"] == 5
    assert saved.read_bytes() == raw_dict


def test_ios_zstd_import_and_repair_including_legacy_garbled(tmp_path: Path) -> None:
    raw_dict = _train_sample_dict()
    dict_file = tmp_path / "ios_msg_dict.zstd"
    dict_file.write_bytes(raw_dict)
    backup_dir = _build_zstd_ios_backup(tmp_path / "ios_backup", raw_dict)
    vault_dir = tmp_path / "vault"

    # 1. Import WITHOUT dictionary -> clean placeholder, zero binary garbage
    with VaultStore(vault_dir) as store:
        res = IosWeChatImporter(backup_dir, store, dict_path=tmp_path / "missing.zstd").sync()
        assert res["new_messages"] == 3
        assert res["zstd_dict_loaded"] is False
        rows, _ = store.list_messages(res["account_id"], "wxid_zstd_friend")
        by_svr = {r["server_id"]: r for r in rows}
        assert "待解压 · MsgDict.zstd" in by_svr["1001"]["text_content"]
        assert by_svr["1001"]["extra"]["zstd_compressed"] is True
        assert by_svr["1003"]["text_content"] == "普通明文消息"

        # Simulate legacy garbled row like an already-imported DB
        garbled = b"\x28\xb5\x2f\xfd\x61\x05".decode("utf-8", errors="replace")
        store.conn.execute(
            "UPDATE messages SET text_content = ?, extra_json = NULL WHERE server_id = '1002'",
            (garbled,),
        )
        store.conn.commit()

        # 2. Repair with installed dictionary -> restores both placeholder & legacy garbled rows + FTS5
        rep = repair_ios_zstd_messages(store, backup_dir, dict_path=dict_file)
        assert rep["repaired_messages"] == 2

        rows_after, _ = store.list_messages(res["account_id"], "wxid_zstd_friend")
        by_svr_after = {r["server_id"]: r for r in rows_after}
        assert "被 iOS 微信字典压缩的超长中文消息" in by_svr_after["1001"]["text_content"]
        assert by_svr_after["1002"]["msg_type"] == "file"
        assert by_svr_after["1002"]["media_name"] == "2026合作协议.pdf"
        assert len(store.search_messages("超长中文消息")) == 1
        assert len(store.search_messages("2026合作协议")) == 1


def test_ios_zstd_decoder_plain_and_missing_dict() -> None:
    dec = IosZstdDecoder(dict_path=Path("/nonexistent/dict.zstd"))
    txt, meta = dec.decode_message_content(zstd.ZstdCompressor().compress("无字典压缩".encode("utf-8")))
    assert txt == "无字典压缩"
    assert meta == {}


def test_media_cas_put_file_clone_and_dedup(tmp_path: Path) -> None:
    vault_dir = tmp_path / "cas_vault"
    src = tmp_path / "sample.bin"
    src.write_bytes(b"hello apfs clonefile " * 100)
    with VaultStore(vault_dir) as store:
        sha1, rel1, sz1, new1 = store.cas.put_file(src, ext="bin")
        sha2, rel2, sz2, new2 = store.cas.put_file(src, ext="bin")
        assert sha1 == sha2 and rel1 == rel2 and sz1 == sz2
        assert new1 is True and new2 is False
        assert store.cas.resolve(rel1).read_bytes() == src.read_bytes()


def test_vault_read_during_active_write_no_lock(tmp_path: Path) -> None:
    vault_dir = tmp_path / "wal_vault"
    with VaultStore(vault_dir, ensure_schema=True) as writer:
        writer.upsert_account("acc1", "wechat_ios")
        writer.conn.execute("BEGIN IMMEDIATE")
        writer.conn.execute(
            "INSERT INTO contacts(account_id, username, nickname, is_group, updated_at) VALUES ('acc1', 'u1', 'n1', 0, 1)"
        )
        # Concurrent reader with ensure_schema=False must NOT hit 'database is locked'
        with VaultStore(vault_dir, ensure_schema=False) as reader:
            assert reader.get_stats().accounts == 1
        writer.conn.commit()


def test_async_ios_import_job_api(tmp_path: Path) -> None:
    raw_dict = _train_sample_dict()
    backup_dir = _build_zstd_ios_backup(tmp_path / "api_ios_backup", raw_dict)
    vault_dir = tmp_path / "api_jobs_vault"
    client = TestClient(create_app(vault_dir), base_url="http://127.0.0.1")

    start = client.post("/api/backups/import-ios-async", json={"path": str(backup_dir)})
    assert start.status_code == 200, start.text
    job_id = start.json()["id"]

    finished = None
    for _ in range(50):
        snap = client.get("/api/jobs").json()
        found = next((j for j in snap["recent"] if j["id"] == job_id), None)
        if found:
            finished = found
            break
        time.sleep(0.1)

    assert finished is not None
    assert finished["status"] == "ok", finished
    assert finished["percent"] == 100
    assert finished["result"]["new_messages"] == 3

    dict_st = client.get("/api/system/ios-zstd-dict").json()
    assert dict_st["corrupted_count"] == 2


def test_ios_opendata_file_import_without_dict_and_backfill(tmp_path: Path) -> None:
    raw_dict = _train_sample_dict()
    backup_dir = _build_zstd_ios_backup(tmp_path / "od_backup", raw_dict)
    acct_hash = "0123456789abcdef0123456789abcdef"
    chat_md5 = hashlib.md5(b"wxid_zstd_friend").hexdigest()
    # Add OpenData/<chat_md5>/<local_id=2>/合同.pdf matching the ZSTD-compressed Type=49 message
    pdf_path = backup_dir / "Documents" / acct_hash / "OpenData" / chat_md5 / "2" / "合同.pdf"
    pdf_path.parent.mkdir(parents=True)
    pdf_path.write_bytes(b"%PDF-1.4 fake contract bytes")

    # 1. Fresh import WITHOUT MsgDict.zstd still imports the OpenData file!
    vault1 = tmp_path / "v1"
    with VaultStore(vault1) as store:
        res = IosWeChatImporter(backup_dir, store, dict_path=tmp_path / "missing.zstd").sync()
        rows, _ = store.list_messages(res["account_id"], "wxid_zstd_friend")
        by_svr = {r["server_id"]: r for r in rows}
        assert by_svr["1002"]["msg_type"] == "file"
        assert by_svr["1002"]["media_name"] == "合同.pdf"
        assert by_svr["1002"]["media_status"] == "stored"
        files = store.list_media(kind="file")
        assert len(files) == 1 and files[0]["media_name"] == "合同.pdf"

    # 2. Simulate legacy Vault where local_id=2 was imported as 'app' with NULL media_sha256,
    #    then run backfill_ios_opendata_files + async API endpoint.
    vault2 = tmp_path / "v2"
    with VaultStore(vault2) as store:
        res = IosWeChatImporter(backup_dir, store, dict_path=tmp_path / "missing.zstd").sync()
        store.conn.execute(
            "UPDATE messages SET msg_type = 'app', media_sha256 = NULL, media_name = NULL, media_status = 'none', text_content = '[压缩消息 · 待解压 · MsgDict.zstd]' WHERE server_id = '1002'"
        )
        store.conn.commit()
        assert len(store.list_media(kind="file")) == 0

        bf = backfill_ios_opendata_files(store, backup_dir)
        assert bf["attached_messages"] == 1
        assert bf["new_files"] == 0  # CAS blob already existed -> deduplicated cleanly
        assert len(store.list_media(kind="file")) == 1
        assert len(store.search_messages("合同")) == 1

    # Also verify POST /api/backups/backfill-ios-files endpoint runs cleanly
    client = TestClient(create_app(vault2), base_url="http://127.0.0.1")
    job_resp = client.post("/api/backups/backfill-ios-files", json={"backup_path": str(backup_dir)})
    assert job_resp.status_code == 200
    job_id = job_resp.json()["id"]
    for _ in range(50):
        snap = client.get("/api/jobs").json()
        done = next((j for j in snap["recent"] if j["id"] == job_id), None)
        if done:
            assert done["status"] == "ok"
            break
        time.sleep(0.05)


def test_fts_rowid_schema_rebuild_thumbnail_upgrade_and_group_titles(tmp_path: Path) -> None:
    from liwechat.platform.env_check import _find_suggested_backup_dirs
    from liwechat.vault.schema import fts_uses_rowid, rebuild_fts_by_rowid
    from liwechat.vault import ContactInput, MessageInput

    # test_backup must never appear in suggested backup dirs
    assert all("test_backup" not in d for d in _find_suggested_backup_dirs())

    vault_dir = tmp_path / "rowid_vault"
    with VaultStore(vault_dir) as store:
        assert fts_uses_rowid(store.conn) is True
        cols = {r[1] for r in store.conn.execute("PRAGMA table_info(messages_fts)").fetchall()}
        assert "message_id" not in cols
        assert "raw_text" not in cols

        store.upsert_account("acc1", "wechat_ios")
        store.upsert_contacts(
            "acc1",
            [
                ContactInput(username="wxid_a", nickname="张三"),
                ContactInput(username="wxid_b", nickname="李四"),
            ],
        )
        thumb_sha, _ = store.store_media_bytes(b"thumb", kind="image", ext="jpg", original_name="t.jpg")
        full_sha, _ = store.store_media_bytes(b"full-resolution-image", kind="image", ext="jpg", original_name="f.jpg")

        # Ingest thumbnail first, then upgrade to full-res on re-ingest
        store.ingest_messages(
            "acc1",
            "123@chatroom",
            [
                MessageInput(timestamp=1700000001, msg_type="text", server_id="m1", sender_id="wxid_a", text_content="大家好"),
                MessageInput(timestamp=1700000002, msg_type="text", server_id="m2", sender_id="wxid_b", text_content="收到"),
                MessageInput(
                    timestamp=1700000003,
                    msg_type="image",
                    server_id="m3",
                    sender_id="wxid_a",
                    media_sha256=thumb_sha,
                    media_name="1.jpg",
                    media_status="thumbnail",
                ),
            ],
        )
        store.ingest_messages(
            "acc1",
            "123@chatroom",
            [
                MessageInput(
                    timestamp=1700000003,
                    msg_type="image",
                    server_id="m3",
                    sender_id="wxid_a",
                    media_sha256=full_sha,
                    media_name="1.jpg",
                    media_status="stored",
                ),
            ],
        )
        rows, _ = store.list_messages("acc1", "123@chatroom")
        img_row = next(r for r in rows if r["server_id"] == "m3")
        assert img_row["media_sha256"] == full_sha
        assert img_row["media_status"] == "stored"

        # Unnamed group title synthesized from top senders
        renamed = store.refresh_unnamed_group_titles("acc1")
        assert renamed == 1
        conv = store.get_conversation("acc1", "123@chatroom")
        assert "张三" in conv["title"] and "李四" in conv["title"]

        # Rebuild FTS5 cleanly & search still works
        rep = rebuild_fts_by_rowid(store.conn)
        assert rep["indexed"] >= 2
        assert len(store.search_messages("大家好")) == 1


def test_group_media_sender_repair_and_media_pagination(tmp_path: Path) -> None:
    acct_hash = "0123456789abcdef0123456789abcdef"
    backup_dir = tmp_path / "grp_backup"
    db_dir = backup_dir / "Documents" / acct_hash / "DB"
    db_dir.mkdir(parents=True)
    cconn = sqlite3.connect(str(db_dir / "WCDB_Contact.sqlite"))
    cconn.execute("CREATE TABLE Friend (userName TEXT, dbContactRemark BLOB)")
    cconn.execute("INSERT INTO Friend VALUES ('999@chatroom', NULL)")
    cconn.commit()
    cconn.close()

    chat_md5 = hashlib.md5(b"999@chatroom").hexdigest()
    mconn = sqlite3.connect(str(db_dir / "message_1.sqlite"))
    mconn.execute(
        f"""
        CREATE TABLE Chat_{chat_md5} (
            MesLocalID INTEGER, MesSvrID INTEGER, CreateTime INTEGER,
            Message TEXT, Type INTEGER, Des INTEGER
        )
        """
    )
    mconn.execute(
        f"INSERT INTO Chat_{chat_md5} VALUES (1, 5001, 1700000001, 'wxid_real_sender:\n<msg><img/></msg>', 3, 1)"
    )
    mconn.commit()
    mconn.close()

    vault_dir = tmp_path / "grp_vault"
    with VaultStore(vault_dir) as store:
        res = IosWeChatImporter(backup_dir, store, dict_path=tmp_path / "missing.zstd").sync()
        # Simulate legacy bug where sender_id was overwritten with chat_id
        store.conn.execute("UPDATE messages SET sender_id = '999@chatroom' WHERE server_id = '5001'")
        store.conn.commit()
        rep = repair_ios_zstd_messages(store, backup_dir, allow_without_dict=True)
        assert rep["repaired_messages"] == 1
        rows, _ = store.list_messages(res["account_id"], "999@chatroom")
        assert rows[0]["sender_id"] == "wxid_real_sender"

        # Seed 3 media items and check offset pagination
        for i in range(3):
            sha, _ = store.store_media_bytes(f"data-{i}".encode(), kind="file", ext="txt", original_name=f"f{i}.txt")
            store.conn.execute(
                """
                INSERT INTO messages(account_id, chat_id, dedup_key, server_id, timestamp, msg_type, media_sha256, media_name, media_status)
                VALUES (?, '999@chatroom', ?, ?, ?, 'file', ?, ?, 'stored')
                """,
                (res["account_id"], f"k{i}", f"s{i}", 1700000100 + i, sha, f"f{i}.txt"),
            )
        store.conn.commit()

    client = TestClient(create_app(vault_dir), base_url="http://127.0.0.1")
    p1 = client.get("/api/media", params={"kind": "file", "limit": 2, "offset": 0}).json()
    p2 = client.get("/api/media", params={"kind": "file", "limit": 2, "offset": 2}).json()
    assert len(p1) == 2 and len(p2) == 1
    assert p1[0]["media_name"] != p2[0]["media_name"]
    fts_st = client.get("/api/system/fts-status").json()
    assert fts_st["uses_rowid"] is True


def _build_plain_ios_backup_with_opendata(root: Path) -> tuple[Path, str]:
    """Plain (uncompressed) iOS backup: a link card, a text and a PDF file, each with OpenData."""
    acct_hash = "0123456789abcdef0123456789abcdef"
    db_dir = root / "Documents" / acct_hash / "DB"
    db_dir.mkdir(parents=True)
    cconn = sqlite3.connect(str(db_dir / "WCDB_Contact.sqlite"))
    cconn.execute("CREATE TABLE Friend (userName TEXT, dbContactRemark BLOB)")
    cconn.execute("INSERT INTO Friend VALUES ('wxid_od_friend', NULL)")
    cconn.commit()
    cconn.close()
    chat_md5 = hashlib.md5(b"wxid_od_friend").hexdigest()
    link_xml = (
        "<msg><appmsg><title>深度解析季度增长报告</title><des>一篇长文</des><type>5</type>"
        "<url>https://example.com/a</url></appmsg></msg>"
    )
    file_xml = (
        "<msg><appmsg><title>年度预算.pdf</title><type>6</type>"
        "<appattach><fileext>pdf</fileext><totallen>20</totallen></appattach></appmsg></msg>"
    )
    mconn = sqlite3.connect(str(db_dir / "message_1.sqlite"))
    mconn.execute(
        f"CREATE TABLE Chat_{chat_md5} (MesLocalID INTEGER, MesSvrID INTEGER, CreateTime INTEGER, "
        "Message BLOB, Type INTEGER, Des INTEGER)"
    )
    mconn.execute(f"INSERT INTO Chat_{chat_md5} VALUES (11, 2011, 1700000011, ?, 49, 1)", (link_xml,))
    mconn.execute(f"INSERT INTO Chat_{chat_md5} VALUES (12, 2012, 1700000012, '明天一起吃午饭吗', 1, 1)")
    mconn.execute(f"INSERT INTO Chat_{chat_md5} VALUES (13, 2013, 1700000013, ?, 49, 0)", (file_xml,))
    mconn.commit()
    mconn.close()
    od = root / "Documents" / acct_hash / "OpenData" / chat_md5
    for lid, name, data in (
        ("11", "11.pic_thum", b"\xff\xd8 link thumbnail"),
        ("12", "12.record_dat", b"aux payload"),
        ("13", "13.pic_thum", b"\xff\xd8 file thumbnail"),
        ("13", "年度预算.pdf", b"%PDF-1.4 budget bytes"),
    ):
        (od / lid).mkdir(parents=True, exist_ok=True)
        (od / lid / name).write_bytes(data)
    return root, chat_md5


def test_opendata_backfill_never_retypes_decoded_messages(tmp_path: Path) -> None:
    backup_dir, _ = _build_plain_ios_backup_with_opendata(tmp_path / "plain_backup")
    with VaultStore(tmp_path / "v") as store:
        res = IosWeChatImporter(backup_dir, store, dict_path=tmp_path / "missing.zstd").sync()
        acc = res["account_id"]
        rows = {r["server_id"]: r for r in store.list_messages(acc, "wxid_od_friend")[0]}
        assert rows["2011"]["msg_type"] == "link" and rows["2011"]["media_sha256"] is None
        # Import attaches the real PDF, never the thumbnail.
        assert rows["2013"]["msg_type"] == "file" and rows["2013"]["media_name"] == "年度预算.pdf"
        pdf_sha = rows["2013"]["media_sha256"]
        assert pdf_sha

        # File message whose attachment went missing: backfill re-attaches the PDF, keeps the title.
        store.conn.execute(
            "UPDATE messages SET media_sha256 = NULL, media_status = 'missing' WHERE server_id = '2013'"
        )
        store.conn.commit()
        bf = backfill_ios_opendata_files(store, backup_dir)
        assert bf["attached_messages"] == 1
        rows = {r["server_id"]: r for r in store.list_messages(acc, "wxid_od_friend")[0]}
        assert rows["2011"]["msg_type"] == "link"
        assert rows["2011"]["text_content"] == "深度解析季度增长报告"
        assert rows["2011"]["media_sha256"] is None
        assert rows["2012"]["msg_type"] == "text" and rows["2012"]["text_content"] == "明天一起吃午饭吗"
        assert rows["2013"]["media_sha256"] == pdf_sha
        assert rows["2013"]["media_name"] == "年度预算.pdf"
        assert rows["2013"]["text_content"] == "年度预算.pdf"
        assert len(store.search_messages("季度增长")) == 1


def test_repair_restores_messages_misfiled_by_old_backfill(tmp_path: Path) -> None:
    backup_dir, chat_md5 = _build_plain_ios_backup_with_opendata(tmp_path / "plain_backup")
    acct_hash = "0123456789abcdef0123456789abcdef"
    od = backup_dir / "Documents" / acct_hash / "OpenData" / chat_md5
    with VaultStore(tmp_path / "v") as store:
        res = IosWeChatImporter(backup_dir, store, dict_path=tmp_path / "missing.zstd").sync()
        acc = res["account_id"]
        # Reproduce what the old backfill did: retype link + text as 'file', overwrite text.
        for svr, lid, fname in (("2011", "11", "11.pic_thum"), ("2012", "12", "12.record_dat")):
            sha, _ = store.store_media_file(od / lid / fname, kind="file", ext=fname.split(".")[-1], original_name=fname)
            row = store.conn.execute("SELECT id, extra_json FROM messages WHERE server_id = ?", (svr,)).fetchone()
            extra = json.loads(row["extra_json"] or "{}")
            extra.setdefault("title", fname)
            extra.setdefault("fileext", fname.split(".")[-1])
            store.conn.execute(
                "UPDATE messages SET msg_type = 'file', text_content = ?, media_sha256 = ?, media_name = ?, "
                "media_status = 'stored', extra_json = ? WHERE id = ?",
                (fname, sha, fname, json.dumps(extra, ensure_ascii=False), row["id"]),
            )
            store._fts_delete(store.conn, row["id"])
        store.conn.commit()
        info = store.get_ios_zstd_corrupted_info(exact=True)
        assert info["misfiled_count"] == 2  # the genuine PDF (appmsg_type 6) is not counted
        assert store.search_messages("季度增长") == []

        rep = repair_ios_zstd_messages(store, backup_dir, allow_without_dict=True)
        assert rep["repaired_messages"] == 2

        rows = {r["server_id"]: r for r in store.list_messages(acc, "wxid_od_friend")[0]}
        link = rows["2011"]
        assert link["msg_type"] == "link"
        assert link["text_content"] == "深度解析季度增长报告"
        assert link["media_sha256"] is None and link["media_name"] is None
        assert link["media_status"] == "none"
        assert link["extra"]["url"] == "https://example.com/a"
        assert "fileext" not in link["extra"]
        text = rows["2012"]
        assert text["msg_type"] == "text" and text["text_content"] == "明天一起吃午饭吗"
        assert text["media_sha256"] is None and text["media_name"] is None
        assert rows["2013"]["msg_type"] == "file" and rows["2013"]["media_name"] == "年度预算.pdf"
        assert store.get_ios_zstd_corrupted_info(exact=True)["misfiled_count"] == 0
        assert len(store.search_messages("季度增长")) == 1
        assert len(store.search_messages("午饭")) == 1
        assert store.search_messages("pic_thum") == []
