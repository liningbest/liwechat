"""Tests for iPhone Finder/iTunes local backup discovery and WeChat importer."""

from __future__ import annotations

import datetime
import hashlib
import io
import plistlib
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from liwechat.connectors.ios_backup import (
    WECHAT_IOS_DOMAIN,
    IosWeChatImporter,
    discover_ios_backups,
)
from liwechat.vault import VaultStore


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        out.append(b | 0x80 if val else b)
        if not val:
            return bytes(out)


def _pb_str(field_no: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    return _varint((field_no << 3) | 2) + _varint(len(raw)) + raw


def _make_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (20, 15), color=(20, 160, 110)).save(buf, format="JPEG")
    return buf.getvalue()


def _build_synthetic_ios_backup(
    backup_root: Path,
    *,
    is_encrypted: bool = False,
) -> Path:
    udid = "00008110-0011223344556677"
    bdir = backup_root / udid
    bdir.mkdir(parents=True)

    with open(bdir / "Info.plist", "wb") as fh:
        plistlib.dump(
            {
                "Device Name": "Test iPhone",
                "Product Version": "19.2",
                "Unique Identifier": udid,
                "Last Backup Date": datetime.datetime(2026, 12, 19, 10, 0, 0),
            },
            fh,
        )
    with open(bdir / "Manifest.plist", "wb") as fh:
        plistlib.dump({"IsEncrypted": is_encrypted}, fh)

    manifest_db = bdir / "Manifest.db"
    mconn = sqlite3.connect(str(manifest_db))
    mconn.execute(
        "CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER)"
    )

    def _put_file(rel: str, data: bytes) -> None:
        fid = hashlib.sha1(f"{WECHAT_IOS_DOMAIN}-{rel}".encode("utf-8")).hexdigest()
        dest = bdir / fid[:2] / fid
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        mconn.execute(
            "INSERT INTO Files VALUES (?, ?, ?, 1)",
            (fid, WECHAT_IOS_DOMAIN, rel),
        )

    acct_hash = "a" * 32
    friend_user = "wxid_ios_friend"
    friend_md5 = hashlib.md5(friend_user.encode("utf-8")).hexdigest()

    # Build WCDB_Contact.sqlite
    tmp_contact = backup_root / "_tmp_contact.sqlite"
    cconn = sqlite3.connect(str(tmp_contact))
    cconn.execute("CREATE TABLE Friend (userName TEXT, dbContactRemark BLOB)")
    remark_blob = _pb_str(1, "苹果好友") + _pb_str(2, "friend_alias") + _pb_str(3, "老王")
    cconn.execute("INSERT INTO Friend VALUES (?, ?)", (friend_user, remark_blob))
    cconn.commit()
    cconn.close()
    _put_file(f"Documents/{acct_hash}/DB/WCDB_Contact.sqlite", tmp_contact.read_bytes())
    tmp_contact.unlink()

    # Build message_1.sqlite
    tmp_msg = backup_root / "_tmp_msg.sqlite"
    sconn = sqlite3.connect(str(tmp_msg))
    tname = f"Chat_{friend_md5}"
    sconn.execute(
        f"""
        CREATE TABLE "{tname}" (
            MesLocalID INTEGER,
            MesSvrID INTEGER,
            CreateTime INTEGER,
            Message TEXT,
            Type INTEGER,
            Des INTEGER
        )
        """
    )
    file_xml = (
        "<msg><appmsg><type>6</type><title>报价单.pdf</title>"
        "<appattach><fileext>pdf</fileext></appattach></appmsg></msg>"
    )
    transfer_xml = (
        "<msg><appmsg><type>2000</type><wcpayinfo><feedesc>¥88.00</feedesc></wcpayinfo></appmsg></msg>"
    )
    sconn.executemany(
        f'INSERT INTO "{tname}" VALUES (?, ?, ?, ?, ?, ?)',
        [
            (1, 5001, 1797600001, "你好，这是从 iPhone 备份导入的消息", 1, 1),
            (2, 5002, 1797600002, "<img>", 3, 0),
            (3, 5003, 1797600003, "<videomsg>", 43, 1),
            (4, 5004, 1797600004, file_xml, 49, 1),
            (5, 5005, 1797600005, transfer_xml, 49, 0),
        ],
    )
    sconn.commit()
    sconn.close()
    _put_file(f"Documents/{acct_hash}/DB/message_1.sqlite", tmp_msg.read_bytes())
    tmp_msg.unlink()

    # Media files
    _put_file(f"Documents/{acct_hash}/Img/{friend_md5}/2.pic_hd", _make_jpeg())
    _put_file(f"Documents/{acct_hash}/Video/{friend_md5}/3.mp4", b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    _put_file(f"Documents/{acct_hash}/OpenData/{friend_md5}/4.pdf", b"%PDF-1.7 ios attachment")

    mconn.commit()
    mconn.close()
    return bdir


def test_discover_and_import_ios_backup(tmp_path: Path) -> None:
    root = tmp_path / "MobileSyncBackup"
    bdir = _build_synthetic_ios_backup(root, is_encrypted=False)

    found = discover_ios_backups(root)
    assert len(found) == 1
    assert found[0].device_name == "Test iPhone"
    assert found[0].is_encrypted is False
    assert found[0].has_wechat is True
    assert len(found[0].account_hashes) == 1

    with VaultStore(tmp_path / "vault") as store:
        imp = IosWeChatImporter(bdir, store)
        res1 = imp.sync()
        assert res1["contacts_synced"] == 1
        assert res1["new_messages"] == 5
        assert res1["skipped_messages"] == 0
        assert res1["new_media"] == 3

        # Verify decoded contact remark
        hits = store.search_messages("iPhone 备份")
        assert len(hits) == 1
        assert hits[0]["chat_title"] == "老王"

        # Verify image, video, and file are in MediaCAS
        imgs = store.list_media(kind="image")
        assert len(imgs) == 1 and imgs[0]["width"] == 20 and imgs[0]["height"] == 15
        vids = store.list_media(kind="video")
        assert len(vids) == 1
        files = store.list_media(kind="file")
        assert len(files) == 1 and files[0]["media_name"] == "报价单.pdf"

        # Second import must be idempotent
        res2 = imp.sync()
        assert res2["new_messages"] == 0
        assert res2["skipped_messages"] == 5
        assert res2["new_media"] == 0


def test_encrypted_ios_backup_raises_clear_error(tmp_path: Path) -> None:
    root = tmp_path / "EncryptedBackup"
    bdir = _build_synthetic_ios_backup(root, is_encrypted=True)

    found = discover_ios_backups(root)
    assert len(found) == 1
    assert found[0].is_encrypted is True

    with VaultStore(tmp_path / "vault") as store:
        with pytest.raises(ValueError, match="已加密"):
            IosWeChatImporter(bdir, store).sync()
