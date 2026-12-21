"""Markdown, Excel-friendly CSV, and plain-text transcript exporters."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

from .common import ExportBundle, format_bytes, format_ts


def _format_msg_text(msg: dict[str, Any]) -> str:
    mtype = str(msg.get("msg_type") or "text")
    text = msg.get("text_content")
    media_name = msg.get("media_name")
    extra = msg.get("extra") or {}
    if text:
        if mtype == "quote" and extra.get("refer_content"):
            return f"{text} (引用 {extra.get('refer_displayname', '')}: {extra['refer_content']})"
        return str(text)
    if mtype == "file":
        sz = format_bytes(msg.get("media_size_bytes") or extra.get("size_bytes"))
        return f"[文件] {media_name or '未命名'}" + (f" ({sz})" if sz else "")
    if mtype == "image":
        return f"[图片] {media_name or ''}".strip()
    if mtype == "video":
        return f"[视频] {media_name or ''}".strip()
    if mtype == "voice":
        tr = msg.get("media_transcript")
        return f"[语音] {tr}" if tr else "[语音]"
    return f"[{mtype}]"


def export_markdown(bundle: ExportBundle, output_path: Path | str) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(f"# {bundle.title}\n\n")
        fh.write(f"- 账号: `{bundle.account_id}`\n")
        fh.write(f"- 会话: `{bundle.chat_id}`\n")
        fh.write(f"- 消息数: {bundle.total_messages}\n")
        if bundle.first_ts and bundle.last_ts:
            fh.write(
                f"- 时间范围: {format_ts(bundle.first_ts)} ~ {format_ts(bundle.last_ts)}\n"
            )
        fh.write("\n")

        last_day = ""
        for msg in bundle.iter_messages():
            ts = int(msg.get("timestamp") or 0)
            day = format_ts(ts, "%Y-%m-%d")
            if day and day != last_day:
                fh.write(f"## {day}\n\n")
                last_day = day
            time_str = format_ts(ts, "%H:%M:%S")
            sender = msg.get("sender_name") or "未知"
            body = _format_msg_text(msg)
            if msg.get("msg_type") in ("system", "recall"):
                fh.write(f"> *{time_str} — {body}*\n\n")
            else:
                fh.write(f"**{sender}** `{time_str}`\n\n{body}\n\n")
    return out


def export_txt(bundle: ExportBundle, output_path: Path | str) -> Path:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(f"=== {bundle.title} ({bundle.total_messages} 条消息) ===\n\n")
        for msg in bundle.iter_messages():
            ts_str = format_ts(int(msg.get("timestamp") or 0))
            sender = msg.get("sender_name") or "未知"
            body = _format_msg_text(msg)
            fh.write(f"[{ts_str}] {sender}: {body}\n")
    return out


def export_csv(bundle: ExportBundle, output_path: Path | str) -> Path:
    """Write Excel-friendly CSV encoded with UTF-8 BOM (``utf-8-sig``)."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "timestamp",
                "datetime",
                "sender",
                "is_self",
                "msg_type",
                "text",
                "media_name",
                "media_sha256",
                "media_status",
            ]
        )
        for msg in bundle.iter_messages():
            ts = int(msg.get("timestamp") or 0)
            writer.writerow(
                [
                    ts,
                    format_ts(ts),
                    msg.get("sender_name") or "",
                    "1" if msg.get("is_self") else "0",
                    msg.get("msg_type") or "",
                    _format_msg_text(msg),
                    msg.get("media_name") or "",
                    msg.get("media_sha256") or "",
                    msg.get("media_status") or "none",
                ]
            )
    return out
