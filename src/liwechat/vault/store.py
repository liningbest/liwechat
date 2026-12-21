"""VaultStore — high-level API for reading, writing, searching, and auditing a Vault."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from ..media.ios_zstd import sanitize_sender_name, sanitize_zstd_text, zstd_placeholder_sql
from .media_cas import MediaCAS
from .schema import build_fts_query, fts_uses_rowid, init_schema, tokenize_for_fts


@dataclass
class ContactInput:
    username: str
    nickname: str | None = None
    remark: str | None = None
    alias: str | None = None
    avatar_sha256: str | None = None
    is_group: bool = False
    extra_json: str | None = None

    @property
    def display_name(self) -> str:
        return self.remark or self.nickname or self.alias or self.username


@dataclass
class MediaInput:
    kind: str  # image | video | voice | file | avatar | sticker
    ext: str
    original_name: str | None = None
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None
    transcript: str | None = None


@dataclass
class MessageInput:
    timestamp: int
    msg_type: str
    sender_id: str | None = None
    is_self: bool = False
    server_id: str | None = None
    local_id: int | None = None
    text_content: str | None = None
    extra_json: str | None = None
    media_sha256: str | None = None
    media_name: str | None = None
    media_status: str = "none"  # none | stored | missing
    is_deleted: bool = False


@dataclass
class VaultStats:
    vault_dir: str
    accounts: int = 0
    contacts: int = 0
    conversations: int = 0
    messages: int = 0
    media_assets: int = 0
    media_by_kind: dict[str, int] = field(default_factory=dict)
    total_media_bytes: int = 0
    backup_runs: int = 0
    raw_backups: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now_ts() -> int:
    return int(time.time())


def _compute_dedup_key(msg: MessageInput) -> str:
    if msg.server_id and str(msg.server_id) != "0":
        return f"svr:{msg.server_id}"
    payload = "|".join(
        [
            str(msg.timestamp),
            msg.sender_id or "",
            msg.msg_type,
            msg.text_content or "",
            msg.media_sha256 or "",
            msg.media_name or "",
        ]
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"h:{digest}"


compute_dedup_key = _compute_dedup_key


def opendata_misfiled_sql() -> str:
    """SQL condition for ``file`` rows whose attachment was inferred from iOS ``OpenData/``.

    A genuine file message parsed from XML carries ``appmsg_type = 6``. Rows typed ``file``
    without it were inferred without decoding the message: either by the OpenData backfill of
    older versions, which mis-typed decoded links / mini-programs / forwarded records / text as
    files and overwrote their text with a thumbnail name, or by importing without the dictionary.
    ``repair_ios_zstd_messages`` re-parses these rows from the backup.
    """
    return (
        "(msg_type = 'file' AND media_sha256 IS NOT NULL AND ("
        "extra_json IS NULL OR NOT json_valid(extra_json) "
        "OR COALESCE(json_extract(extra_json, '$.appmsg_type'), 0) != 6))"
    )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _preview_for_message(msg_type: str, text_content: str | None, media_name: str | None) -> str:
    if text_content:
        single = " ".join(text_content.split())
        return single[:80]
    labels = {
        "image": "[图片]",
        "video": "[视频]",
        "voice": "[语音]",
        "file": f"[文件] {media_name}" if media_name else "[文件]",
        "sticker": "[表情]",
        "location": "[位置]",
        "link": "[链接]",
        "transfer": "[转账]",
        "redpacket": "[红包]",
        "quote": "[引用]",
        "forward": "[合并转发]",
        "system": "[系统消息]",
        "recall": "[撤回消息]",
    }
    return labels.get(msg_type, f"[{msg_type}]")


class VaultStore:
    """Manages a local ``liwechat`` Vault (``vault.db`` + ``media/`` CAS)."""

    def __init__(self, vault_dir: Path | str, *, ensure_schema: bool = True) -> None:
        self.vault_dir = Path(vault_dir).expanduser().resolve()
        self.db_path = self.vault_dir / "vault.db"
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.cas = MediaCAS(self.vault_dir)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        if ensure_schema:
            init_schema(self.conn)
        self._fts_uses_rowid: bool = fts_uses_rowid(self.conn)

    def _fts_delete(self, cur: sqlite3.Cursor | sqlite3.Connection, message_id: int) -> None:
        if self._fts_uses_rowid:
            cur.execute("DELETE FROM messages_fts WHERE rowid = ?", (int(message_id),))
        else:
            cur.execute("DELETE FROM messages_fts WHERE message_id = ?", (int(message_id),))

    def _fts_insert(
        self,
        cur: sqlite3.Cursor | sqlite3.Connection,
        message_id: int,
        account_id: str,
        chat_id: str,
        tokens: str,
        raw_text: str = "",
    ) -> None:
        if self._fts_uses_rowid:
            cur.execute(
                "INSERT INTO messages_fts(rowid, account_id, chat_id, tokens) VALUES (?, ?, ?, ?)",
                (int(message_id), account_id, chat_id, tokens),
            )
        else:
            cur.execute(
                "INSERT INTO messages_fts(message_id, account_id, chat_id, tokens, raw_text) VALUES (?, ?, ?, ?, ?)",
                (int(message_id), account_id, chat_id, tokens, raw_text),
            )

    def __enter__(self) -> VaultStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self.conn:
            self.conn.close()

    # ------------------------------------------------------------------ #
    # Accounts & Contacts
    # ------------------------------------------------------------------ #
    def upsert_account(
        self,
        account_id: str,
        platform: str,
        wxid: str | None = None,
        nickname: str | None = None,
        avatar_sha256: str | None = None,
    ) -> None:
        now = _now_ts()
        self.conn.execute(
            """
            INSERT INTO accounts(account_id, platform, wxid, nickname, avatar_sha256, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id) DO UPDATE SET
                platform = excluded.platform,
                wxid = COALESCE(excluded.wxid, accounts.wxid),
                nickname = COALESCE(excluded.nickname, accounts.nickname),
                avatar_sha256 = COALESCE(excluded.avatar_sha256, accounts.avatar_sha256),
                updated_at = excluded.updated_at
            """,
            (account_id, platform, wxid, nickname, avatar_sha256, now, now),
        )
        self.conn.commit()

    def upsert_contacts(self, account_id: str, contacts: Iterable[ContactInput]) -> int:
        now = _now_ts()
        rows = [
            (
                account_id,
                c.username,
                c.nickname,
                c.remark,
                c.alias,
                c.avatar_sha256,
                1 if c.is_group or c.username.endswith("@chatroom") else 0,
                c.extra_json,
                now,
            )
            for c in contacts
        ]
        if not rows:
            return 0
        self.conn.executemany(
            """
            INSERT INTO contacts(account_id, username, nickname, remark, alias, avatar_sha256, is_group, extra_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, username) DO UPDATE SET
                nickname = COALESCE(excluded.nickname, contacts.nickname),
                remark = COALESCE(excluded.remark, contacts.remark),
                alias = COALESCE(excluded.alias, contacts.alias),
                avatar_sha256 = COALESCE(excluded.avatar_sha256, contacts.avatar_sha256),
                is_group = excluded.is_group,
                extra_json = COALESCE(excluded.extra_json, contacts.extra_json),
                updated_at = excluded.updated_at
            """,
            rows,
        )
        # Keep existing conversation titles in sync when contacts gain or change names/remarks.
        usernames = list(dict.fromkeys(str(r[1]) for r in rows if r[1]))
        chunk_size = 500
        for i in range(0, len(usernames), chunk_size):
            chunk = usernames[i : i + chunk_size]
            ph = ",".join("?" for _ in chunk)
            self.conn.execute(
                f"""
                UPDATE conversations
                   SET title = (
                       SELECT COALESCE(NULLIF(ct.remark, ''), NULLIF(ct.nickname, ''), NULLIF(ct.alias, ''))
                         FROM contacts ct
                        WHERE ct.account_id = conversations.account_id
                          AND ct.username = conversations.chat_id
                   )
                 WHERE account_id = ?
                   AND chat_id IN ({ph})
                   AND EXISTS (
                       SELECT 1
                         FROM contacts ct
                        WHERE ct.account_id = conversations.account_id
                          AND ct.username = conversations.chat_id
                          AND COALESCE(NULLIF(ct.remark, ''), NULLIF(ct.nickname, ''), NULLIF(ct.alias, '')) IS NOT NULL
                   )
                """,
                [account_id, *chunk],
            )
        self.conn.commit()
        return len(rows)

    # ------------------------------------------------------------------ #
    # Backup runs
    # ------------------------------------------------------------------ #
    def begin_backup_run(
        self,
        source_type: str,
        account_id: str | None = None,
        source_path: str | None = None,
        notes: str | None = None,
    ) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO backup_runs(source_type, account_id, source_path, started_at, status, notes)
            VALUES (?, ?, ?, ?, 'running', ?)
            """,
            (source_type, account_id, str(source_path) if source_path else None, _now_ts(), notes),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_backup_run(
        self,
        run_id: int,
        status: str,
        new_messages: int = 0,
        skipped_messages: int = 0,
        new_media: int = 0,
        high_water_ts: int | None = None,
        notes: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE backup_runs
               SET finished_at = ?,
                   status = ?,
                   new_messages = ?,
                   skipped_messages = ?,
                   new_media = ?,
                   high_water_ts = ?,
                   notes = COALESCE(?, notes)
             WHERE id = ?
            """,
            (_now_ts(), status, new_messages, skipped_messages, new_media, high_water_ts, notes, run_id),
        )
        self.conn.commit()

    def list_backup_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM backup_runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # Media CAS registration
    # ------------------------------------------------------------------ #
    def _record_media_asset(
        self,
        sha256: str,
        rel_path: str,
        size_bytes: int,
        meta: MediaInput,
    ) -> bool:
        mime = meta.mime_type or mimetypes.guess_type(f"x.{meta.ext}")[0]
        cur = self.conn.execute(
            """
            INSERT OR IGNORE INTO media_assets(
                sha256, kind, mime_type, ext, original_name, size_bytes,
                width, height, duration_ms, transcript, rel_path, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sha256,
                meta.kind,
                mime,
                meta.ext.lower().lstrip(".") or "bin",
                meta.original_name,
                size_bytes,
                meta.width,
                meta.height,
                meta.duration_ms,
                meta.transcript,
                rel_path,
                _now_ts(),
            ),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def store_media_bytes(
        self,
        data: bytes,
        kind: str,
        ext: str,
        original_name: str | None = None,
        mime_type: str | None = None,
        width: int | None = None,
        height: int | None = None,
        duration_ms: int | None = None,
        transcript: str | None = None,
    ) -> tuple[str, bool]:
        """Store raw media bytes in CAS and register in ``media_assets``.

        Returns ``(sha256, is_new_blob)``.
        """
        sha256, rel_path, blob_new = self.cas.put_bytes(data, ext)
        meta = MediaInput(
            kind=kind,
            ext=ext,
            original_name=original_name,
            mime_type=mime_type,
            width=width,
            height=height,
            duration_ms=duration_ms,
            transcript=transcript,
        )
        row_new = self._record_media_asset(sha256, rel_path, len(data), meta)
        return sha256, (blob_new or row_new)

    def store_media_file(
        self,
        src_path: Path | str,
        kind: str,
        ext: str | None = None,
        original_name: str | None = None,
        mime_type: str | None = None,
        width: int | None = None,
        height: int | None = None,
        duration_ms: int | None = None,
        transcript: str | None = None,
    ) -> tuple[str, bool]:
        """Stream a file into CAS and register in ``media_assets``."""
        src = Path(src_path)
        chosen_ext = ext if ext is not None else (src.suffix.lstrip(".") or "bin")
        sha256, rel_path, size_bytes, blob_new = self.cas.put_file(src, chosen_ext)
        meta = MediaInput(
            kind=kind,
            ext=chosen_ext,
            original_name=original_name or src.name,
            mime_type=mime_type,
            width=width,
            height=height,
            duration_ms=duration_ms,
            transcript=transcript,
        )
        row_new = self._record_media_asset(sha256, rel_path, size_bytes, meta)
        return sha256, (blob_new or row_new)

    # ------------------------------------------------------------------ #
    # Messages & FTS5
    # ------------------------------------------------------------------ #
    def ingest_messages(
        self,
        account_id: str,
        chat_id: str,
        messages: Iterable[MessageInput],
        backup_run_id: int | None = None,
    ) -> tuple[int, int]:
        """Idempotently insert messages and update FTS5 + conversation summary.

        Returns ``(inserted_count, skipped_count)``.
        """
        inserted = 0
        skipped = 0
        asset_extra_text: dict[str, tuple[str, str]] = {}

        cur = self.conn.cursor()
        for msg in messages:
            dedup_key = _compute_dedup_key(msg)
            media_status = msg.media_status
            if msg.media_sha256 and media_status == "none":
                media_status = "stored"

            cur.execute(
                """
                INSERT OR IGNORE INTO messages(
                    account_id, chat_id, dedup_key, server_id, local_id,
                    sender_id, is_self, timestamp, msg_type, text_content,
                    extra_json, media_sha256, media_name, media_status,
                    backup_run_id, is_deleted
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    chat_id,
                    dedup_key,
                    str(msg.server_id) if msg.server_id is not None else None,
                    msg.local_id,
                    msg.sender_id,
                    1 if msg.is_self else 0,
                    int(msg.timestamp),
                    msg.msg_type,
                    msg.text_content,
                    msg.extra_json,
                    msg.media_sha256,
                    msg.media_name,
                    media_status,
                    backup_run_id,
                    1 if msg.is_deleted else 0,
                ),
            )
            if cur.rowcount == 1:
                inserted += 1
                msg_id = cur.lastrowid
                transcript = ""
                extracted_text = ""
                if msg.media_sha256:
                    if msg.media_sha256 not in asset_extra_text:
                        row = cur.execute(
                            "SELECT transcript, extracted_text FROM media_assets WHERE sha256 = ?",
                            (msg.media_sha256,),
                        ).fetchone()
                        asset_extra_text[msg.media_sha256] = (
                            (row["transcript"] or "") if row else "",
                            (row["extracted_text"] or "") if row else "",
                        )
                    transcript, extracted_text = asset_extra_text[msg.media_sha256]

                searchable_parts = [
                    p for p in (msg.text_content, msg.media_name, transcript, extracted_text) if p
                ]
                if searchable_parts:
                    raw_text = " ".join(searchable_parts)
                    tokens = tokenize_for_fts(raw_text)
                    if tokens:
                        self._fts_insert(cur, int(msg_id), account_id, chat_id, tokens, raw_text)
            else:
                skipped += 1
                # Upgrade previously imported missing/thumbnail media when full-res asset arrives.
                if msg.media_sha256 and media_status == "stored":
                    existing = cur.execute(
                        """
                        SELECT id, media_status FROM messages
                         WHERE account_id = ? AND chat_id = ? AND dedup_key = ?
                        """,
                        (account_id, chat_id, dedup_key),
                    ).fetchone()
                    if existing and existing["media_status"] in ("missing", "thumbnail"):
                        cur.execute(
                            """
                            UPDATE messages
                               SET media_sha256 = ?,
                                   media_name = COALESCE(?, media_name),
                                   media_status = 'stored'
                             WHERE id = ?
                            """,
                            (msg.media_sha256, msg.media_name, existing["id"]),
                        )

        self._refresh_conversation(account_id, chat_id)
        self.conn.commit()
        return inserted, skipped

    def _refresh_conversation(self, account_id: str, chat_id: str) -> None:
        agg = self.conn.execute(
            """
            SELECT COUNT(*) AS msg_count,
                   SUM(CASE WHEN media_sha256 IS NOT NULL OR media_status = 'missing' THEN 1 ELSE 0 END) AS media_count,
                   MIN(timestamp) AS first_ts,
                   MAX(timestamp) AS last_ts
              FROM messages
             WHERE account_id = ? AND chat_id = ? AND is_deleted = 0
            """,
            (account_id, chat_id),
        ).fetchone()
        if not agg or agg["msg_count"] == 0:
            self.conn.execute(
                """
                UPDATE conversations
                   SET msg_count = 0,
                       media_count = 0,
                       first_ts = NULL,
                       last_ts = NULL,
                       last_preview = ''
                 WHERE account_id = ? AND chat_id = ?
                """,
                (account_id, chat_id),
            )
            return

        last_msg = self.conn.execute(
            """
            SELECT msg_type, text_content, media_name, sender_id
              FROM messages
             WHERE account_id = ? AND chat_id = ? AND is_deleted = 0
             ORDER BY timestamp DESC, id DESC
             LIMIT 1
            """,
            (account_id, chat_id),
        ).fetchone()
        contact = self.conn.execute(
            """
            SELECT remark, nickname, alias, is_group
              FROM contacts
             WHERE account_id = ? AND username = ?
            """,
            (account_id, chat_id),
        ).fetchone()
        contact_name = (
            (contact["remark"] or contact["nickname"] or contact["alias"] or "").strip()
            if contact
            else ""
        )
        title = contact_name or chat_id
        # Only a clean contact name may overwrite the stored title. A missing name, or one
        # polluted with raw ``wxid_`` ids, must not clobber a better title that is already
        # stored (e.g. one synthesized by ``refresh_unnamed_group_titles``).
        title_is_authoritative = 1 if contact_name and "wxid_" not in contact_name else 0
        is_group = (
            int(contact["is_group"])
            if contact
            else (1 if chat_id.endswith("@chatroom") else 0)
        )
        preview = (
            _preview_for_message(
                last_msg["msg_type"],
                sanitize_zstd_text(
                    last_msg["text_content"],
                    last_msg["msg_type"],
                    sender_id=last_msg["sender_id"],
                ),
                last_msg["media_name"],
            )
            if last_msg
            else ""
        )
        self.conn.execute(
            """
            INSERT INTO conversations(
                account_id, chat_id, title, is_group, msg_count, media_count,
                first_ts, last_ts, last_preview
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, chat_id) DO UPDATE SET
                title = CASE
                    WHEN ? = 1 THEN excluded.title
                    WHEN conversations.title IS NULL
                         OR conversations.title = ''
                         OR conversations.title = conversations.chat_id
                        THEN excluded.title
                    ELSE conversations.title
                END,
                is_group = excluded.is_group,
                msg_count = excluded.msg_count,
                media_count = excluded.media_count,
                first_ts = excluded.first_ts,
                last_ts = excluded.last_ts,
                last_preview = excluded.last_preview
            """,
            (
                account_id,
                chat_id,
                title,
                is_group,
                int(agg["msg_count"]),
                int(agg["media_count"] or 0),
                agg["first_ts"],
                agg["last_ts"],
                preview,
                title_is_authoritative,
            ),
        )

    def search_messages(
        self,
        query: str,
        chat_id: str | None = None,
        account_id: str | None = None,
        msg_type: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        limit: int = 50,
        respect_ai_policy: bool = False,
        *,
        _probe_budget_s: float = 0.50,
    ) -> list[dict[str, Any]]:
        """Full-text search across messages, filenames, and voice transcripts."""
        tokens = build_fts_query(query)
        params: list[Any] = []
        where: list[str] = ["m.is_deleted = 0"]

        if chat_id:
            where.append("m.chat_id = ?")
            params.append(chat_id)
            if not account_id:
                owners = self.conn.execute(
                    "SELECT account_id FROM conversations WHERE chat_id = ? LIMIT 2",
                    (chat_id,),
                ).fetchall()
                if len(owners) == 1:
                    account_id = str(owners[0]["account_id"])
        if account_id:
            where.append("m.account_id = ?")
            params.append(account_id)
        if msg_type:
            if msg_type == "link":
                # Include unparsed iOS `app` link cards until MsgDict.zstd repair converts them.
                where.append("m.msg_type IN (?, ?)")
                params.extend(["link", "app"])
            else:
                where.append("m.msg_type = ?")
                params.append(msg_type)
        if start_ts is not None:
            where.append("m.timestamp >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            where.append("m.timestamp <= ?")
            params.append(int(end_ts))
        ai_policy = self.get_ai_policy() if respect_ai_policy else None
        if ai_policy is not None:
            clause, bparams = self._blocked_chats_sql_clause("m.account_id", "m.chat_id", ai_policy)
            if clause:
                where.append(clause)
                params.extend(bparams)

        rows: list[sqlite3.Row] | None = None
        if tokens:
            match_expr = " ".join(f'"{t}"' for t in tokens)
            if self._fts_uses_rowid:
                is_rare_type = msg_type is not None and msg_type != "text"
                has_selective_non_chat = bool(
                    account_id or msg_type or start_ts is not None or end_ts is not None
                )
                if chat_id:
                    sql = f"""
                        SELECT m.*,
                               c.title AS chat_title,
                               a.rel_path AS media_rel_path,
                               a.ext AS media_ext,
                               a.size_bytes AS media_size_bytes
                          FROM messages m
                          LEFT JOIN conversations c
                                 ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                          LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                         WHERE {' AND '.join(where)}
                           AND m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)
                         ORDER BY m.timestamp DESC, m.id DESC
                         LIMIT ?
                    """
                    query_params = [*params, match_expr, int(limit)]
                elif is_rare_type:
                    # Non-text types (file/voice/system/link/image/video): drive directly from
                    # idx_messages_type and filter with FTS5 hit set — fast for both rare & common terms.
                    type_where = [
                        "+m.account_id = ?" if cond == "m.account_id = ?" else cond
                        for cond in where
                    ]
                    sql = f"""
                        SELECT m.*,
                               c.title AS chat_title,
                               a.rel_path AS media_rel_path,
                               a.ext AS media_ext,
                               a.size_bytes AS media_size_bytes
                          FROM messages m
                          LEFT JOIN conversations c
                                 ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                          LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                         WHERE {' AND '.join(type_where)}
                           AND m.id IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)
                         ORDER BY m.timestamp DESC, m.id DESC
                         LIMIT ?
                    """
                    query_params = [*params, match_expr, int(limit)]
                elif has_selective_non_chat:
                    # Pass 1: time-budgeted EXISTS point-probe along idx_messages_timestamp DESC.
                    if _probe_budget_s > 0:
                        probe_where: list[str] = []
                        for cond in where:
                            if cond == "m.account_id = ?":
                                probe_where.append("+m.account_id = ?")
                            elif cond == "m.msg_type = ?":
                                probe_where.append("+m.msg_type = ?")
                            else:
                                probe_where.append(cond)
                        probe_sql = f"""
                            SELECT m.*,
                                   c.title AS chat_title,
                                   a.rel_path AS media_rel_path,
                                   a.ext AS media_ext,
                                   a.size_bytes AS media_size_bytes
                              FROM messages m
                              LEFT JOIN conversations c
                                     ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                              LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                             WHERE {' AND '.join(probe_where)}
                               AND EXISTS (
                                   SELECT 1 FROM messages_fts
                                    WHERE messages_fts.rowid = m.id
                                      AND messages_fts MATCH ?
                               )
                             ORDER BY m.timestamp DESC, m.id DESC
                             LIMIT ?
                        """
                        probe_params = [*params, match_expr, int(limit)]
                        deadline = time.monotonic() + float(_probe_budget_s)
                        self.conn.set_progress_handler(
                            lambda: 1 if time.monotonic() >= deadline else 0,
                            20_000,
                        )
                        try:
                            rows = self.conn.execute(probe_sql, probe_params).fetchall()
                        except sqlite3.OperationalError as exc:
                            if "interrupted" not in str(exc).lower():
                                raise
                            rows = None
                        finally:
                            self.conn.set_progress_handler(None, 0)

                    # Pass 2: rare-term fallback driving from messages_fts (complete & fast for rare terms).
                    if rows is None:
                        fts_where = ["messages_fts MATCH ?"]
                        fts_params: list[Any] = [match_expr]
                        if account_id:
                            fts_where.append("messages_fts.account_id = ?")
                            fts_params.append(account_id)
                        sql = f"""
                            SELECT m.*,
                                   c.title AS chat_title,
                                   a.rel_path AS media_rel_path,
                                   a.ext AS media_ext,
                                   a.size_bytes AS media_size_bytes
                              FROM messages_fts
                              CROSS JOIN messages m ON m.id = messages_fts.rowid
                              LEFT JOIN conversations c
                                     ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                              LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                             WHERE {' AND '.join(fts_where)}
                               AND {' AND '.join(where)}
                             ORDER BY m.timestamp DESC, m.id DESC
                             LIMIT ?
                        """
                        query_params = [*fts_params, *params, int(limit)]
                else:
                    fts_where = ["messages_fts MATCH ?"]
                    fts_params = [match_expr]
                    if ai_policy is not None:
                        fts_clause, fts_bparams = self._blocked_chats_sql_clause(
                            "account_id", "chat_id", ai_policy
                        )
                        if fts_clause:
                            fts_where.append(fts_clause)
                            fts_params.extend(fts_bparams)
                    candidate_limit = max(int(limit) * 10, 500)
                    sql = f"""
                        WITH fts_hits AS (
                            SELECT rowid AS doc_id, bm25(messages_fts) AS rank
                              FROM messages_fts
                             WHERE {' AND '.join(fts_where)}
                             ORDER BY rank
                             LIMIT ?
                        )
                        SELECT m.*,
                               c.title AS chat_title,
                               a.rel_path AS media_rel_path,
                               a.ext AS media_ext,
                               a.size_bytes AS media_size_bytes
                          FROM fts_hits f
                          JOIN messages m ON m.id = f.doc_id
                          LEFT JOIN conversations c
                                 ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                          LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                         WHERE {' AND '.join(where)}
                         ORDER BY f.rank ASC, m.timestamp DESC
                         LIMIT ?
                    """
                    query_params = [*fts_params, int(candidate_limit), *params, int(limit)]
            else:
                where.append("messages_fts MATCH ?")
                sql = f"""
                    SELECT m.*,
                           c.title AS chat_title,
                           a.rel_path AS media_rel_path,
                           a.ext AS media_ext,
                           a.size_bytes AS media_size_bytes
                      FROM messages_fts
                      JOIN messages m ON m.id = messages_fts.message_id
                      LEFT JOIN conversations c
                             ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                      LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                     WHERE {' AND '.join(where)}
                     ORDER BY m.timestamp DESC
                     LIMIT ?
                """
                query_params = [*params, match_expr, int(limit)]
        else:
            # Punctuation-only fallback using LIKE
            like_pat = f"%{_escape_like(query)}%"
            where.append("(m.text_content LIKE ? ESCAPE '\\' OR m.media_name LIKE ? ESCAPE '\\')")
            sql = f"""
                SELECT m.*,
                       c.title AS chat_title,
                       a.rel_path AS media_rel_path,
                       a.ext AS media_ext,
                       a.size_bytes AS media_size_bytes
                  FROM messages m
                  LEFT JOIN conversations c
                         ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                  LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                 WHERE {' AND '.join(where)}
                 ORDER BY m.timestamp DESC
                 LIMIT ?
            """
            query_params = [*params, like_pat, like_pat, int(limit)]

        if rows is None:
            rows = self.conn.execute(sql, query_params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["text_content"] = sanitize_zstd_text(
                d.get("text_content"), d.get("msg_type"), sender_id=d.get("sender_id")
            )
            d["media_name"] = sanitize_zstd_text(
                d.get("media_name"), d.get("msg_type"), sender_id=d.get("sender_id")
            )
            if "sender_name" in d:
                d["sender_name"] = sanitize_sender_name(d.get("sender_id"), d.get("sender_name"))
            out.append(d)
        return out

    def list_media(
        self,
        kind: str | None = None,
        chat_id: str | None = None,
        query: str | None = None,
        sort: str = "time",
        limit: int = 50,
        offset: int = 0,
        respect_ai_policy: bool = False,
        *,
        before_ts: int | None = None,
        before_id: int | None = None,
        before_size: int | None = None,
        before_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """List stored media assets joined with message and conversation context.

        Supports both legacy ``offset`` pagination and fast keyset cursor pagination:
        - ``sort='time'``: pass ``before_ts`` and ``before_id`` from the last item.
        - ``sort='size'``: pass ``before_size`` and ``before_sha`` (fast path) or
          ``before_ts`` + ``before_id`` (filtered path) from the last item.
        """
        where: list[str] = ["m.is_deleted = 0", "m.media_sha256 IS NOT NULL"]
        params: list[Any] = []
        if kind:
            where.append("a.kind = ?")
            params.append(kind)
            if kind in ("image", "video", "voice", "file"):
                where.append("m.msg_type = ?")
                params.append(kind)
        if chat_id:
            where.append("m.chat_id = ?")
            params.append(chat_id)
        if query:
            like = f"%{_escape_like(query)}%"
            where.append(
                "(m.media_name LIKE ? ESCAPE '\\' OR a.original_name LIKE ? ESCAPE '\\' OR a.transcript LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])
        if respect_ai_policy:
            clause, bparams = self._blocked_chats_sql_clause("m.account_id", "m.chat_id", self.get_ai_policy())
            if clause:
                where.append(clause)
                params.extend(bparams)

        # Fast path: when sorting by size without message-level filters, drive from
        # media_assets (indexed on size_bytes DESC) and look up one message per asset.
        if sort == "size" and not chat_id and not query and not respect_ai_policy:
            a_where_parts: list[str] = [
                "EXISTS (SELECT 1 FROM messages m WHERE m.media_sha256 = a.sha256 AND m.is_deleted = 0)"
            ]
            a_params: list[Any] = []
            if kind:
                a_where_parts.append("a.kind = ?")
                a_params.append(kind)
            use_cursor = before_size is not None
            if use_cursor:
                bs = int(before_size)
                if before_sha:
                    a_where_parts.append("(a.size_bytes < ? OR (a.size_bytes = ? AND a.sha256 < ?))")
                    a_params.extend([bs, bs, before_sha.lower()])
                else:
                    a_where_parts.append("a.size_bytes < ?")
                    a_params.append(bs)
            a_where = f"WHERE {' AND '.join(a_where_parts)}" if a_where_parts else ""
            if use_cursor:
                a_sql = f"""
                    SELECT a.sha256, a.kind, a.mime_type, a.ext, a.original_name,
                           a.size_bytes, a.width, a.height, a.duration_ms, a.transcript, a.rel_path
                      FROM media_assets a
                      {a_where}
                     ORDER BY a.size_bytes DESC, a.sha256 DESC
                     LIMIT ?
                """
                a_query_params = [*a_params, int(limit)]
            else:
                a_sql = f"""
                    SELECT a.sha256, a.kind, a.mime_type, a.ext, a.original_name,
                           a.size_bytes, a.width, a.height, a.duration_ms, a.transcript, a.rel_path
                      FROM media_assets a
                      {a_where}
                     ORDER BY a.size_bytes DESC, a.sha256 DESC
                     LIMIT ? OFFSET ?
                """
                a_query_params = [*a_params, int(limit), int(offset)]
            a_rows = self.conn.execute(a_sql, a_query_params).fetchall()
            out_fast: list[dict[str, Any]] = []
            for a in a_rows:
                m = self.conn.execute(
                    """
                    SELECT m.id AS message_id, m.account_id, m.chat_id,
                           c.title AS chat_title, m.sender_id, m.is_self,
                           m.timestamp, m.media_name, m.media_status
                      FROM messages m
                      LEFT JOIN conversations c
                             ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                     WHERE m.media_sha256 = ? AND m.is_deleted = 0
                     ORDER BY m.timestamp DESC, m.id DESC
                     LIMIT 1
                    """,
                    (a["sha256"],),
                ).fetchone()
                if m is None:
                    continue
                out_fast.append({**dict(m), **dict(a)})
            return out_fast

        use_cursor = False
        if sort == "size":
            order_sql = "a.size_bytes DESC, m.timestamp DESC, m.id DESC"
            if before_size is not None:
                use_cursor = True
                bs = int(before_size)
                bt = int(before_ts or 0)
                bid = int(before_id or 0)
                where.append(
                    "(a.size_bytes < ? OR (a.size_bytes = ? AND (m.timestamp < ? OR (m.timestamp = ? AND m.id < ?))))"
                )
                params.extend([bs, bs, bt, bt, bid])
        else:
            order_sql = "m.timestamp DESC, m.id DESC"
            if before_ts is not None:
                use_cursor = True
                bt = int(before_ts)
                bid = int(before_id or 0)
                where.append("(m.timestamp < ? OR (m.timestamp = ? AND m.id < ?))")
                params.extend([bt, bt, bid])

        limit_clause = "LIMIT ?" if use_cursor else "LIMIT ? OFFSET ?"
        sql = f"""
            SELECT m.id AS message_id,
                   m.account_id,
                   m.chat_id,
                   c.title AS chat_title,
                   m.sender_id,
                   m.is_self,
                   m.timestamp,
                   m.media_name,
                   m.media_status,
                   a.sha256,
                   a.kind,
                   a.mime_type,
                   a.ext,
                   a.original_name,
                   a.size_bytes,
                   a.width,
                   a.height,
                   a.duration_ms,
                   a.transcript,
                   a.rel_path
              FROM messages m
              JOIN media_assets a ON a.sha256 = m.media_sha256
              LEFT JOIN conversations c
                     ON c.account_id = m.account_id AND c.chat_id = m.chat_id
             WHERE {' AND '.join(where)}
             ORDER BY {order_sql}
             {limit_clause}
        """
        if use_cursor:
            params.append(int(limit))
        else:
            params.extend([int(limit), int(offset)])
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ #
    # Extended query APIs (accounts, contacts, conversations, messages)
    # ------------------------------------------------------------------ #
    def list_accounts(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM accounts ORDER BY updated_at DESC, account_id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def list_contacts(self, account_id: str | None = None) -> list[dict[str, Any]]:
        if account_id:
            rows = self.conn.execute(
                "SELECT * FROM contacts WHERE account_id = ? ORDER BY username ASC",
                (account_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM contacts ORDER BY account_id ASC, username ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def contact_display_map(self, account_id: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT username, remark, nickname, alias FROM contacts WHERE account_id = ?",
            (account_id,),
        ).fetchall()
        out: dict[str, str] = {}
        for r in rows:
            out[r["username"]] = r["remark"] or r["nickname"] or r["alias"] or r["username"]
        return out

    def list_conversations(
        self,
        account_id: str | None = None,
        query: str | None = None,
        archived: bool | None = None,
        is_group: bool | None = None,
        tag: str | None = None,
        limit: int = 200,
        offset: int = 0,
        respect_ai_policy: bool = False,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if account_id:
            where.append("c.account_id = ?")
            params.append(account_id)
        if archived is not None:
            where.append("c.archived = ?")
            params.append(1 if archived else 0)
        if is_group is not None:
            where.append("c.is_group = ?")
            params.append(1 if is_group else 0)
        if query:
            like = f"%{_escape_like(query)}%"
            where.append(
                "(c.title LIKE ? ESCAPE '\\' OR c.chat_id LIKE ? ESCAPE '\\' OR c.last_preview LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like])
        if tag:
            where.append(
                """
                EXISTS (
                    SELECT 1 FROM item_tags it
                    JOIN tags t ON t.id = it.tag_id
                    WHERE it.target_type = 'conversation'
                      AND it.target_id = (c.account_id || ':' || c.chat_id)
                      AND t.name = ?
                )
                """
            )
            params.append(tag)
        if respect_ai_policy:
            clause, bparams = self._blocked_chats_sql_clause("c.account_id", "c.chat_id", self.get_ai_policy())
            if clause:
                where.append(clause)
                params.extend(bparams)

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        sql = f"""
            SELECT c.*
              FROM conversations c
              {where_sql}
             ORDER BY c.pinned DESC, COALESCE(c.last_ts, 0) DESC
             LIMIT ? OFFSET ?
        """
        params.extend([int(limit), int(offset)])
        rows = self.conn.execute(sql, params).fetchall()
        target_ids = [f"{r['account_id']}:{r['chat_id']}" for r in rows]
        tags_map = self.get_items_tags_batch("conversation", target_ids)
        out: list[dict[str, Any]] = []
        for r, tid in zip(rows, target_ids):
            d = dict(r)
            d["last_preview"] = sanitize_zstd_text(d.get("last_preview"))
            d["tags"] = tags_map.get(tid, [])
            out.append(d)
        return out

    def get_conversation(self, account_id: str, chat_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM conversations WHERE account_id = ? AND chat_id = ?",
            (account_id, chat_id),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["last_preview"] = sanitize_zstd_text(d.get("last_preview"))
        d["tags"] = self.get_item_tags("conversation", f"{account_id}:{chat_id}")
        return d

    def find_conversation_by_chat_id(
        self, chat_id: str, account_id: str | None = None
    ) -> dict[str, Any] | None:
        if account_id:
            return self.get_conversation(account_id, chat_id)
        row = self.conn.execute(
            """
            SELECT * FROM conversations
             WHERE chat_id = ?
             ORDER BY COALESCE(last_ts, 0) DESC
             LIMIT 1
            """,
            (chat_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["last_preview"] = sanitize_zstd_text(d.get("last_preview"))
        d["tags"] = self.get_item_tags("conversation", f"{d['account_id']}:{d['chat_id']}")
        return d

    def toggle_conversation_flag(
        self,
        account_id: str,
        chat_id: str,
        pinned: bool | None = None,
        archived: bool | None = None,
    ) -> bool:
        updates: list[str] = []
        params: list[Any] = []
        if pinned is not None:
            updates.append("pinned = ?")
            params.append(1 if pinned else 0)
        if archived is not None:
            updates.append("archived = ?")
            params.append(1 if archived else 0)
        if not updates:
            return False
        params.extend([account_id, chat_id])
        cur = self.conn.execute(
            f"UPDATE conversations SET {', '.join(updates)} WHERE account_id = ? AND chat_id = ?",
            params,
        )
        self.conn.commit()
        return cur.rowcount > 0

    def _hydrate_message_rows(
        self, rows: list[sqlite3.Row], display_maps: dict[str, dict[str, str]] | None = None
    ) -> list[dict[str, Any]]:
        maps = display_maps if display_maps is not None else {}
        tags_map = self.get_items_tags_batch("message", [str(r["id"]) for r in rows])
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            acc = d["account_id"]
            if acc not in maps:
                maps[acc] = self.contact_display_map(acc)
            sender = d.get("sender_id")
            if d.get("is_self"):
                d["sender_name"] = "我"
            elif sender:
                d["sender_name"] = sanitize_sender_name(sender, maps[acc].get(sender, sender))
            else:
                d["sender_name"] = sanitize_sender_name(d["chat_id"], maps[acc].get(d["chat_id"], d["chat_id"]))
            d["text_content"] = sanitize_zstd_text(
                d.get("text_content"), d.get("msg_type"), sender_id=d.get("sender_id")
            )
            d["media_name"] = sanitize_zstd_text(
                d.get("media_name"), d.get("msg_type"), sender_id=d.get("sender_id")
            )
            try:
                d["extra"] = json.loads(d["extra_json"]) if d.get("extra_json") else {}
            except ValueError:
                d["extra"] = {}
            d["tags"] = tags_map.get(str(d["id"]), [])
            out.append(d)
        return out

    def list_messages(
        self,
        account_id: str,
        chat_id: str,
        start_ts: int | None = None,
        end_ts: int | None = None,
        msg_type: str | None = None,
        include_deleted: bool = False,
        limit: int = 200,
        offset: int = 0,
        order: str = "asc",
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = ["m.account_id = ?", "m.chat_id = ?"]
        params: list[Any] = [account_id, chat_id]
        if not include_deleted:
            where.append("m.is_deleted = 0")
        if start_ts is not None:
            where.append("m.timestamp >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            where.append("m.timestamp <= ?")
            params.append(int(end_ts))
        if msg_type:
            where.append("m.msg_type = ?")
            params.append(msg_type)

        where_sql = " AND ".join(where)
        total: int | None = None
        if not include_deleted and start_ts is None and end_ts is None and not msg_type:
            crow = self.conn.execute(
                "SELECT msg_count FROM conversations WHERE account_id = ? AND chat_id = ?",
                (account_id, chat_id),
            ).fetchone()
            if crow is not None and crow["msg_count"] is not None:
                total = int(crow["msg_count"])
        if total is None:
            total = int(
                self.conn.execute(
                    f"SELECT COUNT(*) FROM messages m WHERE {where_sql}", params
                ).fetchone()[0]
            )
        direction = "DESC" if order.lower() == "desc" else "ASC"
        sql = f"""
            SELECT m.*,
                   a.kind AS media_kind,
                   a.mime_type AS media_mime_type,
                   a.ext AS media_ext,
                   a.original_name AS media_original_name,
                   a.size_bytes AS media_size_bytes,
                   a.width AS media_width,
                   a.height AS media_height,
                   a.duration_ms AS media_duration_ms,
                   a.transcript AS media_transcript,
                   a.rel_path AS media_rel_path
              FROM messages m
              LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
             WHERE {where_sql}
             ORDER BY m.timestamp {direction}, m.id {direction}
             LIMIT ? OFFSET ?
        """
        rows = self.conn.execute(sql, [*params, int(limit), int(offset)]).fetchall()
        return self._hydrate_message_rows(rows), total

    def get_conversation_export_meta(
        self,
        account_id: str,
        chat_id: str,
        *,
        start_ts: int | None = None,
        end_ts: int | None = None,
        include_deleted: bool = False,
    ) -> dict[str, Any]:
        where: list[str] = ["account_id = ?", "chat_id = ?"]
        params: list[Any] = [account_id, chat_id]
        if not include_deleted:
            where.append("is_deleted = 0")
        if start_ts is not None:
            where.append("timestamp >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            where.append("timestamp <= ?")
            params.append(int(end_ts))
        row = self.conn.execute(
            f"SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM messages WHERE {' AND '.join(where)}",
            params,
        ).fetchone()
        return {
            "total": int(row[0] or 0) if row else 0,
            "first_ts": int(row[1]) if row and row[1] is not None else None,
            "last_ts": int(row[2]) if row and row[2] is not None else None,
        }

    def iter_messages(
        self,
        account_id: str,
        chat_id: str,
        *,
        start_ts: int | None = None,
        end_ts: int | None = None,
        msg_type: str | None = None,
        include_deleted: bool = False,
        batch_size: int = 2000,
    ) -> Iterator[dict[str, Any]]:
        """Stream conversation messages in chronological order using keyset pagination."""
        base_where: list[str] = ["m.account_id = ?", "m.chat_id = ?"]
        base_params: list[Any] = [account_id, chat_id]
        if not include_deleted:
            base_where.append("m.is_deleted = 0")
        if start_ts is not None:
            base_where.append("m.timestamp >= ?")
            base_params.append(int(start_ts))
        if end_ts is not None:
            base_where.append("m.timestamp <= ?")
            base_params.append(int(end_ts))
        if msg_type:
            base_where.append("m.msg_type = ?")
            base_params.append(msg_type)

        display_maps = {account_id: self.contact_display_map(account_id)}
        cursor_ts: int | None = None
        cursor_id: int | None = None
        bsize = max(100, int(batch_size))

        while True:
            where = list(base_where)
            params = list(base_params)
            if cursor_ts is not None and cursor_id is not None:
                where.append("(m.timestamp > ? OR (m.timestamp = ? AND m.id > ?))")
                params.extend([cursor_ts, cursor_ts, cursor_id])
            sql = f"""
                SELECT m.*,
                       a.kind AS media_kind,
                       a.mime_type AS media_mime_type,
                       a.ext AS media_ext,
                       a.original_name AS media_original_name,
                       a.size_bytes AS media_size_bytes,
                       a.width AS media_width,
                       a.height AS media_height,
                       a.duration_ms AS media_duration_ms,
                       a.transcript AS media_transcript,
                       a.rel_path AS media_rel_path
                  FROM messages m
                  LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                 WHERE {' AND '.join(where)}
                 ORDER BY m.timestamp ASC, m.id ASC
                 LIMIT ?
            """
            rows = self.conn.execute(sql, [*params, bsize]).fetchall()
            if not rows:
                break
            hydrated = self._hydrate_message_rows(rows, display_maps=display_maps)
            for item in hydrated:
                yield item
            last = rows[-1]
            cursor_ts = int(last["timestamp"])
            cursor_id = int(last["id"])
            if len(rows) < bsize:
                break

    def get_message_context(self, message_id: int, window: int = 20) -> dict[str, Any] | None:
        target = self.conn.execute(
            "SELECT id, account_id, chat_id, timestamp FROM messages WHERE id = ?",
            (int(message_id),),
        ).fetchone()
        if not target:
            return None
        acc = target["account_id"]
        chat = target["chat_id"]
        ts = int(target["timestamp"])
        tid = int(target["id"])

        select_prefix = """
            SELECT m.*,
                   a.kind AS media_kind,
                   a.mime_type AS media_mime_type,
                   a.ext AS media_ext,
                   a.original_name AS media_original_name,
                   a.size_bytes AS media_size_bytes,
                   a.width AS media_width,
                   a.height AS media_height,
                   a.duration_ms AS media_duration_ms,
                   a.transcript AS media_transcript,
                   a.rel_path AS media_rel_path
              FROM messages m
              LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
        """
        before = self.conn.execute(
            f"""
            {select_prefix}
             WHERE m.account_id = ? AND m.chat_id = ? AND m.is_deleted = 0
               AND (m.timestamp < ? OR (m.timestamp = ? AND m.id < ?))
             ORDER BY m.timestamp DESC, m.id DESC
             LIMIT ?
            """,
            (acc, chat, ts, ts, tid, int(window)),
        ).fetchall()
        center = self.conn.execute(
            f"{select_prefix} WHERE m.id = ?",
            (tid,),
        ).fetchall()
        after = self.conn.execute(
            f"""
            {select_prefix}
             WHERE m.account_id = ? AND m.chat_id = ? AND m.is_deleted = 0
               AND (m.timestamp > ? OR (m.timestamp = ? AND m.id > ?))
             ORDER BY m.timestamp ASC, m.id ASC
             LIMIT ?
            """,
            (acc, chat, ts, ts, tid, int(window)),
        ).fetchall()

        combined = list(reversed(before)) + list(center) + list(after)
        return {
            "account_id": acc,
            "chat_id": chat,
            "target_id": tid,
            "messages": self._hydrate_message_rows(combined),
        }

    def set_message_deleted(self, message_id: int, deleted: bool = True) -> bool:
        row = self.conn.execute(
            "SELECT account_id, chat_id FROM messages WHERE id = ?",
            (int(message_id),),
        ).fetchone()
        if not row:
            return False
        self.conn.execute(
            "UPDATE messages SET is_deleted = ? WHERE id = ?",
            (1 if deleted else 0, int(message_id)),
        )
        self._refresh_conversation(row["account_id"], row["chat_id"])
        self.conn.commit()
        return True

    def get_media_asset(self, sha256: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM media_assets WHERE sha256 = ?",
            (sha256.lower(),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["abs_path"] = str(self.cas.resolve(d["rel_path"]))
        return d

    def refresh_unnamed_group_titles(self, account_id: str | None = None) -> int:
        """Synthesize readable titles for unnamed/wxid groups and ``Chat_<md5>`` private chats."""
        if account_id:
            groups = self.conn.execute(
                """
                SELECT account_id, chat_id FROM conversations
                 WHERE account_id = ? AND is_group = 1
                   AND (title IS NULL OR title = '' OR title = chat_id OR title LIKE '%wxid_%')
                """,
                (account_id,),
            ).fetchall()
            md5_chats = self.conn.execute(
                """
                SELECT account_id, chat_id FROM conversations
                 WHERE account_id = ? AND is_group = 0
                   AND chat_id LIKE 'Chat_%'
                   AND (title IS NULL OR title = '' OR title = chat_id)
                """,
                (account_id,),
            ).fetchall()
        else:
            groups = self.conn.execute(
                """
                SELECT account_id, chat_id FROM conversations
                 WHERE is_group = 1
                   AND (title IS NULL OR title = '' OR title = chat_id OR title LIKE '%wxid_%')
                """
            ).fetchall()
            md5_chats = self.conn.execute(
                """
                SELECT account_id, chat_id FROM conversations
                 WHERE is_group = 0
                   AND chat_id LIKE 'Chat_%'
                   AND (title IS NULL OR title = '' OR title = chat_id)
                """
            ).fetchall()
        if not groups and not md5_chats:
            return 0
        display_maps: dict[str, dict[str, str]] = {}
        updated = 0
        for g in groups:
            acc = g["account_id"]
            cid = g["chat_id"]
            if acc not in display_maps:
                display_maps[acc] = self.contact_display_map(acc)
            dmap = display_maps[acc]
            senders = self.conn.execute(
                """
                SELECT sender_id, COUNT(*) AS cnt
                  FROM messages
                 WHERE account_id = ? AND chat_id = ?
                   AND is_self = 0 AND sender_id IS NOT NULL
                   AND sender_id != chat_id
                   AND substr(sender_id, 1, 4) != '(' || char(65533) || '/' || char(65533)
                 GROUP BY sender_id
                 ORDER BY cnt DESC
                 LIMIT 15
                """,
                (acc, cid),
            ).fetchall()
            human_names: list[str] = []
            seen_names: set[str] = set()
            for r in senders:
                sid = r["sender_id"]
                if not sid:
                    continue
                resolved = (dmap.get(sid) or "").strip()
                if (
                    not resolved
                    or resolved == cid
                    or resolved.startswith(("wxid_", "Chat_", "(\ufffd/\ufffd"))
                ):
                    continue
                if resolved not in seen_names:
                    seen_names.add(resolved)
                    human_names.append(resolved)
            if human_names:
                has_more = len(human_names) > 3 or len(senders) > len(human_names[:3])
                synth = "、".join(human_names[:3]) + (" 等" if has_more else "")
                self.conn.execute(
                    "UPDATE conversations SET title = ? WHERE account_id = ? AND chat_id = ?",
                    (synth, acc, cid),
                )
                updated += 1
            elif senders:
                synth = f"未命名群聊 ({len(senders)}人)"
                self.conn.execute(
                    "UPDATE conversations SET title = ? WHERE account_id = ? AND chat_id = ?",
                    (synth, acc, cid),
                )
                updated += 1

        if md5_chats:
            acct_wxids = {
                str(r["account_id"]): str(r["wxid"] or "").lower()
                for r in self.conn.execute("SELECT account_id, wxid FROM accounts").fetchall()
            }
            name_patterns = (
                re.compile(r"你已添加了(.+?)，(?:现在)?可以开始聊天了"),
                re.compile(r"^(.+?)刚刚把你添加到通讯录"),
                re.compile(r"^我是(.+?)，这是我的企业微信"),
                re.compile(r"^(.+?)通过扫描.+?添加了你"),
            )
            for c in md5_chats:
                acc = str(c["account_id"])
                cid = str(c["chat_id"])
                acct_hash = acct_wxids.get(acc, "")
                if acct_hash and cid[5:].lower() == acct_hash:
                    self.conn.execute(
                        "UPDATE conversations SET title = ? WHERE account_id = ? AND chat_id = ?",
                        ("自己（微信笔记）", acc, cid),
                    )
                    updated += 1
                    continue
                early_rows = self.conn.execute(
                    """
                    SELECT text_content, sender_id
                      FROM messages
                     WHERE account_id = ? AND chat_id = ?
                       AND text_content IS NOT NULL
                     ORDER BY timestamp ASC, id ASC
                     LIMIT 20
                    """,
                    (acc, cid),
                ).fetchall()
                recovered: str | None = None
                for er in early_rows:
                    txt = er["text_content"] or ""
                    sid = er["sender_id"] or ""
                    if not txt or txt.startswith("(\ufffd/\ufffd") or sid.startswith("(\ufffd/\ufffd"):
                        continue
                    for pat in name_patterns:
                        m = pat.search(txt)
                        if m:
                            cand = m.group(1).strip()
                            if 1 <= len(cand) <= 40 and "<" not in cand and "\ufffd" not in cand:
                                recovered = cand
                                break
                    if recovered:
                        break
                if recovered:
                    self.conn.execute(
                        "UPDATE conversations SET title = ? WHERE account_id = ? AND chat_id = ?",
                        (recovered, acc, cid),
                    )
                    updated += 1

        if updated:
            self.conn.commit()
        return updated

    def _reindex_media_messages(self, sha256: str) -> int:
        row = self.conn.execute(
            "SELECT transcript, extracted_text FROM media_assets WHERE sha256 = ?",
            (sha256,),
        ).fetchone()
        if not row:
            return 0
        transcript = row["transcript"] or ""
        extracted_text = row["extracted_text"] or ""
        msgs = self.conn.execute(
            "SELECT id, account_id, chat_id, text_content, media_name FROM messages WHERE media_sha256 = ?",
            (sha256,),
        ).fetchall()
        for m in msgs:
            self._fts_delete(self.conn, m["id"])
            raw_text = " ".join(
                p for p in (m["text_content"], m["media_name"], transcript, extracted_text) if p
            )
            tokens = tokenize_for_fts(raw_text)
            if tokens:
                self._fts_insert(self.conn, m["id"], m["account_id"], m["chat_id"], tokens, raw_text)
        return len(msgs)

    def update_media_transcript(self, sha256: str, transcript: str) -> int:
        """Update a media asset's transcript and re-index referencing messages in FTS5."""
        digest = sha256.lower()
        cur = self.conn.execute(
            "UPDATE media_assets SET transcript = ? WHERE sha256 = ?",
            (transcript, digest),
        )
        if cur.rowcount == 0:
            self.conn.commit()
            return 0
        count = self._reindex_media_messages(digest)
        self.conn.commit()
        return count

    def update_media_extracted_text(self, sha256: str, text: str) -> int:
        """Store OCR/document extracted text on a media asset and re-index FTS5."""
        digest = sha256.lower()
        clean = text.strip()
        cur = self.conn.execute(
            "UPDATE media_assets SET extracted_text = ?, extracted_at = ? WHERE sha256 = ?",
            (clean, _now_ts(), digest),
        )
        if cur.rowcount == 0:
            self.conn.commit()
            return 0
        count = self._reindex_media_messages(digest) if clean else 0
        self.conn.commit()
        return count

    # ------------------------------------------------------------------ #
    # Tags
    # ------------------------------------------------------------------ #
    def list_tags(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT t.id, t.name, t.color, COUNT(it.tag_id) AS item_count
              FROM tags t
              LEFT JOIN item_tags it ON it.tag_id = t.id
             GROUP BY t.id
             ORDER BY t.name ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def create_tag(self, name: str, color: str | None = None) -> dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise ValueError("Tag name cannot be empty")
        chosen_color = color or "#10b981"
        self.conn.execute(
            "INSERT INTO tags(name, color) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET color = COALESCE(?, tags.color)",
            (clean, chosen_color, color),
        )
        self.conn.commit()
        row = self.conn.execute("SELECT id, name, color FROM tags WHERE name = ?", (clean,)).fetchone()
        return dict(row)

    def assign_tag(
        self,
        tag_name: str,
        target_type: str,
        target_id: str,
        color: str | None = None,
    ) -> dict[str, Any]:
        tag = self.create_tag(tag_name, color=color)
        self.conn.execute(
            "INSERT OR IGNORE INTO item_tags(tag_id, target_type, target_id) VALUES (?, ?, ?)",
            (tag["id"], target_type, str(target_id)),
        )
        self.conn.commit()
        return tag

    def remove_tag(self, tag_name: str, target_type: str, target_id: str) -> bool:
        row = self.conn.execute("SELECT id FROM tags WHERE name = ?", (tag_name.strip(),)).fetchone()
        if not row:
            return False
        cur = self.conn.execute(
            "DELETE FROM item_tags WHERE tag_id = ? AND target_type = ? AND target_id = ?",
            (row["id"], target_type, str(target_id)),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def get_item_tags(self, target_type: str, target_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT t.id, t.name, t.color
              FROM item_tags it
              JOIN tags t ON t.id = it.tag_id
             WHERE it.target_type = ? AND it.target_id = ?
             ORDER BY t.name ASC
            """,
            (target_type, str(target_id)),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_items_tags_batch(
        self, target_type: str, target_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        unique_ids = list(dict.fromkeys(str(tid) for tid in target_ids if tid is not None))
        result: dict[str, list[dict[str, Any]]] = {}
        if not unique_ids:
            return result
        chunk_size = 500
        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"""
                SELECT it.target_id, t.id, t.name, t.color
                  FROM item_tags it
                  JOIN tags t ON t.id = it.tag_id
                 WHERE it.target_type = ? AND it.target_id IN ({placeholders})
                 ORDER BY t.name ASC
                """,
                [target_type, *chunk],
            ).fetchall()
            for r in rows:
                result.setdefault(str(r["target_id"]), []).append(
                    {"id": r["id"], "name": r["name"], "color": r["color"]}
                )
        return result

    # ------------------------------------------------------------------ #
    # Storage & Activity Analytics
    # ------------------------------------------------------------------ #
    def get_storage_analytics(self, force_refresh: bool = False) -> dict[str, Any]:
        stats = self.get_stats().to_dict()
        cache_sig = (
            f"{stats['messages']}:{stats['media_assets']}:"
            f"{stats['backup_runs']}:{stats['conversations']}"
        )
        if not force_refresh:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key = 'analytics_cache_v1'"
            ).fetchone()
            if row:
                try:
                    cached = json.loads(row["value"])
                    if isinstance(cached, dict) and cached.get("cache_sig") == cache_sig:
                        payload = dict(cached["data"])
                        payload["stats"] = stats
                        payload["cached"] = True
                        payload["computed_at"] = cached.get("computed_at")
                        return payload
                except (ValueError, KeyError, TypeError):
                    pass

        media_kind_rows = self.conn.execute(
            """
            SELECT kind, COUNT(*) AS count, COALESCE(SUM(size_bytes), 0) AS size_bytes
              FROM media_assets
             GROUP BY kind
             ORDER BY size_bytes DESC
            """
        ).fetchall()

        # Drive top conversations from the 30 highest media_count conversations (fast even at 5M rows).
        top_cand_rows = self.conn.execute(
            """
            SELECT account_id, chat_id, title
              FROM conversations
             WHERE media_count > 0
             ORDER BY media_count DESC
             LIMIT 30
            """
        ).fetchall()
        top_convs: list[dict[str, Any]] = []
        for cand in top_cand_rows:
            agg = self.conn.execute(
                """
                SELECT COUNT(DISTINCT m.media_sha256) AS media_count,
                       COALESCE(SUM(a.size_bytes), 0) AS size_bytes
                  FROM messages m
                  JOIN media_assets a ON a.sha256 = m.media_sha256
                 WHERE m.account_id = ? AND m.chat_id = ? AND m.is_deleted = 0
                """,
                (cand["account_id"], cand["chat_id"]),
            ).fetchone()
            top_convs.append(
                {
                    "account_id": cand["account_id"],
                    "chat_id": cand["chat_id"],
                    "title": cand["title"],
                    "media_count": int(agg["media_count"] or 0),
                    "size_bytes": int(agg["size_bytes"] or 0),
                }
            )
        top_convs.sort(key=lambda x: x["size_bytes"], reverse=True)
        top_convs = top_convs[:10]

        # Drive largest media from media_assets indexed on size_bytes DESC (top 15 only).
        top_assets = self.conn.execute(
            """
            SELECT sha256, kind, ext, original_name, size_bytes, rel_path
              FROM media_assets
             ORDER BY size_bytes DESC
             LIMIT 15
            """
        ).fetchall()
        largest_media: list[dict[str, Any]] = []
        for a in top_assets:
            m = self.conn.execute(
                """
                SELECT m.id AS message_id, m.chat_id, c.title AS chat_title, m.timestamp
                  FROM messages m
                  LEFT JOIN conversations c
                         ON c.account_id = m.account_id AND c.chat_id = m.chat_id
                 WHERE m.media_sha256 = ? AND m.is_deleted = 0
                 ORDER BY m.timestamp DESC
                 LIMIT 1
                """,
                (a["sha256"],),
            ).fetchone()
            largest_media.append(
                {
                    **dict(a),
                    "message_id": int(m["message_id"]) if m else None,
                    "chat_id": m["chat_id"] if m else None,
                    "chat_title": m["chat_title"] if m else None,
                    "timestamp": int(m["timestamp"]) if m and m["timestamp"] is not None else None,
                }
            )

        missing_count = int(
            self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE is_deleted = 0 AND media_status = 'missing'"
            ).fetchone()[0]
        )
        monthly_rows = self.conn.execute(
            """
            SELECT strftime('%Y-%m', timestamp, 'unixepoch', 'localtime') AS month,
                   COUNT(*) AS count
              FROM messages
             WHERE is_deleted = 0 AND timestamp > 0
             GROUP BY month
             ORDER BY month DESC
             LIMIT 24
            """
        ).fetchall()
        monthly = [dict(r) for r in reversed(monthly_rows)]
        computed_at = _now_ts()
        result: dict[str, Any] = {
            "stats": stats,
            "media_by_kind": [dict(r) for r in media_kind_rows],
            "top_conversations_by_media": top_convs,
            "largest_media": largest_media,
            "missing_media_count": missing_count,
            "monthly_activity": monthly,
            "cached": False,
            "computed_at": computed_at,
        }
        try:
            cache_blob = json.dumps(
                {
                    "cache_sig": cache_sig,
                    "computed_at": computed_at,
                    "data": {k: v for k, v in result.items() if k not in ("stats", "cached", "computed_at")},
                },
                ensure_ascii=False,
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('analytics_cache_v1', ?)",
                (cache_blob,),
            )
            self.conn.commit()
        except Exception:
            pass
        return result

    def get_ios_zstd_corrupted_info(self, exact: bool = False) -> dict[str, Any]:
        """Fast check for undecoded iOS ZSTD messages (avoids full 5M-row scans on page load)."""
        cond = (
            "substr(text_content, 1, 4) = '(' || char(65533) || '/' || char(65533) "
            "OR extra_json LIKE '%\"zstd_compressed\": true%' "
            f"OR {zstd_placeholder_sql('text_content')}"
        )
        conv_msgs = int(
            self.conn.execute("SELECT COALESCE(SUM(msg_count), 0) FROM conversations").fetchone()[0]
        )
        if exact or conv_msgs <= 100_000:
            cnt = int(self.conn.execute(f"SELECT COUNT(*) FROM messages WHERE {cond}").fetchone()[0])
        else:
            row = self.conn.execute(f"SELECT 1 FROM messages WHERE {cond} LIMIT 1").fetchone()
            cnt = None
        # ``file`` rows are a small slice served by ``idx_messages_type``: always count exactly.
        misfiled = int(
            self.conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE msg_type = 'file' AND {opendata_misfiled_sql()}"
            ).fetchone()[0]
        )
        return {
            "has_corrupted": (cnt > 0) if cnt is not None else row is not None,
            "corrupted_count": cnt,
            "misfiled_count": misfiled,
        }

    # ------------------------------------------------------------------ #
    # Raw Official Backups Registry
    # ------------------------------------------------------------------ #
    def register_raw_backup(self, report: Any) -> int:
        """Upsert a scanned ``RoamBackupReport`` (or dict) into ``raw_backups``."""
        data = report.to_dict() if hasattr(report, "to_dict") else dict(report)
        cur = self.conn.execute(
            """
            INSERT INTO raw_backups(
                format, root_path, account_hint, package_name, device_name,
                total_size_bytes, file_count, media_file_count, chat_wxids_json,
                min_ts, max_ts, backup_ts, integrity_ok, integrity_detail,
                scanned_at, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(root_path) DO UPDATE SET
                format = excluded.format,
                account_hint = excluded.account_hint,
                package_name = excluded.package_name,
                device_name = excluded.device_name,
                total_size_bytes = excluded.total_size_bytes,
                file_count = excluded.file_count,
                media_file_count = excluded.media_file_count,
                chat_wxids_json = excluded.chat_wxids_json,
                min_ts = excluded.min_ts,
                max_ts = excluded.max_ts,
                backup_ts = excluded.backup_ts,
                integrity_ok = excluded.integrity_ok,
                integrity_detail = excluded.integrity_detail,
                scanned_at = excluded.scanned_at,
                notes = COALESCE(excluded.notes, raw_backups.notes)
            """,
            (
                data.get("format", "wechat_v4_roam"),
                str(Path(data["root_path"]).resolve()),
                data.get("account_hint"),
                data.get("package_name"),
                data.get("device_name"),
                int(data.get("total_size_bytes", 0)),
                int(data.get("file_count", 0)),
                int(data.get("media_file_count", 0)),
                json.dumps(data.get("chat_wxids", []), ensure_ascii=False),
                data.get("min_ts"),
                data.get("max_ts"),
                data.get("backup_ts"),
                1 if data.get("integrity_ok") else 0,
                data.get("integrity_detail"),
                _now_ts(),
                data.get("notes"),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_raw_backups(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM raw_backups ORDER BY scanned_at DESC, id DESC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["chat_wxids"] = json.loads(d.get("chat_wxids_json") or "[]")
            except ValueError:
                d["chat_wxids"] = []
            out.append(d)
        return out

    # ------------------------------------------------------------------ #
    # Stats & Integrity
    # ------------------------------------------------------------------ #
    def get_stats(self) -> VaultStats:
        def _count(table: str) -> int:
            return int(self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

        conv_count = _count("conversations")
        if conv_count > 0:
            msg_count = int(
                self.conn.execute("SELECT COALESCE(SUM(msg_count), 0) FROM conversations").fetchone()[0]
            )
        else:
            msg_count = _count("messages")

        kind_rows = self.conn.execute(
            "SELECT kind, COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS bytes FROM media_assets GROUP BY kind"
        ).fetchall()
        media_by_kind = {r["kind"]: int(r["cnt"]) for r in kind_rows}
        media_assets = sum(int(r["cnt"]) for r in kind_rows)
        total_media_bytes = sum(int(r["bytes"]) for r in kind_rows)
        return VaultStats(
            vault_dir=str(self.vault_dir),
            accounts=_count("accounts"),
            contacts=_count("contacts"),
            conversations=conv_count,
            messages=msg_count,
            media_assets=media_assets,
            media_by_kind=media_by_kind,
            total_media_bytes=total_media_bytes,
            backup_runs=_count("backup_runs"),
            raw_backups=_count("raw_backups"),
        )

    def verify_integrity(
        self,
        *,
        progress_cb: Callable[..., None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Run SQLite ``PRAGMA integrity_check`` and verify all CAS media blobs."""
        if progress_cb is not None:
            progress_cb(stage="正在校验 SQLite 数据库完整性…", current=0, total=0, detail="")
        db_check_rows = self.conn.execute("PRAGMA integrity_check").fetchall()
        db_messages = [str(r[0]) for r in db_check_rows]
        db_ok = db_messages == ["ok"]

        assets = self.conn.execute(
            "SELECT sha256, rel_path, size_bytes FROM media_assets"
        ).fetchall()
        total = len(assets)
        bad_media: list[dict[str, str]] = []
        cancelled = False
        checked = 0
        for idx, row in enumerate(assets, start=1):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            ok, detail = self.cas.verify_asset(
                row["sha256"], row["rel_path"], int(row["size_bytes"])
            )
            checked = idx
            if not ok:
                bad_media.append(
                    {"sha256": row["sha256"], "rel_path": row["rel_path"], "error": detail}
                )
            if progress_cb is not None and (idx == 1 or idx % 200 == 0 or idx == total):
                progress_cb(
                    stage="正在校验媒体文件 SHA-256…",
                    current=idx,
                    total=total,
                    detail=f"已检查 {idx}/{total} 个媒体 · 异常 {len(bad_media)} 个",
                )

        return {
            "ok": db_ok and not bad_media and not cancelled,
            "db_ok": db_ok,
            "db_detail": db_messages,
            "media_checked": checked,
            "media_total": total,
            "media_bad_count": len(bad_media),
            "media_bad": bad_media,
            "cancelled": cancelled,
        }

    def get_db_maintenance_info(self) -> dict[str, Any]:
        """Return FTS5 layout, freelist reclaimable bytes, disk free space, and maintenance flags."""
        unnamed = int(
            self.conn.execute(
                """
                SELECT COUNT(*) FROM conversations
                 WHERE is_group = 1 AND (title IS NULL OR title = '' OR title = chat_id)
                """
            ).fetchone()[0]
        )
        db_size_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        page_size = int(self.conn.execute("PRAGMA page_size").fetchone()[0] or 4096)
        freelist_count = int(self.conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        freelist_bytes = freelist_count * page_size
        disk_free_bytes = int(shutil.disk_usage(self.vault_dir).free)
        margin = 2 * 1024**3 if db_size_bytes >= 50 * 1024**2 else 16 * 1024**2
        vacuum_required_bytes = int(db_size_bytes * 1.25) + margin

        conv_msgs = int(
            self.conn.execute("SELECT COALESCE(SUM(msg_count), 0) FROM conversations").fetchone()[0]
        )
        thumb_cond = (
            "m.msg_type = 'image' AND m.media_status = 'stored' "
            "AND EXISTS ("
            "  SELECT 1 FROM media_assets a "
            "   WHERE a.sha256 = m.media_sha256 AND a.kind = 'image' "
            "     AND a.width IS NOT NULL AND a.height IS NOT NULL "
            "     AND a.width <= 160 AND a.height <= 160 AND a.size_bytes < 32768"
            ")"
        )
        if conv_msgs <= 100_000:
            thumb_candidates = int(
                self.conn.execute(f"SELECT COUNT(*) FROM messages m WHERE {thumb_cond}").fetchone()[0]
            )
            has_thumb_candidates = thumb_candidates > 0
        else:
            row = self.conn.execute(f"SELECT 1 FROM messages m WHERE {thumb_cond} LIMIT 1").fetchone()
            thumb_candidates = None
            has_thumb_candidates = row is not None

        return {
            "uses_rowid": fts_uses_rowid(self.conn),
            "unnamed_groups": unnamed,
            "db_size_bytes": db_size_bytes,
            "freelist_bytes": freelist_bytes,
            "disk_free_bytes": disk_free_bytes,
            "vacuum_required_bytes": vacuum_required_bytes,
            "can_vacuum": disk_free_bytes >= vacuum_required_bytes,
            "thumbnail_candidates": thumb_candidates,
            "has_thumbnail_candidates": has_thumb_candidates,
        }

    def vacuum_database(
        self,
        *,
        min_free_bytes: int | None = None,
        progress_cb: Callable[..., None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Safely run SQLite ``VACUUM`` after verifying available disk space."""
        from ..jobs import JobCancelledError

        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("VACUUM cancelled before start")
        before_size = self.db_path.stat().st_size if self.db_path.is_file() else 0
        free_bytes = int(shutil.disk_usage(self.vault_dir).free)
        margin = 2 * 1024**3 if before_size >= 50 * 1024**2 else 16 * 1024**2
        required = int(min_free_bytes) if min_free_bytes is not None else (int(before_size * 1.25) + margin)
        if free_bytes < required:
            raise RuntimeError(
                f"磁盘可用空间不足：当前可用 {free_bytes / 1024**3:.1f} GB，"
                f"安全执行 VACUUM 至少需要 {required / 1024**3:.1f} GB。"
                "请先清理磁盘或迁移 Vault 到外置硬盘。"
            )
        if progress_cb is not None:
            progress_cb(
                stage="正在执行 SQLite VACUUM 回收空闲空间…",
                current=15,
                total=100,
                detail=f"压缩前 {before_size / 1024**2:.1f} MB · 可用磁盘 {free_bytes / 1024**3:.1f} GB",
            )
        self.conn.commit()
        if cancel_event is not None:
            self.conn.set_progress_handler(lambda: 1 if cancel_event.is_set() else 0, 50_000)
        try:
            self.conn.execute("VACUUM")
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
        except sqlite3.OperationalError:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass
                raise JobCancelledError("VACUUM cancelled")
            raise
        finally:
            if cancel_event is not None:
                self.conn.set_progress_handler(None, 0)
        after_size = self.db_path.stat().st_size if self.db_path.is_file() else 0
        after_free = int(shutil.disk_usage(self.vault_dir).free)
        return {
            "before_size_bytes": before_size,
            "after_size_bytes": after_size,
            "saved_bytes": max(0, before_size - after_size),
            "disk_free_bytes": after_free,
        }

    def backfill_thumbnail_status(
        self,
        *,
        max_dim: int = 160,
        max_bytes: int = 32768,
        progress_cb: Callable[..., None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Mark already-imported tiny thumbnail images as ``media_status='thumbnail'``."""
        from ..jobs import JobCancelledError

        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Thumbnail backfill cancelled before start")
        if progress_cb is not None:
            progress_cb(
                stage="正在标记历史缩略图记录…",
                current=20,
                total=100,
                detail=f"阈值：宽高 ≤ {max_dim}px 且体积 < {max_bytes // 1024} KB",
            )
        if cancel_event is not None:
            self.conn.set_progress_handler(lambda: 1 if cancel_event.is_set() else 0, 50_000)
        try:
            cur = self.conn.execute(
                """
                UPDATE messages
                   SET media_status = 'thumbnail'
                 WHERE msg_type = 'image'
                   AND media_status = 'stored'
                   AND media_sha256 IN (
                       SELECT sha256 FROM media_assets
                        WHERE kind = 'image'
                          AND width IS NOT NULL AND height IS NOT NULL
                          AND width <= ? AND height <= ? AND size_bytes < ?
                   )
                """,
                (int(max_dim), int(max_dim), int(max_bytes)),
            )
            self.conn.commit()
        except sqlite3.OperationalError:
            if cancel_event is not None and cancel_event.is_set():
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass
                raise JobCancelledError("Thumbnail backfill cancelled")
            raise
        finally:
            if cancel_event is not None:
                self.conn.set_progress_handler(None, 0)
        return {"updated_messages": int(cur.rowcount or 0)}

    # ------------------------------------------------------------------ #
    # Unused media cleanup
    # ------------------------------------------------------------------ #
    # An asset is "in use" when a message, an account avatar or a contact avatar points at it.
    # (Tags only target conversations/messages, never media.)
    _UNUSED_ASSET_SQL = (
        "NOT EXISTS (SELECT 1 FROM messages m WHERE m.media_sha256 = a.sha256) "
        "AND a.sha256 NOT IN (SELECT avatar_sha256 FROM accounts WHERE avatar_sha256 IS NOT NULL) "
        "AND a.sha256 NOT IN (SELECT avatar_sha256 FROM contacts WHERE avatar_sha256 IS NOT NULL)"
    )
    _SHA_FILE_RE = re.compile(r"^([0-9a-f]{64})\.[a-z0-9]+$")

    def _scan_media_dir_junk(self, min_age_s: int) -> dict[str, list[tuple[Path, int]]]:
        """Find files under ``media/`` and ``cache/`` that no ``media_assets`` row serves.

        * ``tmp``:   interrupted writes (``.tmp-*``) older than ``min_age_s``;
        * ``stray``: ``media/<xx>/<sha>.<ext>`` files whose path is not the asset's ``rel_path``
          (no row at all, or a duplicate stored under another extension), older than ``min_age_s``;
        * ``cache``: transcoded previews (``cache/<xx>/<sha>.wav|.jpg``) of assets that no longer exist.

        Files with any other name are never reported.
        """
        cutoff = time.time() - max(0, int(min_age_s))
        found: dict[str, list[tuple[Path, int]]] = {"tmp": [], "stray": [], "cache": []}
        by_prefix: dict[str, tuple[set[str], set[str]]] = {}

        def served(prefix: str) -> tuple[set[str], set[str]]:
            """``(served file names, known sha256s)`` for one ``<xx>`` bucket, via one PK range scan."""
            if prefix not in by_prefix:
                names: set[str] = set()
                shas: set[str] = set()
                if re.fullmatch(r"[0-9a-f]{2}", prefix):
                    for sha, rel in self.conn.execute(
                        "SELECT sha256, rel_path FROM media_assets WHERE sha256 >= ? AND sha256 < ?",
                        (prefix, prefix + "g"),
                    ):
                        shas.add(str(sha))
                        rel_s = str(rel)
                        if rel_s.startswith(f"media/{prefix}/"):
                            names.add(rel_s.rsplit("/", 1)[-1])
                by_prefix[prefix] = (names, shas)
            return by_prefix[prefix]

        for top, kind in ((self.cas.media_dir, "media"), (self.vault_dir / "cache", "cache")):
            if not top.is_dir():
                continue
            for sub in sorted(p for p in top.iterdir() if p.is_dir() and not p.is_symlink()):
                names, shas = served(sub.name)
                for entry in os.scandir(sub):
                    try:
                        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                            continue
                        name = entry.name
                        if name.startswith(".tmp-"):
                            st = entry.stat(follow_symlinks=False)
                            if st.st_mtime < cutoff:
                                found["tmp"].append((Path(entry.path), st.st_size))
                            continue
                        m = self._SHA_FILE_RE.match(name)
                        if not m:
                            continue
                        if kind == "media":
                            if name in names:
                                continue
                            sha = m.group(1)
                            if sha in shas and not any(
                                (sub / n).is_file() for n in names if n.startswith(sha)
                            ):
                                # Duplicate of an asset whose served file is missing: it may be the
                                # only copy of those bytes, so keep it.
                                continue
                            st = entry.stat(follow_symlinks=False)
                            if st.st_mtime < cutoff:
                                found["stray"].append((Path(entry.path), st.st_size))
                        elif m.group(1) not in shas:
                            found["cache"].append((Path(entry.path), entry.stat(follow_symlinks=False).st_size))
                    except OSError:
                        continue
        return found

    def scan_unused_media(self, *, include_files: bool = True, min_age_s: int = 3600) -> dict[str, Any]:
        """Preview what :meth:`clean_unused_media` would delete. Read-only."""
        row = self.conn.execute(
            f"SELECT COUNT(*), COALESCE(SUM(a.size_bytes), 0) FROM media_assets a WHERE {self._UNUSED_ASSET_SQL}"
        ).fetchone()
        by_ext = [
            {"ext": r[0], "count": int(r[1]), "bytes": int(r[2] or 0)}
            for r in self.conn.execute(
                f"""
                SELECT a.ext, COUNT(*), SUM(a.size_bytes) FROM media_assets a
                 WHERE {self._UNUSED_ASSET_SQL}
                 GROUP BY a.ext ORDER BY SUM(a.size_bytes) DESC LIMIT 12
                """
            ).fetchall()
        ]
        res: dict[str, Any] = {
            "unused_assets": int(row[0]),
            "unused_asset_bytes": int(row[1]),
            "unused_by_ext": by_ext,
            "files_scanned": include_files,
        }
        files_bytes = 0
        for key in ("tmp", "stray", "cache"):
            res[f"{key}_files"] = 0
            res[f"{key}_bytes"] = 0
        if include_files:
            for key, items in self._scan_media_dir_junk(min_age_s).items():
                res[f"{key}_files"] = len(items)
                res[f"{key}_bytes"] = sum(sz for _, sz in items)
                files_bytes += res[f"{key}_bytes"]
        res["total_files"] = res["unused_assets"] + sum(res[f"{k}_files"] for k in ("tmp", "stray", "cache"))
        res["total_bytes"] = res["unused_asset_bytes"] + files_bytes
        res["disk_free_bytes"] = int(shutil.disk_usage(self.vault_dir).free)
        return res

    def clean_unused_media(
        self,
        *,
        include_files: bool = True,
        min_age_s: int = 3600,
        batch_size: int = 500,
        progress_cb: Callable[..., None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Delete media no message / avatar uses, plus leftover temp, stray and cache files.

        Each batch re-checks "unused" inside the ``DELETE`` itself, so an asset that got referenced
        after the preview is kept. The row is deleted before its file: an interruption can only
        leave a stray file behind, which the next run removes — never a row without its file.
        """
        from ..jobs import JobCancelledError

        def check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                self.conn.commit()
                raise JobCancelledError("Unused media cleanup cancelled")

        check_cancel()
        disk_before = int(shutil.disk_usage(self.vault_dir).free)
        shas = [
            str(r[0])
            for r in self.conn.execute(
                f"SELECT a.sha256 FROM media_assets a WHERE {self._UNUSED_ASSET_SQL}"
            ).fetchall()
        ]
        total = len(shas)
        deleted_assets = 0
        deleted_bytes = 0
        errors: list[str] = []

        def unlink(path: Path) -> bool:
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return True
            except OSError as exc:
                if len(errors) < 20:
                    errors.append(f"{path.name}: {exc}")
                return False

        step = max(1, int(batch_size))
        for start in range(0, total, step):
            check_cancel()
            chunk = shas[start : start + step]
            ph = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"""
                DELETE FROM media_assets AS a
                 WHERE a.sha256 IN ({ph}) AND {self._UNUSED_ASSET_SQL}
                RETURNING sha256, rel_path, size_bytes
                """,
                chunk,
            ).fetchall()
            self.conn.commit()
            for sha, rel, size in rows:
                deleted_assets += 1
                deleted_bytes += int(size or 0)
                unlink(self.cas.resolve(str(rel)))
                cache_dir = self.vault_dir / "cache" / str(sha)[:2]
                if cache_dir.is_dir():
                    for cached in cache_dir.glob(f"{sha}.*"):
                        unlink(cached)
            if progress_cb is not None:
                progress_cb(
                    stage="正在删除无引用的媒体文件…",
                    current=min(start + len(chunk), total),
                    total=total,
                    detail=f"已删除 {deleted_assets:,} 个 · {deleted_bytes / 1024**3:.2f} GB",
                )

        junk_counts = {"tmp": 0, "stray": 0, "cache": 0}
        junk_bytes = 0
        if include_files:
            check_cancel()
            if progress_cb is not None:
                progress_cb(
                    stage="正在清理临时文件、重复副本和预览缓存…",
                    current=total,
                    total=total,
                    detail=f"已删除 {deleted_assets:,} 个无引用媒体",
                )
            for key, items in self._scan_media_dir_junk(min_age_s).items():
                for path, size in items:
                    if unlink(path):
                        junk_counts[key] += 1
                        junk_bytes += size

        disk_after = int(shutil.disk_usage(self.vault_dir).free)
        return {
            "deleted_assets": deleted_assets,
            "deleted_asset_bytes": deleted_bytes,
            "deleted_tmp_files": junk_counts["tmp"],
            "deleted_stray_files": junk_counts["stray"],
            "deleted_cache_files": junk_counts["cache"],
            "deleted_file_bytes": junk_bytes,
            "disk_freed_bytes": max(0, disk_after - disk_before),
            "disk_free_bytes": disk_after,
            "errors": errors,
        }

    # ------------------------------------------------------------------ #
    # AI Privacy Policy (shared by MCP Server & Agent CLI mode)
    # ------------------------------------------------------------------ #
    def get_ai_policy(self) -> dict[str, Any]:
        default_policy: dict[str, Any] = {
            "blocked_chats": [],
            "max_messages_per_call": 80,
            "allow_media_paths": True,
        }
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'ai_policy'").fetchone()
        if not row:
            return default_policy
        try:
            data = json.loads(row["value"])
            if not isinstance(data, dict):
                return default_policy
            blocked = [str(x).strip() for x in data.get("blocked_chats", []) if str(x).strip()]
            max_msgs = int(data.get("max_messages_per_call", 80))
            max_msgs = max(1, min(500, max_msgs))
            return {
                "blocked_chats": sorted(set(blocked)),
                "max_messages_per_call": max_msgs,
                "allow_media_paths": bool(data.get("allow_media_paths", True)),
            }
        except (ValueError, TypeError):
            return default_policy

    def set_ai_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        cur_policy = self.get_ai_policy()
        blocked_raw = policy.get("blocked_chats", cur_policy["blocked_chats"])
        blocked = sorted({str(x).strip() for x in blocked_raw if str(x).strip()})
        max_msgs = int(policy.get("max_messages_per_call", cur_policy["max_messages_per_call"]))
        max_msgs = max(1, min(500, max_msgs))
        allow_paths = bool(policy.get("allow_media_paths", cur_policy["allow_media_paths"]))
        clean = {
            "blocked_chats": blocked,
            "max_messages_per_call": max_msgs,
            "allow_media_paths": allow_paths,
        }
        self.conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('ai_policy', ?)",
            (json.dumps(clean, ensure_ascii=False),),
        )
        self.conn.commit()
        return clean

    def _blocked_chats_sql_clause(
        self,
        account_col: str,
        chat_col: str,
        policy: dict[str, Any] | None = None,
    ) -> tuple[str | None, list[Any]]:
        pol = policy if policy is not None else self.get_ai_policy()
        blocked = [str(x).strip() for x in (pol.get("blocked_chats") or []) if str(x).strip()]
        if not blocked:
            return None, []
        bare = sorted({b for b in blocked if ":" not in b})
        scoped = sorted({b for b in blocked if ":" in b})
        clauses: list[str] = []
        params: list[Any] = []
        if bare:
            ph = ",".join("?" for _ in bare)
            clauses.append(f"{chat_col} NOT IN ({ph})")
            params.extend(bare)
        if scoped:
            ph = ",".join("?" for _ in scoped)
            clauses.append(f"({account_col} || ':' || {chat_col}) NOT IN ({ph})")
            params.extend(scoped)
        return f"({' AND '.join(clauses)})", params

    def is_chat_blocked_for_ai(
        self, account_id: str, chat_id: str, policy: dict[str, Any] | None = None
    ) -> bool:
        pol = policy if policy is not None else self.get_ai_policy()
        blocked = set(pol.get("blocked_chats") or [])
        return chat_id in blocked or f"{account_id}:{chat_id}" in blocked

    # ------------------------------------------------------------------ #
    # Daily / Date-Range Digest
    # ------------------------------------------------------------------ #
    def get_digest(
        self,
        start_ts: int,
        end_ts: int,
        account_id: str | None = None,
        respect_ai_policy: bool = False,
        max_messages: int = 200,
    ) -> dict[str, Any]:
        policy = self.get_ai_policy() if respect_ai_policy else None
        where = ["m.is_deleted = 0", "m.timestamp >= ?", "m.timestamp <= ?"]
        params: list[Any] = [int(start_ts), int(end_ts)]
        if account_id:
            where.append("m.account_id = ?")
            params.append(account_id)
        if policy is not None:
            clause, bparams = self._blocked_chats_sql_clause("m.account_id", "m.chat_id", policy)
            if clause:
                where.append(clause)
                params.extend(bparams)

        rows = self.conn.execute(
            f"""
            SELECT m.*,
                   c.title AS chat_title,
                   a.kind AS media_kind,
                   a.mime_type AS media_mime_type,
                   a.ext AS media_ext,
                   a.original_name AS media_original_name,
                   a.size_bytes AS media_size_bytes,
                   a.transcript AS media_transcript,
                   a.extracted_text AS media_extracted_text,
                   a.rel_path AS media_rel_path
              FROM messages m
              LEFT JOIN conversations c
                     ON c.account_id = m.account_id AND c.chat_id = m.chat_id
              LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
             WHERE {' AND '.join(where)}
             ORDER BY m.timestamp ASC, m.id ASC
            """,
            params,
        ).fetchall()

        hydrated = self._hydrate_message_rows(rows)

        files_shared: list[dict[str, Any]] = []
        transfers: list[dict[str, Any]] = []
        by_chat: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for m in hydrated:
            key = (m["account_id"], m["chat_id"])
            by_chat.setdefault(key, []).append(m)
            if m["msg_type"] == "file":
                files_shared.append(
                    {
                        "message_id": m["id"],
                        "chat_id": m["chat_id"],
                        "chat_title": m.get("chat_title") or m["chat_id"],
                        "sender_name": m["sender_name"],
                        "timestamp": m["timestamp"],
                        "media_name": m.get("media_name") or m.get("media_original_name"),
                        "size_bytes": m.get("media_size_bytes"),
                    }
                )
            elif m["msg_type"] in ("transfer", "redpacket"):
                transfers.append(
                    {
                        "message_id": m["id"],
                        "chat_id": m["chat_id"],
                        "chat_title": m.get("chat_title") or m["chat_id"],
                        "sender_name": m["sender_name"],
                        "timestamp": m["timestamp"],
                        "msg_type": m["msg_type"],
                        "amount": sanitize_zstd_text(
                            (m.get("extra") or {}).get("amount") or m.get("text_content"),
                            m["msg_type"],
                            sender_id=m.get("sender_id"),
                        ),
                    }
                )

        conv_summaries: list[dict[str, Any]] = []
        budget = max(1, int(max_messages))
        used = 0
        for (acc, cid), mlist in sorted(by_chat.items(), key=lambda kv: -len(kv[1])):
            slice_msgs = []
            for m in mlist:
                if used >= budget:
                    break
                slice_msgs.append(
                    {
                        "id": m["id"],
                        "timestamp": m["timestamp"],
                        "sender_name": m["sender_name"],
                        "is_self": bool(m["is_self"]),
                        "msg_type": m["msg_type"],
                        "text": sanitize_zstd_text(
                            m.get("text_content") or m.get("media_name") or "",
                            m["msg_type"],
                            sender_id=m.get("sender_id"),
                        ),
                    }
                )
                used += 1
            conv_summaries.append(
                {
                    "account_id": acc,
                    "chat_id": cid,
                    "title": mlist[0].get("chat_title") or cid,
                    "message_count": len(mlist),
                    "messages": slice_msgs,
                }
            )

        return {
            "start_ts": int(start_ts),
            "end_ts": int(end_ts),
            "total_messages": len(hydrated),
            "active_conversations": len(by_chat),
            "files_shared": files_shared,
            "transfers": transfers,
            "conversations": conv_summaries,
        }

    # ------------------------------------------------------------------ #
    # Account Merge (e.g. fuse iPhone ios_* account into Mac wxid_*)
    # ------------------------------------------------------------------ #
    def merge_accounts(self, source_account_id: str, target_account_id: str) -> dict[str, Any]:
        if source_account_id == target_account_id:
            raise ValueError("源账号和目标账号不能相同")
        src_row = self.conn.execute(
            "SELECT * FROM accounts WHERE account_id = ?", (source_account_id,)
        ).fetchone()
        dst_row = self.conn.execute(
            "SELECT * FROM accounts WHERE account_id = ?", (target_account_id,)
        ).fetchone()
        if not src_row:
            raise ValueError(f"源账号不存在: {source_account_id}")
        if not dst_row:
            raise ValueError(f"目标账号不存在: {target_account_id}")

        cur = self.conn.cursor()
        # 1. Merge contacts (prefer non-null existing values on target, fill gaps from source)
        src_contacts = cur.execute(
            "SELECT * FROM contacts WHERE account_id = ?", (source_account_id,)
        ).fetchall()
        merged_contacts = 0
        for c in src_contacts:
            cur.execute(
                """
                INSERT INTO contacts(account_id, username, nickname, remark, alias, avatar_sha256, is_group, extra_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, username) DO UPDATE SET
                    nickname = COALESCE(contacts.nickname, excluded.nickname),
                    remark = COALESCE(contacts.remark, excluded.remark),
                    alias = COALESCE(contacts.alias, excluded.alias),
                    avatar_sha256 = COALESCE(contacts.avatar_sha256, excluded.avatar_sha256),
                    extra_json = COALESCE(contacts.extra_json, excluded.extra_json)
                """,
                (
                    target_account_id,
                    c["username"],
                    c["nickname"],
                    c["remark"],
                    c["alias"],
                    c["avatar_sha256"],
                    c["is_group"],
                    c["extra_json"],
                    c["updated_at"],
                ),
            )
            merged_contacts += 1

        # 2. Migrate messages idempotently & keep FTS5 in sync
        src_msgs = cur.execute(
            "SELECT * FROM messages WHERE account_id = ?", (source_account_id,)
        ).fetchall()
        moved_messages = 0
        deduplicated_messages = 0
        affected_chats: set[str] = set()
        for m in src_msgs:
            old_id = m["id"]
            chat_id = m["chat_id"]
            affected_chats.add(chat_id)
            cur.execute(
                """
                INSERT OR IGNORE INTO messages(
                    account_id, chat_id, dedup_key, server_id, local_id,
                    sender_id, is_self, timestamp, msg_type, text_content,
                    extra_json, media_sha256, media_name, media_status,
                    backup_run_id, is_deleted
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_account_id,
                    chat_id,
                    m["dedup_key"],
                    m["server_id"],
                    m["local_id"],
                    m["sender_id"],
                    m["is_self"],
                    m["timestamp"],
                    m["msg_type"],
                    m["text_content"],
                    m["extra_json"],
                    m["media_sha256"],
                    m["media_name"],
                    m["media_status"],
                    m["backup_run_id"],
                    m["is_deleted"],
                ),
            )
            if cur.rowcount == 1:
                new_id = int(cur.lastrowid)
                moved_messages += 1
                self._fts_delete(cur, old_id)
                fts_row = cur.execute(
                    """
                    SELECT m.text_content, m.media_name, a.transcript, a.extracted_text
                      FROM messages m
                      LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                     WHERE m.id = ?
                    """,
                    (new_id,),
                ).fetchone()
                if fts_row:
                    raw_fts = " ".join(p for p in fts_row if p)
                    toks = tokenize_for_fts(raw_fts)
                    if toks:
                        self._fts_insert(cur, new_id, target_account_id, chat_id, toks, raw_fts)
                msg_tag_target = new_id
            else:
                deduplicated_messages += 1
                self._fts_delete(cur, old_id)
                existing_row = cur.execute(
                    "SELECT id FROM messages WHERE account_id = ? AND chat_id = ? AND dedup_key = ?",
                    (target_account_id, chat_id, m["dedup_key"]),
                ).fetchone()
                msg_tag_target = int(existing_row["id"]) if existing_row else None

            # Preserve message-level tags for both moved and deduplicated messages
            old_tag_rows = cur.execute(
                "SELECT tag_id FROM item_tags WHERE target_type = 'message' AND target_id = ?",
                (str(old_id),),
            ).fetchall()
            if old_tag_rows:
                if msg_tag_target is not None:
                    for otr in old_tag_rows:
                        cur.execute(
                            "INSERT OR IGNORE INTO item_tags(tag_id, target_type, target_id) VALUES (?, 'message', ?)",
                            (otr["tag_id"], str(msg_tag_target)),
                        )
                cur.execute(
                    "DELETE FROM item_tags WHERE target_type = 'message' AND target_id = ?",
                    (str(old_id),),
                )

        # 3. Migrate conversation tags & update backup_runs
        src_prefix = f"{source_account_id}:"
        tag_rows = cur.execute(
            "SELECT tag_id, target_id FROM item_tags WHERE target_type = 'conversation' AND target_id LIKE ? ESCAPE '\\'",
            (f"{_escape_like(src_prefix)}%",),
        ).fetchall()
        for tr in tag_rows:
            cid = tr["target_id"][len(src_prefix) :]
            new_target = f"{target_account_id}:{cid}"
            cur.execute(
                "INSERT OR IGNORE INTO item_tags(tag_id, target_type, target_id) VALUES (?, 'conversation', ?)",
                (tr["tag_id"], new_target),
            )
            cur.execute(
                "DELETE FROM item_tags WHERE tag_id = ? AND target_type = 'conversation' AND target_id = ?",
                (tr["tag_id"], tr["target_id"]),
            )
        cur.execute(
            "UPDATE backup_runs SET account_id = ? WHERE account_id = ?",
            (target_account_id, source_account_id),
        )

        # 4. Update AI policy blocked_chats entries referencing source_account_id
        pol = self.get_ai_policy()
        updated_blocked = [
            f"{target_account_id}:{item[len(src_prefix):]}" if item.startswith(src_prefix) else item
            for item in pol["blocked_chats"]
        ]
        if updated_blocked != pol["blocked_chats"]:
            self.set_ai_policy({**pol, "blocked_chats": updated_blocked})

        # 5. Clean up source rows and refresh target conversations
        cur.execute("DELETE FROM messages WHERE account_id = ?", (source_account_id,))
        cur.execute("DELETE FROM conversations WHERE account_id = ?", (source_account_id,))
        cur.execute("DELETE FROM contacts WHERE account_id = ?", (source_account_id,))
        cur.execute("DELETE FROM accounts WHERE account_id = ?", (source_account_id,))
        for cid in affected_chats:
            self._refresh_conversation(target_account_id, cid)

        self.conn.commit()
        return {
            "source_account_id": source_account_id,
            "target_account_id": target_account_id,
            "moved_messages": moved_messages,
            "deduplicated_messages": deduplicated_messages,
            "merged_contacts": merged_contacts,
            "affected_conversations": len(affected_chats),
        }
