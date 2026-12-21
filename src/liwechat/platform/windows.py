"""Windows platform adapter stub (discovery ready; pass keys.json for decryption)."""

from __future__ import annotations

import shutil
from pathlib import Path

from .base import (
    AccountLayout,
    KeyExtractionError,
    PlatformAdapter,
    discover_v3_in_root,
    discover_v4_in_root,
)

WIN_V4_ROOT = Path("~/Documents/xwechat_files").expanduser()
WIN_V3_ROOT = Path("~/Documents/WeChat Files").expanduser()


class WindowsPlatformAdapter(PlatformAdapter):
    """Cross-platform Windows adapter sharing all connector and Vault logic."""

    def discover_accounts(self, custom_root: Path | None = None) -> list[AccountLayout]:
        if custom_root is not None:
            root = Path(custom_root).expanduser().resolve()
            v4 = discover_v4_in_root(root)
            if v4:
                return v4
            return discover_v3_in_root(root)

        return discover_v4_in_root(WIN_V4_ROOT) + discover_v3_in_root(WIN_V3_ROOT)

    def find_wechat_pid(self) -> int | None:
        return None

    def clone_file(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    def extract_db_keys(self, pid: int | None = None) -> dict[str, str]:
        raise KeyExtractionError(
            "Automatic Windows live-memory key extraction is not yet implemented. "
            "Supply an extracted keys.json via: liwechat sync --keys path\\to\\keys.json"
        )
