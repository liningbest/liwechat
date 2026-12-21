"""Idempotent importer for ``liwechat_archive_v1`` bundles and other Vault directories."""

from __future__ import annotations

import collections
import json
import sqlite3
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from ..sqlite_util import sqlite_ro_uri
from ..vault import ContactInput, MessageInput, VaultStore

DEFAULT_MAX_ZIP_FILES = 500_000
DEFAULT_MAX_ZIP_FILE_BYTES = 2 * 1024**3  # 2 GiB per entry
DEFAULT_MAX_ZIP_TOTAL_BYTES = 50 * 1024**3  # 50 GiB total uncompressed
_EXTRACT_CHUNK_BYTES = 64 * 1024


def _safe_extract_zip(
    zip_path: Path,
    dest_dir: Path,
    *,
    max_files: int = DEFAULT_MAX_ZIP_FILES,
    max_file_bytes: int = DEFAULT_MAX_ZIP_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_ZIP_TOTAL_BYTES,
) -> None:
    """Safely extract a ZIP archive with file-count, size, symlink, and path-traversal guards."""
    dest_root = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_files:
            raise ValueError(f"ZIP archive contains too many entries ({len(infos)} > {max_files})")

        declared_total = 0
        for info in infos:
            fname = info.filename
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError(f"ZIP archive contains forbidden symlink entry: {fname}")
            if fname.startswith(("/", "\\")) or "\x00" in fname:
                raise ValueError(f"ZIP archive contains unsafe absolute path: {fname}")
            target = (dest_root / fname).resolve()
            if not target.is_relative_to(dest_root):
                raise ValueError(f"ZIP archive contains path traversal entry: {fname}")
            if info.is_dir():
                continue
            if info.file_size > max_file_bytes:
                raise ValueError(
                    f"ZIP entry exceeds max allowed size ({info.file_size} > {max_file_bytes}): {fname}"
                )
            declared_total += max(0, info.file_size)
            if declared_total > max_total_bytes:
                raise ValueError(
                    f"ZIP archive total declared size exceeds limit ({declared_total} > {max_total_bytes})"
                )

        actual_total = 0
        for info in infos:
            target = (dest_root / info.filename).resolve()
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            entry_written = 0
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(_EXTRACT_CHUNK_BYTES)
                    if not chunk:
                        break
                    entry_written += len(chunk)
                    actual_total += len(chunk)
                    if entry_written > max_file_bytes:
                        raise ValueError(
                            f"ZIP entry decompressed size exceeds limit ({max_file_bytes}): {info.filename}"
                        )
                    if actual_total > max_total_bytes:
                        raise ValueError(
                            f"ZIP archive total decompressed size exceeds limit ({max_total_bytes})"
                        )
                    dst.write(chunk)


def _import_from_archive_dir(src_dir: Path, vault: VaultStore, source_label: str) -> dict[str, Any]:
    manifest_path = src_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"Missing manifest.json in {source_label}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("format") != "liwechat_archive_v1":
        raise ValueError(f"Unsupported archive format: {manifest.get('format')}")

    run_id = vault.begin_backup_run(
        source_type="liwechat_archive",
        source_path=source_label,
    )
    new_msgs = 0
    skipped_msgs = 0
    new_media = 0
    high_water_ts: int | None = None
    contacts_count = 0

    try:
        accounts_file = src_dir / "accounts.json"
        if accounts_file.is_file():
            for acc in json.loads(accounts_file.read_text(encoding="utf-8")):
                vault.upsert_account(
                    account_id=acc["account_id"],
                    platform=acc.get("platform") or "imported",
                    wxid=acc.get("wxid"),
                    nickname=acc.get("nickname"),
                    avatar_sha256=acc.get("avatar_sha256"),
                )

        contacts_file = src_dir / "contacts.json"
        if contacts_file.is_file():
            by_acc: dict[str, list[ContactInput]] = collections.defaultdict(list)
            for c in json.loads(contacts_file.read_text(encoding="utf-8")):
                by_acc[c["account_id"]].append(
                    ContactInput(
                        username=c["username"],
                        nickname=c.get("nickname"),
                        remark=c.get("remark"),
                        alias=c.get("alias"),
                        avatar_sha256=c.get("avatar_sha256"),
                        is_group=bool(c.get("is_group")),
                        extra_json=c.get("extra_json"),
                    )
                )
            for acc_id, clist in by_acc.items():
                contacts_count += vault.upsert_contacts(acc_id, clist)

        msgs_file = src_dir / "messages.jsonl"
        grouped: dict[tuple[str, str], list[MessageInput]] = collections.defaultdict(list)
        if msgs_file.is_file():
            for line in msgs_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                d = json.loads(line)
                acc_id = d["account_id"]
                chat_id = d["chat_id"]
                ts = int(d.get("timestamp") or 0)
                if ts > 0:
                    high_water_ts = ts if high_water_ts is None else max(high_water_ts, ts)

                media_sha = d.get("media_sha256")
                media_rel = d.get("media_rel_path")
                media_status = d.get("media_status") or "none"
                if media_sha and media_rel:
                    blob_path = src_dir / str(media_rel)
                    if blob_path.is_file():
                        _, is_new = vault.store_media_file(
                            blob_path,
                            kind=d.get("media_kind") or "file",
                            ext=d.get("media_ext") or blob_path.suffix.lstrip(".") or "bin",
                            original_name=d.get("media_original_name") or d.get("media_name"),
                            mime_type=d.get("media_mime_type"),
                            width=d.get("media_width"),
                            height=d.get("media_height"),
                            duration_ms=d.get("media_duration_ms"),
                            transcript=d.get("media_transcript"),
                        )
                        media_status = "stored"
                        if is_new:
                            new_media += 1
                    else:
                        media_sha = None
                        media_status = "missing"
                elif media_sha and not vault.get_media_asset(media_sha):
                    media_sha = None
                    media_status = "missing"

                grouped[(acc_id, chat_id)].append(
                    MessageInput(
                        timestamp=ts,
                        msg_type=d.get("msg_type") or "text",
                        sender_id=d.get("sender_id"),
                        is_self=bool(d.get("is_self")),
                        server_id=d.get("server_id"),
                        local_id=d.get("local_id"),
                        text_content=d.get("text_content"),
                        extra_json=d.get("extra_json"),
                        media_sha256=media_sha,
                        media_name=d.get("media_name"),
                        media_status=media_status,
                        is_deleted=bool(d.get("is_deleted")),
                    )
                )

        for (acc_id, chat_id), mlist in grouped.items():
            ins, skp = vault.ingest_messages(acc_id, chat_id, mlist, backup_run_id=run_id)
            new_msgs += ins
            skipped_msgs += skp

        vault.finish_backup_run(
            run_id,
            status="ok",
            new_messages=new_msgs,
            skipped_messages=skipped_msgs,
            new_media=new_media,
            high_water_ts=high_water_ts,
            notes=f"contacts={contacts_count}",
        )
        return {
            "run_id": run_id,
            "source_type": "liwechat_archive",
            "contacts_imported": contacts_count,
            "new_messages": new_msgs,
            "skipped_messages": skipped_msgs,
            "new_media": new_media,
            "high_water_ts": high_water_ts,
        }
    except Exception as exc:
        vault.finish_backup_run(
            run_id,
            status="error",
            new_messages=new_msgs,
            skipped_messages=skipped_msgs,
            new_media=new_media,
            high_water_ts=high_water_ts,
            notes=str(exc),
        )
        raise


def _merge_vault_dir(src_vault: Path, vault: VaultStore) -> dict[str, Any]:
    src_db = src_vault / "vault.db"
    if not src_db.is_file():
        raise ValueError(f"Missing vault.db in {src_vault}")

    run_id = vault.begin_backup_run(source_type="vault_merge", source_path=str(src_vault))
    new_msgs = 0
    skipped_msgs = 0
    new_media = 0
    high_water_ts: int | None = None
    contacts_count = 0

    src_conn = sqlite3.connect(sqlite_ro_uri(src_db), uri=True)
    src_conn.row_factory = sqlite3.Row
    try:
        for acc in src_conn.execute("SELECT * FROM accounts").fetchall():
            vault.upsert_account(
                account_id=acc["account_id"],
                platform=acc["platform"],
                wxid=acc["wxid"],
                nickname=acc["nickname"],
                avatar_sha256=acc["avatar_sha256"],
            )

        by_acc: dict[str, list[ContactInput]] = collections.defaultdict(list)
        for c in src_conn.execute("SELECT * FROM contacts").fetchall():
            by_acc[c["account_id"]].append(
                ContactInput(
                    username=c["username"],
                    nickname=c["nickname"],
                    remark=c["remark"],
                    alias=c["alias"],
                    avatar_sha256=c["avatar_sha256"],
                    is_group=bool(c["is_group"]),
                    extra_json=c["extra_json"],
                )
            )
        for acc_id, clist in by_acc.items():
            contacts_count += vault.upsert_contacts(acc_id, clist)

        for a in src_conn.execute("SELECT * FROM media_assets").fetchall():
            blob = src_vault / a["rel_path"]
            if blob.is_file():
                _, is_new = vault.store_media_file(
                    blob,
                    kind=a["kind"],
                    ext=a["ext"],
                    original_name=a["original_name"],
                    mime_type=a["mime_type"],
                    width=a["width"],
                    height=a["height"],
                    duration_ms=a["duration_ms"],
                    transcript=a["transcript"],
                )
                if is_new:
                    new_media += 1

        grouped: dict[tuple[str, str], list[MessageInput]] = collections.defaultdict(list)
        for m in src_conn.execute("SELECT * FROM messages ORDER BY timestamp ASC, id ASC").fetchall():
            ts = int(m["timestamp"] or 0)
            if ts > 0:
                high_water_ts = ts if high_water_ts is None else max(high_water_ts, ts)
            media_sha = m["media_sha256"]
            media_status = m["media_status"]
            if media_sha and not vault.get_media_asset(media_sha):
                media_sha = None
                media_status = "missing"
            grouped[(m["account_id"], m["chat_id"])].append(
                MessageInput(
                    timestamp=ts,
                    msg_type=m["msg_type"],
                    sender_id=m["sender_id"],
                    is_self=bool(m["is_self"]),
                    server_id=m["server_id"],
                    local_id=m["local_id"],
                    text_content=m["text_content"],
                    extra_json=m["extra_json"],
                    media_sha256=media_sha,
                    media_name=m["media_name"],
                    media_status=media_status,
                    is_deleted=bool(m["is_deleted"]),
                )
            )

        for (acc_id, chat_id), mlist in grouped.items():
            ins, skp = vault.ingest_messages(acc_id, chat_id, mlist, backup_run_id=run_id)
            new_msgs += ins
            skipped_msgs += skp

        for rb in src_conn.execute("SELECT * FROM raw_backups").fetchall():
            d = dict(rb)
            try:
                d["chat_wxids"] = json.loads(d.get("chat_wxids_json") or "[]")
            except ValueError:
                d["chat_wxids"] = []
            vault.register_raw_backup(d)

        vault.finish_backup_run(
            run_id,
            status="ok",
            new_messages=new_msgs,
            skipped_messages=skipped_msgs,
            new_media=new_media,
            high_water_ts=high_water_ts,
            notes=f"contacts={contacts_count}",
        )
        return {
            "run_id": run_id,
            "source_type": "vault_merge",
            "contacts_imported": contacts_count,
            "new_messages": new_msgs,
            "skipped_messages": skipped_msgs,
            "new_media": new_media,
            "high_water_ts": high_water_ts,
        }
    except Exception as exc:
        vault.finish_backup_run(
            run_id,
            status="error",
            new_messages=new_msgs,
            skipped_messages=skipped_msgs,
            new_media=new_media,
            high_water_ts=high_water_ts,
            notes=str(exc),
        )
        raise
    finally:
        src_conn.close()


def import_liwechat_archive(
    archive_path: Path | str,
    vault: VaultStore,
    *,
    max_files: int = DEFAULT_MAX_ZIP_FILES,
    max_file_bytes: int = DEFAULT_MAX_ZIP_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_ZIP_TOTAL_BYTES,
) -> dict[str, Any]:
    """Import a ``liwechat_archive_v1`` ZIP/directory or merge another Vault directory."""
    path = Path(archive_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"Archive path not found: {path}")

    if path.is_file() and path.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="liwechat-imp-") as tmp:
            _safe_extract_zip(
                path,
                Path(tmp),
                max_files=max_files,
                max_file_bytes=max_file_bytes,
                max_total_bytes=max_total_bytes,
            )
            return _import_from_archive_dir(Path(tmp), vault, source_label=str(path))

    if path.is_dir():
        if (path / "vault.db").is_file():
            return _merge_vault_dir(path, vault)
        if (path / "manifest.json").is_file():
            return _import_from_archive_dir(path, vault, source_label=str(path))

    raise ValueError(f"Unrecognized archive or Vault at: {path}")
