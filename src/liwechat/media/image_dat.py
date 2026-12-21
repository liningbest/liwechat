"""Decode WeChat image ``.dat`` files (legacy XOR, v4 V1/V2 AES+XOR, and wxgf/HEVC)."""

from __future__ import annotations

import glob
import hashlib
import io
import os
import re
import struct
from pathlib import Path

V1_SIG = b"\x07\x08V1\x08\x07"
V2_SIG = b"\x07\x08V2\x08\x07"
V1_KEY = b"cfcd208495d565ef"  # md5("0")[:16]

_MAGICS = [
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"II*\x00", "tif"),
    (b"MM\x00*", "tif"),
    (b"RIFF", "webp"),
    (b"wxgf", "wxgf"),
]


def detect_ext(buf: bytes) -> str | None:
    for sig, ext in _MAGICS:
        if buf.startswith(sig):
            return ext
    return None


def _aligned_aes(aes_size: int) -> int:
    # WeChat appends a full PKCS7 block even when aes_size is already 16-byte aligned.
    return aes_size + (16 - aes_size % 16) if aes_size % 16 else aes_size + 16


def encode_v1_dat(raw_image: bytes, aes_size: int | None = None, xor_size: int = 0) -> bytes:
    """Encode raw image bytes as a WeChat v4 V1 ``.dat`` payload (useful for testing)."""
    from Crypto.Cipher import AES

    a_len = len(raw_image) if aes_size is None else min(aes_size, len(raw_image))
    xor_size = min(xor_size, len(raw_image) - a_len)
    plain_a = raw_image[:a_len]
    mid = raw_image[a_len : len(raw_image) - xor_size] if xor_size else raw_image[a_len:]
    tail = raw_image[len(raw_image) - xor_size :] if xor_size else b""

    pad_len = 16 - (len(plain_a) % 16)
    padded = plain_a + bytes([pad_len]) * pad_len
    enc_a = AES.new(V1_KEY, AES.MODE_ECB).encrypt(padded)
    header = V1_SIG + struct.pack("<II", a_len, xor_size) + b"\x00"
    return header + enc_a + mid + tail


def decode_dat(
    data: bytes,
    aes_key: bytes | str | None = None,
    xor_byte: int | None = None,
) -> tuple[bytes, str] | None:
    """Decode a ``.dat`` payload to ``(image_bytes, ext)`` or ``None``."""
    if not data or len(data) < 6:
        return None

    # Legacy single-byte XOR format
    if data[:3] != b"\x07\x08\x56":
        for magic, ext in _MAGICS:
            if ext in ("webp", "wxgf"):
                continue
            key_byte = data[0] ^ magic[0]
            limit = min(len(magic), len(data))
            if all((data[i] ^ key_byte) == magic[i] for i in range(limit)):
                return bytes(b ^ key_byte for b in data), ext
        return None

    if len(data) < 15:
        return None
    aes_size, xor_size = struct.unpack_from("<II", data, 6)

    if data[3] == 0x31:  # V1
        key = V1_KEY
    elif data[3] == 0x32:  # V2
        if not aes_key:
            return None
        key = aes_key.encode("ascii") if isinstance(aes_key, str) else aes_key
    else:
        return None

    key = key[:16]
    if len(key) != 16:
        return None

    from Crypto.Cipher import AES

    aligned = _aligned_aes(aes_size)
    enc = data[15 : 15 + aligned]
    if len(enc) < 16:
        return None
    try:
        plain_a = AES.new(key, AES.MODE_ECB).decrypt(enc[: (len(enc) // 16) * 16])
    except Exception:
        return None

    if plain_a:
        pad = plain_a[-1]
        if 1 <= pad <= 16 and plain_a[-pad:] == bytes([pad]) * pad:
            plain_a = plain_a[:-pad]

    raw = data[15 + aligned : len(data) - xor_size] if xor_size else data[15 + aligned :]
    tail = data[len(data) - xor_size :] if xor_size else b""
    if xor_size:
        xb = (tail[-1] ^ 0xD9) if xor_byte is None else xor_byte
        xored = bytes(b ^ xb for b in tail)
    else:
        xored = b""

    out = plain_a + raw + xored
    ext = detect_ext(out)
    return (out, ext) if ext else None


def wxgf_to_jpeg(wxgf_bytes: bytes) -> bytes | None:
    """Decode a ``wxgf`` (HEVC Annex-B) container to JPEG using optional PyAV."""
    idx = wxgf_bytes.find(b"\x00\x00\x00\x01")
    if idx < 0:
        return None
    try:
        import av  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        cont = av.open(io.BytesIO(wxgf_bytes[idx:]), format="hevc")
        try:
            for frame in cont.decode(video=0):
                img = frame.to_image().convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=88)
                return buf.getvalue()
        finally:
            cont.close()
    except Exception:
        return None
    return None


def decode_to_displayable(
    data: bytes,
    aes_key: bytes | str | None = None,
    xor_byte: int | None = None,
) -> tuple[bytes, str] | None:
    """Decode a ``.dat`` file and convert ``wxgf`` to JPEG when PyAV is available."""
    res = decode_dat(data, aes_key=aes_key, xor_byte=xor_byte)
    if not res:
        return None
    img, ext = res
    if ext == "wxgf":
        jpg = wxgf_to_jpeg(img)
        if jpg:
            return jpg, "jpg"
    return img, ext


def derive_v4_image_key(account_dir: Path | str) -> tuple[str | None, int | None]:
    """Offline derive WeChat 4.x V2 image AES key + XOR byte from ``kvcomm`` cache."""
    acct = Path(account_dir)
    acct_id = acct.name
    suffix = acct_id.rsplit("_", 1)[1] if "_" in acct_id else ""
    docs = acct.parent  # .../xwechat_files
    patterns = [
        str(docs / ".." / "app_data" / "**" / "kvcomm" / "key_*_*.statistic"),
        str(docs / ".." / "**" / "key_*_*.statistic"),
    ]
    seen: list[int] = []
    found_uin: int | None = None
    for pat in patterns:
        for f in glob.glob(pat, recursive=True):
            m = re.search(r"key_(\d+)_", os.path.basename(f))
            if not m:
                continue
            uin = int(m.group(1))
            seen.append(uin)
            if not suffix or hashlib.md5(str(uin).encode()).hexdigest()[:4] == suffix:
                found_uin = uin
                break
        if found_uin is not None:
            break

    if found_uin is None:
        found_uin = seen[0] if seen else None
    if found_uin is None:
        return None, None

    wxid = acct_id.rsplit("_", 1)[0] if "_" in acct_id else acct_id
    aes_key = hashlib.md5(f"{found_uin}{wxid}".encode("utf-8")).hexdigest()[:16]
    return aes_key, found_uin & 0xFF
