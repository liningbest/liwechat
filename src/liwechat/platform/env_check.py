"""Auto-key discovery and sync readiness diagnostics."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .base import SandboxPermissionError
from .macos import MAC_V4_ROOT
from . import get_platform_adapter

DEFAULT_KEY_CANDIDATES: list[Path] = [
    Path("~/.liwechat/keys.json"),
    Path("~/.wechat_exporter/keys.json"),
]


def find_default_keys_file() -> Path | None:
    """Return the first existing readable default ``keys.json`` path, or ``None``."""
    for cand in DEFAULT_KEY_CANDIDATES:
        p = cand.expanduser()
        try:
            if p.is_file():
                # Verify readability without leaking contents.
                with open(p, "rb") as fh:
                    fh.read(1)
                return p.resolve()
        except OSError:
            continue
    return None


def inspect_keys_file(path: Path | str) -> dict[str, Any]:
    """Validate a ``keys.json`` file and return safe metadata (never raw key values)."""
    p = Path(path).expanduser().resolve()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"path": str(p), "db_key_count": 0, "has_image_key": False, "valid": False}
        db_keys = [k for k, v in data.items() if not str(k).startswith("_") and isinstance(v, str) and len(v) >= 64]
        mpw = data.get("_master_pw")
        has_master_pw = isinstance(mpw, str) and len(mpw.strip()) == 64
        has_img = bool(data.get("_image_aes"))
        return {
            "path": str(p),
            "db_key_count": len(db_keys) if db_keys else (1 if has_master_pw else 0),
            "has_image_key": has_img,
            "valid": len(db_keys) > 0 or has_master_pw,
        }
    except (OSError, ValueError):
        return {"path": str(p), "db_key_count": 0, "has_image_key": False, "valid": False}


def _find_suggested_backup_dirs() -> list[str]:
    found: list[str] = []
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.append(MAC_V4_ROOT / "Backup")
    for c in candidates:
        try:
            if c.is_dir():
                list(c.iterdir())
                resolved = str(c.resolve())
                if resolved not in found:
                    found.append(resolved)
        except OSError:
            continue
    return found


def check_sip_enabled() -> bool | None:
    """Read macOS SIP status via ``csrutil status`` (read-only)."""
    if sys.platform != "darwin":
        return None
    try:
        res = subprocess.run(
            ["csrutil", "status"], capture_output=True, text=True, timeout=5, check=False
        )
        out = (res.stdout or "").lower()
        if "disabled" in out:
            return False
        if "enabled" in out:
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def get_sync_readiness(
    custom_source: str | None = None,
    custom_keys: str | None = None,
) -> dict[str, Any]:
    """Compute live sync readiness without exposing secrets."""
    adapter = get_platform_adapter()
    pid = adapter.find_wechat_pid()

    disk_access_ok = True
    disk_access_error: str | None = None
    accounts_list: list[dict[str, Any]] = []
    try:
        src = Path(custom_source).expanduser() if custom_source else None
        accounts_list = [a.to_dict() for a in adapter.discover_accounts(custom_root=src)]
    except SandboxPermissionError as exc:
        disk_access_ok = False
        disk_access_error = str(exc)
    except OSError as exc:
        disk_access_ok = False
        disk_access_error = str(exc)

    key_file: Path | None = None
    if custom_keys:
        cand = Path(custom_keys).expanduser()
        key_file = cand if cand.is_file() else None
    else:
        key_file = find_default_keys_file()

    if key_file is not None:
        key_meta = inspect_keys_file(key_file)
        keys_ready = bool(key_meta["valid"])
        keys_path: str | None = key_meta["path"]
        db_key_count = int(key_meta["db_key_count"])
        has_image_key = bool(key_meta["has_image_key"])
    else:
        keys_ready = False
        keys_path = None
        db_key_count = 0
        has_image_key = False

    return {
        "platform": sys.platform,
        "sip_enabled": check_sip_enabled(),
        "wechat_running": pid is not None,
        "wechat_pid": pid,
        "disk_access_ok": disk_access_ok,
        "disk_access_error": disk_access_error,
        "accounts": accounts_list,
        "keys_ready": keys_ready,
        "keys_path": keys_path,
        "db_key_count": db_key_count,
        "has_image_key": has_image_key,
        "ready_to_sync": disk_access_ok and len(accounts_list) > 0 and keys_ready,
        "suggested_backup_dirs": _find_suggested_backup_dirs(),
    }
