"""iPhone Finder/iTunes local backup importer for WeChat (zero SIP / zero key needed).

On iOS, WeChat stores its core SQLite databases (``WCDB_Contact.sqlite``,
``message_*.sqlite`` / ``MM.sqlite``) unencrypted inside the app sandbox, so an
unencrypted Finder/iTunes backup can be imported directly into a ``liwechat``
Vault — complete with contacts, messages, images, videos, voice, and files.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import ntpath
import os
import plistlib
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from ..sqlite_util import sqlite_ro_uri
from ..jobs import JobCancelledError
from ..media.image_dat import detect_ext
from ..media.ios_zstd import IosZstdDecoder, zstd_placeholder, zstd_placeholder_sql
from ..media.voice import decode_silk_to_wav
from ..vault import ContactInput, MessageInput, VaultStore
from ..vault.schema import tokenize_for_fts
from ..vault.store import compute_dedup_key, opendata_misfiled_sql
from .official_backup import _as_utf8, _first_field, _try_decode
from .wechat_db import (
    BASE_MSG_TYPES,
    _strip_group_prefix,
    parse_wechat_xml_message,
)

DEFAULT_IOS_BACKUP_ROOT = Path("~/Library/Application Support/MobileSync/Backup").expanduser()


def default_ios_backup_roots(platform: str | None = None, env: dict[str, str] | None = None) -> list[Path]:
    """Folders where this OS keeps local iPhone backups, most common first.

    Windows has two: the "Apple Devices" app / Microsoft Store iTunes use
    ``%USERPROFILE%\\Apple\\MobileSync\\Backup``; iTunes downloaded from apple.com uses
    ``%APPDATA%\\Apple Computer\\MobileSync\\Backup``.
    """
    plat = platform or sys.platform
    if plat == "darwin":
        return [DEFAULT_IOS_BACKUP_ROOT]
    if plat == "win32":
        e = os.environ if env is None else env
        profile = e.get("USERPROFILE") or str(Path.home())
        appdata = e.get("APPDATA") or ntpath.join(profile, "AppData", "Roaming")
        return [
            Path(ntpath.join(profile, "Apple", "MobileSync", "Backup")),
            Path(ntpath.join(appdata, "Apple Computer", "MobileSync", "Backup")),
        ]
    return []


def _backup_tool(platform: str | None = None) -> str:
    """Name of the app that makes iPhone backups on this OS, ready to drop into 「在…里」."""
    plat = platform or sys.platform
    if plat == "win32":
        return " iTunes 或「Apple 设备」App "
    return "访达"


def _permission_hint(platform: str | None = None) -> str:
    plat = platform or sys.platform
    if plat == "win32":
        return (
            "请确认当前 Windows 账户能打开这个文件夹（右键 → 属性 → 安全 可查看权限）；"
            "也可以把备份文件夹拷到自己的用户目录下再选。"
        )
    return (
        "请在「系统设置 → 隐私与安全性」里给 LiWeChat 打开「完全磁盘访问权限」；"
        "如果备份在移动硬盘上，还要在「文件与文件夹」里允许访问「可移除的宗卷」。"
    )
WECHAT_IOS_DOMAIN = "AppDomain-com.tencent.xin"
_ACCT_HASH_RE = re.compile(r"^Documents/([0-9a-fA-F]{32})/DB/", re.IGNORECASE)
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _is_wechat_db_file(rel: str) -> bool:
    return rel.endswith((".sqlite", ".db"))


def _wechat_db_paths(conn: sqlite3.Connection, max_top_entries: int = 5000) -> dict[str, list[str]]:
    """``{account_hash: [relativePath of each file under Documents/<hash>/DB/]}`` from Manifest.db.

    Real Manifest.db files reach several GB (millions of rows). Listing ``Documents/%`` walks
    almost all of WeChat's rows, which on an external hard disk takes minutes. Instead this does a
    skip-scan over the (domain, relativePath) index: one seek per top-level ``Documents/<name>``
    entry, then one narrow range per account's ``DB/`` folder — a few hundred page reads in all.
    Byte order matters here: ``'0'`` is the character right after ``'/'``, so ``'<prefix>0'`` is
    the first key past everything inside ``'<prefix>/'``.
    """
    tops: list[str] = []
    key = "Documents/"
    for _ in range(max_top_entries):
        row = conn.execute(
            "SELECT relativePath FROM Files WHERE domain = ? AND relativePath > ? AND relativePath < 'Documents0' "
            "ORDER BY relativePath LIMIT 1",
            (WECHAT_IOS_DOMAIN, key),
        ).fetchone()
        if row is None or not isinstance(row[0], str):
            break
        top = row[0][len("Documents/"):].split("/", 1)[0]
        if not top:
            break
        tops.append(top)
        key = f"Documents/{top}0"
    out: dict[str, list[str]] = {}
    for top in tops:
        if not _HEX32_RE.match(top):
            continue
        lo = f"Documents/{top}/DB/"
        rels = [
            str(r[0])
            for r in conn.execute(
                "SELECT relativePath FROM Files WHERE domain = ? AND relativePath >= ? AND relativePath < ? "
                "ORDER BY relativePath",
                (WECHAT_IOS_DOMAIN, lo, f"Documents/{top}/DB0"),
            )
            if isinstance(r[0], str)
        ]
        if rels:
            out[top.lower()] = rels
    return out
_CHAT_TABLE_RE = re.compile(r"^Chat_([0-9a-fA-F]{32})$")


@dataclass
class IosBackupInfo:
    path: str
    udid: str
    device_name: str | None = None
    product_version: str | None = None
    last_backup_ts: int | None = None
    is_encrypted: bool = False
    account_hashes: list[str] = field(default_factory=list)
    has_wechat: bool = False
    # Where the backup really lives (after following symlinks): internal / external / other / network.
    # The system backup folder is often a symlink to an external drive.
    location: str = "internal"
    volume_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_plist(path: Path) -> dict[str, Any]:
    try:
        with open(path, "rb") as fh:
            data = plistlib.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# Reading a large backup's Manifest.db (several GB, possibly on an external hard disk) is the slow
# part of every backup listing and check. Results are kept per backup and reused for as long as
# the backup's own files are unchanged (a new Finder backup rewrites Manifest.db and Info.plist),
# so switching back to the Backups page answers instantly.
_BACKUP_CACHE_LOCK = threading.Lock()
_INFO_CACHE: dict[str, tuple[tuple, IosBackupInfo]] = {}
_BLOB_CACHE: dict[str, tuple[tuple, float, tuple[int, int, int, int]]] = {}
_BLOB_CACHE_TTL_S = 30 * 60
_CACHE_MAX = 64


def _backup_cache_key(backup_dir: Path) -> tuple | None:
    try:
        parts = []
        for name in ("Manifest.db", "Manifest.plist", "Info.plist"):
            try:
                st = (backup_dir / name).stat()
                parts.append((name, st.st_size, st.st_mtime_ns))
            except FileNotFoundError:
                parts.append((name, None, None))
        return (str(backup_dir.resolve()), tuple(parts))
    except OSError:
        return None


def _cache_put(cache: dict, key: str, value: Any) -> None:
    if len(cache) >= _CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[key] = value


def clear_ios_backup_cache() -> None:
    with _BACKUP_CACHE_LOCK:
        _INFO_CACHE.clear()
        _BLOB_CACHE.clear()


def _inspect_single_ios_backup(backup_dir: Path) -> IosBackupInfo | None:
    key = _backup_cache_key(backup_dir)
    if key is not None:
        with _BACKUP_CACHE_LOCK:
            hit = _INFO_CACHE.get(key[0])
        if hit and hit[0] == key:
            return dataclasses.replace(hit[1], account_hashes=list(hit[1].account_hashes))
    info = _inspect_single_ios_backup_uncached(backup_dir)
    if info is not None and key is not None:
        with _BACKUP_CACHE_LOCK:
            _cache_put(_INFO_CACHE, key[0], (key, dataclasses.replace(info, account_hashes=list(info.account_hashes))))
    return info


def _inspect_single_ios_backup_uncached(backup_dir: Path) -> IosBackupInfo | None:
    manifest_db = backup_dir / "Manifest.db"
    if not manifest_db.is_file():
        return None

    info_plist = _read_plist(backup_dir / "Info.plist")
    manifest_plist = _read_plist(backup_dir / "Manifest.plist")

    last_dt = info_plist.get("Last Backup Date")
    last_ts: int | None = None
    if isinstance(last_dt, datetime.datetime):
        last_ts = int(last_dt.timestamp())

    is_encrypted = bool(manifest_plist.get("IsEncrypted", False))
    location, volume_name = _volume_label(backup_dir)
    info = IosBackupInfo(
        path=str(backup_dir.resolve()),
        udid=str(info_plist.get("Unique Identifier") or backup_dir.name),
        device_name=str(info_plist["Device Name"]) if info_plist.get("Device Name") else None,
        product_version=str(info_plist["Product Version"]) if info_plist.get("Product Version") else None,
        last_backup_ts=last_ts,
        is_encrypted=is_encrypted,
        location=location,
        volume_name=volume_name,
    )

    if not is_encrypted:
        try:
            conn = sqlite3.connect(sqlite_ro_uri(manifest_db), uri=True)
            try:
                hashes = list(_wechat_db_paths(conn))
                info.account_hashes = sorted(hashes)
                info.has_wechat = bool(hashes)
            finally:
                conn.close()
        except Exception:
            pass
    return info


def discover_ios_backups(root: Path | str | None = None) -> list[IosBackupInfo]:
    """Discover local Finder/iTunes/Apple Devices iPhone backups (unencrypted & encrypted).

    With no ``root``, every default backup folder of this OS is searched.
    """
    if root:
        return _discover_in(Path(root).expanduser(), explicit=True)
    out: list[IosBackupInfo] = []
    seen: set[str] = set()
    for base in default_ios_backup_roots():
        for info in _discover_in(base, explicit=False):
            if info.path not in seen:
                seen.add(info.path)
                out.append(info)
    out.sort(key=lambda b: b.last_backup_ts or 0, reverse=True)
    return out


def _discover_in(base: Path, explicit: bool) -> list[IosBackupInfo]:
    try:
        if not base.is_dir():
            return []
        if (base / "Manifest.db").is_file():
            single = _inspect_single_ios_backup(base)
            return [single] if single else []
        entries = sorted(base.iterdir())
    except PermissionError:
        if explicit:
            raise PermissionError(f"无权读取 iPhone 备份目录 {base}。" + _permission_hint())
        return []

    out: list[IosBackupInfo] = []
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
            info = _inspect_single_ios_backup(entry)
        except PermissionError:
            continue
        if info:
            out.append(info)
    out.sort(key=lambda b: b.last_backup_ts or 0, reverse=True)
    return out


_WIN_DRIVE_REMOVABLE = 2
_WIN_DRIVE_REMOTE = 4


def _classify_win_drive(
    drive: str, system_drive: str, drive_type: int | None, label: str | None
) -> tuple[str, str | None]:
    """Pure classification of a Windows drive, kept separate so it is testable on any OS.

    USB hard disks usually report as *fixed*, just like a second internal disk, so a non-system
    fixed drive is reported as ``"other"`` (shown as 磁盘「E: 卷标」) rather than guessed.
    """
    name = f"{drive} {label}".strip() if label else drive
    if drive.startswith("\\\\") or drive_type == _WIN_DRIVE_REMOTE:
        return "network", name
    if drive_type == _WIN_DRIVE_REMOVABLE:
        return "external", name
    if not drive or drive.upper() == (system_drive or "C:").upper():
        return "internal", None
    return "other", name


def _win_drive_info(drive: str) -> tuple[int | None, str | None]:
    try:
        import ctypes

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        root = drive + "\\"
        dtype = int(k32.GetDriveTypeW(ctypes.c_wchar_p(root)))
        buf = ctypes.create_unicode_buffer(261)
        ok = k32.GetVolumeInformationW(ctypes.c_wchar_p(root), buf, 261, None, None, None, None, 0)
        return dtype, (buf.value or None) if ok else None
    except Exception:
        return None, None


def _volume_label(path: Path, platform: str | None = None) -> tuple[str, str | None]:
    """``(location, volume name)``; location is internal / external / other / network."""
    plat = platform or sys.platform
    if plat == "win32":
        drive = ntpath.splitdrive(str(path.resolve()))[0]
        if not drive:
            return "internal", None
        dtype, label = (None, None) if drive.startswith("\\\\") else _win_drive_info(drive)
        return _classify_win_drive(drive, os.environ.get("SystemDrive", "C:"), dtype, label)
    parts = path.resolve().parts
    try:
        on_root_dev = path.stat().st_dev == Path("/").stat().st_dev
    except OSError:
        on_root_dev = False
    if len(parts) >= 3 and parts[1] == "Volumes" and not on_root_dev:
        return "external", parts[2]
    return "internal", None


def _missing_drive(raw: str, platform: str | None = None, exists: Callable[[str], bool] = os.path.exists) -> str | None:
    """Name of the drive a non-existent path points at, if that whole drive is absent."""
    plat = platform or sys.platform
    if plat == "win32":
        drive = ntpath.splitdrive(raw)[0]
        if drive and not exists(drive + "\\"):
            return drive
        return None
    parts = PurePosixPath(raw).parts
    if len(parts) >= 3 and parts[1] == "Volumes" and not exists(f"/Volumes/{parts[2]}"):
        return parts[2]
    return None


def _find_backup_dirs_below(base: Path, depth: int = 2) -> list[Path]:
    found: list[Path] = []
    frontier = [base]
    for _ in range(depth):
        nxt: list[Path] = []
        for d in frontier:
            try:
                children = sorted(p for p in d.iterdir() if p.is_dir() and not p.name.startswith("."))
            except (PermissionError, OSError):
                continue
            for c in children:
                if (c / "Manifest.db").is_file():
                    found.append(c)
                else:
                    nxt.append(c)
        if found:
            break
        frontier = nxt[:200]
    return found


IOS_BLOB_SAMPLE_SIZE = 400


def _check_wechat_blobs(backup_dir: Path, sample: int = IOS_BLOB_SAMPLE_SIZE) -> tuple[int, int, int, int]:
    """Cached :func:`_check_wechat_blobs_uncached`: reused while the backup is unchanged, at most 30 minutes."""
    key = _backup_cache_key(backup_dir)
    now = time.monotonic()
    if key is not None:
        with _BACKUP_CACHE_LOCK:
            hit = _BLOB_CACHE.get(key[0])
        if hit and hit[0] == key and now - hit[1] < _BLOB_CACHE_TTL_S:
            return hit[2]
    result = _check_wechat_blobs_uncached(backup_dir, sample)
    if key is not None:
        with _BACKUP_CACHE_LOCK:
            _cache_put(_BLOB_CACHE, key[0], (key, now, result))
    return result


def _check_wechat_blobs_uncached(backup_dir: Path, sample: int = IOS_BLOB_SAMPLE_SIZE) -> tuple[int, int, int, int]:
    """``(db_files, db_missing, sampled_files, sampled_missing)`` for WeChat files listed in Manifest.db.

    Every WeChat database file is checked; other files (images, videos, attachments) are only
    *sampled* — up to ``sample`` of them, spread across the backup. Catches a backup that was only
    partly copied (e.g. to an external drive).

    Large backups have Manifest.db files of several GB, so every query here walks an index and
    never the whole table: the DB files come from a skip-scan of the (domain, relativePath) index
    (see ``_wechat_db_paths``), and the sample
    from evenly spaced probes into the fileID primary key (fileIDs are SHA-1 hashes, so the probes
    land all over the backup). On a 2 GB Manifest.db on a USB hard disk this takes seconds.
    """
    conn = sqlite3.connect(sqlite_ro_uri(backup_dir / "Manifest.db"), uri=True)
    try:
        db_rels = [
            rel for rels in _wechat_db_paths(conn).values() for rel in rels if _is_wechat_db_file(rel)
        ]
        db_ids: list[str] = []
        for rel in db_rels:
            row = conn.execute(
                "SELECT fileID, flags FROM Files WHERE domain = ? AND relativePath = ?",
                (WECHAT_IOS_DOMAIN, rel),
            ).fetchone()
            if row and row[1] == 1:
                db_ids.append(str(row[0]))

        probes = 16
        per_probe = max(1, -(-int(sample) // probes))
        sample_ids: list[str] = []
        seen: set[str] = set()
        for i in range(probes):
            if len(sample_ids) >= sample:
                break
            start = f"{(i * 256) // probes:02x}"
            taken = 0
            for fid, domain, rel, flags in conn.execute(
                "SELECT fileID, domain, relativePath, flags FROM Files WHERE fileID >= ? ORDER BY fileID LIMIT ?",
                (start, per_probe * 4),
            ):
                fid = str(fid)
                if fid in seen or domain != WECHAT_IOS_DOMAIN or flags != 1:
                    continue
                if rel and _ACCT_HASH_RE.match(str(rel)) and _is_wechat_db_file(str(rel)):
                    continue
                seen.add(fid)
                sample_ids.append(fid)
                taken += 1
                if taken >= per_probe or len(sample_ids) >= sample:
                    break
    finally:
        conn.close()

    def missing(ids: list[str]) -> int:
        return sum(1 for fid in ids if not (backup_dir / fid[:2] / fid).is_file())

    return len(db_ids), missing(db_ids), len(sample_ids), missing(sample_ids)


def inspect_ios_backup_path(path: str | Path, vault: VaultStore | None = None) -> dict[str, Any]:
    """Explain, in plain words, what an arbitrary user-picked path is and whether it can be imported.

    Tolerates the usual mistakes: picking ``Manifest.db`` itself, a sub-folder inside a backup, or
    a parent folder (``MobileSync/Backup`` or a folder on an external drive) that holds backups.
    """
    raw = str(path or "").strip()
    res: dict[str, Any] = {
        "input_path": raw,
        "resolved_path": None,
        "status": "error",
        "code": "empty",
        "message": "请选择 iPhone 备份文件夹。",
        "hint": None,
        "notes": [],
        "backup": None,
        "candidates": [],
        "location": None,
        "volume_name": None,
        "same_volume_as_vault": None,
        "vault_free_bytes": None,
        "imported_accounts": [],
        "integrity": None,
    }
    if not raw:
        return res
    p = Path(raw).expanduser()
    if p.name in ("Manifest.db", "Manifest.plist", "Info.plist", "Status.plist"):
        p = p.parent

    if not p.exists():
        drive = _missing_drive(str(p))
        if drive and drive.startswith("\\\\"):
            res.update(
                code="drive_missing",
                message=f"网络位置「{drive}」现在无法访问。",
                hint="请确认网络和共享文件夹可用后再试。",
            )
        elif drive and sys.platform == "win32":
            res.update(
                code="drive_missing",
                message=f"磁盘「{drive}」没有连接。",
                hint=(
                    "如果备份在移动硬盘上，请插上硬盘后再试。Windows 有时会给硬盘换一个盘符，"
                    "插上后仍提示找不到的话，请点「选择文件夹」重新选一次。"
                ),
            )
        elif drive:
            res.update(
                code="drive_missing",
                message=f"移动硬盘「{drive}」没有连接。",
                hint="请插上这块硬盘后再试；路径会一直保留，插上即可直接使用。",
            )
        else:
            res.update(code="not_found", message="这个路径不存在。", hint="可能已被移动或删除，请点「选择文件夹」重新选择。")
        return res
    if not p.is_dir():
        res.update(code="not_dir", message="这里选中的是文件，不是文件夹。", hint="请选择备份文件夹。")
        return res

    location, volume = _volume_label(p)
    res.update(location=location, volume_name=volume)

    try:
        with os.scandir(p) as it:  # surfaces a missing permission instead of "not a backup"
            next(it, None)
        backup_dir: Path | None = None
        if (p / "Manifest.db").is_file():
            backup_dir = p
        else:
            for up in (p.parent, p.parent.parent):
                if (up / "Manifest.db").is_file():
                    backup_dir = up
                    res["notes"].append("你选的是备份里面的子文件夹，已自动改用整个备份文件夹。")
                    break
        if backup_dir is None:
            below = _find_backup_dirs_below(p)
            if len(below) == 1:
                backup_dir = below[0]
                res["notes"].append("你选的是存放备份的上层文件夹，已自动定位到里面唯一的一份备份。")
            elif len(below) > 1:
                cands = [i for i in (_inspect_single_ios_backup(d) for d in below) if i]
                cands.sort(key=lambda b: b.last_backup_ts or 0, reverse=True)
                res.update(
                    status="choose",
                    code="multiple",
                    message=f"这个文件夹里有 {len(cands)} 份 iPhone 备份，请选择要用的那一份。",
                    candidates=[c.to_dict() for c in cands],
                )
                return res
        if backup_dir is None:
            res.update(
                code="not_backup",
                message="这个文件夹不是 iPhone 备份（里面没有 Manifest.db）。",
                hint="请选择名字是一长串字符（设备 ID，例如 00008150-…）的那个文件夹；不要选它里面或外面的文件夹。",
            )
            return res

        info = _inspect_single_ios_backup(backup_dir)
        if info is None:
            res.update(code="not_backup", message="无法读取这份备份。")
            return res
        res["resolved_path"] = info.path
        res["backup"] = info.to_dict()
        status_plist = _read_plist(backup_dir / "Status.plist")
        snapshot = status_plist.get("SnapshotState")

        if info.is_encrypted:
            res.update(
                code="encrypted",
                message="这是加密备份，无法读取。",
                hint=f"在{_backup_tool()}里选中 iPhone，取消勾选「加密本地备份」（需输入备份密码），然后点「立即备份」重新备份一次。",
            )
            return res
        if not info.has_wechat:
            res.update(
                code="no_wechat",
                message="这份备份里没有微信数据。",
                hint=f"请确认这台 iPhone 装有并登录过微信，并用{_backup_tool()}备份到电脑（iCloud 备份不行）。",
            )
            return res

        db_total, db_missing, sampled, sampled_missing = _check_wechat_blobs(backup_dir)
        res["integrity"] = {
            "db_files": db_total,
            "db_missing": db_missing,
            "sampled_files": sampled,
            "sampled_missing": sampled_missing,
            "sample_limit": IOS_BLOB_SAMPLE_SIZE,
            "full_check": False,
        }
        if db_missing:
            res.update(
                code="incomplete",
                message=f"备份不完整：{db_missing}/{db_total} 个微信数据库文件缺失。",
                hint=f"多半是拷贝到移动硬盘时没拷完。请重新完整拷贝整个备份文件夹，或在{_backup_tool()}里重新备份。",
            )
            return res

        res.update(status="ok", code="ok", message="可以导入。")
        if snapshot and snapshot != "finished":
            res["status"] = "warning"
            res["notes"].append(f"上一次备份没有正常完成，部分数据可能缺失；建议在{_backup_tool()}里重新备份一次。")
        if sampled and sampled_missing:
            res["status"] = "warning"
            res["notes"].append(
                f"抽样检查了 {sampled} 个图片 / 文件，其中 {sampled_missing} 个缺失，部分图片或文件可能导不出来；"
                "如果是拷贝到移动硬盘的，请检查是否拷完整。"
            )
    except PermissionError:
        res.update(
            status="error",
            code="permission",
            message="没有权限读取这个文件夹。",
            hint=_permission_hint(),
        )
        return res

    if vault is not None:
        try:
            vault_dev = vault.vault_dir.stat().st_dev
            res["same_volume_as_vault"] = Path(res["resolved_path"]).stat().st_dev == vault_dev
            res["vault_free_bytes"] = int(shutil.disk_usage(vault.vault_dir).free)
        except OSError:
            pass
        for h in res["backup"]["account_hashes"]:
            account_id = f"ios_{h[:12]}"
            acc = vault.conn.execute(
                "SELECT nickname, wxid FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
            if acc is None:
                res["imported_accounts"].append({"account_hash": h, "account_id": account_id, "imported": False})
                continue
            run = vault.conn.execute(
                "SELECT MAX(finished_at) FROM backup_runs WHERE account_id = ? AND status = 'ok'", (account_id,)
            ).fetchone()
            agg = vault.conn.execute(
                "SELECT COALESCE(SUM(msg_count), 0), MAX(last_ts) FROM conversations WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            res["imported_accounts"].append(
                {
                    "account_hash": h,
                    "account_id": account_id,
                    "imported": True,
                    "nickname": acc[0],
                    "last_import_ts": run[0] if run else None,
                    "message_count": int(agg[0] or 0),
                    "latest_message_ts": agg[1],
                }
            )
        if res["same_volume_as_vault"] is False and not all(a["imported"] for a in res["imported_accounts"]):
            res["notes"].append(
                "备份和聊天库不在同一块磁盘上：首次导入时图片、视频会完整复制一份到聊天库，"
                "请确保系统盘有足够的空余空间。"
            )
    return res


class _IosFileStore:
    """Uniform read-only accessor for Finder backups (Manifest.db) or unpacked folders."""

    def __init__(self, path: Path) -> None:
        self.root = path.expanduser().resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(f"iPhone backup path not found: {self.root}")
        self.is_manifest_backup = (self.root / "Manifest.db").is_file()
        self._rel_map: dict[str, Path] = {}
        self.account_hashes: list[str] = []

        if self.is_manifest_backup:
            manifest_plist = _read_plist(self.root / "Manifest.plist")
            if manifest_plist.get("IsEncrypted", False):
                raise ValueError(
                    f"该 iPhone 备份已加密，请在{_backup_tool()}里取消勾选「加密本地备份」后再备份一次。"
                )
            conn = sqlite3.connect(sqlite_ro_uri(self.root / 'Manifest.db'), uri=True)
            try:
                rows = conn.execute(
                    "SELECT fileID, relativePath FROM Files WHERE domain = ? AND flags = 1",
                    (WECHAT_IOS_DOMAIN,),
                ).fetchall()
            finally:
                conn.close()

            hashes: set[str] = set()
            for file_id, rel in rows:
                if not file_id or not rel:
                    continue
                norm = str(rel).lstrip("/")
                blob_path = self.root / str(file_id)[:2] / str(file_id)
                self._rel_map[norm] = blob_path
                m = _ACCT_HASH_RE.match(norm)
                if m:
                    hashes.add(m.group(1).lower())
            self.account_hashes = sorted(hashes)
        else:
            docs = self.root / "Documents" if (self.root / "Documents").is_dir() else self.root
            hashes: set[str] = set()
            for entry in sorted(docs.iterdir()):
                if entry.is_dir() and re.fullmatch(r"[0-9a-fA-F]{32}", entry.name) and (entry / "DB").is_dir():
                    hashes.add(entry.name.lower())
            self.account_hashes = sorted(hashes)
            self._docs_root = docs

    def get_path(self, rel_path: str) -> Path | None:
        norm = rel_path.lstrip("/")
        if self.is_manifest_backup:
            p = self._rel_map.get(norm)
            return p if (p is not None and p.is_file()) else None
        sub = norm[len("Documents/") :] if norm.startswith("Documents/") else norm
        p = self._docs_root / sub
        return p if p.is_file() else None

    def list_prefix(self, prefix: str) -> list[tuple[str, Path]]:
        norm_prefix = prefix.lstrip("/")
        out: list[tuple[str, Path]] = []
        if self.is_manifest_backup:
            for rel, p in self._rel_map.items():
                if rel.startswith(norm_prefix) and p.is_file():
                    out.append((rel, p))
        else:
            sub = norm_prefix[len("Documents/") :] if norm_prefix.startswith("Documents/") else norm_prefix
            base = self._docs_root / sub
            if base.is_dir():
                for dp, _, fns in os.walk(base):
                    for fn in sorted(fns):
                        fp = Path(dp) / fn
                        rel = "Documents/" + str(fp.relative_to(self._docs_root)).replace(os.sep, "/")
                        out.append((rel, fp))
        out.sort(key=lambda item: item[0])
        return out


def _decode_contact_remark_blob(blob: Any) -> tuple[str | None, str | None, str | None]:
    """Parse iOS ``dbContactRemark`` protobuf BLOB -> ``(nickname, alias, remark)``."""
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return None, None, None
    fields = _try_decode(bytes(blob))
    nick = _as_utf8(_first_field(fields, 1, "bytes"))
    alias = _as_utf8(_first_field(fields, 2, "bytes"))
    remark = _as_utf8(_first_field(fields, 3, "bytes"))
    return (
        nick.strip() if nick and nick.strip() else None,
        alias.strip() if alias and alias.strip() else None,
        remark.strip() if remark and remark.strip() else None,
    )


def _pick_col(cols: set[str], candidates: list[str]) -> str | None:
    lmap = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand in cols:
            return cand
        if cand.lower() in lmap:
            return lmap[cand.lower()]
    return None


def _decode_chatroom_members_blob(blob: Any) -> list[tuple[str, str | None]]:
    """Extract ``(username, display_name)`` pairs from iOS ``dbContactChatRoom`` BLOB."""
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return []
    text = bytes(blob).decode("utf-8", errors="ignore")
    out: list[tuple[str, str | None]] = []
    # Match <Member UserName="..."><DisplayName>...</DisplayName></Member>
    for m in re.finditer(
        r'<Member\s+UserName="([^"]+)"[^>]*>(.*?)</Member>',
        text,
        re.DOTALL | re.IGNORECASE,
    ):
        uname = m.group(1).strip()
        body = m.group(2)
        dn_m = re.search(r"<DisplayName>(.*?)</DisplayName>", body, re.DOTALL | re.IGNORECASE)
        dname = dn_m.group(1).strip() if dn_m and dn_m.group(1).strip() else None
        if uname:
            out.append((uname, dname))
    return out


def _image_dimensions_from_path(path: Path) -> tuple[int | None, int | None]:
    try:
        import warnings
        from PIL import Image

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path) as im:
                return int(im.width), int(im.height)
    except Exception:
        return None, None


def _placeholder_for_zstd(msg_type: str) -> str:
    labels = {
        "sticker": "[表情]",
        "location": "[位置]",
        "recall": "[撤回消息]",
        "voip": "[音视频通话]",
        "card": "[名片]",
        "system": "[系统消息 · 压缩]",
        "app": zstd_placeholder("应用/链接消息"),
    }
    return labels.get(msg_type, zstd_placeholder("压缩消息"))


# ``OpenData/<chat_md5>/<local_id>/`` also holds card thumbnails (``.pic_thum``), forwarded
# chat-record payloads (``.record_dat`` / ``.record_thumb``) and temp files. Those are NOT the
# message's file attachment and must never be attached as one.
_OPENDATA_AUX_EXT_RE = re.compile(
    r"^(?:pic_\w*|\w*_thum|\w*_thumb|thumb|record_\w*|\w*_temp|\w*_tmp|tmp|temp)$",
    re.IGNORECASE,
)


def _is_opendata_aux_file(rel: str) -> bool:
    ext = Path(rel).suffix.lstrip(".")
    return bool(ext) and _OPENDATA_AUX_EXT_RE.match(ext) is not None


def _pick_opendata_file(cand_list: list[tuple[str, Path]]) -> tuple[str, Path] | None:
    """Pick the real file attachment of a message, ignoring thumbnails and auxiliary payloads."""
    pool = [item for item in cand_list if not _is_opendata_aux_file(item[0])]
    if not pool:
        return None
    try:
        return max(pool, key=lambda item: item[1].stat().st_size if item[1].is_file() else -1)
    except OSError:
        return pool[0]


def _count_chat_tables(msg_dbs: list[tuple[str, Path]]) -> int:
    total = 0
    for _, db_path in msg_dbs:
        conn = sqlite3.connect(sqlite_ro_uri(db_path), uri=True)
        try:
            for (tname,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                if _CHAT_TABLE_RE.match(tname):
                    total += 1
        finally:
            conn.close()
    return total


class IosWeChatImporter:
    """Imports unencrypted iOS WeChat chat history & media into a ``liwechat`` Vault."""

    def __init__(
        self,
        backup_path: Path | str,
        vault: VaultStore,
        account: str | None = None,
        *,
        dict_path: Path | str | None = None,
        progress_cb: Callable[..., None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.store = _IosFileStore(Path(backup_path))
        self.vault = vault
        self.preferred_account = account
        self.zstd_decoder = IosZstdDecoder(dict_path)
        self.progress_cb = progress_cb
        self.cancel_event = cancel_event

    def sync(self) -> dict[str, Any]:
        if not self.store.account_hashes:
            raise ValueError("在该备份中未找到微信账号数据库（Documents/<hash>/DB/）。")

        if self.preferred_account:
            selected = [h for h in self.store.account_hashes if self.preferred_account.lower() in h]
            if not selected:
                raise ValueError(f"未找到匹配的 iOS 微信账号: {self.preferred_account}")
            acct_hash = selected[0]
        else:
            acct_hash = self.store.account_hashes[0]

        account_id = f"ios_{acct_hash[:12]}"
        run_id = self.vault.begin_backup_run(
            source_type="wechat_ios_backup",
            account_id=account_id,
            source_path=str(self.store.root),
        )
        new_msgs = 0
        skipped_msgs = 0
        new_media = 0
        high_water_ts: int | None = None
        contacts_synced = 0

        try:
            self.vault.upsert_account(
                account_id=account_id,
                platform="wechat_ios",
                wxid=acct_hash,
            )

            self._emit_progress(stage="读取联系人与索引附件…", current=0, total=0, detail=account_id)

            # 1. Contacts (WCDB_Contact.sqlite preferred, fallback MM.sqlite)
            md5_to_user: dict[str, str] = {}
            contact_db = self.store.get_path(f"Documents/{acct_hash}/DB/WCDB_Contact.sqlite")
            if contact_db is None:
                contact_db = self.store.get_path(f"Documents/{acct_hash}/DB/MM.sqlite")
            if contact_db is not None:
                contacts_synced, md5_to_user = self._sync_contacts(account_id, contact_db)

            # Index OpenData files once for fast attachment lookup
            opendata_entries = self.store.list_prefix(f"Documents/{acct_hash}/OpenData/")
            opendata_by_chat_local: dict[tuple[str, str], list[tuple[str, Path]]] = {}
            for rel, p in opendata_entries:
                parts = rel.split("/")
                # Documents/<acct>/OpenData/<chat_md5>/<local_id>[/...] or <local_id>.<ext>
                if len(parts) >= 5:
                    c_md5 = parts[3].lower()
                    lid_raw = parts[4].split(".", 1)[0]
                    if lid_raw.isdigit():
                        opendata_by_chat_local.setdefault((c_md5, lid_raw), []).append((rel, p))

            # 2. Message databases (message_*.sqlite + MM.sqlite fallback)
            db_prefix = f"Documents/{acct_hash}/DB/"
            msg_dbs: list[tuple[str, Path]] = [
                (rel, p)
                for rel, p in self.store.list_prefix(db_prefix)
                if re.match(r"^message_\d+\.sqlite$", Path(rel).name, re.IGNORECASE)
            ]
            mm_db = self.store.get_path(f"{db_prefix}MM.sqlite")
            if mm_db is not None:
                msg_dbs.append((f"{db_prefix}MM.sqlite", mm_db))

            total_chats = _count_chat_tables(msg_dbs)
            progress_state = {"done": 0, "total": total_chats, "msgs": 0, "media": 0}
            self._emit_progress(
                stage="正在导入聊天记录与媒体…",
                current=0,
                total=total_chats,
                detail=f"共发现 {total_chats} 个会话表（ZSTD 字典：{'已加载' if self.zstd_decoder.has_dict else '未安装'}）",
            )

            for _, db_path in msg_dbs:
                nm, sm, nmed, max_ts = self._sync_message_db(
                    account_id,
                    acct_hash,
                    db_path,
                    run_id,
                    md5_to_user,
                    opendata_by_chat_local,
                    progress_state=progress_state,
                )
                new_msgs += nm
                skipped_msgs += sm
                new_media += nmed
                if max_ts is not None:
                    high_water_ts = max_ts if high_water_ts is None else max(high_water_ts, max_ts)

            self.vault.refresh_unnamed_group_titles(account_id)
            self.vault.finish_backup_run(
                run_id,
                status="ok",
                new_messages=new_msgs,
                skipped_messages=skipped_msgs,
                new_media=new_media,
                high_water_ts=high_water_ts,
                notes=f"contacts={contacts_synced}, acct_hash={acct_hash}",
            )
            return {
                "run_id": run_id,
                "account_id": account_id,
                "account_hash": acct_hash,
                "contacts_synced": contacts_synced,
                "new_messages": new_msgs,
                "skipped_messages": skipped_msgs,
                "new_media": new_media,
                "high_water_ts": high_water_ts,
                "zstd_dict_loaded": self.zstd_decoder.has_dict,
            }
        except JobCancelledError:
            self.vault.finish_backup_run(
                run_id,
                status="cancelled",
                new_messages=new_msgs,
                skipped_messages=skipped_msgs,
                new_media=new_media,
                high_water_ts=high_water_ts,
                notes="cancelled_by_user",
            )
            raise
        except Exception as exc:
            self.vault.finish_backup_run(
                run_id,
                status="error",
                new_messages=new_msgs,
                skipped_messages=skipped_msgs,
                new_media=new_media,
                high_water_ts=high_water_ts,
                notes=str(exc),
            )
            raise

    def _sync_contacts(self, account_id: str, db_path: Path) -> tuple[int, dict[str, str]]:
        md5_map: dict[str, str] = {}
        contacts: list[ContactInput] = []
        conn = sqlite3.connect(sqlite_ro_uri(db_path), uri=True)
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "Friend" not in tables:
                return 0, md5_map
            cols = {r[1] for r in conn.execute('PRAGMA table_info("Friend")').fetchall()}
            c_user = _pick_col(cols, ["userName", "username"])
            c_rem = _pick_col(cols, ["dbContactRemark"])
            c_room = _pick_col(cols, ["dbContactChatRoom"])
            if not c_user:
                return 0, md5_map
            sql = f'SELECT "{c_user}", {f"{c_rem}" if c_rem else "NULL"}, {f"{c_room}" if c_room else "NULL"} FROM "Friend"'
            known_names: dict[str, str] = {}
            room_members: list[tuple[str, list[tuple[str, str | None]]]] = []
            for uname, rem_blob, room_blob in conn.execute(sql).fetchall():
                if not uname:
                    continue
                u = str(uname)
                is_grp = u.endswith("@chatroom")
                md5_map[hashlib.md5(u.encode("utf-8")).hexdigest().lower()] = u
                nick, alias, remark = _decode_contact_remark_blob(rem_blob)
                if not is_grp and (remark or nick or alias):
                    known_names[u] = remark or nick or alias or u
                if is_grp and room_blob:
                    members = _decode_chatroom_members_blob(room_blob)
                    if members:
                        room_members.append((u, members))
                        for m_user, m_disp in members:
                            if m_disp and m_user not in known_names:
                                known_names[m_user] = m_disp
                                contacts.append(ContactInput(username=m_user, nickname=m_disp, is_group=False))
                contacts.append(
                    ContactInput(
                        username=u,
                        nickname=nick,
                        remark=remark,
                        alias=alias,
                        is_group=is_grp,
                    )
                )
            # Fill unnamed @chatroom titles from member display names.
            existing_grp_idx = {c.username: i for i, c in enumerate(contacts) if c.is_group}
            for grp_u, members in room_members:
                idx = existing_grp_idx.get(grp_u)
                if idx is None:
                    continue
                cobj = contacts[idx]
                if cobj.remark or cobj.nickname or cobj.alias:
                    continue
                mnames = [m_disp or known_names.get(m_user) for m_user, m_disp in members]
                clean = [n.strip() for n in mnames if n and n.strip()]
                if clean:
                    cobj.nickname = "、".join(clean[:3]) + (" 等" if len(clean) > 3 else "")
        finally:
            conn.close()
        return self.vault.upsert_contacts(account_id, contacts), md5_map

    def _emit_progress(self, **kwargs: Any) -> None:
        if self.progress_cb is not None:
            try:
                self.progress_cb(**kwargs)
            except Exception:
                pass

    def _sync_message_db(
        self,
        account_id: str,
        acct_hash: str,
        db_path: Path,
        run_id: int,
        md5_to_user: dict[str, str],
        opendata_idx: dict[tuple[str, str], list[tuple[str, Path]]],
        progress_state: dict[str, int] | None = None,
    ) -> tuple[int, int, int, int | None]:
        new_msgs = 0
        skipped_msgs = 0
        new_media = 0
        max_ts: int | None = None

        conn = sqlite3.connect(sqlite_ro_uri(db_path), uri=True)
        try:
            tables = [
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            ]
            for tname in tables:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise JobCancelledError("iOS backup import cancelled")
                m = _CHAT_TABLE_RE.match(tname)
                if not m:
                    continue
                chat_md5 = m.group(1).lower()
                chat_id = md5_to_user.get(chat_md5, tname)
                is_group = chat_id.endswith("@chatroom")

                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()}
                c_local = _pick_col(cols, ["MesLocalID"])
                c_svr = _pick_col(cols, ["MesSvrID"])
                c_ts = _pick_col(cols, ["CreateTime"])
                c_msg = _pick_col(cols, ["Message"])
                c_type = _pick_col(cols, ["Type"])
                c_des = _pick_col(cols, ["Des"])
                if not (c_ts and c_msg and c_type):
                    continue

                sql = (
                    f'SELECT {c_local or "NULL"}, {c_svr or "NULL"}, {c_ts}, '
                    f'{c_msg}, {c_type}, {c_des or "1"} FROM "{tname}" ORDER BY {c_ts} ASC'
                )
                rows = conn.execute(sql).fetchall()
                if not rows:
                    continue

                # Pre-load existing dedup_key -> media_status for fast incremental re-import
                # (avoids re-reading and SHA-256 hashing media files for already-stored messages).
                existing_by_key: dict[str, str] = {
                    str(r[0]): str(r[1] or "none")
                    for r in self.vault.conn.execute(
                        "SELECT dedup_key, media_status FROM messages WHERE account_id = ? AND chat_id = ?",
                        (account_id, chat_id),
                    ).fetchall()
                }
                existing_by_svr: dict[str, str] = {
                    k[4:]: v for k, v in existing_by_key.items() if k.startswith("svr:")
                }

                parsed: list[MessageInput] = []
                for row_idx, r in enumerate(rows):
                    if (
                        self.cancel_event is not None
                        and row_idx % 1000 == 0
                        and self.cancel_event.is_set()
                    ):
                        raise JobCancelledError("iOS backup import cancelled")
                    local_id = int(r[0]) if r[0] is not None else None
                    server_id = str(r[1]) if r[1] is not None else None
                    ts = int(r[2] or 0)
                    if ts > 0:
                        max_ts = ts if max_ts is None else max(max_ts, ts)

                    type_code = int(r[4] or 0)
                    des_val = int(r[5]) if r[5] is not None else 1
                    is_self = des_val == 0
                    msg_type = BASE_MSG_TYPES.get(type_code, "unknown")

                    # Fast incremental skip by server_id BEFORE decoding content or hashing media.
                    if server_id and server_id != "0" and server_id in existing_by_svr:
                        prev_status = existing_by_svr[server_id]
                        if prev_status == "stored" or (
                            msg_type not in ("image", "video", "voice", "app")
                            and prev_status != "missing"
                        ):
                            skipped_msgs += 1
                            continue
                        if msg_type == "image" and prev_status == "thumbnail" and local_id is not None:
                            has_full = (
                                self.store.get_path(f"Documents/{acct_hash}/Img/{chat_md5}/{local_id}.pic_hd") is not None
                                or self.store.get_path(f"Documents/{acct_hash}/Img/{chat_md5}/{local_id}.pic") is not None
                            )
                            if not has_full:
                                skipped_msgs += 1
                                continue
                        elif msg_type in ("video", "voice") and prev_status == "missing" and local_id is not None:
                            if msg_type == "video":
                                if self.store.get_path(f"Documents/{acct_hash}/Video/{chat_md5}/{local_id}.mp4") is None:
                                    skipped_msgs += 1
                                    continue
                            else:
                                if self.store.get_path(f"Documents/{acct_hash}/Audio/{chat_md5}/{local_id}.aud") is None:
                                    skipped_msgs += 1
                                    continue
                        elif msg_type == "app" and prev_status == "missing" and local_id is not None:
                            if not opendata_idx.get((chat_md5, str(local_id))):
                                skipped_msgs += 1
                                continue

                    raw_content = r[3]
                    raw_text, zstd_meta = self.zstd_decoder.decode_message_content(raw_content)

                    if zstd_meta.get("zstd_compressed"):
                        group_sender = None
                        content_body = ""
                    else:
                        group_sender, content_body = _strip_group_prefix(raw_text, is_group and not is_self)
                    sender_id = account_id if is_self else (group_sender or chat_id)

                    text_content: str | None = content_body
                    extra: dict[str, Any] = dict(zstd_meta) if zstd_meta else {}
                    media_sha256: str | None = None
                    media_name: str | None = None
                    media_status = "none"

                    # Also check content-hash dedup_key for non-server_id rows before hashing media.
                    if not (server_id and server_id != "0") and msg_type in ("text", "location", "sticker", "card", "voip", "recall", "system"):
                        if not zstd_meta.get("zstd_compressed") and msg_type in ("location", "sticker", "card", "voip", "recall", "system"):
                            msg_type, text_content, extra = parse_wechat_xml_message(msg_type, content_body)
                        dk = compute_dedup_key(
                            MessageInput(
                                timestamp=ts,
                                msg_type=msg_type,
                                sender_id=sender_id,
                                is_self=is_self,
                                server_id=server_id,
                                local_id=local_id,
                                text_content=text_content,
                            )
                        )
                        if dk in existing_by_key:
                            skipped_msgs += 1
                            continue

                    if zstd_meta.get("zstd_compressed") and msg_type not in ("image", "video", "voice"):
                        # Even without MsgDict.zstd, Type=49 file messages can be recovered directly from OpenData/.
                        if msg_type == "app" and local_id is not None:
                            chosen = _pick_opendata_file(opendata_idx.get((chat_md5, str(local_id)), []))
                            if chosen is not None:
                                rel_f, fp = chosen
                                fname = Path(rel_f).name
                                ext = Path(rel_f).suffix.lstrip(".") or "bin"
                                sha, is_new = self.vault.store_media_file(
                                    fp,
                                    kind="file",
                                    ext=ext,
                                    original_name=fname,
                                )
                                msg_type = "file"
                                media_sha256 = sha
                                media_name = fname
                                text_content = fname
                                media_status = "stored"
                                # Inferred without decoding the XML: repair re-parses it later.
                                extra = {**extra, "opendata_inferred": True}
                                if is_new:
                                    new_media += 1
                            else:
                                text_content = _placeholder_for_zstd(msg_type)
                        else:
                            text_content = _placeholder_for_zstd(msg_type)
                    elif msg_type in ("app", "location", "sticker", "card", "voip", "recall", "system"):
                        msg_type, text_content, extra = parse_wechat_xml_message(msg_type, content_body)
                        if msg_type == "file":
                            media_name = str(extra.get("title") or "") or None
                            cand_list = opendata_idx.get((chat_md5, str(local_id)), []) if local_id is not None else []
                            chosen_file = _pick_opendata_file(cand_list)
                            if chosen_file is not None:
                                rel_f, fp = chosen_file
                                ext = extra.get("fileext") or Path(rel_f).suffix.lstrip(".") or (Path(media_name).suffix.lstrip(".") if media_name else "bin")
                                sha, is_new = self.vault.store_media_file(
                                    fp,
                                    kind="file",
                                    ext=ext,
                                    original_name=media_name or Path(rel_f).name,
                                )
                                media_sha256 = sha
                                media_status = "stored"
                                if is_new:
                                    new_media += 1
                            else:
                                media_status = "missing"
                    elif msg_type == "image" and local_id is not None:
                        text_content = None
                        img_path = None
                        chosen_suffix = None
                        for suffix in (".pic_hd", ".pic", ".pic_thum"):
                            cand = self.store.get_path(f"Documents/{acct_hash}/Img/{chat_md5}/{local_id}{suffix}")
                            if cand is not None:
                                img_path = cand
                                chosen_suffix = suffix
                                break
                        if img_path is not None:
                            with open(img_path, "rb") as ih:
                                head = ih.read(64)
                            ext = detect_ext(head) or "jpg"
                            w, h = _image_dimensions_from_path(img_path)
                            sha, is_new = self.vault.store_media_file(
                                img_path,
                                kind="image",
                                ext=ext,
                                original_name=f"{local_id}.{ext}",
                                width=w,
                                height=h,
                            )
                            media_sha256 = sha
                            media_name = f"{local_id}.{ext}"
                            media_status = "thumbnail" if chosen_suffix == ".pic_thum" else "stored"
                            if is_new:
                                new_media += 1
                        else:
                            media_status = "missing"
                    elif msg_type == "video" and local_id is not None:
                        text_content = None
                        vpath = self.store.get_path(f"Documents/{acct_hash}/Video/{chat_md5}/{local_id}.mp4")
                        if vpath is not None:
                            sha, is_new = self.vault.store_media_file(
                                vpath, kind="video", ext="mp4", original_name=f"{local_id}.mp4"
                            )
                            media_sha256 = sha
                            media_name = f"{local_id}.mp4"
                            media_status = "stored"
                            if is_new:
                                new_media += 1
                        else:
                            media_status = "missing"
                    elif msg_type == "voice" and local_id is not None:
                        text_content = None
                        apath = self.store.get_path(f"Documents/{acct_hash}/Audio/{chat_md5}/{local_id}.aud")
                        if apath is not None:
                            raw_aud = apath.read_bytes()
                            wav = decode_silk_to_wav(raw_aud)
                            if wav:
                                sha, is_new = self.vault.store_media_bytes(
                                    wav, kind="voice", ext="wav", original_name=f"{local_id}.wav"
                                )
                                media_name = f"{local_id}.wav"
                            else:
                                sha, is_new = self.vault.store_media_bytes(
                                    raw_aud, kind="voice", ext="aud", original_name=f"{local_id}.aud"
                                )
                                media_name = f"{local_id}.aud"
                            media_sha256 = sha
                            media_status = "stored"
                            if is_new:
                                new_media += 1
                        else:
                            media_status = "missing"

                    parsed.append(
                        MessageInput(
                            timestamp=ts,
                            msg_type=msg_type,
                            sender_id=sender_id,
                            is_self=is_self,
                            server_id=server_id,
                            local_id=local_id,
                            text_content=text_content,
                            extra_json=json.dumps(extra, ensure_ascii=False) if extra else None,
                            media_sha256=media_sha256,
                            media_name=media_name,
                            media_status=media_status,
                        )
                    )

                if parsed:
                    ins, skp = self.vault.ingest_messages(
                        account_id, chat_id, parsed, backup_run_id=run_id
                    )
                    new_msgs += ins
                    skipped_msgs += skp
                if progress_state is not None:
                    progress_state["done"] += 1
                    progress_state["msgs"] = new_msgs
                    progress_state["media"] = new_media
                    self._emit_progress(
                        current=progress_state["done"],
                        total=progress_state["total"],
                        detail=(
                            f"会话 {progress_state['done']}/{progress_state['total']} · "
                            f"已导入 {progress_state['msgs']} 条消息 · 新增 {progress_state['media']} 个媒体"
                        ),
                    )
        finally:
            conn.close()

        return new_msgs, skipped_msgs, new_media, max_ts


def repair_ios_zstd_messages(
    vault: VaultStore,
    backup_path: Path | str,
    account: str | None = None,
    *,
    dict_path: Path | str | None = None,
    allow_without_dict: bool = False,
    progress_cb: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Retroactively decompress ZSTD iOS messages, garbled senders, and group media senders."""
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError("iOS ZSTD repair cancelled before start")
    decoder = IosZstdDecoder(dict_path)
    if not decoder.has_dict and not allow_without_dict:
        raise ValueError("尚未安装有效的 iOS 微信 MsgDict.zstd 字典文件，请先导入字典后再执行修复。")

    store = _IosFileStore(Path(backup_path))
    if not store.account_hashes:
        raise ValueError("在该备份中未找到微信账号数据库（Documents/<hash>/DB/）。")
    if account:
        selected = [h for h in store.account_hashes if account.lower() in h]
        if not selected:
            raise ValueError(f"未找到匹配的 iOS 微信账号: {account}")
        acct_hash = selected[0]
    else:
        acct_hash = store.account_hashes[0]

    account_id = f"ios_{acct_hash[:12]}"
    # Resolve md5 -> username map from contacts DB
    md5_to_user: dict[str, str] = {}
    contact_db = store.get_path(f"Documents/{acct_hash}/DB/WCDB_Contact.sqlite")
    if contact_db is None:
        contact_db = store.get_path(f"Documents/{acct_hash}/DB/MM.sqlite")
    if contact_db is not None:
        cconn = sqlite3.connect(sqlite_ro_uri(contact_db), uri=True)
        try:
            tables = {r[0] for r in cconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "Friend" in tables:
                cols = {r[1] for r in cconn.execute('PRAGMA table_info("Friend")').fetchall()}
                c_user = _pick_col(cols, ["userName", "username"])
                if c_user:
                    for (u,) in cconn.execute(f'SELECT "{c_user}" FROM "Friend"').fetchall():
                        if u:
                            us = str(u)
                            md5_to_user[hashlib.md5(us.encode("utf-8")).hexdigest().lower()] = us
        finally:
            cconn.close()

    # Index OpenData files for attaching file messages newly parsed from XML
    opendata_idx: dict[tuple[str, str], list[tuple[str, Path]]] = {}
    for rel, p in store.list_prefix(f"Documents/{acct_hash}/OpenData/"):
        parts = rel.split("/")
        if len(parts) >= 5:
            lid_raw = parts[4].split(".", 1)[0]
            if lid_raw.isdigit():
                opendata_idx.setdefault((parts[3].lower(), lid_raw), []).append((rel, p))

    db_prefix = f"Documents/{acct_hash}/DB/"
    msg_dbs: list[tuple[str, Path]] = [
        (rel, p)
        for rel, p in store.list_prefix(db_prefix)
        if re.match(r"^message_\d+\.sqlite$", Path(rel).name, re.IGNORECASE)
    ]
    mm_db = store.get_path(f"{db_prefix}MM.sqlite")
    if mm_db is not None:
        msg_dbs.append((f"{db_prefix}MM.sqlite", mm_db))

    placeholder_sql = zstd_placeholder_sql("text_content")
    misfiled_sql = opendata_misfiled_sql()
    total_chats = _count_chat_tables(msg_dbs)
    done_chats = 0
    repaired = 0
    linked_files = 0
    affected_chats: set[str] = set()

    for _, db_path in msg_dbs:
        conn = sqlite3.connect(sqlite_ro_uri(db_path), uri=True)
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            for tname in tables:
                if cancel_event is not None and cancel_event.is_set():
                    vault.conn.commit()
                    raise JobCancelledError("iOS ZSTD repair cancelled")
                m = _CHAT_TABLE_RE.match(tname)
                if not m:
                    continue
                chat_md5 = m.group(1).lower()
                chat_id = md5_to_user.get(chat_md5, tname)
                is_group = chat_id.endswith("@chatroom")
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()}
                c_local = _pick_col(cols, ["MesLocalID"])
                c_svr = _pick_col(cols, ["MesSvrID"])
                c_ts = _pick_col(cols, ["CreateTime"])
                c_msg = _pick_col(cols, ["Message"])
                c_type = _pick_col(cols, ["Type"])
                c_des = _pick_col(cols, ["Des"])
                if not (c_ts and c_msg and c_type):
                    done_chats += 1
                    continue

                # Fetch vault rows needing repair:
                # 1) garbled ZSTD content / placeholder
                # 2) garbled sender_id (e.g. group text with \x05/\x02 tails)
                # 3) group media messages whose sender_id fell back to chat_id
                if is_group:
                    candidates = vault.conn.execute(
                        f"""
                        SELECT id, server_id, local_id, timestamp, sender_id, msg_type,
                               media_sha256, media_name, media_status
                          FROM messages
                         WHERE account_id = ? AND chat_id = ?
                           AND (
                             substr(text_content, 1, 4) = '(' || char(65533) || '/' || char(65533)
                             OR extra_json LIKE '%"zstd_compressed": true%'
                             OR {placeholder_sql}
                             OR substr(sender_id, 1, 4) = '(' || char(65533) || '/' || char(65533)
                             OR (is_self = 0 AND sender_id = chat_id AND msg_type IN ('image', 'video', 'voice'))
                             OR {misfiled_sql}
                           )
                        """,
                        (account_id, chat_id),
                    ).fetchall()
                else:
                    candidates = vault.conn.execute(
                        f"""
                        SELECT id, server_id, local_id, timestamp, sender_id, msg_type,
                               media_sha256, media_name, media_status
                          FROM messages
                         WHERE account_id = ? AND chat_id = ?
                           AND (
                             substr(text_content, 1, 4) = '(' || char(65533) || '/' || char(65533)
                             OR extra_json LIKE '%"zstd_compressed": true%'
                             OR {placeholder_sql}
                             OR {misfiled_sql}
                           )
                        """,
                        (account_id, chat_id),
                    ).fetchall()
                if not candidates:
                    done_chats += 1
                    continue

                by_svr = {
                    str(r["server_id"]): r
                    for r in candidates
                    if r["server_id"] and str(r["server_id"]) != "0"
                }
                by_local_ts = {(int(r["local_id"]), int(r["timestamp"])): r for r in candidates if r["local_id"] is not None}

                sql = (
                    f'SELECT {c_local or "NULL"}, {c_svr or "NULL"}, {c_ts}, '
                    f'{c_msg}, {c_type}, {c_des or "1"} FROM "{tname}"'
                )
                chat_updated = False
                for r_idx, r in enumerate(conn.execute(sql).fetchall()):
                    if cancel_event is not None and r_idx % 1000 == 0 and cancel_event.is_set():
                        vault.conn.commit()
                        raise JobCancelledError("iOS ZSTD repair cancelled")
                    local_id = int(r[0]) if r[0] is not None else None
                    server_id = str(r[1]) if r[1] is not None else None
                    ts = int(r[2] or 0)
                    raw_content = r[3]
                    if raw_content is None:
                        continue
                    target = None
                    if server_id and server_id != "0" and server_id in by_svr:
                        target = by_svr[server_id]
                    elif local_id is not None and (local_id, ts) in by_local_ts:
                        target = by_local_ts[(local_id, ts)]
                    if target is None:
                        continue

                    raw_text, meta = decoder.decode_message_content(raw_content)
                    if meta.get("zstd_compressed"):
                        continue

                    type_code = int(r[4] or 0)
                    des_val = int(r[5]) if r[5] is not None else 1
                    is_self = des_val == 0
                    msg_type = BASE_MSG_TYPES.get(type_code, "unknown")
                    group_sender, content_body = _strip_group_prefix(raw_text, is_group and not is_self)
                    sender_id = account_id if is_self else (group_sender or chat_id)

                    # Fast path for group media messages: only update sender_id without touching media/FTS.
                    if msg_type in ("image", "video", "voice") and target["msg_type"] == msg_type:
                        if sender_id != target["sender_id"]:
                            vault.conn.execute(
                                "UPDATE messages SET sender_id = ? WHERE id = ?",
                                (sender_id, target["id"]),
                            )
                            repaired += 1
                            chat_updated = True
                        continue

                    text_content: str | None = content_body
                    extra: dict[str, Any] = {}
                    media_sha256 = target["media_sha256"]
                    media_name = None
                    media_status = target["media_status"]

                    if msg_type in ("app", "location", "sticker", "card", "voip", "recall", "system"):
                        msg_type, text_content, extra = parse_wechat_xml_message(msg_type, content_body)
                    # A ``file`` row whose attachment was inferred from OpenData (see
                    # ``opendata_misfiled_sql``): drop the attachment unless the re-parsed message
                    # really is a file AND the attachment is not a thumbnail / auxiliary payload.
                    reset_media = target["msg_type"] == "file" and bool(target["media_sha256"]) and (
                        msg_type != "file" or _is_opendata_aux_file(str(target["media_name"] or ""))
                    )
                    if reset_media:
                        media_sha256 = None
                        media_status = "missing" if msg_type in ("image", "video", "voice") else "none"
                    if msg_type == "file":
                        media_name = str(extra.get("title") or "") or None
                        if not media_sha256:
                            media_status = "missing"
                            chosen = (
                                _pick_opendata_file(opendata_idx.get((chat_md5, str(local_id)), []))
                                if local_id is not None
                                else None
                            )
                            if chosen is not None:
                                rel_f, fp = chosen
                                ext = (
                                    extra.get("fileext")
                                    or Path(rel_f).suffix.lstrip(".")
                                    or (Path(media_name).suffix.lstrip(".") if media_name else "bin")
                                )
                                sha, _ = vault.store_media_file(
                                    fp,
                                    kind="file",
                                    ext=ext,
                                    original_name=media_name or Path(rel_f).name,
                                )
                                media_sha256 = sha
                                media_status = "stored"
                                linked_files += 1
                    elif msg_type in ("image", "video", "voice"):
                        text_content = None

                    vault.conn.execute(
                        """
                        UPDATE messages
                           SET msg_type = ?, sender_id = ?, text_content = ?,
                               extra_json = ?, media_sha256 = ?,
                               media_name = CASE WHEN ? = 1 THEN ? ELSE COALESCE(?, media_name) END,
                               media_status = ?
                         WHERE id = ?
                        """,
                        (
                            msg_type,
                            sender_id,
                            text_content,
                            json.dumps(extra, ensure_ascii=False) if extra else None,
                            media_sha256,
                            1 if reset_media else 0,
                            media_name,
                            media_name,
                            media_status,
                            target["id"],
                        ),
                    )
                    # Fast O(log N) FTS5 update via rowid helper
                    vault._fts_delete(vault.conn, target["id"])
                    fts_src = " ".join(p for p in (text_content, media_name) if p)
                    toks = tokenize_for_fts(fts_src)
                    if toks:
                        vault._fts_insert(vault.conn, target["id"], account_id, chat_id, toks, fts_src)
                    repaired += 1
                    chat_updated = True

                if chat_updated:
                    affected_chats.add(chat_id)
                    vault._refresh_conversation(account_id, chat_id)
                    vault.conn.commit()
                done_chats += 1
                if progress_cb is not None:
                    progress_cb(
                        current=done_chats,
                        total=total_chats,
                        detail=f"会话 {done_chats}/{total_chats} · 已解压修复 {repaired} 条消息 · 补挂文件 {linked_files} 个",
                    )
        finally:
            conn.close()

    for cid in affected_chats:
        vault._refresh_conversation(account_id, cid)
    vault.conn.commit()
    if affected_chats:
        # Heal titles that older versions reset to the raw chat id during refresh.
        vault.refresh_unnamed_group_titles(account_id)
    return {
        "account_id": account_id,
        "repaired_messages": repaired,
        "linked_files": linked_files,
        "affected_conversations": len(affected_chats),
    }


def backfill_ios_opendata_files(
    vault: VaultStore,
    backup_path: Path | str,
    account: str | None = None,
    *,
    progress_cb: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Attach files from iPhone backup ``OpenData/`` directly to existing Vault messages.

    Works WITHOUT ``MsgDict.zstd`` because ``Documents/<acct>/OpenData/<chat_md5>/<local_id>/<filename>``
    already encodes the conversation hash, message ``local_id``, and original filename.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError("OpenData backfill cancelled before start")
    store = _IosFileStore(Path(backup_path))
    if not store.account_hashes:
        raise ValueError("在该备份中未找到微信账号数据库（Documents/<hash>/DB/）。")
    if account:
        selected = [h for h in store.account_hashes if account.lower() in h]
        if not selected:
            raise ValueError(f"未找到匹配的 iOS 微信账号: {account}")
        acct_hash = selected[0]
    else:
        acct_hash = store.account_hashes[0]

    account_id = f"ios_{acct_hash[:12]}"
    md5_to_user: dict[str, str] = {}
    contact_db = store.get_path(f"Documents/{acct_hash}/DB/WCDB_Contact.sqlite")
    if contact_db is None:
        contact_db = store.get_path(f"Documents/{acct_hash}/DB/MM.sqlite")
    if contact_db is not None:
        cconn = sqlite3.connect(sqlite_ro_uri(contact_db), uri=True)
        try:
            tables = {r[0] for r in cconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "Friend" in tables:
                cols = {r[1] for r in cconn.execute('PRAGMA table_info("Friend")').fetchall()}
                c_user = _pick_col(cols, ["userName", "username"])
                if c_user:
                    for (u,) in cconn.execute(f'SELECT "{c_user}" FROM "Friend"').fetchall():
                        if u:
                            us = str(u)
                            md5_to_user[hashlib.md5(us.encode("utf-8")).hexdigest().lower()] = us
        finally:
            cconn.close()

    if progress_cb is not None:
        progress_cb(stage="扫描 OpenData 附件索引…", current=0, total=0, detail=account_id)

    opendata_idx: dict[tuple[str, str], list[tuple[str, Path]]] = {}
    for rel, p in store.list_prefix(f"Documents/{acct_hash}/OpenData/"):
        parts = rel.split("/")
        if len(parts) >= 5:
            lid_raw = parts[4].split(".", 1)[0]
            if lid_raw.isdigit():
                opendata_idx.setdefault((parts[3].lower(), lid_raw), []).append((rel, p))

    keys = sorted(opendata_idx.keys())
    total_keys = len(keys)
    placeholder_sql = zstd_placeholder_sql("text_content")
    attached = 0
    new_files = 0
    affected_chats: set[str] = set()

    if progress_cb is not None:
        progress_cb(
            stage="正在补挂 OpenData 聊天文件…",
            current=0,
            total=total_keys,
            detail=f"共发现 {total_keys} 个 OpenData 附件项",
        )

    # Batch per chat_md5 for fast indexed lookups via idx_messages_chat_ts.
    by_chat: dict[str, list[tuple[str, list[tuple[str, Path]]]]] = {}
    for (c_md5, lid_str), cands in opendata_idx.items():
        by_chat.setdefault(c_md5, []).append((lid_str, cands))

    done = 0
    for c_md5, entries in by_chat.items():
        chat_id = md5_to_user.get(c_md5, f"Chat_{c_md5}")
        # Only two kinds of rows may receive an OpenData attachment:
        #   * file messages whose attachment is missing (type and title stay as parsed);
        #   * still-compressed / legacy-garbled ``app`` rows, which may be inferred as files.
        # Decoded links, mini-programs, forwarded records, text etc. must never be touched:
        # their OpenData folder only holds thumbnails / auxiliary payloads.
        cand_rows = vault.conn.execute(
            f"""
            SELECT id, local_id, msg_type, media_sha256, media_name, text_content, extra_json
              FROM messages
             WHERE account_id = ? AND chat_id = ?
               AND local_id IS NOT NULL
               AND media_sha256 IS NULL
               AND (
                 msg_type = 'file'
                 OR (
                   msg_type = 'app'
                   AND (
                     extra_json LIKE '%"zstd_compressed": true%'
                     OR {placeholder_sql}
                     OR substr(text_content, 1, 4) = '(' || char(65533) || '/' || char(65533)
                   )
                 )
               )
            """,
            (account_id, chat_id),
        ).fetchall()
        by_local: dict[int, sqlite3.Row] = {int(r["local_id"]): r for r in cand_rows}

        chat_updated = False
        for lid_str, cands in entries:
            if cancel_event is not None and done % 100 == 0 and cancel_event.is_set():
                vault.conn.commit()
                raise JobCancelledError("OpenData backfill cancelled")
            done += 1
            lid = int(lid_str)
            target = by_local.get(lid)
            if target is None or target["media_sha256"]:
                continue
            chosen = _pick_opendata_file(cands)
            if chosen is None:
                continue
            rel_f, fp = chosen
            if not fp.is_file():
                continue
            fname = Path(rel_f).name
            ext = Path(rel_f).suffix.lstrip(".") or "bin"
            extra: dict[str, Any] = {}
            if target["extra_json"]:
                try:
                    parsed_ex = json.loads(target["extra_json"])
                    if isinstance(parsed_ex, dict):
                        extra = parsed_ex
                except ValueError:
                    extra = {}
            if target["msg_type"] == "file":
                # Parsed file message: keep its title / text, just attach the bytes.
                media_name = target["media_name"] or str(extra.get("title") or "") or fname
                text_content = target["text_content"] or media_name
            else:
                # Still-compressed app row: infer a file; keep the zstd flag so that
                # ``repair_ios_zstd_messages`` re-parses it once the dictionary is available.
                media_name = fname
                text_content = fname
                extra.setdefault("title", fname)
                extra.setdefault("fileext", ext)
                extra["opendata_inferred"] = True
            sha, is_new = vault.store_media_file(
                fp, kind="file", ext=ext, original_name=media_name
            )
            if is_new:
                new_files += 1
            vault.conn.execute(
                """
                UPDATE messages
                   SET msg_type = 'file',
                       text_content = ?,
                       media_sha256 = ?,
                       media_name = ?,
                       media_status = 'stored',
                       extra_json = ?
                 WHERE id = ?
                """,
                (text_content, sha, media_name, json.dumps(extra, ensure_ascii=False), target["id"]),
            )
            vault._fts_delete(vault.conn, target["id"])
            fts_src = " ".join(dict.fromkeys(p for p in (text_content, media_name) if p))
            toks = tokenize_for_fts(fts_src)
            if toks:
                vault._fts_insert(vault.conn, target["id"], account_id, chat_id, toks, fts_src)
            attached += 1
            chat_updated = True

        if chat_updated:
            affected_chats.add(chat_id)
            vault.conn.commit()
        if progress_cb is not None and (done % 100 == 0 or done == total_keys):
            progress_cb(
                current=done,
                total=total_keys,
                detail=f"已扫描 {done}/{total_keys} 个附件 · 补挂文件 {attached} 个 · 新增 {new_files} 个",
            )

    for cid in affected_chats:
        vault._refresh_conversation(account_id, cid)
    vault.conn.commit()
    if affected_chats:
        # Heal titles that older versions reset to the raw chat id during refresh.
        vault.refresh_unnamed_group_titles(account_id)
    return {
        "account_id": account_id,
        "scanned_entries": total_keys,
        "attached_messages": attached,
        "new_files": new_files,
        "affected_conversations": len(affected_chats),
    }
