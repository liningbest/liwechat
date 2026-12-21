"""Tests for WeChat 4.x official RMFH backup inspector & Vault registry."""

from __future__ import annotations

from pathlib import Path

import pytest

from liwechat.connectors.official_backup import (
    RMFH_BLOCK_SIZE,
    RMFH_MAGIC,
    RMFT_MAGIC,
    decode_protobuf,
    inspect_rmfh_file,
    scan_roam_backup,
    scan_roam_backups,
)
from liwechat.vault import VaultStore


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes(field_no: int, data: bytes) -> bytes:
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(data)) + data


def _pb_varint(field_no: int, val: int) -> bytes:
    return _encode_varint((field_no << 3) | 0) + _encode_varint(val)


def _make_rmfh_blob(payload_len: int = 32, valid_tail: bool = True) -> bytes:
    head = bytearray(RMFH_BLOCK_SIZE)
    head[0:4] = RMFH_MAGIC
    head[8:10] = (1).to_bytes(2, "little")
    head[10] = 1
    head[19:31] = b"\xaa" * 12
    body = b"\x55" * payload_len
    tail = bytearray(RMFH_BLOCK_SIZE)
    tail[0:4] = RMFT_MAGIC if valid_tail else b"XXXX"
    tail[10:26] = b"\xbb" * 16
    return bytes(head) + body + bytes(tail)


def test_protobuf_and_rmfh_validation(tmp_path: Path) -> None:
    raw = _pb_varint(1, 42) + _pb_bytes(3, b"hello")
    fields = decode_protobuf(raw)
    assert fields == [(1, "varint", 42), (3, "bytes", b"hello")]

    good_file = tmp_path / "good.dat"
    good_file.write_bytes(_make_rmfh_blob(payload_len=64, valid_tail=True))
    chk_ok = inspect_rmfh_file(good_file)
    assert chk_ok.valid is True
    assert chk_ok.nonce_hex == "aa" * 12
    assert chk_ok.tag_hex == "bb" * 16

    bad_file = tmp_path / "bad.dat"
    bad_file.write_bytes(_make_rmfh_blob(payload_len=64, valid_tail=False))
    chk_bad = inspect_rmfh_file(bad_file)
    assert chk_bad.valid is False
    assert chk_bad.reason == "bad_rmft_magic"

    tiny_file = tmp_path / "tiny.dat"
    tiny_file.write_bytes(b"RMFH123")
    chk_tiny = inspect_rmfh_file(tiny_file)
    assert chk_tiny.valid is False


def test_scan_synthetic_roam_backup_and_register(tmp_path: Path) -> None:
    backup = tmp_path / "mybackup"
    pkg_dir = backup / "accthash" / "files" / "1"
    conv_dir = pkg_dir / "convhash"
    (conv_dir / "ChatPackage").mkdir(parents=True)
    (conv_dir / "Media").mkdir(parents=True)

    pkg_info = (
        _pb_varint(1, 1)
        + _pb_bytes(3, "WXGBACKUPPACKAGEPREFIX_测试备份".encode("utf-8"))
        + _pb_bytes(4, _pb_bytes(4, b"Test Mac"))
        + _pb_bytes(6, _pb_bytes(1, _pb_bytes(1, _pb_bytes(1, b"wxid_sample"))))
        + _pb_bytes(10, _pb_varint(1, 1024) + _pb_varint(2, 1700000000))
    )
    (pkg_dir / "pkg_info.dat").write_bytes(pkg_info)
    (pkg_dir / "detail.dat").write_bytes(_pb_varint(1, 1024))
    (conv_dir / "ChatPackage" / "1600000000000-1700000000000").write_bytes(_make_rmfh_blob(100))
    (conv_dir / "Media" / "123_l").write_bytes(_make_rmfh_blob(200))

    report = scan_roam_backup(backup)
    assert report.package_name == "测试备份"
    assert report.device_name == "Test Mac"
    assert report.chat_wxids == ["wxid_sample"]
    assert report.media_file_count == 1
    assert report.min_ts == 1600000000
    assert report.max_ts == 1700000000
    assert report.integrity_ok is True

    with VaultStore(tmp_path / "vault") as store:
        store.register_raw_backup(report)
        rows = store.list_raw_backups()
        assert len(rows) == 1
        assert rows[0]["package_name"] == "测试备份"
        assert rows[0]["chat_wxids"] == ["wxid_sample"]


LOCAL_TEST_BACKUP = Path("/Users/lining/Desktop/code/liwechat/test_backup")


@pytest.mark.skipif(not LOCAL_TEST_BACKUP.is_dir(), reason="Local test_backup not present")
def test_scan_local_real_test_backup(tmp_path: Path) -> None:
    report = scan_roam_backup(LOCAL_TEST_BACKUP)
    assert report.format == "wechat_v4_roam"
    assert bool(report.package_name)
    assert bool(report.device_name)
    assert len(report.chat_wxids) >= 1
    assert report.media_file_count > 0
    assert report.rmfh_file_count > 0
    assert report.min_ts is not None and report.max_ts is not None
    assert report.min_ts < report.max_ts
    assert report.integrity_ok is True
    assert report.corrupt_files == []

    with VaultStore(tmp_path / "vault") as store:
        store.register_raw_backup(report)
        rows = store.list_raw_backups()
        assert len(rows) == 1
        assert rows[0]["integrity_ok"] == 1


def test_scan_roam_backups_parent_dir(tmp_path: Path) -> None:
    parent = tmp_path / "Backup"
    for acct in ("acct_one", "acct_two"):
        pkg_dir = parent / acct / "hash1" / "files" / "1"
        conv_dir = pkg_dir / "conv1"
        (conv_dir / "ChatPackage").mkdir(parents=True)
        pkg_info = (
            _pb_varint(1, 1)
            + _pb_bytes(3, f"WXGBACKUPPACKAGEPREFIX_{acct}".encode("utf-8"))
            + _pb_bytes(4, _pb_bytes(4, b"Mac"))
            + _pb_bytes(6, _pb_bytes(1, _pb_bytes(1, _pb_bytes(1, f"wxid_{acct}".encode("utf-8")))))
            + _pb_bytes(10, _pb_varint(1, 512) + _pb_varint(2, 1700000000))
        )
        (pkg_dir / "pkg_info.dat").write_bytes(pkg_info)
        (conv_dir / "ChatPackage" / "1600000000000-1700000000000").write_bytes(_make_rmfh_blob(64))

    reports = scan_roam_backups(parent)
    assert len(reports) == 2
    assert {r.package_name for r in reports} == {"acct_one", "acct_two"}
    assert all(r.integrity_ok for r in reports)
