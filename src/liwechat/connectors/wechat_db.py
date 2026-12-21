"""WeChat v4/v3 SQLCipher DB decryptor and incremental Vault importer."""

from __future__ import annotations

import collections
import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import zstandard as zstd

from ..sqlite_util import sqlite_ro_uri
from ..media.image_dat import decode_to_displayable, derive_v4_image_key
from ..media.voice import decode_silk_to_wav
from ..platform import AccountLayout, PlatformAdapter, get_platform_adapter
from ..vault import ContactInput, MessageInput, VaultStore

SQLITE_MAGIC = b"SQLite format 3\x00"
WCDB_CT_ZSTD = 4

BASE_MSG_TYPES: dict[int, str] = {
    1: "text",
    3: "image",
    34: "voice",
    42: "card",
    43: "video",
    47: "sticker",
    48: "location",
    49: "app",
    50: "voip",
    10000: "system",
    10002: "recall",
}

APPMSG_SUBTYPES: dict[int, str] = {
    1: "text",
    3: "music",
    5: "link",
    6: "file",
    8: "sticker",
    17: "location_share",
    19: "forward",
    33: "miniprogram",
    36: "miniprogram",
    44: "miniprogram",
    51: "channel",
    57: "quote",
    63: "channel_live",
    2000: "transfer",
    2001: "redpacket",
}


class DecryptionError(RuntimeError):
    """Raised when a SQLCipher database cannot be decrypted."""


def load_keys_file(path: Path | str) -> dict[str, str]:
    """Load a ``keys.json`` map (``{salt_hex_or_"*": key_hex}``)."""
    p = Path(path).expanduser().resolve()
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {p}")
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def _is_plaintext_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def _read_salt_hex(path: Path) -> str:
    with open(path, "rb") as fh:
        return fh.read(16).hex().lower()


def _pick_columns(existing: set[str], candidates: list[str]) -> str | None:
    lower_map = {c.lower(): c for c in existing}
    for cand in candidates:
        if cand in existing:
            return cand
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def decrypt_sqlcipher_db(
    src_db: Path,
    dst_db: Path,
    keys: dict[str, str],
    version: str = "v4",
    adapter: PlatformAdapter | None = None,
) -> Path:
    """Copy ``src_db`` to a temporary snapshot and decrypt into ``dst_db``.

    If ``src_db`` is already a plaintext SQLite database, copies it directly.
    Never modifies ``src_db`` or its WAL/SHM companions.
    """
    plat = adapter or get_platform_adapter()
    dst_db.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="liwechat-snap-") as snap_dir:
        snap_path = Path(snap_dir) / src_db.name
        plat.clone_file(src_db, snap_path)
        for suffix in ("-wal", "-shm"):
            side = Path(str(src_db) + suffix)
            if side.is_file():
                plat.clone_file(side, Path(str(snap_path) + suffix))

        if _is_plaintext_sqlite(snap_path):
            shutil.copy2(snap_path, dst_db)
            return dst_db

        salt = _read_salt_hex(snap_path)
        salt_bytes = bytes.fromhex(salt)

        candidates: list[str] = []

        def _add_candidate(hex_expr: str) -> None:
            if hex_expr not in candidates:
                candidates.append(hex_expr)

        def _add_key_variants(raw_hex: str) -> None:
            clean = raw_hex.strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", clean):
                return
            _add_candidate(f"{clean}{salt}")
            _add_candidate(clean)
            try:
                dk = hashlib.pbkdf2_hmac(
                    "sha512", bytes.fromhex(clean), salt_bytes, 256000, dklen=32
                ).hex()
                _add_candidate(f"{dk}{salt}")
                _add_candidate(dk)
            except Exception:
                pass

        if salt in keys:
            _add_key_variants(keys[salt])
        if "_master_pw" in keys:
            mpw = keys["_master_pw"].strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", mpw):
                dk = hashlib.pbkdf2_hmac(
                    "sha512", bytes.fromhex(mpw), salt_bytes, 256000, dklen=32
                ).hex()
                _add_candidate(f"{dk}{salt}")
                _add_candidate(dk)
                _add_candidate(f"{mpw}{salt}")
                _add_candidate(mpw)
        if "*" in keys:
            _add_key_variants(keys["*"])

        if not candidates:
            raise DecryptionError(
                f"No decryption key found for {src_db.name} (salt={salt}). "
                "Provide a matching keys.json entry or _master_pw."
            )

        try:
            from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-not-found]
        except ImportError as exc:
            raise DecryptionError(
                "sqlcipher3 is not installed. Run `uv sync` to enable SQLCipher decryption."
            ) from exc

        if dst_db.exists():
            dst_db.unlink()

        last_err: Exception | None = None
        unlocked = False
        for key_expr in candidates:
            conn = sqlcipher.connect(str(snap_path))
            try:
                conn.execute(f"PRAGMA key = \"x'{key_expr}'\";")
                if version == "v4":
                    conn.execute("PRAGMA cipher_page_size = 4096;")
                    conn.execute("PRAGMA kdf_iter = 256000;")
                    conn.execute("PRAGMA cipher_hmac_algorithm = HMAC_SHA512;")
                    conn.execute("PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;")
                else:
                    conn.execute("PRAGMA cipher_compatibility = 3;")
                conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
                escaped = str(dst_db).replace("'", "''")
                conn.execute(f"ATTACH DATABASE '{escaped}' AS plaintext KEY '';")
                conn.execute("SELECT sqlcipher_export('plaintext');")
                conn.execute("DETACH DATABASE plaintext;")
                unlocked = True
                break
            except Exception as exc:
                last_err = exc
                if dst_db.exists():
                    dst_db.unlink()
            finally:
                conn.close()

        if not unlocked:
            raise DecryptionError(f"Failed to decrypt {src_db.name}: {last_err}")

    return dst_db


def _decompress_zstd(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    data = bytes(raw)
    try:
        dctx = zstd.ZstdDecompressor()
        out = dctx.decompress(data, max_output_size=8 * 1024 * 1024)
        return out.decode("utf-8", errors="replace")
    except Exception:
        return data.decode("utf-8", errors="replace")


def _decode_content(raw: Any, ct_flag: Any) -> str:
    if raw is None:
        return ""
    if ct_flag == WCDB_CT_ZSTD or (isinstance(raw, (bytes, bytearray)) and raw[:4] == b"\x28\xb5\x2f\xfd"):
        return _decompress_zstd(raw)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace")
    return str(raw)


def _strip_group_prefix(content: str, is_group: bool) -> tuple[str | None, str]:
    """Strip leading ``<wxid>:\\n`` sender prefix in group messages when present."""
    if is_group and ":\n" in content:
        first, rest = content.split(":\n", 1)
        if first and len(first) <= 64 and " " not in first and "<" not in first:
            return first, rest
    return None, content


def _parse_xml_root(xml_text: str) -> ET.Element | None:
    idx = xml_text.find("<")
    if idx < 0:
        return None
    try:
        return ET.fromstring(xml_text[idx:].strip())
    except ET.ParseError:
        return None


def _parse_appmsg(xml_text: str) -> tuple[str, str | None, dict[str, Any]]:
    root = _parse_xml_root(xml_text)
    if root is None:
        return "app", xml_text or None, {}
    appmsg = root.find(".//appmsg") if root.tag != "appmsg" else root
    if appmsg is None:
        return "app", xml_text or None, {}

    try:
        subtype_code = int((appmsg.findtext("type") or "0").strip())
    except ValueError:
        subtype_code = 0
    kind = APPMSG_SUBTYPES.get(subtype_code, "app")

    title = (appmsg.findtext("title") or "").strip() or None
    des = (appmsg.findtext("des") or "").strip() or None
    url = (appmsg.findtext("url") or "").strip() or None
    fileext = (appmsg.findtext("appattach/fileext") or "").strip() or None
    totallen = (appmsg.findtext("appattach/totallen") or "").strip() or None
    md5 = (appmsg.findtext("md5") or appmsg.findtext("appattach/md5") or "").strip() or None
    feedesc = (appmsg.findtext("wcpayinfo/feedesc") or "").strip() or None

    extra: dict[str, Any] = {}
    if subtype_code:
        extra["appmsg_type"] = subtype_code
    if title:
        extra["title"] = title
    if des:
        extra["des"] = des
    if url:
        extra["url"] = url
    if fileext:
        extra["fileext"] = fileext
    if totallen and totallen.isdigit():
        extra["size_bytes"] = int(totallen)
    if md5:
        extra["md5"] = md5.lower()
    if feedesc:
        extra["amount"] = feedesc

    refer = appmsg.find("refermsg")
    if refer is not None:
        extra["refer_displayname"] = (refer.findtext("displayname") or "").strip()
        extra["refer_content"] = (refer.findtext("content") or "").strip()

    if kind == "file":
        return kind, title, extra
    if kind == "transfer":
        return kind, f"[转账] {feedesc or ''}".strip(), extra
    if kind == "redpacket":
        return kind, f"[红包] {title or des or ''}".strip(), extra
    if kind == "link":
        return kind, title or des or url, extra
    if kind == "quote":
        return kind, title or des, extra
    return kind, title or des, extra


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_xml_tags(text: str) -> str:
    cleaned = _HTML_TAG_RE.sub("", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _parse_location_xml(xml_text: str) -> tuple[str, str | None, dict[str, Any]]:
    root = _parse_xml_root(xml_text)
    if root is None:
        return "location", "[位置]", {}
    loc = root.find(".//location") if root.tag != "location" else root
    if loc is None:
        return "location", "[位置]", {}
    poiname = (loc.attrib.get("poiname") or "").strip() or None
    label = (loc.attrib.get("label") or "").strip() or None
    lat = (loc.attrib.get("x") or "").strip() or None
    lng = (loc.attrib.get("y") or "").strip() or None
    extra: dict[str, Any] = {}
    if lat:
        extra["lat"] = lat
    if lng:
        extra["lng"] = lng
    if label:
        extra["label"] = label
    if poiname:
        extra["poiname"] = poiname
    display = poiname or label
    return "location", (f"[位置] {display}" if display else "[位置]"), extra


def _parse_sticker_xml(xml_text: str) -> tuple[str, str | None, dict[str, Any]]:
    root = _parse_xml_root(xml_text)
    if root is None:
        return "sticker", "[表情]", {}
    emoji = root.find(".//emoji") if root.tag != "emoji" else root
    if emoji is None:
        return "sticker", "[表情]", {}
    md5 = (emoji.attrib.get("md5") or "").strip() or None
    cdnurl = (emoji.attrib.get("cdnurl") or "").strip() or None
    productid = (emoji.attrib.get("productid") or "").strip() or None
    desc = (emoji.attrib.get("desc") or emoji.attrib.get("name") or "").strip() or None
    extra: dict[str, Any] = {}
    if md5:
        extra["md5"] = md5.lower()
    if cdnurl:
        extra["cdnurl"] = cdnurl
    if productid:
        extra["productid"] = productid
    if desc:
        extra["desc"] = desc
    return "sticker", (f"[表情] {desc}" if desc else "[表情]"), extra


def _parse_card_xml(xml_text: str) -> tuple[str, str | None, dict[str, Any]]:
    root = _parse_xml_root(xml_text)
    if root is None:
        return "card", "[名片]", {}
    card_el = root.find(".//msg") if root.tag != "msg" else root
    if card_el is None:
        card_el = root
    username = (card_el.attrib.get("username") or "").strip() or None
    nickname = (card_el.attrib.get("nickname") or "").strip() or None
    alias = (card_el.attrib.get("alias") or "").strip() or None
    extra: dict[str, Any] = {}
    if username:
        extra["username"] = username
    if nickname:
        extra["nickname"] = nickname
    if alias:
        extra["alias"] = alias
    display = nickname or alias or username
    return "card", (f"[名片] {display}" if display else "[名片]"), extra


def _parse_voip_xml(xml_text: str) -> tuple[str, str | None, dict[str, Any]]:
    root = _parse_xml_root(xml_text)
    extra: dict[str, Any] = {}
    if root is not None:
        status_text = (root.findtext(".//msg") or "").strip()
        if status_text:
            extra["detail"] = status_text
    detail = extra.get("detail")
    return "voip", (f"[音视频通话] {detail}" if detail and "<" not in detail else "[音视频通话]"), extra


def _parse_system_or_recall_xml(msg_type: str, xml_text: str) -> tuple[str, str | None, dict[str, Any]]:
    fallback = "[撤回了一条消息]" if msg_type == "recall" else "[系统消息]"
    if not xml_text:
        return msg_type, fallback, {}
    if "<" not in xml_text:
        return msg_type, xml_text.strip() or fallback, {}

    # Prefer explicit <revokemsg><replacemsg> text for recall messages.
    if "revokemsg" in xml_text or "replacemsg" in xml_text:
        root = _parse_xml_root(xml_text)
        if root is not None:
            rep = (root.findtext(".//replacemsg") or "").strip()
            if rep:
                return msg_type, _strip_xml_tags(rep) or fallback, {"recall": True}
        m = re.search(r"<replacemsg>\s*(?:<!\[CDATA\[(.*?)\]\]>|(.*?))\s*</replacemsg>", xml_text, re.S)
        if m:
            rep = (m.group(1) or m.group(2) or "").strip()
            if rep:
                return msg_type, _strip_xml_tags(rep) or fallback, {"recall": True}

    # Handle <sysmsgtemplate> by preferring <plain> or <template> nodes when present.
    if "sysmsgtemplate" in xml_text:
        root = _parse_xml_root(xml_text)
        if root is not None:
            tpl = (root.findtext(".//template") or "").strip()
            if tpl:
                # Replace simple $key$ placeholders with matching <link><plain> text if present.
                link_texts: dict[str, str] = {}
                for lk in root.findall(".//link"):
                    lname = (lk.attrib.get("name") or "").strip()
                    ltext = (lk.findtext("plain") or lk.findtext("title") or "").strip()
                    if lname and ltext:
                        link_texts[lname] = ltext
                if link_texts:
                    def _sub_link(match: re.Match[str]) -> str:
                        return link_texts.get(match.group(1), "")
                    tpl = re.sub(r"\$([^$]+)\$", _sub_link, tpl)
                else:
                    tpl = re.sub(r"\$[^$]+\$", "", tpl)
                cleaned = _strip_xml_tags(tpl)
                if cleaned:
                    return msg_type, cleaned, {}

    cleaned = _strip_xml_tags(xml_text)
    return msg_type, cleaned or fallback, {}


def parse_wechat_xml_message(msg_type: str, content: str) -> tuple[str, str | None, dict[str, Any]]:
    """Parse structured XML payloads for WeChat message types into clean text & metadata."""
    if msg_type == "app":
        return _parse_appmsg(content)
    if msg_type == "location":
        return _parse_location_xml(content)
    if msg_type == "sticker":
        return _parse_sticker_xml(content)
    if msg_type == "card":
        return _parse_card_xml(content)
    if msg_type == "voip":
        return _parse_voip_xml(content)
    if msg_type in ("recall", "system"):
        return _parse_system_or_recall_xml(msg_type, content)
    return msg_type, content, {}


def _extract_image_md5(xml_text: str) -> str | None:
    root = _parse_xml_root(xml_text)
    if root is None:
        return None
    img = root.find(".//img") if root.tag != "img" else root
    if img is None:
        return None
    md5 = img.attrib.get("md5") or img.attrib.get("cdnbigimgurl") or ""
    if re.fullmatch(r"[0-9a-fA-F]{32}", md5):
        return md5.lower()
    return None


def _index_attach_images(media_root: Path | None, chat_id: str) -> tuple[dict[str, Path], dict[str, list[Path]]]:
    """Return ``(by_stem_md5, by_month_sorted)`` for a chat's ``.dat`` images."""
    by_md5: dict[str, Path] = {}
    by_month: dict[str, list[tuple[float, Path]]] = collections.defaultdict(list)
    if not media_root:
        return by_md5, {}
    chat_hash = hashlib.md5(chat_id.encode("utf-8")).hexdigest()
    attach_dir = media_root / "attach" / chat_hash
    if not attach_dir.is_dir():
        return by_md5, {}

    for pat in (attach_dir / "*" / "Img" / "*.dat", attach_dir / "Img" / "*.dat"):
        for raw_p in glob.glob(str(pat)):
            p = Path(raw_p)
            name = p.name
            if "_t." in name or "_h." in name:
                continue
            stem = p.stem.lower()
            by_md5[stem] = p
            month = p.parent.parent.name if p.parent.parent != attach_dir else ""
            try:
                mtime = p.stat().st_mtime
            except OSError:
                mtime = 0.0
            by_month[month].append((mtime, p))

    sorted_by_month = {m: [p for _, p in sorted(items, key=lambda x: (x[0], x[1].name))] for m, items in by_month.items()}
    return by_md5, sorted_by_month


def _index_files(media_root: Path | None) -> dict[str, list[Path]]:
    """Index files under ``<media_root>/file/`` by lowercase filename."""
    index: dict[str, list[Path]] = collections.defaultdict(list)
    if not media_root:
        return index
    file_dir = media_root / "file"
    if not file_dir.is_dir():
        return index
    for dp, _, fns in os.walk(file_dir):
        for fn in fns:
            p = Path(dp) / fn
            index[fn.lower()].append(p)
    return index


def _index_videos(media_root: Path | None) -> dict[str, Path]:
    """Index mp4 videos under ``<media_root>/video/`` by lowercase stem."""
    index: dict[str, Path] = {}
    if not media_root:
        return index
    video_dir = media_root / "video"
    if not video_dir.is_dir():
        return index
    for dp, _, fns in os.walk(video_dir):
        for fn in fns:
            p = Path(dp) / fn
            if p.suffix.lower() == ".mp4":
                index[p.stem.lower()] = p
    return index


def _image_dimensions(img_bytes: bytes) -> tuple[int | None, int | None]:
    try:
        import warnings
        from io import BytesIO
        from PIL import Image

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(BytesIO(img_bytes)) as im:
                return im.width, im.height
    except Exception:
        return None, None


class WeChatV4Importer:
    """Decrypts a WeChat 4.x local account snapshot and syncs incrementally into a Vault."""

    def __init__(
        self,
        layout: AccountLayout,
        vault: VaultStore,
        keys: dict[str, str] | None = None,
        adapter: PlatformAdapter | None = None,
    ) -> None:
        self.layout = layout
        self.vault = vault
        self.keys = dict(keys or {})
        self.adapter = adapter or get_platform_adapter()

        # Resolve image V2 key from keys.json hints or offline derivation.
        self.image_aes: str | None = self.keys.get("_image_aes")
        xor_raw = self.keys.get("_image_xor")
        self.image_xor: int | None = int(xor_raw) if xor_raw is not None and str(xor_raw).isdigit() else None
        if not self.image_aes and layout.is_v4:
            derived_key, derived_xor = derive_v4_image_key(layout.account_dir)
            if derived_key:
                self.image_aes = derived_key
                self.image_xor = derived_xor

    def sync(self) -> dict[str, Any]:
        """Run an incremental sync inside a tracked Vault ``backup_run``."""
        run_id = self.vault.begin_backup_run(
            source_type=f"wechat_{self.layout.version}_live",
            account_id=self.layout.account_id,
            source_path=str(self.layout.account_dir),
        )
        total_new_msgs = 0
        total_skipped_msgs = 0
        total_new_media = 0
        high_water_ts: int | None = None
        contacts_synced = 0

        try:
            self.vault.upsert_account(
                account_id=self.layout.account_id,
                platform=f"wechat_{self.layout.version}",
                wxid=self.layout.account_id,
            )

            file_index = _index_files(self.layout.media_root)
            video_index = _index_videos(self.layout.media_root)

            with tempfile.TemporaryDirectory(prefix="liwechat-dec-") as tmp:
                tmp_dir = Path(tmp)

                # 1. Contacts
                if self.layout.contact_db and self.layout.contact_db.is_file():
                    dec_contact = decrypt_sqlcipher_db(
                        self.layout.contact_db,
                        tmp_dir / "contact.db",
                        self.keys,
                        version=self.layout.version,
                        adapter=self.adapter,
                    )
                    contacts_synced = self._sync_contacts(dec_contact)

                # 2. Message shards
                for idx, src_msg_db in enumerate(self.layout.message_dbs):
                    dec_msg = decrypt_sqlcipher_db(
                        src_msg_db,
                        tmp_dir / f"message_{idx}.db",
                        self.keys,
                        version=self.layout.version,
                        adapter=self.adapter,
                    )
                    nm, sm, nmed, max_ts = self._sync_message_db(
                        dec_msg, run_id, file_index, video_index
                    )
                    total_new_msgs += nm
                    total_skipped_msgs += sm
                    total_new_media += nmed
                    if max_ts is not None:
                        high_water_ts = max_ts if high_water_ts is None else max(high_water_ts, max_ts)

            self.vault.finish_backup_run(
                run_id,
                status="ok",
                new_messages=total_new_msgs,
                skipped_messages=total_skipped_msgs,
                new_media=total_new_media,
                high_water_ts=high_water_ts,
                notes=f"contacts={contacts_synced}",
            )
            return {
                "run_id": run_id,
                "account_id": self.layout.account_id,
                "contacts_synced": contacts_synced,
                "new_messages": total_new_msgs,
                "skipped_messages": total_skipped_msgs,
                "new_media": total_new_media,
                "high_water_ts": high_water_ts,
            }
        except Exception as exc:
            self.vault.finish_backup_run(
                run_id,
                status="error",
                new_messages=total_new_msgs,
                skipped_messages=total_skipped_msgs,
                new_media=total_new_media,
                high_water_ts=high_water_ts,
                notes=str(exc),
            )
            raise

    def _sync_contacts(self, contact_db: Path) -> int:
        conn = sqlite3.connect(sqlite_ro_uri(contact_db), uri=True)
        conn.row_factory = sqlite3.Row
        contacts: list[ContactInput] = []
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for tname in ("contact", "stranger"):
                if tname not in tables:
                    continue
                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()}
                c_user = _pick_columns(cols, ["username"])
                if not c_user:
                    continue
                c_nick = _pick_columns(cols, ["nick_name", "nickname"])
                c_rem = _pick_columns(cols, ["remark"])
                c_alias = _pick_columns(cols, ["alias"])
                select_cols = [c_user]
                for c in (c_nick, c_rem, c_alias):
                    select_cols.append(c if c else "NULL")
                rows = conn.execute(
                    f'SELECT {", ".join(select_cols)} FROM "{tname}"'
                ).fetchall()
                for row in rows:
                    username = row[0]
                    if not username:
                        continue
                    contacts.append(
                        ContactInput(
                            username=str(username),
                            nickname=str(row[1]) if row[1] else None,
                            remark=str(row[2]) if row[2] else None,
                            alias=str(row[3]) if row[3] else None,
                            is_group=str(username).endswith("@chatroom"),
                        )
                    )
        finally:
            conn.close()
        return self.vault.upsert_contacts(self.layout.account_id, contacts)

    def _sync_message_db(
        self,
        msg_db: Path,
        run_id: int,
        file_index: dict[str, list[Path]],
        video_index: dict[str, Path],
    ) -> tuple[int, int, int, int | None]:
        conn = sqlite3.connect(sqlite_ro_uri(msg_db), uri=True)
        conn.row_factory = sqlite3.Row
        new_msgs = 0
        skipped_msgs = 0
        new_media = 0
        max_ts: int | None = None

        try:
            tables = [
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            ]
            # Build rowid -> username map from Name2Id.
            name_map: dict[int, str] = {}
            hash_to_username: dict[str, str] = {}
            if "Name2Id" in tables:
                ncols = {r[1] for r in conn.execute('PRAGMA table_info("Name2Id")').fetchall()}
                user_col = _pick_columns(ncols, ["user_name", "username"])
                if user_col:
                    for rid, uname in conn.execute(f'SELECT rowid, "{user_col}" FROM "Name2Id"').fetchall():
                        if uname:
                            u = str(uname)
                            name_map[int(rid)] = u
                            hash_to_username[hashlib.md5(u.encode("utf-8")).hexdigest().lower()] = u

            for tname in tables:
                if not tname.startswith("Msg_"):
                    continue
                md5_suffix = tname[4:].lower()
                chat_id = hash_to_username.get(md5_suffix, tname)
                is_group = chat_id.endswith("@chatroom")

                cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{tname}")').fetchall()}
                c_local = _pick_columns(cols, ["local_id"])
                c_svr = _pick_columns(cols, ["server_id"])
                c_ts = _pick_columns(cols, ["create_time"])
                c_content = _pick_columns(cols, ["message_content"])
                c_ct = _pick_columns(cols, ["WCDB_CT_message_content"])
                c_type = _pick_columns(cols, ["local_type"])
                c_sender = _pick_columns(cols, ["real_sender_id"])
                c_status = _pick_columns(cols, ["status"])
                if not (c_ts and c_content and c_type):
                    continue

                sql = (
                    f'SELECT {c_local or "NULL"}, {c_svr or "NULL"}, {c_ts}, '
                    f'{c_content}, {c_ct or "0"}, {c_type}, {c_sender or "NULL"}, {c_status or "NULL"} '
                    f'FROM "{tname}" ORDER BY {c_ts} ASC'
                )
                rows = conn.execute(sql).fetchall()
                if not rows:
                    continue

                img_by_md5, img_by_month = _index_attach_images(self.layout.media_root, chat_id)
                month_cursor: dict[str, int] = collections.defaultdict(int)
                parsed_messages: list[MessageInput] = []

                for r in rows:
                    local_id = int(r[0]) if r[0] is not None else None
                    server_id = str(r[1]) if r[1] is not None else None
                    ts = int(r[2] or 0)
                    if ts > 0:
                        max_ts = ts if max_ts is None else max(max_ts, ts)

                    raw_text = _decode_content(r[3], r[4])
                    base_type_code = int(r[5] or 0) & 0xFFFFFFFF
                    msg_type = BASE_MSG_TYPES.get(base_type_code, "unknown")
                    sender_id = name_map.get(int(r[6])) if r[6] is not None else None
                    is_self = bool(sender_id and sender_id == self.layout.account_id)

                    group_sender, content_body = _strip_group_prefix(raw_text, is_group)
                    if group_sender and not sender_id:
                        sender_id = group_sender

                    text_content: str | None = content_body
                    extra: dict[str, Any] = {}
                    media_sha256: str | None = None
                    media_name: str | None = None
                    media_status = "none"

                    if msg_type in ("app", "location", "sticker", "card", "voip", "recall", "system"):
                        msg_type, text_content, extra = parse_wechat_xml_message(msg_type, content_body)
                        if msg_type == "file" and extra.get("title"):
                            media_name = str(extra["title"])
                            candidates = file_index.get(media_name.lower(), [])
                            if candidates:
                                sha, is_new = self.vault.store_media_file(
                                    candidates[0],
                                    kind="file",
                                    ext=extra.get("fileext") or candidates[0].suffix.lstrip(".") or "bin",
                                    original_name=media_name,
                                )
                                media_sha256 = sha
                                media_status = "stored"
                                if is_new:
                                    new_media += 1
                            else:
                                media_status = "missing"
                    elif msg_type == "image":
                        text_content = None
                        dat_path: Path | None = None
                        img_md5 = _extract_image_md5(content_body)
                        if img_md5 and img_md5 in img_by_md5:
                            dat_path = img_by_md5[img_md5]
                            extra["match"] = "md5"
                        else:
                            month_key = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m") if ts > 0 else ""
                            bucket = img_by_month.get(month_key) or img_by_month.get("") or []
                            idx_in_month = month_cursor[month_key]
                            if idx_in_month < len(bucket):
                                dat_path = bucket[idx_in_month]
                                month_cursor[month_key] = idx_in_month + 1
                                extra["match"] = "month_order"
                        if dat_path and dat_path.is_file():
                            decoded = decode_to_displayable(
                                dat_path.read_bytes(),
                                aes_key=self.image_aes,
                                xor_byte=self.image_xor,
                            )
                            if decoded:
                                img_bytes, ext = decoded
                                w, h = _image_dimensions(img_bytes)
                                sha, is_new = self.vault.store_media_bytes(
                                    img_bytes,
                                    kind="image",
                                    ext=ext,
                                    original_name=f"{dat_path.stem}.{ext}",
                                    width=w,
                                    height=h,
                                )
                                media_sha256 = sha
                                media_name = f"{dat_path.stem}.{ext}"
                                media_status = "stored"
                                if is_new:
                                    new_media += 1
                            else:
                                media_status = "missing"
                        else:
                            media_status = "missing"
                    elif msg_type == "video":
                        text_content = None
                        root = _parse_xml_root(content_body)
                        v_md5 = None
                        if root is not None:
                            v_el = root.find(".//videomsg") if root.tag != "videomsg" else root
                            if v_el is not None:
                                v_md5 = (v_el.attrib.get("md5") or "").lower() or None
                        vp = video_index.get(v_md5) if v_md5 else None
                        if vp and vp.is_file():
                            sha, is_new = self.vault.store_media_file(
                                vp, kind="video", ext="mp4", original_name=vp.name
                            )
                            media_sha256 = sha
                            media_name = vp.name
                            media_status = "stored"
                            if is_new:
                                new_media += 1
                        else:
                            media_status = "missing"
                    elif msg_type == "voice":
                        text_content = None
                        # Voice blobs live in media_0.db or voice dirs; keep hook clean.
                        wav = decode_silk_to_wav(r[3]) if isinstance(r[3], (bytes, bytearray)) and r[3][:6] in (b"\x02#!SIL", b"#!SILK") else None
                        if wav:
                            sha, is_new = self.vault.store_media_bytes(
                                wav, kind="voice", ext="wav", original_name=f"voice_{local_id or ts}.wav"
                            )
                            media_sha256 = sha
                            media_status = "stored"
                            if is_new:
                                new_media += 1
                        else:
                            media_status = "missing"

                    parsed_messages.append(
                        MessageInput(
                            timestamp=ts,
                            msg_type=msg_type,
                            sender_id=sender_id,
                            is_self=is_self,
                            server_id=server_id,
                            local_id=local_id,
                            text_content=text_content,
                            extra_json=json.dumps(extra, ensure_ascii=False) if extra else None,
                            media_sha256=media_sha256,
                            media_name=media_name,
                            media_status=media_status,
                        )
                    )

                ins, skp = self.vault.ingest_messages(
                    self.layout.account_id, chat_id, parsed_messages, backup_run_id=run_id
                )
                new_msgs += ins
                skipped_msgs += skp
        finally:
            conn.close()

        return new_msgs, skipped_msgs, new_media, max_ts
