"""Shared helpers and bundle loader for Vault exporters."""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from ..vault import VaultStore

_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


@dataclass
class ExportOptions:
    account_id: str
    chat_id: str
    start_ts: int | None = None
    end_ts: int | None = None
    exclude_deleted: bool = True
    self_contained: bool = True
    inline_limit_bytes: int = 10 * 1024 * 1024  # 10 MiB per file
    max_inline_total_bytes: int = 100 * 1024 * 1024  # 100 MiB total per single-file HTML


@dataclass
class ExportBundle:
    account_id: str
    chat_id: str
    title: str
    is_group: bool
    messages: list[dict[str, Any]] = field(default_factory=list)
    vault_dir: Path | None = None
    inline_limit_bytes: int = 10 * 1024 * 1024
    max_inline_total_bytes: int = 100 * 1024 * 1024
    message_iter: Callable[[], Iterable[dict[str, Any]]] | None = None
    message_count: int | None = None
    first_ts_override: int | None = None
    last_ts_override: int | None = None

    def iter_messages(self) -> Iterable[dict[str, Any]]:
        if self.message_iter is not None:
            return self.message_iter()
        return self.messages

    @property
    def total_messages(self) -> int:
        if self.message_count is not None:
            return self.message_count
        return len(self.messages)

    @property
    def first_ts(self) -> int | None:
        if self.first_ts_override is not None:
            return self.first_ts_override
        return int(self.messages[0]["timestamp"]) if self.messages else None

    @property
    def last_ts(self) -> int | None:
        if self.last_ts_override is not None:
            return self.last_ts_override
        return int(self.messages[-1]["timestamp"]) if self.messages else None


def safe_filename(name: str, fallback: str = "export") -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", name).strip(" .")
    return cleaned[:80] if cleaned else fallback


def format_ts(ts: int | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if not ts:
        return ""
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime(fmt)
    except (OSError, OverflowError, ValueError):
        return str(ts)


def format_bytes(size: int | None) -> str:
    if size is None:
        return ""
    val = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024
    return f"{size} B"


def load_export_bundle(
    store: VaultStore,
    opts: ExportOptions,
    *,
    stream: bool = False,
) -> ExportBundle:
    conv = store.get_conversation(opts.account_id, opts.chat_id)
    title = (conv["title"] if conv and conv.get("title") else None) or opts.chat_id
    is_group = bool(conv["is_group"]) if conv else opts.chat_id.endswith("@chatroom")
    if stream:
        meta = store.get_conversation_export_meta(
            opts.account_id,
            opts.chat_id,
            start_ts=opts.start_ts,
            end_ts=opts.end_ts,
            include_deleted=not opts.exclude_deleted,
        )
        return ExportBundle(
            account_id=opts.account_id,
            chat_id=opts.chat_id,
            title=title,
            is_group=is_group,
            messages=[],
            vault_dir=store.vault_dir,
            inline_limit_bytes=opts.inline_limit_bytes,
            max_inline_total_bytes=opts.max_inline_total_bytes,
            message_iter=lambda: store.iter_messages(
                account_id=opts.account_id,
                chat_id=opts.chat_id,
                start_ts=opts.start_ts,
                end_ts=opts.end_ts,
                include_deleted=not opts.exclude_deleted,
            ),
            message_count=meta["total"],
            first_ts_override=meta["first_ts"],
            last_ts_override=meta["last_ts"],
        )
    msgs, _ = store.list_messages(
        account_id=opts.account_id,
        chat_id=opts.chat_id,
        start_ts=opts.start_ts,
        end_ts=opts.end_ts,
        include_deleted=not opts.exclude_deleted,
        limit=1_000_000,
        offset=0,
        order="asc",
    )
    return ExportBundle(
        account_id=opts.account_id,
        chat_id=opts.chat_id,
        title=title,
        is_group=is_group,
        messages=msgs,
        vault_dir=store.vault_dir,
        inline_limit_bytes=opts.inline_limit_bytes,
        max_inline_total_bytes=opts.max_inline_total_bytes,
    )
