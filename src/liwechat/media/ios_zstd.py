"""iOS WeChat 8.x WCDB Zstandard dictionary extraction and message decompression."""

from __future__ import annotations

import hashlib
import os
import re
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import zstandard as zstd
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
ZSTD_DICT_MAGIC = b"\x37\xa4\x30\xec"
DEFAULT_IOS_DICT_PATH = Path("~/.liwechat/ios_msg_dict.zstd")
_FALLBACK_DICT_NAMES = ("ios_msg_dict.zstd", "MsgDict.zstd")
# Decoded MsgDict (zstd dict_id 5) shipped with the package; see media/dicts/README.md.
BUNDLED_IOS_DICT_PATH = Path(__file__).resolve().parent / "dicts" / "ios_msg_dict_5.zdict"
BUNDLED_IOS_DICT_MD5 = "c82eb149ab0af44c0ab98d85933ef866"
# Tests may set this to False to simulate an install without the bundled dictionary.
USE_BUNDLED_IOS_DICT = True


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _parse_zstd_dict_id(dict_bytes: bytes) -> int | None:
    if len(dict_bytes) >= 8 and dict_bytes.startswith(ZSTD_DICT_MAGIC):
        return int(struct.unpack_from("<I", dict_bytes, 4)[0])
    return None


def _parse_zstd_frame_dict_id(blob: bytes) -> int:
    """Parse optional Dictionary_ID from a ZSTD frame header."""
    if len(blob) < 6 or not blob.startswith(ZSTD_MAGIC):
        return 0
    fhd = blob[4]
    did_flag = fhd & 0x03
    if did_flag == 0:
        return 0
    single_segment = (fhd >> 5) & 0x01
    pos = 5 if single_segment else 6
    did_size = {1: 1, 2: 2, 3: 4}[did_flag]
    if len(blob) < pos + did_size:
        return 0
    raw_did = blob[pos : pos + did_size]
    if did_size == 1:
        return raw_did[0]
    if did_size == 2:
        return int(struct.unpack("<H", raw_did)[0])
    return int(struct.unpack("<I", raw_did)[0])


def _decompress_zstd_frame(frame: bytes, dctx: zstd.ZstdDecompressor | None = None) -> bytes:
    ctx = dctx or zstd.ZstdDecompressor()
    try:
        return ctx.decompress(frame)
    except zstd.ZstdError:
        with ctx.stream_reader(frame) as reader:
            return reader.read()


def decode_ios_zstd_dict_bytes(raw: bytes) -> bytes:
    """Decode raw, ZSTD-wrapped, or AES-256-CBC encrypted ``MsgDict.zstd`` bytes."""
    if not raw:
        raise ValueError("字典文件为空")
    # 1. Already a plain ZSTD dictionary
    if raw.startswith(ZSTD_DICT_MAGIC):
        return raw
    # 2. Plain ZSTD frame wrapping the dictionary
    if raw.startswith(ZSTD_MAGIC):
        unpacked = _decompress_zstd_frame(raw)
        if not unpacked.startswith(ZSTD_DICT_MAGIC):
            raise ValueError("ZSTD 解压后不是有效的字典文件（缺少 37a430ec 文件头）")
        return unpacked
    # 3. Encrypted iOS WeChat MsgDict.zstd: AES-256-CBC, key = ascii hex of md5("WCKey"), zero IV
    if len(raw) % 16 != 0:
        raise ValueError("无法识别的字典文件格式（既不是 ZSTD 字典，也不是 16 字节对齐的加密 MsgDict.zstd）")
    key = hashlib.md5(b"WCKey").hexdigest().encode("ascii")
    iv = b"\x00" * 16
    dec = AES.new(key, AES.MODE_CBC, iv).decrypt(raw)
    try:
        dec_unpadded = unpad(dec, 16)
    except ValueError:
        dec_unpadded = dec
    for candidate in (dec_unpadded, dec):
        if candidate.startswith(ZSTD_DICT_MAGIC):
            return candidate
        if candidate.startswith(ZSTD_MAGIC):
            unpacked = _decompress_zstd_frame(candidate)
            if unpacked.startswith(ZSTD_DICT_MAGIC):
                return unpacked
    raise ValueError("AES 解密 MsgDict.zstd 失败，请确认文件来自 iOS 版微信安装包（Payload/WeChat.app/MsgDict.zstd）")


def extract_ios_zstd_dict_from_file(path: Path | str) -> bytes:
    """Extract and decode ``MsgDict.zstd`` from either a direct file or an ``.ipa``/ZIP archive."""
    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"未找到文件：{src}")
    if src.suffix.lower() in (".ipa", ".zip") or zipfile.is_zipfile(src):
        with zipfile.ZipFile(src, "r") as zf:
            target_name = None
            for name in zf.namelist():
                lower = name.lower()
                if lower.endswith("/msgdict.zstd") or lower == "msgdict.zstd":
                    target_name = name
                    break
            if not target_name:
                raise ValueError(f"在安装包内未找到 MsgDict.zstd：{src.name}")
            raw = zf.read(target_name)
    else:
        raw = src.read_bytes()
    return decode_ios_zstd_dict_bytes(raw)


def bundled_ios_dict_path() -> Path | None:
    """Return the packaged dictionary if enabled, present, and matching its known MD5."""
    if not USE_BUNDLED_IOS_DICT:
        return None
    try:
        data = BUNDLED_IOS_DICT_PATH.read_bytes()
    except OSError:
        return None
    if not data.startswith(ZSTD_DICT_MAGIC) or hashlib.md5(data).hexdigest() != BUNDLED_IOS_DICT_MD5:
        return None
    return BUNDLED_IOS_DICT_PATH


def _user_ios_dict_path() -> Path | None:
    base = Path.home() / ".liwechat"
    for name in _FALLBACK_DICT_NAMES:
        cand = base / name
        if cand.is_file():
            return cand
    return None


def resolve_ios_dict_path(dict_path: Path | str | None = None) -> Path | None:
    """Pick the dictionary to use: explicit path, else user-installed, else the bundled one."""
    if dict_path is not None:
        p = Path(dict_path).expanduser().resolve()
        return p if p.is_file() else None
    return _user_ios_dict_path() or bundled_ios_dict_path()


def _dict_source(target: Path, explicit: bool) -> str:
    if explicit:
        return "explicit"
    return "bundled" if target == BUNDLED_IOS_DICT_PATH else "user"


def install_ios_zstd_dict(
    src_path: Path | str, dest_path: Path | None = None
) -> dict[str, Any]:
    """Extract, validate, and save the decoded ZSTD dictionary for reuse."""
    decoded = extract_ios_zstd_dict_from_file(src_path)
    dst = Path(dest_path).expanduser().resolve() if dest_path else DEFAULT_IOS_DICT_PATH.expanduser().resolve()
    _atomic_write_bytes(dst, decoded)
    return {
        "installed": True,
        "path": str(dst),
        "size_bytes": len(decoded),
        "dict_id": _parse_zstd_dict_id(decoded),
        "md5": hashlib.md5(decoded).hexdigest(),
    }


def get_ios_zstd_dict_status(dict_path: Path | None = None) -> dict[str, Any]:
    """Inspect whether an iOS WeChat ZSTD dictionary is available and valid.

    ``source`` is ``user`` (imported into ~/.liwechat), ``bundled`` (shipped with
    the program) or ``explicit`` (a path passed by the caller).
    """
    bundled_available = bundled_ios_dict_path() is not None
    target = resolve_ios_dict_path(dict_path)
    if target is None:
        return {
            "installed": False,
            "path": str(DEFAULT_IOS_DICT_PATH.expanduser().resolve()),
            "size_bytes": 0,
            "dict_id": None,
            "md5": None,
            "source": None,
            "bundled_available": bundled_available,
        }
    source = _dict_source(target, dict_path is not None)
    try:
        raw = target.read_bytes()
        decoded = decode_ios_zstd_dict_bytes(raw)
        return {
            "installed": True,
            "path": str(target),
            "size_bytes": len(decoded),
            "dict_id": _parse_zstd_dict_id(decoded),
            "md5": hashlib.md5(decoded).hexdigest(),
            "source": source,
            "bundled_available": bundled_available,
        }
    except Exception as exc:
        return {
            "installed": False,
            "path": str(target),
            "size_bytes": target.stat().st_size if target.is_file() else 0,
            "dict_id": None,
            "md5": None,
            "source": source,
            "bundled_available": bundled_available,
            "error": str(exc),
        }


_LOSSY_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _looks_like_lossy_text(text: str) -> bool:
    """True for real text with a couple of bad bytes; False for wrong-dictionary garbage."""
    bad = text.count("\ufffd")
    if bad == 0 or bad > 2 or len(text) < 3 or bad / len(text) > 0.34:
        return False
    return _LOSSY_CTRL_RE.search(text) is None


class IosZstdDecoder:
    """Decodes iOS WeChat WCDB ZSTD-compressed message payloads."""

    def __init__(self, dict_path: Path | str | None = None) -> None:
        self.dict_path: Path | None = resolve_ios_dict_path(dict_path)
        self.dict_id: int | None = None
        self._plain_dctx = zstd.ZstdDecompressor()
        self._dict_dctx: zstd.ZstdDecompressor | None = None
        # dict_id -> decompressor, so frames pick the dictionary they were written with.
        self._dctx_by_id: dict[int, zstd.ZstdDecompressor] = {}
        candidates: list[Path] = [self.dict_path] if self.dict_path is not None else []
        if dict_path is None:
            bundled = bundled_ios_dict_path()
            if bundled is not None and bundled not in candidates:
                candidates.append(bundled)
        for cand in candidates:
            try:
                decoded = decode_ios_zstd_dict_bytes(cand.read_bytes())
                did = _parse_zstd_dict_id(decoded)
                dctx = zstd.ZstdDecompressor(dict_data=zstd.ZstdCompressionDict(decoded))
            except Exception:
                continue
            if self._dict_dctx is None:
                # The first dictionary that loads is the primary one.
                self.dict_path, self.dict_id, self._dict_dctx = cand, did, dctx
            if did is not None:
                self._dctx_by_id.setdefault(did, dctx)

    @property
    def has_dict(self) -> bool:
        return self._dict_dctx is not None

    def decode_message_content(
        self, raw: bytes | bytearray | str | None
    ) -> tuple[str, dict[str, Any]]:
        """Return ``(decoded_text, meta)`` for a raw SQLite ``Message`` value.

        ``meta`` may contain ``zstd_compressed: True`` and ``zstd_dict_id: int``
        when a payload could not be decompressed because the matching dictionary
        is not installed yet.
        """
        if raw is None:
            return "", {}
        if isinstance(raw, str):
            return raw, {}
        data = bytes(raw)
        if not data.startswith(ZSTD_MAGIC):
            return data.decode("utf-8", errors="replace"), {}

        did = _parse_zstd_frame_dict_id(data)
        if did == 0:
            try:
                return _decompress_zstd_frame(data, self._plain_dctx).decode("utf-8", errors="replace"), {}
            except Exception:
                return "", {"zstd_compressed": True, "zstd_dict_id": 0}

        matched = self._dctx_by_id.get(did)
        tried: list[zstd.ZstdDecompressor] = []
        for dctx in (matched, self._dict_dctx):
            if dctx is None or any(dctx is t for t in tried):
                continue
            tried.append(dctx)
            try:
                out = _decompress_zstd_frame(data, dctx)
            except Exception:
                continue
            # zstd frames from WeChat carry no checksum, so a wrong dictionary that shares
            # the same dict_id can "succeed" with garbage. Clean UTF-8 is accepted as is;
            # a few bad bytes (e.g. a truncated emoji) only with the dict_id-matched dictionary.
            try:
                return out.decode("utf-8"), {}
            except UnicodeDecodeError:
                pass
            if dctx is matched:
                text = out.decode("utf-8", errors="replace")
                if _looks_like_lossy_text(text):
                    return text, {"utf8_replaced": text.count("\ufffd")}
        return "", {"zstd_compressed": True, "zstd_dict_id": did}


# Stable marker stored in / shown for undecoded compressed messages. SQL that looks for
# pending rows matches both this and the legacy marker written by older versions.
ZSTD_PENDING_MARKER = "待解压 · MsgDict.zstd"
ZSTD_LEGACY_MARKER = "需导入 MsgDict.zstd"


def zstd_placeholder(label: str) -> str:
    return f"[{label} · {ZSTD_PENDING_MARKER}]"


def zstd_placeholder_sql(column: str = "text_content") -> str:
    """SQL condition matching rows whose text is a (current or legacy) compressed placeholder."""
    return (
        f"({column} LIKE '%{ZSTD_PENDING_MARKER}%' OR {column} LIKE '%{ZSTD_LEGACY_MARKER}%')"
    )


_DEFAULT_GARBLED_PLACEHOLDER = zstd_placeholder("压缩消息")
_GARBLED_PLACEHOLDERS: dict[str, str] = {
    "text": zstd_placeholder("压缩消息"),
    "app": zstd_placeholder("压缩卡片/文件"),
    "file": zstd_placeholder("压缩文件消息"),
    "link": zstd_placeholder("压缩链接卡片"),
    "quote": zstd_placeholder("压缩引用消息"),
    "transfer": zstd_placeholder("压缩转账消息"),
    "redpacket": zstd_placeholder("压缩红包消息"),
    "sticker": zstd_placeholder("压缩表情"),
    "location": zstd_placeholder("压缩位置"),
    "card": zstd_placeholder("压缩名片"),
    "voip": zstd_placeholder("压缩通话记录"),
    "recall": zstd_placeholder("压缩撤回消息"),
    "system": zstd_placeholder("压缩系统消息"),
}


def is_zstd_garbled_text(text: str | None) -> bool:
    """Return True if ``text`` looks like undecoded ZSTD binary bytes decoded as UTF-8."""
    if not text:
        return False
    if text.startswith("(\ufffd/\ufffd"):
        return True
    if "\ufffd" in text:
        n_rep = text.count("\ufffd")
        if n_rep >= 8 and n_rep / max(len(text), 1) >= 0.15:
            return True
    return False


_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_zstd_text(
    text: str | None,
    msg_type: str | None = None,
    *,
    sender_id: str | None = None,
) -> str | None:
    """Mask undecoded ZSTD binary garbage, preserving clean Chinese prefixes before binary tails."""
    if is_zstd_garbled_text(text):
        return _GARBLED_PLACEHOLDERS.get(str(msg_type or ""), _DEFAULT_GARBLED_PLACEHOLDER)
    if text and is_zstd_garbled_text(sender_id):
        prefix = _CTRL_CHAR_RE.split(text, maxsplit=1)[0].rstrip()
        if len(prefix) >= 4 and "\ufffd" not in prefix and not prefix.startswith("<"):
            return f"{prefix}… [尾部压缩数据未解压]"
        return _GARBLED_PLACEHOLDERS.get(str(msg_type or ""), _DEFAULT_GARBLED_PLACEHOLDER)
    return text


def sanitize_sender_name(sender_id: str | None, display_name: str | None) -> str:
    """Mask garbled ZSTD group sender prefixes as ``未知群成员``."""
    if is_zstd_garbled_text(display_name):
        return "未知群成员"
    if display_name:
        return display_name
    if is_zstd_garbled_text(sender_id):
        return "未知群成员"
    return sender_id or "未知"
