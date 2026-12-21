"""Abstract platform interface for WeChat discovery, cloning, and key extraction."""

from __future__ import annotations

import glob
import os
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


class SandboxPermissionError(PermissionError):
    """Raised when the OS blocks reading WeChat's sandboxed data directory."""


class KeyExtractionError(RuntimeError):
    """Raised when live-process key extraction fails or is unsupported."""


@dataclass
class AccountLayout:
    version: str  # "v4" | "v3"
    account_dir: Path
    account_id: str
    message_dbs: list[Path] = field(default_factory=list)
    contact_db: Path | None = None
    session_db: Path | None = None
    group_db: Path | None = None
    media_root: Path | None = None

    @property
    def is_v4(self) -> bool:
        return self.version == "v4"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "account_dir": str(self.account_dir),
            "account_id": self.account_id,
            "message_dbs": [str(p) for p in self.message_dbs],
            "contact_db": str(self.contact_db) if self.contact_db else None,
            "session_db": str(self.session_db) if self.session_db else None,
            "group_db": str(self.group_db) if self.group_db else None,
            "media_root": str(self.media_root) if self.media_root else None,
        }


def discover_v4_in_root(root: Path) -> list[AccountLayout]:
    """Discover WeChat 4.x accounts under an ``xwechat_files`` directory.

    Also accepts passing an individual ``<wxid>`` account folder directly.
    """
    if not root.is_dir():
        return []

    candidates: list[Path] = []
    if (root / "db_storage" / "message").is_dir():
        candidates.append(root)
    else:
        try:
            entries = sorted(root.iterdir())
        except PermissionError as exc:
            raise SandboxPermissionError(
                f"Permission denied reading {root}. "
                "Grant Full Disk Access to your terminal app or copy the folder out of the WeChat container."
            ) from exc
        candidates.extend(e for e in entries if e.is_dir())

    layouts: list[AccountLayout] = []
    for acct_dir in candidates:
        msg_dir = acct_dir / "db_storage" / "message"
        if not msg_dir.is_dir():
            continue
        msg_dbs = sorted(Path(p) for p in glob.glob(str(msg_dir / "message_*.db")))
        if not msg_dbs:
            continue
        contact_db = acct_dir / "db_storage" / "contact" / "contact.db"
        session_db = acct_dir / "db_storage" / "session" / "session.db"
        media_root = acct_dir / "msg"
        layouts.append(
            AccountLayout(
                version="v4",
                account_dir=acct_dir,
                account_id=acct_dir.name,
                message_dbs=msg_dbs,
                contact_db=contact_db if contact_db.is_file() else None,
                session_db=session_db if session_db.is_file() else None,
                media_root=media_root if media_root.is_dir() else None,
            )
        )
    return layouts


def discover_v3_in_root(root: Path) -> list[AccountLayout]:
    """Discover WeChat 3.x accounts under legacy data roots."""
    if not root.is_dir():
        return []
    try:
        os.listdir(root)
    except PermissionError as exc:
        raise SandboxPermissionError(
            f"Permission denied reading {root}. "
            "Grant Full Disk Access to your terminal app or copy the folder locally."
        ) from exc

    pattern_mac = str(root / "*" / "*" / "Message" / "msg_*.db")
    pattern_win = str(root / "*" / "Msg" / "Multi" / "MSG*.db")
    by_account: dict[Path, list[Path]] = {}
    for pat, depth in ((pattern_mac, 2), (pattern_win, 3)):
        for m in glob.glob(pat):
            p = Path(m)
            acct = p
            for _ in range(depth):
                acct = acct.parent
            by_account.setdefault(acct, []).append(p)

    layouts: list[AccountLayout] = []
    for acct_dir, dbs in sorted(by_account.items()):
        c_mac = acct_dir / "Contact" / "wccontact_new2.db"
        c_alt = acct_dir / "wccontact_new2.db"
        c_win = acct_dir / "Msg" / "MicroMsg.db"
        contact_db = next((c for c in (c_mac, c_alt, c_win) if c.is_file()), None)
        group_db = acct_dir / "group_new.db"
        layouts.append(
            AccountLayout(
                version="v3",
                account_dir=acct_dir,
                account_id=acct_dir.name,
                message_dbs=sorted(dbs),
                contact_db=contact_db,
                group_db=group_db if group_db.is_file() else None,
                media_root=acct_dir,
            )
        )
    return layouts


class PlatformAdapter(ABC):
    """OS-specific adapter for locating WeChat data and extracting DB keys."""

    @abstractmethod
    def discover_accounts(self, custom_root: Path | None = None) -> list[AccountLayout]:
        """Discover local WeChat accounts (v4 first, then v3)."""

    @abstractmethod
    def find_wechat_pid(self) -> int | None:
        """Return PID of the running WeChat process, or ``None``."""

    @abstractmethod
    def extract_db_keys(self, pid: int | None = None) -> dict[str, str]:
        """Extract ``{salt_hex: key_hex}`` pairs from the running WeChat process."""

    @abstractmethod
    def clone_file(self, src: Path, dst: Path) -> None:
        """Make a read-only snapshot copy of ``src`` at ``dst``."""
