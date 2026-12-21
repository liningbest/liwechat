"""SHA-256 content-addressed media storage (MediaCAS)."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

_EXT_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_COPY_CHUNK = 1024 * 1024  # 1 MiB
_CLONEFILE_FN = None
if sys.platform == "darwin":
    try:
        _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        _fn = _libc.clonefile
        _fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        _fn.restype = ctypes.c_int
        _CLONEFILE_FN = _fn
    except Exception:
        _CLONEFILE_FN = None


def _try_apfs_clone(src: Path, dst: Path) -> bool:
    """Attempt zero-copy APFS clonefile on macOS; returns False on fallback."""
    if _CLONEFILE_FN is None:
        return False
    try:
        rc = _CLONEFILE_FN(os.fsencode(src), os.fsencode(dst), 0)
        return rc == 0
    except Exception:
        return False


def _sanitize_ext(ext: str | None) -> str:
    if not ext:
        return "bin"
    cleaned = _EXT_CLEAN_RE.sub("", ext.lower().lstrip("."))
    return cleaned[:16] if cleaned else "bin"


class MediaCAS:
    """Stores media blobs at ``<root>/media/<sha256[:2]>/<sha256>.<ext>``."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.media_dir = self.root / "media"
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def _rel_path(self, sha256: str, ext: str) -> str:
        return f"media/{sha256[:2]}/{sha256}.{ext}"

    def resolve(self, rel_path: str) -> Path:
        return self.root / rel_path

    def put_bytes(self, data: bytes, ext: str) -> tuple[str, str, bool]:
        """Store raw bytes atomically.

        Returns ``(sha256, rel_path, is_new)``.
        """
        norm_ext = _sanitize_ext(ext)
        digest = hashlib.sha256(data).hexdigest()
        rel = self._rel_path(digest, norm_ext)
        dst = self.resolve(rel)
        if dst.exists():
            return digest, rel, False

        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=dst.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            if not dst.exists():
                os.replace(tmp_name, dst)
                return digest, rel, True
            os.unlink(tmp_name)
            return digest, rel, False
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def put_file(self, src: Path, ext: str | None = None) -> tuple[str, str, int, bool]:
        """Stream-hash a file into CAS, using zero-copy APFS clonefile on macOS when possible.

        Returns ``(sha256, rel_path, size_bytes, is_new)``.
        """
        src_path = Path(src)
        norm_ext = _sanitize_ext(ext if ext is not None else src_path.suffix)
        hasher = hashlib.sha256()
        size = 0
        with open(src_path, "rb") as rfh:
            while True:
                chunk = rfh.read(_COPY_CHUNK)
                if not chunk:
                    break
                hasher.update(chunk)
                size += len(chunk)

        digest = hasher.hexdigest()
        rel = self._rel_path(digest, norm_ext)
        dst = self.resolve(rel)
        if dst.exists():
            return digest, rel, size, False

        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=dst.parent)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            # clonefile requires the destination path NOT to exist.
            tmp_path.unlink(missing_ok=True)
            if not _try_apfs_clone(src_path, tmp_path):
                with open(src_path, "rb") as rfh, open(tmp_path, "wb") as wfh:
                    shutil.copyfileobj(rfh, wfh, length=_COPY_CHUNK)
            if not dst.exists():
                os.replace(tmp_path, dst)
                return digest, rel, size, True
            tmp_path.unlink(missing_ok=True)
            return digest, rel, size, False
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def verify_asset(self, sha256: str, rel_path: str, expected_size: int) -> tuple[bool, str]:
        """Verify existence, size, and SHA-256 digest of a stored media blob."""
        path = self.resolve(rel_path)
        if not path.is_file():
            return False, "missing"
        actual_size = path.stat().st_size
        if actual_size != expected_size:
            return False, f"size_mismatch:{actual_size}!={expected_size}"
        hasher = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_COPY_CHUNK)
                if not chunk:
                    break
                hasher.update(chunk)
        digest = hasher.hexdigest()
        if digest != sha256:
            return False, f"hash_mismatch:{digest[:12]}"
        return True, "ok"

    def get_displayable_file(
        self, sha256: str, rel_path: str, ext: str | None = None
    ) -> tuple[Path, str | None, str | None]:
        """Return ``(path, override_mime_type, override_ext)`` transcoding SILK/wxgf with disk cache."""
        orig_path = self.resolve(rel_path)
        if not orig_path.is_file():
            return orig_path, None, None
        norm_ext = _sanitize_ext(ext or orig_path.suffix)
        try:
            with open(orig_path, "rb") as fh:
                head = fh.read(16)
        except OSError:
            return orig_path, None, None

        cache_dir = self.root / "cache" / sha256[:2]

        # SILK voice -> WAV
        if norm_ext in ("aud", "silk", "slk") or head.startswith((b"#!SILK", b"\x02#!SILK")):
            cached = cache_dir / f"{sha256}.wav"
            if cached.is_file() and cached.stat().st_size > 44:
                return cached, "audio/wav", ".wav"
            try:
                from ..media.voice import decode_silk_to_wav

                wav_bytes = decode_silk_to_wav(orig_path.read_bytes())
                if wav_bytes:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".wav", dir=cache_dir)
                    with os.fdopen(fd, "wb") as wfh:
                        wfh.write(wav_bytes)
                    os.replace(tmp_name, cached)
                    return cached, "audio/wav", ".wav"
            except Exception:
                pass
            return orig_path, None, None

        # wxgf (HEVC) image -> JPEG
        if norm_ext == "wxgf" or head.startswith(b"wxgf"):
            cached = cache_dir / f"{sha256}.jpg"
            if cached.is_file() and cached.stat().st_size > 0:
                return cached, "image/jpeg", ".jpg"
            try:
                from ..media.image_dat import wxgf_to_jpeg

                jpg_bytes = wxgf_to_jpeg(orig_path.read_bytes())
                if jpg_bytes:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".jpg", dir=cache_dir)
                    with os.fdopen(fd, "wb") as wfh:
                        wfh.write(jpg_bytes)
                    os.replace(tmp_name, cached)
                    return cached, "image/jpeg", ".jpg"
            except Exception:
                pass
            return orig_path, None, None

        return orig_path, None, None
