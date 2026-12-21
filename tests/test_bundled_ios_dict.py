"""Tests for the iOS WeChat MsgDict (zstd dict_id 5) shipped with the package."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import zstandard as zstd

from liwechat.media import ios_zstd
from liwechat.media.ios_zstd import (
    BUNDLED_IOS_DICT_MD5,
    BUNDLED_IOS_DICT_PATH,
    IosZstdDecoder,
    bundled_ios_dict_path,
    get_ios_zstd_dict_status,
    install_ios_zstd_dict,
)


@pytest.fixture
def bundled_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ios_zstd, "USE_BUNDLED_IOS_DICT", True)


def test_bundled_dict_file_is_shipped_and_valid() -> None:
    data = BUNDLED_IOS_DICT_PATH.read_bytes()
    assert len(data) == 102_400
    assert data[:4] == b"\x37\xa4\x30\xec"
    assert zstd.ZstdCompressionDict(data).dict_id() == 5
    assert hashlib.md5(data).hexdigest() == BUNDLED_IOS_DICT_MD5
    assert hashlib.sha256(data).hexdigest() == (
        "6413a19197f497ff9d45b18c5e7c78376b7a1020bcdaec8b5a0e04d03bd21a8c"
    )


def test_status_reports_bundled_when_nothing_imported(bundled_on: None) -> None:
    st = get_ios_zstd_dict_status()
    assert st["installed"] is True
    assert st["source"] == "bundled"
    assert st["dict_id"] == 5
    assert st["bundled_available"] is True


def test_disabled_bundled_dict_means_not_installed() -> None:
    # conftest disables the bundled dictionary by default
    st = get_ios_zstd_dict_status()
    assert st["installed"] is False
    assert st["source"] is None
    assert IosZstdDecoder().has_dict is False


def test_user_imported_dict_takes_priority(bundled_on: None, tmp_path: Path) -> None:
    samples = [f"<msg><title>样本 {i}</title><des>描述 {i * 7}</des></msg>".encode() for i in range(400)]
    other = zstd.train_dictionary(4096, samples, dict_id=9).as_bytes()
    src = tmp_path / "other.zdict"
    src.write_bytes(other)
    install_ios_zstd_dict(src)  # -> $HOME/.liwechat/ios_msg_dict.zstd (HOME is isolated)

    st = get_ios_zstd_dict_status()
    assert st["source"] == "user"
    assert st["dict_id"] == 9

    # Frames still pick the dictionary matching their dict_id: id 9 -> user dict, id 5 -> bundled.
    dec = IosZstdDecoder()
    assert dec.dict_id == 9
    f9 = zstd.ZstdCompressor(dict_data=zstd.ZstdCompressionDict(other)).compress("用户字典".encode())
    real = zstd.ZstdCompressionDict(BUNDLED_IOS_DICT_PATH.read_bytes())
    f5 = zstd.ZstdCompressor(dict_data=real).compress("内置字典".encode())
    assert dec.decode_message_content(f9) == ("用户字典", {})
    assert dec.decode_message_content(f5) == ("内置字典", {})


def test_decoder_uses_bundled_dict_round_trip(bundled_on: None) -> None:
    real = zstd.ZstdCompressionDict(BUNDLED_IOS_DICT_PATH.read_bytes())
    msg = '<msg><appmsg appid="" sdkver="0"><title>周末一起吃饭吗</title><type>5</type></appmsg></msg>'
    frame = zstd.ZstdCompressor(dict_data=real).compress(msg.encode())
    dec = IosZstdDecoder()
    assert dec.has_dict and dec.dict_id == 5
    assert dec.decode_message_content(frame) == (msg, {})


def test_non_utf8_output_is_treated_as_undecoded(bundled_on: None) -> None:
    real = zstd.ZstdCompressionDict(BUNDLED_IOS_DICT_PATH.read_bytes())
    frame = zstd.ZstdCompressor(dict_data=real).compress(b"\xff\xfe\x00binary\xc3")
    text, meta = IosZstdDecoder().decode_message_content(frame)
    assert text == ""
    assert meta == {"zstd_compressed": True, "zstd_dict_id": 5}


def test_tampered_bundled_dict_is_ignored(
    bundled_on: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "ios_msg_dict_5.zdict"
    data = bytearray(BUNDLED_IOS_DICT_PATH.read_bytes())
    data[-1] ^= 0xFF
    bad.write_bytes(bytes(data))
    monkeypatch.setattr(ios_zstd, "BUNDLED_IOS_DICT_PATH", bad)
    assert bundled_ios_dict_path() is None
    assert get_ios_zstd_dict_status()["installed"] is False


def _bundled_frame(payload: bytes) -> bytes:
    real = zstd.ZstdCompressionDict(BUNDLED_IOS_DICT_PATH.read_bytes())
    return zstd.ZstdCompressor(dict_data=real).compress(payload)


def test_truncated_emoji_is_accepted_with_matching_dict(bundled_on: None) -> None:
    dec = IosZstdDecoder()
    short = "哈哈哈😂".encode()[:-1]  # cut in the middle of the emoji
    text, meta = dec.decode_message_content(_bundled_frame(short))
    assert text == "哈哈哈\ufffd"
    assert meta == {"utf8_replaced": 1}

    long_msg = ("今天的会议改到下午三点，" * 5).encode() + "👍".encode()[:2] + "收到请回复".encode()
    text, meta = dec.decode_message_content(_bundled_frame(long_msg))
    assert text.startswith("今天的会议") and text.endswith("收到请回复")
    assert meta == {"utf8_replaced": 1}


def test_garbage_like_output_stays_pending(bundled_on: None) -> None:
    dec = IosZstdDecoder()
    # Many bad bytes, a control character, or too short: treated as wrong-dictionary output.
    for payload in (b"\xff\xfeab\xc3\xc3cd", "正常文字\x01".encode() + b"\xff", b"a\xff"):
        text, meta = dec.decode_message_content(_bundled_frame(payload))
        assert text == "" and meta == {"zstd_compressed": True, "zstd_dict_id": 5}, payload


def test_lossy_text_needs_the_dict_id_matched_dictionary(tmp_path: Path) -> None:
    samples = [f"<msg><title>样本 {i}</title></msg>".encode() for i in range(400)]
    other = zstd.train_dictionary(4096, samples, dict_id=9).as_bytes()
    p = tmp_path / "other.zdict"
    p.write_bytes(other)
    dec = IosZstdDecoder(dict_path=p)  # bundled dictionary disabled by conftest
    payload = "这是一条很正常的长消息内容".encode() + b"\xff"

    # Frame written with dict_id 9 -> matched dictionary -> a bad byte is tolerated.
    f9 = zstd.ZstdCompressor(dict_data=zstd.ZstdCompressionDict(other)).compress(payload)
    text, meta = dec.decode_message_content(f9)
    assert text.startswith("这是一条") and meta == {"utf8_replaced": 1}

    # Frame written with dict_id 5 while only dict 9 is loaded -> never accepted as lossy text.
    f5 = _bundled_frame(payload)
    assert dec.decode_message_content(f5) == ("", {"zstd_compressed": True, "zstd_dict_id": 5})


def test_pending_count_matches_new_and_legacy_placeholders(tmp_path: Path) -> None:
    from liwechat.media.ios_zstd import ZSTD_LEGACY_MARKER, ZSTD_PENDING_MARKER, zstd_placeholder
    from liwechat.vault import MessageInput, VaultStore

    assert ZSTD_PENDING_MARKER in zstd_placeholder("压缩消息")
    with VaultStore(tmp_path / "v") as store:
        store.upsert_account("a1", "wechat_ios")
        store.ingest_messages(
            "a1",
            "c1",
            [
                MessageInput(timestamp=1700000000, msg_type="text", server_id="n1",
                             text_content=zstd_placeholder("压缩消息")),
                MessageInput(timestamp=1700000001, msg_type="text", server_id="o1",
                             text_content=f"[压缩消息 · {ZSTD_LEGACY_MARKER} 解压]"),
                MessageInput(timestamp=1700000002, msg_type="text", server_id="ok",
                             text_content="普通消息"),
            ],
        )
        info = store.get_ios_zstd_corrupted_info(exact=True)
        assert info["corrupted_count"] == 2
