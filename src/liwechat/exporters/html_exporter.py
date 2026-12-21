"""Responsive WeChat-style HTML exporter (single-file base64 or ZIP bundle with assets/)."""

from __future__ import annotations

import base64
import html
import mimetypes
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any, TextIO

from ..vault.media_cas import MediaCAS
from .common import ExportBundle, format_bytes, format_ts, safe_filename

_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body {
  margin: 0; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif;
  background: #f2f3f5; color: #1f2329;
}
.header {
  position: sticky; top: 0; z-index: 10; background: #fff; border-bottom: 1px solid #e5e6eb;
  padding: 14px 20px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
}
.header h1 { margin: 0; font-size: 18px; }
.meta { font-size: 12px; color: #646a73; margin-top: 2px; }
#filter {
  width: 240px; padding: 7px 12px; border: 1px solid #d0d3d6; border-radius: 8px;
  font-size: 13px; outline: none;
}
#filter:focus { border-color: #07c160; }
.timeline { max-width: 860px; margin: 0 auto; padding: 20px 16px 60px; }
.date-divider {
  text-align: center; margin: 22px 0 12px; font-size: 12px; color: #8f959e;
}
.date-divider span {
  background: #e5e6eb; padding: 3px 10px; border-radius: 999px;
}
.msg { display: flex; margin: 10px 0; gap: 10px; align-items: flex-start; }
.msg.self { flex-direction: row-reverse; }
.msg.system { justify-content: center; }
.sys-pill { font-size: 12px; color: #646a73; background: #e8eaed; padding: 4px 12px; border-radius: 6px; }
.avatar {
  width: 36px; height: 36px; border-radius: 6px; background: #d8e5f7; color: #2b4c7e;
  display: flex; align-items: center; justify-content: center; font-weight: 600; font-size: 14px; flex-shrink: 0;
}
.msg.self .avatar { background: #07c160; color: #fff; }
.bubble-wrap { max-width: 72%; display: flex; flex-direction: column; }
.msg.self .bubble-wrap { align-items: flex-end; }
.sender { font-size: 11px; color: #8f959e; margin: 0 0 3px 2px; }
.bubble {
  background: #fff; padding: 9px 13px; border-radius: 10px; font-size: 14px; line-height: 1.55;
  box-shadow: 0 1px 2px rgba(0,0,0,0.05); word-break: break-word; white-space: pre-wrap;
}
.msg.self .bubble { background: #95ec69; color: #111; }
.time { font-size: 10px; color: #a3a9b3; margin-top: 3px; }
.bubble img {
  max-width: 280px; max-height: 360px; border-radius: 6px; display: block; cursor: zoom-in;
}
.bubble video { max-width: 320px; border-radius: 6px; display: block; }
.bubble audio { max-width: 260px; display: block; }
.card {
  display: flex; align-items: center; gap: 10px; min-width: 220px;
  text-decoration: none; color: inherit; background: rgba(255,255,255,0.85);
  border: 1px solid #e5e6eb; border-radius: 8px; padding: 9px 12px;
}
.card-icon {
  width: 36px; height: 36px; border-radius: 8px; background: #eef4ff; color: #2f6bff;
  display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 11px; flex-shrink: 0;
}
.card-title { font-weight: 600; font-size: 13px; }
.card-sub { font-size: 11px; color: #646a73; margin-top: 2px; }
.transcript { font-size: 12px; color: #4e5969; margin-top: 6px; padding-top: 6px; border-top: 1px dashed #d0d3d6; }
.quote {
  margin-top: 6px; font-size: 12px; color: #646a73; border-left: 3px solid #c9cdd4; padding-left: 8px;
}
.missing { font-size: 12px; color: #8f959e; font-style: italic; }
#lightbox {
  position: fixed; inset: 0; background: rgba(0,0,0,0.85); display: none;
  align-items: center; justify-content: center; z-index: 100; cursor: zoom-out;
}
#lightbox img { max-width: 92vw; max-height: 92vh; border-radius: 6px; }
"""

_JS = """
const filterEl = document.getElementById('filter');
const msgs = Array.from(document.querySelectorAll('.msg'));
filterEl.addEventListener('input', () => {
  const q = filterEl.value.trim().toLowerCase();
  for (const el of msgs) {
    el.style.display = !q || el.innerText.toLowerCase().includes(q) ? '' : 'none';
  }
});
const lb = document.getElementById('lightbox');
const lbImg = lb.querySelector('img');
document.addEventListener('click', (e) => {
  if (e.target.matches('.bubble img')) {
    lbImg.src = e.target.src;
    lb.style.display = 'flex';
  }
});
lb.addEventListener('click', () => { lb.style.display = 'none'; lbImg.src = ''; });
"""


def _resolve_displayable_media(
    bundle: ExportBundle,
    cas: MediaCAS | None,
    msg: dict[str, Any],
) -> tuple[Path | None, str | None, str | None]:
    rel = msg.get("media_rel_path")
    if not rel or not bundle.vault_dir:
        return None, None, None
    sha = str(msg.get("media_sha256") or "")
    ext = msg.get("media_ext")
    if cas is not None and sha:
        p, ov_mime, ov_ext = cas.get_displayable_file(sha, rel, ext)
        return (p if p.is_file() else None), ov_mime, ov_ext
    p = bundle.vault_dir / rel
    return (p if p.is_file() else None), None, None


def _media_href(
    bundle: ExportBundle,
    cas: MediaCAS | None,
    msg: dict[str, Any],
    self_contained: bool,
    assets_collector: dict[str, Path] | None,
    inline_state: dict[str, Any] | None = None,
) -> tuple[str | None, str, str | None]:
    """Return ``(href, mime, skip_reason)`` for a message's media asset."""
    p, ov_mime, ov_ext = _resolve_displayable_media(bundle, cas, msg)
    if p is None:
        return None, "", "missing"
    mime = (
        ov_mime
        or msg.get("media_mime_type")
        or mimetypes.guess_type(p.name)[0]
        or "application/octet-stream"
    )
    size = p.stat().st_size

    if self_contained:
        if size > bundle.inline_limit_bytes:
            return None, mime, "file_limit"
        if inline_state is not None:
            used = int(inline_state["used"])
            if used + size > bundle.max_inline_total_bytes:
                inline_state["cap_hit"] = True
                return None, mime, "total_limit"
            inline_state["used"] = used + size
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}", mime, None

    sha = str(msg.get("media_sha256") or "asset")
    ext = (ov_ext or str(msg.get("media_ext") or p.suffix or "bin")).lstrip(".") or "bin"
    raw_name = msg.get("media_name") or msg.get("media_original_name") or f"{sha[:12]}.{ext}"
    if ov_ext and not str(raw_name).lower().endswith(ov_ext.lower()):
        raw_name = f"{Path(str(raw_name)).stem}{ov_ext}"
    asset_file = f"{sha[:16]}_{safe_filename(str(raw_name), fallback=f'file.{ext}')}"
    if assets_collector is not None:
        assets_collector[asset_file] = p
    return f"assets/{asset_file}", mime, None


def _write_html(
    bundle: ExportBundle,
    fh: TextIO,
    self_contained: bool,
    assets_collector: dict[str, Path] | None = None,
) -> None:
    esc_title = html.escape(bundle.title)
    date_range = ""
    if bundle.first_ts and bundle.last_ts:
        date_range = f"{format_ts(bundle.first_ts, '%Y-%m-%d')} ~ {format_ts(bundle.last_ts, '%Y-%m-%d')}"
    meta_line = f"{bundle.total_messages} 条消息" + (f" · {date_range}" if date_range else "")
    cas = MediaCAS(bundle.vault_dir) if bundle.vault_dir else None
    inline_state: dict[str, Any] = {"used": 0, "cap_hit": False}

    fh.write(
        "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{esc_title} — liwechat 导出</title>"
        f"<style>{_CSS}</style></head><body>"
        f"<header class='header'><div><h1>{esc_title}</h1><div class='meta'>{html.escape(meta_line)}</div></div>"
        "<input id='filter' type='search' placeholder='搜索消息或文件名...'></header>"
        "<main class='timeline'>"
    )

    last_date = ""
    for msg in bundle.iter_messages():
        ts = int(msg.get("timestamp") or 0)
        day = format_ts(ts, "%Y-%m-%d")
        if day and day != last_date:
            fh.write(f"<div class='date-divider'><span>{html.escape(day)}</span></div>")
            last_date = day

        mtype = str(msg.get("msg_type") or "text")
        if mtype in ("system", "recall"):
            body = html.escape(str(msg.get("text_content") or "[系统消息]"))
            fh.write(f"<div class='msg system'><div class='sys-pill'>{body}</div></div>")
            continue

        is_self = bool(msg.get("is_self"))
        sender_name = str(msg.get("sender_name") or ("我" if is_self else bundle.title))
        avatar_char = html.escape(sender_name[:1].upper() or "?")
        extra = msg.get("extra") or {}

        bubble_html = ""
        if mtype == "image":
            href, _, reason = _media_href(
                bundle, cas, msg, self_contained, assets_collector, inline_state
            )
            if href:
                alt = html.escape(str(msg.get("media_name") or "图片"))
                bubble_html = f"<img src='{href}' alt='{alt}' loading='lazy'>"
            elif reason == "total_limit":
                bubble_html = "<div class='missing'>[超过单文件内嵌总上限，建议使用 HTML ZIP 导出]</div>"
            else:
                bubble_html = "<div class='missing'>[图片未下载或超过内嵌上限]</div>"
        elif mtype == "video":
            href, mime, reason = _media_href(
                bundle, cas, msg, self_contained, assets_collector, inline_state
            )
            if href:
                bubble_html = f"<video controls preload='metadata' src='{href}' type='{html.escape(mime)}'></video>"
            elif reason == "total_limit":
                vname = html.escape(str(msg.get("media_name") or "视频"))
                bubble_html = f"<div class='missing'>[视频: {vname} — 超过单文件内嵌总上限，建议使用 HTML ZIP 导出]</div>"
            else:
                vname = html.escape(str(msg.get("media_name") or "视频"))
                bubble_html = f"<div class='missing'>[视频: {vname} — 未内嵌/未下载]</div>"
        elif mtype == "voice":
            href, _, reason = _media_href(
                bundle, cas, msg, self_contained, assets_collector, inline_state
            )
            if href:
                bubble_html = f"<audio controls src='{href}'></audio>"
            elif reason == "total_limit":
                bubble_html = "<div class='missing'>[语音超过单文件内嵌总上限，建议使用 HTML ZIP 导出]</div>"
            else:
                bubble_html = "<div class='missing'>[语音消息]</div>"
            tr = msg.get("media_transcript")
            if tr:
                bubble_html += f"<div class='transcript'>{html.escape(str(tr))}</div>"
        elif mtype == "file":
            fname = str(msg.get("media_name") or msg.get("text_content") or "附件")
            ext_label = str(msg.get("media_ext") or extra.get("fileext") or "FILE").upper()[:4]
            fsize = format_bytes(msg.get("media_size_bytes") or extra.get("size_bytes"))
            href, _, reason = _media_href(
                bundle, cas, msg, self_contained, assets_collector, inline_state
            )
            sub_default = (
                "超过单文件内嵌上限，请用 HTML ZIP 导出"
                if reason == "total_limit"
                else ("可下载" if href else "文件未下载")
            )
            sub = html.escape(fsize or sub_default)
            if href:
                bubble_html = (
                    f"<a class='card' href='{href}' download='{html.escape(fname)}'>"
                    f"<div class='card-icon'>{html.escape(ext_label)}</div>"
                    f"<div><div class='card-title'>{html.escape(fname)}</div>"
                    f"<div class='card-sub'>{sub}</div></div></a>"
                )
            else:
                bubble_html = (
                    f"<div class='card'><div class='card-icon'>{html.escape(ext_label)}</div>"
                    f"<div><div class='card-title'>{html.escape(fname)}</div>"
                    f"<div class='card-sub'>{sub}</div></div></div>"
                )
        elif mtype == "link":
            title_t = html.escape(str(extra.get("title") or msg.get("text_content") or "链接"))
            des_t = html.escape(str(extra.get("des") or ""))
            url_t = str(extra.get("url") or "")
            safe_url = html.escape(url_t) if url_t.startswith(("http://", "https://")) else ""
            inner = (
                f"<div class='card-icon'>URL</div><div><div class='card-title'>{title_t}</div>"
                + (f"<div class='card-sub'>{des_t}</div>" if des_t else "")
                + "</div>"
            )
            bubble_html = (
                f"<a class='card' href='{safe_url}' target='_blank' rel='noopener noreferrer'>{inner}</a>"
                if safe_url
                else f"<div class='card'>{inner}</div>"
            )
        elif mtype in ("transfer", "redpacket"):
            label = "转账" if mtype == "transfer" else "红包"
            amt = html.escape(str(extra.get("amount") or msg.get("text_content") or ""))
            bubble_html = (
                f"<div class='card'><div class='card-icon' style='background:#fff3e0;color:#d46b08'>{label}</div>"
                f"<div><div class='card-title'>{amt}</div><div class='card-sub'>{label}消息</div></div></div>"
            )
        else:
            bubble_html = html.escape(str(msg.get("text_content") or f"[{mtype}]"))
            refer_text = extra.get("refer_content")
            if refer_text:
                ref_name = html.escape(str(extra.get("refer_displayname") or ""))
                prefix = f"{ref_name}: " if ref_name else ""
                bubble_html += f"<div class='quote'>{prefix}{html.escape(str(refer_text))}</div>"

        cls = "msg self" if is_self else "msg"
        time_str = html.escape(format_ts(ts, "%H:%M"))
        sender_html = f"<div class='sender'>{html.escape(sender_name)}</div>" if (bundle.is_group and not is_self) else ""
        fh.write(
            f"<div class='{cls}'><div class='avatar'>{avatar_char}</div>"
            f"<div class='bubble-wrap'>{sender_html}<div class='bubble'>{bubble_html}</div>"
            f"<div class='time'>{time_str}</div></div></div>"
        )

    if inline_state.get("cap_hit"):
        limit_mb = bundle.max_inline_total_bytes // (1024 * 1024)
        fh.write(
            "<div class='msg system'><div class='sys-pill'>"
            f"提示：本会话媒体总大小超过单文件内嵌上限（{limit_mb} MB），"
            "超出部分未内嵌；建议使用「HTML 离线压缩包 (html-zip)」导出全部媒体。"
            "</div></div>"
        )
    fh.write(f"</main><div id='lightbox'><img alt='preview'></div><script>{_JS}</script></body></html>")


def export_html(bundle: ExportBundle, output_path: Path | str, self_contained: bool = True) -> Path:
    """Write a standalone HTML transcript streamed directly to disk."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        _write_html(bundle, fh, self_contained=self_contained)
    return out


def export_html_zip(bundle: ExportBundle, output_zip: Path | str) -> Path:
    """Write an offline ``index.html`` + ``assets/`` bundle into a ZIP archive via streaming temp file."""
    out = Path(output_zip)
    out.parent.mkdir(parents=True, exist_ok=True)
    assets: dict[str, Path] = {}
    fd, tmp_html = tempfile.mkstemp(prefix=".liwechat-html-", suffix=".html", dir=out.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            _write_html(bundle, fh, self_contained=False, assets_collector=assets)
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(tmp_html, arcname="index.html")
            for asset_name, src_path in assets.items():
                if src_path.is_file():
                    zf.write(src_path, arcname=f"assets/{asset_name}")
    finally:
        if os.path.exists(tmp_html):
            os.unlink(tmp_html)
    return out
