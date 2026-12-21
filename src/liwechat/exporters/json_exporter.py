"""Lossless portable JSON+media ZIP archive exporter (``liwechat_archive_v1``)."""

from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path
from typing import Any

from ..vault import VaultStore

ARCHIVE_FORMAT = "liwechat_archive_v1"


def export_json_archive(
    store: VaultStore,
    output_zip: Path | str,
    account_id: str | None = None,
    chat_id: str | None = None,
    start_ts: int | None = None,
    end_ts: int | None = None,
    include_media: bool = True,
) -> Path:
    """Export Vault records and deduplicated CAS media blobs to a portable ZIP."""
    out = Path(output_zip)
    out.parent.mkdir(parents=True, exist_ok=True)

    accounts = [
        a for a in store.list_accounts() if not account_id or a["account_id"] == account_id
    ]
    contacts = store.list_contacts(account_id=account_id)

    where: list[str] = []
    params: list[Any] = []
    if account_id:
        where.append("m.account_id = ?")
        params.append(account_id)
    if chat_id:
        where.append("m.chat_id = ?")
        params.append(chat_id)
    if start_ts is not None:
        where.append("m.timestamp >= ?")
        params.append(int(start_ts))
    if end_ts is not None:
        where.append("m.timestamp <= ?")
        params.append(int(end_ts))

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    msg_rows = store.conn.execute(
        f"""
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
          {where_sql}
         ORDER BY m.account_id ASC, m.chat_id ASC, m.timestamp ASC, m.id ASC
        """,
        params,
    ).fetchall()

    media_to_pack: dict[str, Path] = {}
    msg_lines: list[str] = []
    for row in msg_rows:
        d = dict(row)
        d.pop("id", None)
        d.pop("backup_run_id", None)
        if include_media and d.get("media_sha256") and d.get("media_rel_path"):
            rel = str(d["media_rel_path"])
            abs_p = store.cas.resolve(rel)
            if abs_p.is_file():
                media_to_pack[rel] = abs_p
        msg_lines.append(json.dumps(d, ensure_ascii=False))

    manifest = {
        "format": ARCHIVE_FORMAT,
        "created_at": int(time.time()),
        "account_filter": account_id,
        "chat_filter": chat_id,
        "accounts_count": len(accounts),
        "contacts_count": len(contacts),
        "messages_count": len(msg_lines),
        "media_count": len(media_to_pack),
    }

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("accounts.json", json.dumps(accounts, ensure_ascii=False, indent=2))
        zf.writestr("contacts.json", json.dumps(contacts, ensure_ascii=False, indent=2))
        zf.writestr("messages.jsonl", "\n".join(msg_lines) + ("\n" if msg_lines else ""))
        for rel, abs_p in sorted(media_to_pack.items()):
            zf.write(abs_p, arcname=rel)

    return out
