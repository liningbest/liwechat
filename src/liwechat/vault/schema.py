"""SQLite + FTS5 schema definition and CJK-aware tokenization for liwechat Vault."""

from __future__ import annotations

import re
import sqlite3
import threading

SCHEMA_VERSION = 3

_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id    TEXT PRIMARY KEY,
    platform      TEXT NOT NULL,
    wxid          TEXT,
    nickname      TEXT,
    avatar_sha256 TEXT,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    account_id    TEXT NOT NULL,
    username      TEXT NOT NULL,
    nickname      TEXT,
    remark        TEXT,
    alias         TEXT,
    avatar_sha256 TEXT,
    is_group      INTEGER NOT NULL DEFAULT 0,
    extra_json    TEXT,
    updated_at    INTEGER NOT NULL,
    PRIMARY KEY (account_id, username)
);

CREATE TABLE IF NOT EXISTS conversations (
    account_id   TEXT NOT NULL,
    chat_id      TEXT NOT NULL,
    title        TEXT,
    is_group     INTEGER NOT NULL DEFAULT 0,
    msg_count    INTEGER NOT NULL DEFAULT 0,
    media_count  INTEGER NOT NULL DEFAULT 0,
    first_ts     INTEGER,
    last_ts      INTEGER,
    last_preview TEXT,
    pinned       INTEGER NOT NULL DEFAULT 0,
    archived     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, chat_id)
);

CREATE TABLE IF NOT EXISTS backup_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type      TEXT NOT NULL,
    account_id       TEXT,
    source_path      TEXT,
    started_at       INTEGER NOT NULL,
    finished_at      INTEGER,
    status           TEXT NOT NULL,
    new_messages     INTEGER NOT NULL DEFAULT 0,
    skipped_messages INTEGER NOT NULL DEFAULT 0,
    new_media        INTEGER NOT NULL DEFAULT 0,
    high_water_ts    INTEGER,
    notes            TEXT
);

CREATE TABLE IF NOT EXISTS media_assets (
    sha256        TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    mime_type     TEXT,
    ext           TEXT NOT NULL,
    original_name TEXT,
    size_bytes    INTEGER NOT NULL,
    width         INTEGER,
    height        INTEGER,
    duration_ms    INTEGER,
    transcript     TEXT,
    extracted_text TEXT,
    extracted_at   INTEGER,
    rel_path       TEXT NOT NULL,
    created_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    TEXT NOT NULL,
    chat_id       TEXT NOT NULL,
    dedup_key     TEXT NOT NULL,
    server_id     TEXT,
    local_id      INTEGER,
    sender_id     TEXT,
    is_self       INTEGER NOT NULL DEFAULT 0,
    timestamp     INTEGER NOT NULL,
    msg_type      TEXT NOT NULL,
    text_content  TEXT,
    extra_json    TEXT,
    media_sha256  TEXT REFERENCES media_assets(sha256),
    media_name    TEXT,
    media_status  TEXT NOT NULL DEFAULT 'none',
    backup_run_id INTEGER REFERENCES backup_runs(id),
    is_deleted    INTEGER NOT NULL DEFAULT 0,
    UNIQUE(account_id, chat_id, dedup_key)
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(account_id, chat_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_media_sha ON messages(media_sha256);
CREATE INDEX IF NOT EXISTS idx_messages_type ON messages(msg_type);
CREATE INDEX IF NOT EXISTS idx_media_kind ON media_assets(kind);
CREATE INDEX IF NOT EXISTS idx_media_size ON media_assets(size_bytes DESC);
CREATE INDEX IF NOT EXISTS idx_media_kind_size ON media_assets(kind, size_bytes DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    account_id UNINDEXED,
    chat_id UNINDEXED,
    tokens
);

CREATE TABLE IF NOT EXISTS tags (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    name  TEXT UNIQUE NOT NULL,
    color TEXT
);

CREATE TABLE IF NOT EXISTS item_tags (
    tag_id      INTEGER NOT NULL REFERENCES tags(id),
    target_type TEXT NOT NULL,
    target_id   TEXT NOT NULL,
    PRIMARY KEY (tag_id, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS raw_backups (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    format           TEXT NOT NULL,
    root_path        TEXT UNIQUE NOT NULL,
    account_hint     TEXT,
    package_name     TEXT,
    device_name      TEXT,
    total_size_bytes INTEGER NOT NULL DEFAULT 0,
    file_count       INTEGER NOT NULL DEFAULT 0,
    media_file_count INTEGER NOT NULL DEFAULT 0,
    chat_wxids_json  TEXT,
    min_ts           INTEGER,
    max_ts           INTEGER,
    backup_ts        INTEGER,
    integrity_ok     INTEGER NOT NULL DEFAULT 0,
    integrity_detail TEXT,
    scanned_at       INTEGER NOT NULL,
    notes            TEXT
);
"""

# Match contiguous CJK ideographs / kana / hangul or ASCII alphanumeric tokens.
_TOKEN_CHUNK_RE = re.compile(
    r"[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]+|[A-Za-z0-9_]+"
)
_CJK_RUN_RE = re.compile(r"^[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff\uac00-\ud7af]+$")


def tokenize_for_fts(text: str) -> str:
    """Produce space-separated tokens for FTS5 with CJK unigrams and bigrams.

    Example: ``"聊天记录"`` -> ``"聊 天 记 录 聊天 天记 记录"``.
    ASCII words are lowercased and preserved intact so filenames and English
    words match cleanly.
    """
    if not text:
        return ""
    tokens: list[str] = []
    for chunk in _TOKEN_CHUNK_RE.findall(text):
        if _CJK_RUN_RE.match(chunk):
            tokens.extend(chunk)
            if len(chunk) >= 2:
                tokens.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            tokens.append(chunk.lower())
    return " ".join(tokens)


def build_fts_query(text: str) -> list[str]:
    """Build safe quoted FTS5 query tokens from user input.

    For CJK runs of length >= 2, uses bigrams so substring matching is precise;
    for single CJK characters uses the unigram. ASCII tokens are quoted directly.
    """
    if not text:
        return []
    tokens: list[str] = []
    for chunk in _TOKEN_CHUNK_RE.findall(text):
        if _CJK_RUN_RE.match(chunk):
            if len(chunk) == 1:
                tokens.append(chunk)
            else:
                tokens.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            tokens.append(chunk.lower())
    # Deduplicate while preserving order.
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def fts_uses_rowid(conn: sqlite3.Connection) -> bool:
    """Return True if ``messages_fts`` uses native ``rowid = messages.id`` (no ``message_id`` column)."""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(messages_fts)").fetchall()}
        return "message_id" not in cols
    except sqlite3.OperationalError:
        return True


def ensure_large_table_indexes(conn: sqlite3.Connection) -> None:
    """Create partial/time indexes on ``messages`` for fast media, digest, and missing-media queries."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_timestamp "
        "ON messages(timestamp DESC) WHERE is_deleted = 0;"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_media_ts "
        "ON messages(timestamp DESC) WHERE is_deleted = 0 AND media_sha256 IS NOT NULL;"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_type_media_ts "
        "ON messages(msg_type, timestamp DESC) WHERE is_deleted = 0 AND media_sha256 IS NOT NULL;"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_messages_missing_media "
        "ON messages(id) WHERE is_deleted = 0 AND media_status = 'missing';"
    )
    conn.commit()


def rebuild_fts_by_rowid(
    conn: sqlite3.Connection,
    progress_cb=None,
    chunk_size: int = 25000,
    cancel_event: threading.Event | None = None,
) -> dict[str, int]:
    """Rebuild ``messages_fts`` into compact ``rowid = messages.id`` format (no ``raw_text``)."""
    from ..jobs import JobCancelledError

    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError("FTS rebuild cancelled before start")

    # Build into a temporary FTS5 table so mid-way cancel/failure leaves the old index intact.
    temp_table = "messages_fts_new"
    conn.execute(f"DROP TABLE IF EXISTS {temp_table};")
    conn.execute(
        f"""
        CREATE VIRTUAL TABLE {temp_table} USING fts5(
            account_id UNINDEXED,
            chat_id UNINDEXED,
            tokens
        );
        """
    )
    conn.commit()

    max_id_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
    max_id = int(max_id_row[0]) if max_id_row else 0
    last_id = 0
    scanned = 0
    indexed = 0
    skipped_garbled = 0

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise JobCancelledError("FTS rebuild cancelled")
            rows = conn.execute(
                """
                SELECT m.id, m.account_id, m.chat_id, m.text_content, m.media_name,
                       a.transcript, a.extracted_text, m.sender_id
                  FROM messages m
                  LEFT JOIN media_assets a ON a.sha256 = m.media_sha256
                 WHERE m.id > ?
                 ORDER BY m.id ASC
                 LIMIT ?
                """,
                (last_id, int(chunk_size)),
            ).fetchall()
            if not rows:
                break
            batch: list[tuple[int, str, str, str]] = []
            for r in rows:
                mid = int(r[0])
                last_id = mid
                scanned += 1
                txt = r[3] or ""
                sid = r[7] or ""
                if txt.startswith("(\ufffd/\ufffd") or (txt and sid.startswith("(\ufffd/\ufffd")):
                    txt = ""
                    skipped_garbled += 1
                raw = " ".join(p for p in (txt, r[4], r[5], r[6]) if p)
                if not raw:
                    continue
                toks = tokenize_for_fts(raw)
                if toks:
                    batch.append((mid, r[1], r[2], toks))
            if batch:
                conn.executemany(
                    f"INSERT INTO {temp_table}(rowid, account_id, chat_id, tokens) VALUES (?, ?, ?, ?)",
                    batch,
                )
                indexed += len(batch)
            conn.commit()
            if progress_cb is not None and max_id > 0:
                progress_cb(
                    stage="正在重建紧凑 FTS5 索引…",
                    current=min(last_id, max_id),
                    total=max_id,
                    detail=f"已扫描 {scanned:,} 条 · 已索引 {indexed:,} 条 · 跳过乱码 {skipped_garbled:,} 条",
                )

        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("FTS rebuild cancelled before swap")

        conn.commit()
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute("DROP TABLE IF EXISTS messages_fts;")
        conn.execute(f"ALTER TABLE {temp_table} RENAME TO messages_fts;")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION)),
        )
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        try:
            conn.execute(f"DROP TABLE IF EXISTS {temp_table};")
            conn.commit()
        except sqlite3.Error:
            pass
        raise

    return {"scanned": scanned, "indexed": indexed, "skipped_garbled": skipped_garbled}


def init_schema(conn: sqlite3.Connection) -> None:
    """Initialize Vault pragmas, tables, indexes, and schema version."""
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        cur_ver = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        if cur_ver and str(cur_ver[0]) == str(SCHEMA_VERSION):
            media_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(media_assets)").fetchall()
            }
            if "extracted_text" in media_cols and "extracted_at" in media_cols:
                return
    except sqlite3.OperationalError:
        pass

    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(_DDL)
    # Safe additive migration for existing Vault databases
    media_cols = {r[1] for r in conn.execute("PRAGMA table_info(media_assets)").fetchall()}
    if "extracted_text" not in media_cols:
        conn.execute("ALTER TABLE media_assets ADD COLUMN extracted_text TEXT;")
    if "extracted_at" not in media_cols:
        conn.execute("ALTER TABLE media_assets ADD COLUMN extracted_at INTEGER;")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_size ON media_assets(size_bytes DESC);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_kind_size ON media_assets(kind, size_bytes DESC);")
    try:
        est_msgs = int(
            conn.execute("SELECT COALESCE(SUM(msg_count), 0) FROM conversations").fetchone()[0]
        )
    except sqlite3.OperationalError:
        est_msgs = 0
    if est_msgs <= 100_000 and not fts_uses_rowid(conn):
        rebuild_fts_by_rowid(conn)
    if est_msgs <= 200_000:
        ensure_large_table_indexes(conn)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
        ("schema_version", str(SCHEMA_VERSION)),
    )
    conn.commit()
