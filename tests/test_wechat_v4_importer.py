"""End-to-end tests for WeChat v4 importer, image .dat decoder, and SQLCipher 4."""

from __future__ import annotations

import hashlib
import io
import sqlite3
from pathlib import Path

import zstandard as zstd
from PIL import Image

from liwechat.connectors.wechat_db import WeChatV4Importer, decrypt_sqlcipher_db
from liwechat.media.image_dat import decode_dat, encode_v1_dat
from liwechat.platform.base import discover_v4_in_root
from liwechat.vault import VaultStore


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 12), color=(12, 120, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _build_synthetic_v4_account(root: Path, chat_user: str = "wxid_friend") -> tuple[Path, bytes, bytes]:
    acct = root / "wxid_me_abcd"
    (acct / "db_storage" / "contact").mkdir(parents=True)
    (acct / "db_storage" / "message").mkdir(parents=True)
    chat_md5 = hashlib.md5(chat_user.encode("utf-8")).hexdigest()

    # contact.db
    c_conn = sqlite3.connect(str(acct / "db_storage" / "contact" / "contact.db"))
    c_conn.execute(
        "CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, alias TEXT)"
    )
    c_conn.execute(
        "INSERT INTO contact VALUES (?, ?, ?, ?)",
        (chat_user, "FriendNick", "老朋友", "friend_alias"),
    )
    c_conn.commit()
    c_conn.close()

    # Media: real PDF file & V1 encrypted JPEG .dat
    file_bytes = b"%PDF-1.7 test report payload"
    file_dir = acct / "msg" / "file" / "2026-12"
    file_dir.mkdir(parents=True)
    (file_dir / "年度总结.pdf").write_bytes(file_bytes)

    jpg_bytes = _make_jpeg_bytes()
    img_md5 = hashlib.md5(jpg_bytes).hexdigest()
    img_dir = acct / "msg" / "attach" / chat_md5 / "2026-12" / "Img"
    img_dir.mkdir(parents=True)
    (img_dir / f"{img_md5}.dat").write_bytes(encode_v1_dat(jpg_bytes, aes_size=64, xor_size=0))

    # message_0.db
    m_conn = sqlite3.connect(str(acct / "db_storage" / "message" / "message_0.db"))
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", (chat_user,))
    m_conn.execute("INSERT INTO Name2Id VALUES (?)", (acct.name,))
    table_name = f"Msg_{chat_md5}"
    m_conn.execute(
        f"""
        CREATE TABLE "{table_name}" (
            local_id INTEGER,
            server_id INTEGER,
            create_time INTEGER,
            message_content BLOB,
            WCDB_CT_message_content INTEGER,
            local_type INTEGER,
            real_sender_id INTEGER,
            status INTEGER
        )
        """
    )

    cctx = zstd.ZstdCompressor()
    compressed_text = cctx.compress("你好，这是压缩后的中文消息".encode("utf-8"))
    file_xml = (
        "<msg><appmsg><type>6</type><title>年度总结.pdf</title>"
        "<appattach><fileext>pdf</fileext><totallen>28</totallen></appattach>"
        "</appmsg></msg>"
    )
    img_xml = f'<msg><img md5="{img_md5}" /></msg>'

    m_conn.executemany(
        f'INSERT INTO "{table_name}" VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        [
            (1, 9001, 1797000001, compressed_text, 4, 1, 1, 2),
            (2, 9002, 1797000002, file_xml, 0, 49, 1, 2),
            (3, 9003, 1797000003, img_xml, 0, 3, 2, 2),
        ],
    )
    m_conn.commit()
    m_conn.close()
    return acct, jpg_bytes, file_bytes


def test_image_v1_and_legacy_xor_decode() -> None:
    jpg = _make_jpeg_bytes()
    dat = encode_v1_dat(jpg, aes_size=48, xor_size=0)
    res = decode_dat(dat)
    assert res is not None
    decoded, ext = res
    assert ext == "jpg"
    assert decoded == jpg

    # Legacy single-byte XOR
    xored = bytes(b ^ 0x5A for b in jpg)
    res2 = decode_dat(xored)
    assert res2 == (jpg, "jpg")


def test_wechat_v4_importer_end_to_end(tmp_path: Path) -> None:
    acct_root = tmp_path / "xwechat_files"
    _build_synthetic_v4_account(acct_root)
    layouts = discover_v4_in_root(acct_root)
    assert len(layouts) == 1

    with VaultStore(tmp_path / "vault") as store:
        importer = WeChatV4Importer(layouts[0], store)
        summary1 = importer.sync()
        assert summary1["contacts_synced"] == 1
        assert summary1["new_messages"] == 3
        assert summary1["skipped_messages"] == 0
        assert summary1["new_media"] == 2

        # Second sync must be idempotent
        summary2 = importer.sync()
        assert summary2["new_messages"] == 0
        assert summary2["skipped_messages"] == 3
        assert summary2["new_media"] == 0

        # Search Chinese compressed text and filename
        hits_msg = store.search_messages("压缩后的中文")
        assert len(hits_msg) == 1
        assert hits_msg[0]["chat_title"] == "老朋友"

        hits_file = store.search_messages("年度总结")
        assert len(hits_file) == 1

        # Media listing for both image and file
        images = store.list_media(kind="image")
        assert len(images) == 1
        assert images[0]["width"] == 16
        assert images[0]["height"] == 12

        files = store.list_media(kind="file")
        assert len(files) == 1
        assert files[0]["media_name"] == "年度总结.pdf"


def test_sqlcipher4_decrypt_roundtrip(tmp_path: Path) -> None:
    from sqlcipher3 import dbapi2 as sqlcipher

    key_hex = "a1b2c3d4" * 8  # 64 hex chars (32-byte raw key)
    enc_db = tmp_path / "enc.db"
    conn = sqlcipher.connect(str(enc_db))
    conn.execute(f"PRAGMA key = \"x'{key_hex}'\";")
    conn.execute("PRAGMA cipher_page_size = 4096;")
    conn.execute("PRAGMA kdf_iter = 256000;")
    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
    conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
    conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("INSERT INTO demo (body) VALUES ('encrypted secret')")
    conn.commit()
    conn.close()

    salt = enc_db.read_bytes()[:16].hex()
    dec_db = tmp_path / "dec.db"
    decrypt_sqlcipher_db(enc_db, dec_db, {salt: key_hex}, version="v4")

    plain = sqlite3.connect(str(dec_db))
    row = plain.execute("SELECT body FROM demo").fetchone()
    plain.close()
    assert row == ("encrypted secret",)


def test_master_pw_pbkdf2_decrypt_and_wxkeyhook_compile(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess
    import sys
    from sqlcipher3 import dbapi2 as sqlcipher

    # 1. Verify scripts/wxkeyhook.c compiles cleanly and writes LIWECHAT_HOOK_LOG
    hook_c = Path("/Users/lining/Desktop/code/liwechat/scripts/wxkeyhook.c")
    if sys.platform == "darwin" and shutil.which("clang") and hook_c.is_file():
        out_dylib = tmp_path / "libwxkeyhook.dylib"
        arch = os.uname().machine
        res = subprocess.run(
            ["clang", "-O2", "-arch", arch, "-dynamiclib", "-o", str(out_dylib), str(hook_c)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert out_dylib.is_file()

        subprocess.run(["codesign", "--force", "--sign", "-", str(out_dylib)], check=True)
        dummy_c = tmp_path / "dummy.c"
        dummy_c.write_text(
            "#include <CommonCrypto/CommonKeyDerivation.h>\n"
            "int main(void) {\n"
            "  unsigned char dk[32] = {0}, s[16] = {1};\n"
            '  CCKeyDerivationPBKDF(kCCPBKDF2, "01234567890123456789012345678901", 32, s, 16, kCCPRFHmacAlgSHA512, 256000, dk, 32);\n'
            "  return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        dummy_bin = tmp_path / "dummy"
        ent_plist = tmp_path / "ent.plist"
        ent_plist.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            "<key>com.apple.security.cs.disable-library-validation</key><true/>\n"
            "<key>com.apple.security.cs.allow-dyld-environment-variables</key><true/>\n"
            "<key>com.apple.security.get-task-allow</key><true/>\n"
            "</dict></plist>\n",
            encoding="utf-8",
        )
        subprocess.run(["clang", "-O2", "-arch", arch, "-o", str(dummy_bin), str(dummy_c)], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", "--entitlements", str(ent_plist), str(dummy_bin)], check=True)
        hook_log = tmp_path / "hook.log"
        run_env = {"DYLD_INSERT_LIBRARIES": str(out_dylib), "LIWECHAT_HOOK_LOG": str(hook_log)}
        r = subprocess.run([str(dummy_bin)], env=run_env, capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr
        log_text = hook_log.read_text(encoding="utf-8")
        assert "LIWECHAT_HOOK_LOADED" in log_text
        assert "LIWECHAT_PBKDF2 rounds=256000" in log_text

    # 2. Verify _master_pw PBKDF2-HMAC-SHA512 derivation unlocks SQLCipher 4 DB
    master_pw_hex = "fe" * 32
    salt_bytes = bytes.fromhex("0123456789abcdef0123456789abcdef")
    dk_hex = hashlib.pbkdf2_hmac(
        "sha512", bytes.fromhex(master_pw_hex), salt_bytes, 256000, dklen=32
    ).hex()

    enc_db = tmp_path / "enc_master.db"
    conn = sqlcipher.connect(str(enc_db))
    conn.execute(f"PRAGMA key = \"x'{dk_hex}{salt_bytes.hex()}'\";")
    conn.execute("PRAGMA cipher_page_size = 4096;")
    conn.execute("PRAGMA kdf_iter = 256000;")
    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
    conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES ('master ok')")
    conn.commit()
    conn.close()

    dec_db = tmp_path / "dec_master.db"
    decrypt_sqlcipher_db(enc_db, dec_db, {"_master_pw": master_pw_hex}, version="v4")

    plain = sqlite3.connect(str(dec_db))
    row = plain.execute("SELECT v FROM t").fetchone()
    plain.close()
    assert row == ("master ok",)
