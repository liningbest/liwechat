"""Inspector & integrity checker for WeChat 4.x official Roam backups (``RMFH``/``RMFT``).

WeChat 4.x desktop "Backup & Restore" writes plaintext protobuf metadata files
(``roam_device_info.dat``, ``alt_name.dat``, ``pkg_info.dat``, ``detail.dat``)
alongside ``RMFH``/``RMFT`` AES-GCM encrypted payload containers whose master
keys live on the mobile device, not on macOS/Windows.

This module parses all plaintext metadata, infers conversation time ranges from
package filenames, and verifies ``RMFH``/``RMFT`` frame integrity instantaneously
by reading only the first and last 128 bytes of each file.
"""

from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

RMFH_MAGIC = b"RMFH"
RMFT_MAGIC = b"RMFT"
RMFH_BLOCK_SIZE = 128
PKG_PREFIX = "WXGBACKUPPACKAGEPREFIX_"
_TS_RANGE_RE = re.compile(r"^(\d{10,13})-(\d{10,13})(?:\.|$)")


# --------------------------------------------------------------------------- #
# Minimal pure-Python Protobuf wire decoder
# --------------------------------------------------------------------------- #
def _decode_varint(buf: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    n = len(buf)
    while idx < n:
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")
    raise ValueError("truncated varint")


def decode_protobuf(data: bytes, max_depth: int = 6) -> list[tuple[int, str, Any]]:
    """Decode raw Protobuf wire bytes into ``(field_no, wire_kind, value)`` tuples.

    ``wire_kind`` is one of ``"varint"``, ``"fixed64"``, ``"fixed32"``, ``"bytes"``.
    For nested messages or UTF-8 strings, call the helper accessors below on the
    raw ``bytes`` payload rather than guessing eagerly.
    """
    out: list[tuple[int, str, Any]] = []
    idx = 0
    n = len(data)
    while idx < n:
        tag, idx = _decode_varint(data, idx)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if field_no == 0:
            raise ValueError("invalid field number 0")
        if wire_type == 0:
            val, idx = _decode_varint(data, idx)
            out.append((field_no, "varint", val))
        elif wire_type == 1:
            if idx + 8 > n:
                raise ValueError("truncated fixed64")
            val = int.from_bytes(data[idx : idx + 8], "little")
            idx += 8
            out.append((field_no, "fixed64", val))
        elif wire_type == 2:
            length, idx = _decode_varint(data, idx)
            if idx + length > n:
                raise ValueError("truncated length-delimited field")
            out.append((field_no, "bytes", data[idx : idx + length]))
            idx += length
        elif wire_type == 5:
            if idx + 4 > n:
                raise ValueError("truncated fixed32")
            val = int.from_bytes(data[idx : idx + 4], "little")
            idx += 4
            out.append((field_no, "fixed32", val))
        else:
            raise ValueError(f"unsupported wire type {wire_type}")
    return out


def _first_field(fields: list[tuple[int, str, Any]], num: int, kind: str | None = None) -> Any:
    for fn, wk, val in fields:
        if fn == num and (kind is None or wk == kind):
            return val
    return None


def _all_fields(fields: list[tuple[int, str, Any]], num: int, kind: str | None = None) -> list[Any]:
    return [val for fn, wk, val in fields if fn == num and (kind is None or wk == kind)]


def _as_utf8(raw: bytes | None) -> str | None:
    if not isinstance(raw, (bytes, bytearray)):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _try_decode(raw: bytes | None) -> list[tuple[int, str, Any]]:
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return []
    try:
        return decode_protobuf(bytes(raw))
    except ValueError:
        return []


# --------------------------------------------------------------------------- #
# RMFH / RMFT frame inspection
# --------------------------------------------------------------------------- #
@dataclass
class RmfhCheck:
    path: str
    size_bytes: int
    valid: bool
    reason: str
    version: int | None = None
    cipher_flag: int | None = None
    nonce_hex: str | None = None
    tag_hex: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def inspect_rmfh_file(path: Path | str) -> RmfhCheck:
    """Validate an ``RMFH``/``RMFT`` container by inspecting only its head & tail."""
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as exc:
        return RmfhCheck(path=str(p), size_bytes=0, valid=False, reason=f"stat_error:{exc}")

    if size < RMFH_BLOCK_SIZE * 2:
        return RmfhCheck(
            path=str(p), size_bytes=size, valid=False, reason="too_small_for_rmfh_rmft"
        )

    try:
        with open(p, "rb") as fh:
            head = fh.read(RMFH_BLOCK_SIZE)
            fh.seek(-RMFH_BLOCK_SIZE, os.SEEK_END)
            tail = fh.read(RMFH_BLOCK_SIZE)
    except OSError as exc:
        return RmfhCheck(path=str(p), size_bytes=size, valid=False, reason=f"read_error:{exc}")

    if head[:4] != RMFH_MAGIC:
        return RmfhCheck(path=str(p), size_bytes=size, valid=False, reason="bad_rmfh_magic")
    if tail[:4] != RMFT_MAGIC:
        return RmfhCheck(path=str(p), size_bytes=size, valid=False, reason="bad_rmft_magic")

    version = int.from_bytes(head[8:10], "little")
    cipher_flag = head[10]
    nonce_hex = head[19:31].hex()
    tag_hex = tail[10:26].hex()
    return RmfhCheck(
        path=str(p),
        size_bytes=size,
        valid=True,
        reason="ok",
        version=version,
        cipher_flag=cipher_flag,
        nonce_hex=nonce_hex,
        tag_hex=tag_hex,
    )


# --------------------------------------------------------------------------- #
# Roam backup scanner
# --------------------------------------------------------------------------- #
@dataclass
class RoamPackageInfo:
    account_hash: str
    pkg_id: str
    package_name: str | None = None
    device_name: str | None = None
    chat_wxids: list[str] = field(default_factory=list)
    reported_size_bytes: int | None = None
    detail_size_bytes: int | None = None
    backup_ts: int | None = None
    min_ts: int | None = None
    max_ts: int | None = None
    chat_package_count: int = 0
    index_file_count: int = 0
    media_file_count: int = 0
    rmfh_file_count: int = 0
    total_size_bytes: int = 0
    corrupt_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RoamBackupReport:
    format: str
    root_path: str
    account_hint: str | None = None
    roam_id: str | None = None
    ilink_sdk_id: str | None = None
    package_name: str | None = None
    device_name: str | None = None
    chat_wxids: list[str] = field(default_factory=list)
    packages: list[RoamPackageInfo] = field(default_factory=list)
    total_size_bytes: int = 0
    file_count: int = 0
    media_file_count: int = 0
    rmfh_file_count: int = 0
    min_ts: int | None = None
    max_ts: int | None = None
    backup_ts: int | None = None
    integrity_ok: bool = False
    integrity_detail: str = ""
    corrupt_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["packages"] = [p.to_dict() for p in self.packages]
        return d


def _parse_ts_range(name: str) -> tuple[int, int] | None:
    m = _TS_RANGE_RE.match(name)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    # Normalize millisecond timestamps to seconds.
    if a > 10_000_000_000:
        a //= 1000
    if b > 10_000_000_000:
        b //= 1000
    return (min(a, b), max(a, b))


def _parse_pkg_info(path: Path, pkg: RoamPackageInfo) -> None:
    fields = _try_decode(path.read_bytes())
    raw_name = _as_utf8(_first_field(fields, 3, "bytes"))
    if raw_name:
        pkg.package_name = (
            raw_name[len(PKG_PREFIX) :] if raw_name.startswith(PKG_PREFIX) else raw_name
        )

    dev_fields = _try_decode(_first_field(fields, 4, "bytes"))
    dev_name = _as_utf8(_first_field(dev_fields, 4, "bytes"))
    if dev_name:
        pkg.device_name = dev_name

    # Field 6 holds nested chat descriptor entries containing wxid strings.
    wxids: list[str] = []
    for f6_raw in _all_fields(fields, 6, "bytes"):
        for f1_raw in _all_fields(_try_decode(f6_raw), 1, "bytes"):
            inner_1 = _first_field(_try_decode(f1_raw), 1, "bytes")
            wxid = _as_utf8(_first_field(_try_decode(inner_1), 1, "bytes"))
            if wxid and wxid not in wxids:
                wxids.append(wxid)
    pkg.chat_wxids = wxids

    meta10 = _try_decode(_first_field(fields, 10, "bytes"))
    rep_size = _first_field(meta10, 1, "varint")
    bak_ts = _first_field(meta10, 2, "varint")
    if isinstance(rep_size, int):
        pkg.reported_size_bytes = rep_size
    if isinstance(bak_ts, int):
        pkg.backup_ts = bak_ts


def _is_rmfh_candidate(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == RMFH_MAGIC
    except OSError:
        return False


def _normalize_dir(root_dir: Path | str) -> Path:
    if isinstance(root_dir, str):
        cleaned = root_dir.strip().strip("'\"")
        return Path(cleaned).expanduser().resolve()
    return Path(root_dir).expanduser().resolve()


def _permission_error_message(root: Path) -> str:
    return (
        f"无权读取目录 {root} (Permission denied)。"
        "macOS 默认拦截读取 ~/Library/Containers/com.tencent.xinWeChat/；"
        "请给终端开启「系统设置 → 隐私与安全性 → 完全磁盘访问权限」，"
        "或将备份文件夹复制到桌面/其他目录后再扫描。"
    )


def _is_roam_account_dir(directory: Path) -> bool:
    if (directory / "roam_device_info.dat").is_file():
        return True
    try:
        entries = list(directory.iterdir())
    except PermissionError:
        return False
    return any(e.is_dir() and (e / "files").is_dir() for e in entries)


def scan_roam_backups(root_dir: Path | str) -> list[RoamBackupReport]:
    """Scan either a single Roam account backup dir or a parent ``Backup/`` dir."""
    root = _normalize_dir(root_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Backup directory not found: {root}")
    try:
        entries = sorted(root.iterdir())
    except PermissionError as exc:
        raise PermissionError(_permission_error_message(root)) from exc

    if _is_roam_account_dir(root):
        return [scan_roam_backup(root)]

    children = [e for e in entries if e.is_dir() and _is_roam_account_dir(e)]
    if children:
        return [scan_roam_backup(c) for c in children]

    return [scan_roam_backup(root)]


def scan_roam_backup(root_dir: Path | str) -> RoamBackupReport:
    """Scan a WeChat 4.x official Roam backup directory read-only."""
    root = _normalize_dir(root_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"Backup directory not found: {root}")

    try:
        top_entries = sorted(root.iterdir())
    except PermissionError as exc:
        raise PermissionError(_permission_error_message(root)) from exc

    report = RoamBackupReport(
        format="wechat_v4_roam",
        root_path=str(root),
        account_hint=root.name,
    )

    roam_info_path = root / "roam_device_info.dat"
    if roam_info_path.is_file():
        rfields = _try_decode(roam_info_path.read_bytes())
        report.roam_id = _as_utf8(_first_field(rfields, 1, "bytes"))
        report.ilink_sdk_id = _as_utf8(_first_field(rfields, 5, "bytes"))

    all_wxids: list[str] = []
    all_corrupt: list[str] = []
    pkg_names: list[str] = []
    dev_names: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in sorted(filenames):
            if fn == ".DS_Store":
                continue
            p = Path(dirpath) / fn
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            report.file_count += 1
            report.total_size_bytes += sz

            if _is_rmfh_candidate(p):
                report.rmfh_file_count += 1
                chk = inspect_rmfh_file(p)
                if not chk.valid:
                    all_corrupt.append(f"{p.relative_to(root)} ({chk.reason})")

    # Walk structured account/files/<pkg_id> trees.
    for entry in top_entries:
        if not entry.is_dir():
            continue
        files_dir = entry / "files"
        if not files_dir.is_dir():
            continue
        account_hash = entry.name

        for pkg_dir in sorted(files_dir.iterdir()):
            if not pkg_dir.is_dir():
                continue
            pkg = RoamPackageInfo(account_hash=account_hash, pkg_id=pkg_dir.name)

            pkg_info_path = pkg_dir / "pkg_info.dat"
            if pkg_info_path.is_file():
                _parse_pkg_info(pkg_info_path, pkg)
                if pkg.package_name and pkg.package_name not in pkg_names:
                    pkg_names.append(pkg.package_name)
                if pkg.device_name and pkg.device_name not in dev_names:
                    dev_names.append(pkg.device_name)
                for w in pkg.chat_wxids:
                    if w not in all_wxids:
                        all_wxids.append(w)

            detail_path = pkg_dir / "detail.dat"
            if detail_path.is_file():
                df = _try_decode(detail_path.read_bytes())
                dsize = _first_field(df, 1, "varint")
                if isinstance(dsize, int):
                    pkg.detail_size_bytes = dsize

            for dp, dns, fns in os.walk(pkg_dir):
                dns.sort()
                parent_name = Path(dp).name
                for fn in sorted(fns):
                    if fn == ".DS_Store":
                        continue
                    fp = Path(dp) / fn
                    try:
                        fsz = fp.stat().st_size
                    except OSError:
                        continue
                    pkg.total_size_bytes += fsz

                    rng = _parse_ts_range(fn)
                    if rng is not None:
                        lo, hi = rng
                        pkg.min_ts = lo if pkg.min_ts is None else min(pkg.min_ts, lo)
                        pkg.max_ts = hi if pkg.max_ts is None else max(pkg.max_ts, hi)

                    if parent_name == "ChatPackage":
                        pkg.chat_package_count += 1
                    elif parent_name == "Index":
                        pkg.index_file_count += 1
                    elif parent_name == "Media":
                        pkg.media_file_count += 1

                    if _is_rmfh_candidate(fp):
                        pkg.rmfh_file_count += 1
                        chk = inspect_rmfh_file(fp)
                        if not chk.valid:
                            pkg.corrupt_files.append(f"{fp.relative_to(root)} ({chk.reason})")

            report.media_file_count += pkg.media_file_count
            if pkg.min_ts is not None:
                report.min_ts = pkg.min_ts if report.min_ts is None else min(report.min_ts, pkg.min_ts)
            if pkg.max_ts is not None:
                report.max_ts = pkg.max_ts if report.max_ts is None else max(report.max_ts, pkg.max_ts)
            if pkg.backup_ts is not None:
                report.backup_ts = (
                    pkg.backup_ts if report.backup_ts is None else max(report.backup_ts, pkg.backup_ts)
                )
            report.packages.append(pkg)

    report.package_name = ", ".join(pkg_names) if pkg_names else None
    report.device_name = ", ".join(dev_names) if dev_names else None
    report.chat_wxids = all_wxids
    report.corrupt_files = all_corrupt
    report.integrity_ok = len(all_corrupt) == 0 and report.rmfh_file_count > 0
    if report.rmfh_file_count == 0:
        report.integrity_detail = "no_rmfh_files_found"
    elif all_corrupt:
        report.integrity_detail = f"{len(all_corrupt)}_corrupt_files"
    else:
        report.integrity_detail = f"all_{report.rmfh_file_count}_rmfh_files_valid"
    return report
