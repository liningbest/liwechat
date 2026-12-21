"""Optional SILK voice decoder (uses ``silk-python`` when installed)."""

from __future__ import annotations

import io
import wave


def decode_silk_to_wav(silk_bytes: bytes, sample_rate: int = 24000) -> bytes | None:
    """Decode WeChat SILK voice payload into PCM WAV bytes.

    Returns ``None`` cleanly when optional ``silk-python`` is not installed
    or when the payload cannot be decoded.
    """
    if not silk_bytes:
        return None
    try:
        import pysilk  # type: ignore[import-not-found]
    except ImportError:
        return None

    try:
        # Only decode SILK payloads; non-SILK blobs (e.g. OPUS_RAW_V1) return None cleanly.
        if not silk_bytes.startswith((b"\x02#!SILK", b"#!SILK")):
            return None
        # WeChat SILK blobs carry a leading 0x02 byte before '#!SILK_V3'.
        payload = silk_bytes[1:] if silk_bytes.startswith(b"\x02#!SILK") else silk_bytes
        out_pcm = io.BytesIO()
        pysilk.decode(io.BytesIO(payload), out_pcm, sample_rate)
        pcm = out_pcm.getvalue()
        if not pcm:
            return None
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)
        return buf.getvalue()
    except Exception:
        return None
