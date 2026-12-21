"""FastAPI app exposing Vault browsing, media, search, backups, analytics, and export."""

from __future__ import annotations

import mimetypes
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Generator, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.background import BackgroundTask
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ..connectors.archive_import import import_liwechat_archive
from ..connectors.ios_backup import (
    IosWeChatImporter,
    backfill_ios_opendata_files,
    discover_ios_backups,
    inspect_ios_backup_path,
    repair_ios_zstd_messages,
)
from ..jobs import JobManager
from ..media.ios_zstd import get_ios_zstd_dict_status, install_ios_zstd_dict
from ..connectors.official_backup import scan_roam_backups
from ..connectors.wechat_db import DecryptionError, WeChatV4Importer, load_keys_file
from ..exporters import (
    ExportOptions,
    export_csv,
    export_html,
    export_html_zip,
    export_json_archive,
    export_markdown,
    export_txt,
    load_export_bundle,
    safe_filename,
)
from ..integrations import (
    get_all_integrations_status,
    install_all_detected_skills,
    install_cli,
    install_mcp_client,
    install_recommended_bundle,
    install_skill,
    start_extension_install,
    test_cli,
    test_mcp_server,
    uninstall_cli,
    uninstall_mcp_client,
    uninstall_skill,
)
from ..mcp_server import build_mcp_client_config
from ..media.indexer import index_vault_content
from ..media.transcribe import transcribe_vault_voices
from ..platform import KeyExtractionError, SandboxPermissionError, get_platform_adapter
from ..platform.native import NativeHelperUnavailable, display_path
from ..platform.native import pick_path as native_pick_path
from ..platform.native import reveal_path as native_reveal_path
from ..platform.env_check import find_default_keys_file, get_sync_readiness
from ..vault import VaultStore
from ..vault.schema import (
    ensure_large_table_indexes,
    fts_uses_rowid,
    rebuild_fts_by_rowid,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ConversationPatch(BaseModel):
    pinned: Optional[bool] = None
    archived: Optional[bool] = None


class MessagePatch(BaseModel):
    is_deleted: bool


class TagCreate(BaseModel):
    name: str
    color: Optional[str] = "#10b981"


class TagAssign(BaseModel):
    name: str
    target_type: str  # "conversation" | "message"
    target_id: str
    color: Optional[str] = None


class ScanBackupRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    path: str
    save_to_vault: bool = Field(default=True, alias="register")


class DiscoverRequest(BaseModel):
    root: Optional[str] = None


class SyncRequest(BaseModel):
    source: Optional[str] = None
    keys_path: Optional[str] = None
    account: Optional[str] = None


class ImportArchiveRequest(BaseModel):
    path: str


class InspectIosRequest(BaseModel):
    path: str = ""


class ImportIosRequest(BaseModel):
    path: str
    account: Optional[str] = None


class ExportRequest(BaseModel):
    account_id: str
    chat_id: str
    format: str = "html"  # html | html-zip | md | csv | txt | json-zip
    start_ts: Optional[int] = None
    end_ts: Optional[int] = None
    exclude_deleted: bool = True


class PickPathRequest(BaseModel):
    mode: str = "folder"  # "folder" | "file"
    title: Optional[str] = None


class RevealPathRequest(BaseModel):
    path: str


class AiPolicyUpdate(BaseModel):
    blocked_chats: Optional[list[str]] = None
    max_messages_per_call: Optional[int] = None
    allow_media_paths: Optional[bool] = None


class IndexContentRequest(BaseModel):
    index_images: bool = True
    index_files: bool = True
    limit: int = 200


class SkillTargetRequest(BaseModel):
    target_id: str


class McpClientRequest(BaseModel):
    client_id: str


class ExtensionInstallRequest(BaseModel):
    extra: str


class IosZstdDictRequest(BaseModel):
    path: str


class RepairIosZstdRequest(BaseModel):
    backup_path: str
    account: Optional[str] = None
    allow_without_dict: bool = False


class TranscribeRequest(BaseModel):
    model: str = "small"
    language: str = "zh"


class MergeAccountsRequest(BaseModel):
    source_account_id: str
    target_account_id: str


def _find_static_dir() -> Path | None:
    package_dir = Path(__file__).resolve().parent.parent
    candidates = [
        Path(__file__).resolve().parent / "static",
        package_dir / "static",
        Path(__file__).resolve().parents[3] / "web" / "dist",
    ]
    for c in candidates:
        if (c / "index.html").is_file():
            return c
    return None


def _cleanup_file(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


_DEFAULT_ALLOWED_HOSTS = ["127.0.0.1", "localhost", "::1"]
_TOKEN_COOKIE = "liwechat_token"
_TOKEN_HEADER = "x-liwechat-token"


def create_app(
    vault_dir: Path | str,
    *,
    access_token: str | None = None,
    allowed_hosts: list[str] | None = None,
) -> FastAPI:
    resolved_vault = Path(vault_dir).expanduser().resolve()
    # Ensure schema exists up front (single write at startup).
    with VaultStore(resolved_vault, ensure_schema=True) as init_store:
        est_msgs = int(
            init_store.conn.execute(
                "SELECT COALESCE(SUM(msg_count), 0) FROM conversations"
            ).fetchone()[0]
        )
    if est_msgs > 200_000:
        def _bg_build_indexes() -> None:
            try:
                with VaultStore(resolved_vault, ensure_schema=False) as idx_store:
                    ensure_large_table_indexes(idx_store.conn)
            except Exception:
                pass

        threading.Thread(target=_bg_build_indexes, name="liwechat-build-idx", daemon=True).start()
    job_manager = JobManager()

    app = FastAPI(title="liwechat Local Manager", version="0.1.0")
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=allowed_hosts if allowed_hosts is not None else _DEFAULT_ALLOWED_HOSTS,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    if access_token:
        @app.middleware("http")
        async def _enforce_access_token(request: Request, call_next):
            path = request.url.path
            if path.startswith("/api/") and path != "/api/health" and request.method != "OPTIONS":
                header_tok = request.headers.get(_TOKEN_HEADER) or ""
                cookie_tok = request.cookies.get(_TOKEN_COOKIE) or ""
                ok = (
                    (header_tok and secrets.compare_digest(header_tok, access_token))
                    or (cookie_tok and secrets.compare_digest(cookie_tok, access_token))
                )
                if not ok:
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Unauthorized: missing or invalid access token"},
                    )
            return await call_next(request)

    def get_store() -> Generator[VaultStore, None, None]:
        with VaultStore(resolved_vault, ensure_schema=False) as store:
            yield store

    # ------------------------------------------------------------------ #
    # Health, stats, analytics, accounts
    # ------------------------------------------------------------------ #
    @app.get("/api/health")
    def api_health() -> dict[str, Any]:
        return {"ok": True, "vault_dir": str(resolved_vault), "vault_dir_display": display_path(resolved_vault)}

    @app.get("/api/stats")
    def api_stats(store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return store.get_stats().to_dict()

    @app.get("/api/analytics")
    def api_analytics(
        refresh: bool = False,
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        return store.get_storage_analytics(force_refresh=refresh)

    @app.get("/api/accounts")
    def api_accounts(store: VaultStore = Depends(get_store)) -> list[dict[str, Any]]:
        return store.list_accounts()

    # ------------------------------------------------------------------ #
    # Conversations & Messages
    # ------------------------------------------------------------------ #
    @app.get("/api/conversations")
    def api_conversations(
        account_id: Optional[str] = None,
        q: Optional[str] = None,
        archived: Optional[bool] = None,
        is_group: Optional[bool] = None,
        tag: Optional[str] = None,
        limit: int = Query(200, ge=1, le=5000),
        offset: int = Query(0, ge=0),
        store: VaultStore = Depends(get_store),
    ) -> list[dict[str, Any]]:
        return store.list_conversations(
            account_id=account_id,
            query=q,
            archived=archived,
            is_group=is_group,
            tag=tag,
            limit=limit,
            offset=offset,
        )

    @app.get("/api/conversations/{account_id}/{chat_id}")
    def api_get_conversation(
        account_id: str,
        chat_id: str,
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        conv = store.get_conversation(account_id, chat_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return conv

    @app.patch("/api/conversations/{account_id}/{chat_id}")
    def api_patch_conversation(
        account_id: str,
        chat_id: str,
        body: ConversationPatch,
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        ok = store.toggle_conversation_flag(
            account_id, chat_id, pinned=body.pinned, archived=body.archived
        )
        if not ok:
            raise HTTPException(status_code=404, detail="Conversation not found or no changes")
        return store.get_conversation(account_id, chat_id) or {"ok": True}

    @app.get("/api/conversations/{account_id}/{chat_id}/messages")
    def api_messages(
        account_id: str,
        chat_id: str,
        start_ts: Optional[int] = None,
        end_ts: Optional[int] = None,
        msg_type: Optional[str] = None,
        include_deleted: bool = False,
        limit: int = Query(200, ge=1, le=2000),
        offset: int = Query(0, ge=0),
        order: str = Query("asc"),
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        rows, total = store.list_messages(
            account_id=account_id,
            chat_id=chat_id,
            start_ts=start_ts,
            end_ts=end_ts,
            msg_type=msg_type,
            include_deleted=include_deleted,
            limit=limit,
            offset=offset,
            order=order,
        )
        return {"items": rows, "total": total, "limit": limit, "offset": offset}

    @app.get("/api/messages/{message_id}/context")
    def api_message_context(
        message_id: int,
        window: int = Query(20, ge=1, le=100),
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        ctx = store.get_message_context(message_id, window=window)
        if ctx is None:
            raise HTTPException(status_code=404, detail="Message not found")
        return ctx

    @app.patch("/api/messages/{message_id}")
    def api_patch_message(
        message_id: int,
        body: MessagePatch,
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        ok = store.set_message_deleted(message_id, deleted=body.is_deleted)
        if not ok:
            raise HTTPException(status_code=404, detail="Message not found")
        return {"ok": True, "id": message_id, "is_deleted": body.is_deleted}

    # ------------------------------------------------------------------ #
    # Search & Media
    # ------------------------------------------------------------------ #
    @app.get("/api/search")
    def api_search(
        q: str = Query(..., min_length=1),
        chat_id: Optional[str] = None,
        account_id: Optional[str] = None,
        msg_type: Optional[str] = None,
        limit: int = Query(80, ge=1, le=500),
        store: VaultStore = Depends(get_store),
    ) -> list[dict[str, Any]]:
        return store.search_messages(
            q, chat_id=chat_id, account_id=account_id, msg_type=msg_type, limit=limit
        )

    @app.get("/api/media")
    def api_media(
        kind: Optional[str] = None,
        chat_id: Optional[str] = None,
        q: Optional[str] = None,
        sort: str = Query("time"),
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        before_ts: Optional[int] = None,
        before_id: Optional[int] = None,
        before_size: Optional[int] = None,
        before_sha: Optional[str] = None,
        store: VaultStore = Depends(get_store),
    ) -> list[dict[str, Any]]:
        return store.list_media(
            kind=kind,
            chat_id=chat_id,
            query=q,
            sort=sort,
            limit=limit,
            offset=offset,
            before_ts=before_ts,
            before_id=before_id,
            before_size=before_size,
            before_sha=before_sha,
        )

    @app.get("/api/media/{sha256}")
    def api_media_blob(
        sha256: str,
        download: int = Query(0),
        raw: int = Query(0),
        store: VaultStore = Depends(get_store),
    ) -> FileResponse:
        digest = sha256.lower()
        if not _SHA256_RE.match(digest):
            raise HTTPException(status_code=400, detail="Invalid SHA-256 identifier")
        asset = store.get_media_asset(digest)
        if not asset:
            raise HTTPException(status_code=404, detail="Media asset not found")
        orig_path = Path(asset["abs_path"])
        if not orig_path.is_file():
            raise HTTPException(status_code=404, detail="Media file missing on disk")

        serve_path = orig_path
        override_mime: Optional[str] = None
        override_ext: Optional[str] = None
        if not raw:
            serve_path, override_mime, override_ext = store.cas.get_displayable_file(
                digest, asset["rel_path"], asset.get("ext")
            )

        media_type = (
            override_mime
            or asset.get("mime_type")
            or mimetypes.guess_type(serve_path.name)[0]
            or "application/octet-stream"
        )
        filename = asset.get("original_name") or orig_path.name
        if override_ext and not filename.lower().endswith(override_ext):
            filename = f"{Path(filename).stem}{override_ext}"
        disposition = "attachment" if download else "inline"
        return FileResponse(
            path=str(serve_path),
            media_type=media_type,
            filename=filename if download else None,
            content_disposition_type=disposition,
        )

    # ------------------------------------------------------------------ #
    # Tags
    # ------------------------------------------------------------------ #
    @app.get("/api/tags")
    def api_list_tags(store: VaultStore = Depends(get_store)) -> list[dict[str, Any]]:
        return store.list_tags()

    @app.post("/api/tags")
    def api_create_tag(
        body: TagCreate, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        try:
            return store.create_tag(body.name, color=body.color)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/tags/assign")
    def api_assign_tag(
        body: TagAssign, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        if body.target_type not in ("conversation", "message"):
            raise HTTPException(status_code=400, detail="Invalid target_type")
        return store.assign_tag(
            body.name, body.target_type, body.target_id, color=body.color
        )

    @app.post("/api/tags/remove")
    def api_remove_tag(
        body: TagAssign, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        ok = store.remove_tag(body.name, body.target_type, body.target_id)
        return {"ok": ok}

    # ------------------------------------------------------------------ #
    # Backups, Discovery, Sync, Import, Verify
    # ------------------------------------------------------------------ #
    @app.get("/api/backups")
    def api_backups(store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return {
            "raw_backups": store.list_raw_backups(),
            "backup_runs": store.list_backup_runs(),
        }

    @app.post("/api/backups/scan")
    def api_scan_backup(
        body: ScanBackupRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        try:
            reports = scan_roam_backups(body.path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except OSError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if body.save_to_vault:
            for report in reports:
                store.register_raw_backup(report)
        dicts = [r.to_dict() for r in reports]
        return {**dicts[0], "reports": dicts, "scanned_count": len(dicts)}

    @app.post("/api/backups/discover")
    def api_discover(body: DiscoverRequest) -> dict[str, Any]:
        adapter = get_platform_adapter()
        try:
            accounts = adapter.discover_accounts(
                custom_root=Path(body.root) if body.root else None
            )
        except SandboxPermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"accounts": [a.to_dict() for a in accounts]}

    @app.post("/api/backups/sync")
    def api_sync(
        body: SyncRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        adapter = get_platform_adapter()
        try:
            accounts = adapter.discover_accounts(
                custom_root=Path(body.source) if body.source else None
            )
        except SandboxPermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        if body.account:
            accounts = [a for a in accounts if body.account in a.account_id]
        if not accounts:
            raise HTTPException(status_code=404, detail="No matching WeChat account found")
        if len(accounts) > 1:
            raise HTTPException(
                status_code=400,
                detail=f"Multiple accounts found: {[a.account_id for a in accounts]}",
            )
        layout = accounts[0]
        keys: dict[str, str] = {}
        if body.keys_path:
            try:
                keys = load_keys_file(body.keys_path)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"Invalid keys file: {exc}")
        else:
            default_keys = find_default_keys_file()
            if default_keys is not None:
                try:
                    keys = load_keys_file(default_keys)
                except (OSError, ValueError):
                    keys = {}
            first_db = layout.contact_db or layout.message_dbs[0]
            try:
                with open(first_db, "rb") as fh:
                    is_plain = fh.read(16) == b"SQLite format 3\x00"
            except OSError:
                is_plain = False
            if not is_plain and not keys:
                try:
                    keys = adapter.extract_db_keys()
                except KeyExtractionError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
        try:
            return WeChatV4Importer(layout, store, keys=keys, adapter=adapter).sync()
        except DecryptionError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/backups/import")
    def api_import(
        body: ImportArchiveRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        try:
            return import_liwechat_archive(body.path, store)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/system/ios-backups")
    def api_ios_backups(root: Optional[str] = None) -> dict[str, Any]:
        try:
            items = discover_ios_backups(root)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return {"backups": [b.to_dict() for b in items]}

    @app.post("/api/system/ios-backup-inspect")
    def api_ios_backup_inspect(body: InspectIosRequest, store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return inspect_ios_backup_path(body.path, store)

    @app.get("/api/jobs")
    def api_jobs() -> dict[str, Any]:
        return job_manager.snapshot()

    @app.post("/api/jobs/{job_id}/cancel")
    def api_cancel_job(job_id: str) -> dict[str, Any]:
        job = job_manager.cancel(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="未找到正在运行的对应任务")
        return job

    @app.post("/api/backups/import-ios")
    def api_import_ios(
        body: ImportIosRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        try:
            return IosWeChatImporter(body.path, store, account=body.account).sync()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/auth/session")
    def api_auth_session(request: Request) -> JSONResponse:
        resp = JSONResponse({"ok": True})
        if access_token:
            header_tok = request.headers.get(_TOKEN_HEADER) or ""
            if not (header_tok and secrets.compare_digest(header_tok, access_token)):
                raise HTTPException(status_code=401, detail="Unauthorized: missing or invalid access token")
            resp.set_cookie(
                _TOKEN_COOKIE,
                access_token,
                httponly=True,
                samesite="strict",
                path="/",
            )
        return resp

    @app.post("/api/backups/import-ios-async")
    def api_import_ios_async(body: ImportIosRequest) -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                try:
                    return IosWeChatImporter(
                        body.path,
                        bg_store,
                        account=body.account,
                        progress_cb=update_progress,
                        cancel_event=cancel_event,
                    ).sync()
                except sqlite3.DatabaseError as exc:
                    # "database is locked" etc. are about the vault, not the backup: pass through.
                    if "not a database" not in str(exc).lower():
                        raise
                    # The backup's own WeChat database is unreadable (a partial copy or a damaged
                    # backup); the vault itself is fine. Say so in words a user can act on.
                    raise RuntimeError(
                        "备份里的微信数据库文件已损坏或不完整，无法读取。"
                        "请重新完整拷贝整个备份文件夹，或重新备份一次后再导入。"
                        f"（技术信息：{exc}）"
                    ) from exc

        try:
            return job_manager.start(
                kind="ios_import",
                title="导入 iPhone 微信备份",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/system/ios-zstd-dict")
    def api_get_ios_zstd_dict(
        exact: bool = False,
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        st = get_ios_zstd_dict_status()
        st.update(store.get_ios_zstd_corrupted_info(exact=exact))
        return st

    @app.post("/api/system/ios-zstd-dict")
    def api_install_ios_zstd_dict(body: IosZstdDictRequest) -> dict[str, Any]:
        try:
            return install_ios_zstd_dict(body.path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/system/fts-status")
    def api_fts_status(store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return store.get_db_maintenance_info()

    @app.post("/api/system/vacuum")
    def api_vacuum_db() -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return bg_store.vacuum_database(
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="vacuum",
                title="压缩数据库 (VACUUM)",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/system/unused-media")
    def api_unused_media(store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return store.scan_unused_media()

    @app.post("/api/system/unused-media/clean")
    def api_clean_unused_media() -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return bg_store.clean_unused_media(
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="clean_unused_media",
                title="清理无引用媒体",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/system/backfill-thumbnails")
    def api_backfill_thumbnails() -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return bg_store.backfill_thumbnail_status(
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="backfill_thumbnails",
                title="标记历史缩略图记录",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/system/rebuild-fts")
    def api_rebuild_fts() -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                fts_res = rebuild_fts_by_rowid(
                    bg_store.conn,
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )
                bg_store._fts_uses_rowid = True
                ensure_large_table_indexes(bg_store.conn)
                renamed = bg_store.refresh_unnamed_group_titles()
                return {**fts_res, "renamed_groups": renamed}

        try:
            return job_manager.start(
                kind="rebuild_fts",
                title="重建紧凑 FTS 索引与补全群名",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/backups/repair-ios-zstd")
    def api_repair_ios_zstd(body: RepairIosZstdRequest) -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return repair_ios_zstd_messages(
                    bg_store,
                    body.backup_path,
                    account=body.account,
                    allow_without_dict=body.allow_without_dict,
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="ios_repair_zstd",
                title=(
                    "修复群媒体发送者（免字典）"
                    if body.allow_without_dict
                    else "解压修复 iOS 压缩消息"
                ),
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/backups/backfill-ios-files")
    def api_backfill_ios_files(body: RepairIosZstdRequest) -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return backfill_ios_opendata_files(
                    bg_store,
                    body.backup_path,
                    account=body.account,
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="ios_backfill_files",
                title="补导 iPhone 聊天文件 (OpenData)",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/verify")
    def api_verify(store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return store.verify_integrity()

    @app.post("/api/verify-async")
    def api_verify_async() -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return bg_store.verify_integrity(
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="verify_vault",
                title="Vault 完整性体检",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    # ------------------------------------------------------------------ #
    # Native OS helpers (picker / reveal: macOS, Windows, Linux; privacy + key wizard: macOS)
    # ------------------------------------------------------------------ #
    @app.get("/api/system/readiness")
    def api_system_readiness(
        source: Optional[str] = None,
        keys_path: Optional[str] = None,
    ) -> dict[str, Any]:
        return get_sync_readiness(custom_source=source, custom_keys=keys_path)

    @app.post("/api/system/pick-path")
    def api_system_pick_path(body: PickPathRequest) -> dict[str, Any]:
        try:
            picked = native_pick_path(body.mode, body.title)
        except NativeHelperUnavailable as exc:
            raise HTTPException(status_code=501, detail=str(exc))
        return {"path": picked, "cancelled": picked is None}

    @app.post("/api/system/open-privacy")
    def api_system_open_privacy() -> dict[str, Any]:
        if sys.platform != "darwin":
            raise HTTPException(status_code=501, detail="Only supported on macOS.")
        subprocess.run(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
            check=False,
        )
        return {"ok": True}

    @app.post("/api/system/launch-key-wizard")
    def api_system_launch_key_wizard() -> dict[str, Any]:
        if sys.platform != "darwin":
            raise HTTPException(status_code=501, detail="Only supported on macOS.")
        wizard_candidates = [
            Path(__file__).resolve().parents[3] / "首次提取密钥.command",
            Path(__file__).resolve().parents[1] / "resources" / "首次提取密钥.command",
        ]
        wizard = next((candidate for candidate in wizard_candidates if candidate.is_file()), wizard_candidates[0])
        if not wizard.is_file():
            raise HTTPException(status_code=404, detail=f"未找到密钥提取向导脚本: {wizard}")
        subprocess.run(["open", "-a", "Terminal", str(wizard)], check=False)
        return {"ok": True, "path": str(wizard)}

    @app.post("/api/system/reveal")
    def api_system_reveal(body: RevealPathRequest) -> dict[str, Any]:
        p = Path(body.path).expanduser().resolve()
        if not p.exists():
            raise HTTPException(status_code=404, detail=f"Path not found: {p}")
        try:
            native_reveal_path(p)
        except NativeHelperUnavailable as exc:
            raise HTTPException(status_code=501, detail=str(exc))
        return {"ok": True}

    # ------------------------------------------------------------------ #
    # AI Policy, MCP Config, Content Indexing, Digest & Account Merge
    # ------------------------------------------------------------------ #
    @app.get("/api/ai/policy")
    def api_get_ai_policy(store: VaultStore = Depends(get_store)) -> dict[str, Any]:
        return store.get_ai_policy()

    @app.put("/api/ai/policy")
    def api_set_ai_policy(
        body: AiPolicyUpdate, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        patch = {k: v for k, v in body.model_dump().items() if v is not None}
        return store.set_ai_policy(patch)

    @app.get("/api/ai/mcp-config")
    def api_get_mcp_config() -> dict[str, Any]:
        return build_mcp_client_config(resolved_vault)

    @app.post("/api/index-content")
    def api_index_content(
        body: IndexContentRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        return index_vault_content(
            store,
            index_images=body.index_images,
            index_files=body.index_files,
            limit=max(1, min(1000, body.limit)),
        )

    @app.post("/api/index-content-async")
    def api_index_content_async(body: IndexContentRequest) -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return index_vault_content(
                    bg_store,
                    index_images=body.index_images,
                    index_files=body.index_files,
                    limit=max(1, min(2000, body.limit)),
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="index_content",
                title="离线 OCR 与文档正文索引",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/api/transcribe")
    def api_transcribe(
        body: TranscribeRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        try:
            return transcribe_vault_voices(store, model_size=body.model, language=body.language)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/transcribe-async")
    def api_transcribe_async(body: TranscribeRequest) -> dict[str, Any]:
        def _run(update_progress, cancel_event):
            with VaultStore(resolved_vault, ensure_schema=False) as bg_store:
                return transcribe_vault_voices(
                    bg_store,
                    model_size=body.model,
                    language=body.language,
                    progress_cb=update_progress,
                    cancel_event=cancel_event,
                )

        try:
            return job_manager.start(
                kind="transcribe_voices",
                title="批量离线语音转写 (Whisper)",
                runner=_run,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/digest")
    def api_digest(
        days: int = Query(7, ge=1, le=90),
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        respect_ai_policy: bool = False,
        store: VaultStore = Depends(get_store),
    ) -> dict[str, Any]:
        import datetime as _dt

        now_dt = _dt.datetime.now()
        if start_date:
            s_ts = int(_dt.datetime.strptime(start_date, "%Y-%m-%d").timestamp())
        else:
            s_dt = (now_dt - _dt.timedelta(days=days - 1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            s_ts = int(s_dt.timestamp())
        if end_date:
            e_dt = _dt.datetime.strptime(end_date, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59
            )
            e_ts = int(e_dt.timestamp())
        else:
            e_ts = int(now_dt.timestamp())
        return store.get_digest(s_ts, e_ts, respect_ai_policy=respect_ai_policy)

    @app.post("/api/accounts/merge")
    def api_merge_accounts(
        body: MergeAccountsRequest, store: VaultStore = Depends(get_store)
    ) -> dict[str, Any]:
        try:
            return store.merge_accounts(body.source_account_id, body.target_account_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ------------------------------------------------------------------ #
    # One-click CLI, Agent Skills, MCP Auto-Config & Optional Extensions
    # ------------------------------------------------------------------ #
    @app.get("/api/integrations/status")
    def api_integrations_status() -> dict[str, Any]:
        return get_all_integrations_status(resolved_vault)

    @app.post("/api/integrations/install-recommended")
    def api_integrations_install_recommended() -> dict[str, Any]:
        try:
            return install_recommended_bundle(resolved_vault)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/cli/install")
    def api_integrations_cli_install() -> dict[str, Any]:
        try:
            return install_cli()
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/cli/uninstall")
    def api_integrations_cli_uninstall() -> dict[str, Any]:
        try:
            return uninstall_cli()
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/cli/test")
    def api_integrations_cli_test() -> dict[str, Any]:
        try:
            return test_cli(resolved_vault)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/skills/install")
    def api_integrations_skill_install(body: SkillTargetRequest) -> dict[str, Any]:
        try:
            if body.target_id == "all":
                return install_all_detected_skills()
            return install_skill(body.target_id)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/skills/uninstall")
    def api_integrations_skill_uninstall(body: SkillTargetRequest) -> dict[str, Any]:
        try:
            return uninstall_skill(body.target_id)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/mcp/install")
    def api_integrations_mcp_install(body: McpClientRequest) -> dict[str, Any]:
        try:
            return install_mcp_client(body.client_id, resolved_vault)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/mcp/uninstall")
    def api_integrations_mcp_uninstall(body: McpClientRequest) -> dict[str, Any]:
        try:
            return uninstall_mcp_client(body.client_id, resolved_vault)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/mcp/test")
    def api_integrations_mcp_test() -> dict[str, Any]:
        try:
            return test_mcp_server(resolved_vault)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/integrations/extensions/install")
    def api_integrations_extension_install(body: ExtensionInstallRequest) -> dict[str, Any]:
        try:
            return start_extension_install(body.extra)
        except (ValueError, RuntimeError, FileNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ------------------------------------------------------------------ #
    # Export
    # ------------------------------------------------------------------ #
    @app.post("/api/export")
    def api_export(
        body: ExportRequest, store: VaultStore = Depends(get_store)
    ) -> FileResponse:
        opts = ExportOptions(
            account_id=body.account_id,
            chat_id=body.chat_id,
            start_ts=body.start_ts,
            end_ts=body.end_ts,
            exclude_deleted=body.exclude_deleted,
        )
        bundle = load_export_bundle(store, opts, stream=True)
        stem = safe_filename(bundle.title, fallback="chat")
        fmt = body.format.lower()

        ext_map = {
            "html": (".html", "text/html; charset=utf-8"),
            "html-zip": (".zip", "application/zip"),
            "md": (".md", "text/markdown; charset=utf-8"),
            "csv": (".csv", "text/csv; charset=utf-8"),
            "txt": (".txt", "text/plain; charset=utf-8"),
            "json-zip": (".zip", "application/zip"),
        }
        if fmt not in ext_map:
            raise HTTPException(status_code=400, detail=f"Unsupported export format: {fmt}")

        suffix, mime_type = ext_map[fmt]
        fd, tmp_path = tempfile.mkstemp(prefix="liwechat-exp-", suffix=suffix)
        os.close(fd)
        out_path = Path(tmp_path)
        try:
            if fmt == "html":
                export_html(bundle, out_path, self_contained=True)
            elif fmt == "html-zip":
                export_html_zip(bundle, out_path)
            elif fmt == "md":
                export_markdown(bundle, out_path)
            elif fmt == "csv":
                export_csv(bundle, out_path)
            elif fmt == "txt":
                export_txt(bundle, out_path)
            elif fmt == "json-zip":
                export_json_archive(
                    store,
                    out_path,
                    account_id=body.account_id,
                    chat_id=body.chat_id,
                    start_ts=body.start_ts,
                    end_ts=body.end_ts,
                    include_media=True,
                )
        except Exception as exc:
            _cleanup_file(tmp_path)
            raise HTTPException(status_code=500, detail=str(exc))

        dl_name = f"{stem}_{fmt}{suffix}"
        return FileResponse(
            path=str(out_path),
            media_type=mime_type,
            filename=dl_name,
            background=BackgroundTask(_cleanup_file, tmp_path),
        )

    # ------------------------------------------------------------------ #
    # Static Frontend SPA fallback
    # ------------------------------------------------------------------ #
    def _maybe_set_token_cookie(response: FileResponse | JSONResponse, request: Request):
        if access_token:
            qtok = request.query_params.get("token") or ""
            if qtok and secrets.compare_digest(qtok, access_token):
                response.set_cookie(
                    _TOKEN_COOKIE,
                    access_token,
                    httponly=True,
                    samesite="strict",
                    path="/",
                )
        return response

    static_dir = _find_static_dir()
    if static_dir is not None:
        static_root = static_dir.resolve()
        index_file = static_dir / "index.html"

        @app.get("/{full_path:path}")
        def serve_spa(full_path: str, request: Request):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API endpoint not found")
            if full_path:
                candidate = (static_root / full_path).resolve()
                if candidate.is_relative_to(static_root) and candidate.is_file():
                    return _maybe_set_token_cookie(FileResponse(str(candidate)), request)
            return _maybe_set_token_cookie(FileResponse(str(index_file)), request)
    else:

        @app.get("/")
        def root_placeholder(request: Request) -> JSONResponse:
            resp = JSONResponse(
                {
                    "app": "liwechat",
                    "vault_dir": str(resolved_vault),
                    "message": "Web UI not built yet. Run `cd web && pnpm install && pnpm run build`.",
                }
            )
            return _maybe_set_token_cookie(resp, request)

    return app
