"""Optional offline voice transcription using ``faster-whisper``."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any, Callable

from ..vault import VaultStore


def transcribe_vault_voices(
    store: VaultStore,
    model_size: str = "small",
    language: str = "zh",
    *,
    limit: int | None = None,
    progress_cb: Callable[..., None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Transcribe untranscribed ``voice`` assets in the Vault and re-index FTS5."""
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "未安装可选语音转写扩展 faster-whisper。如需启用离线语音转文字，请在项目目录运行：uv sync --extra voice"
        ) from exc

    sql = """
        SELECT sha256, ext, rel_path
          FROM media_assets
         WHERE kind = 'voice' AND (transcript IS NULL OR transcript = '')
    """
    params: list[Any] = []
    if limit is not None and int(limit) > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = store.conn.execute(sql, params).fetchall()
    if not rows:
        return {"processed": 0, "updated_messages": 0, "skipped": 0, "cancelled": False}

    total = len(rows)
    if progress_cb is not None:
        progress_cb(stage="正在加载 Whisper 语音模型…", current=0, total=total, detail=f"模型：{model_size}，待处理 {total} 条")

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    processed = 0
    updated_msgs = 0
    skipped = 0
    cancelled = False
    for idx, row in enumerate(rows, start=1):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        audio_path, _, _ = store.cas.get_displayable_file(row["sha256"], row["rel_path"], row["ext"])
        audio_path = Path(audio_path)
        if not audio_path.is_file():
            skipped += 1
        else:
            segments, _ = model.transcribe(str(audio_path), language=language)
            text = "".join(seg.text for seg in segments).strip()
            if text:
                updated_msgs += store.update_media_transcript(row["sha256"], text)
                processed += 1
            else:
                skipped += 1
        if progress_cb is not None:
            progress_cb(
                stage="正在离线转写语音…",
                current=idx,
                total=total,
                detail=f"{idx}/{total} · 成功 {processed} 条 · 更新索引 {updated_msgs} 条消息",
            )
    return {
        "processed": processed,
        "updated_messages": updated_msgs,
        "skipped": skipped,
        "cancelled": cancelled,
    }
