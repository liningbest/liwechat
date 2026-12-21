"""Seed a realistic demo Vault so users can explore the Web UI and exporters immediately."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from .connectors.official_backup import scan_roam_backup
from .vault import ContactInput, MessageInput, VaultStore


def _make_demo_image(color: tuple[int, int, int], label: str) -> bytes:
    im = Image.new("RGB", (640, 400), color=color)
    draw = ImageDraw.Draw(im)
    draw.rectangle([28, 28, 612, 372], outline=(255, 255, 255), width=4)
    draw.text((60, 180), label, fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def seed_demo_vault(vault_dir: Path | str, register_local_backup: Path | None = None) -> dict[str, Any]:
    """Populate a demo Vault with sample conversations, images, files, tags, and backup logs."""
    now = int(time.time())
    day = 86400
    with VaultStore(vault_dir) as store:
        store.upsert_account("demo_acc", "wechat_v4", wxid="wxid_demo_me", nickname="演示账号")
        store.upsert_contacts(
            "demo_acc",
            [
                ContactInput(username="wxid_zhangsan", nickname="张三", remark="张三 · 产品经理"),
                ContactInput(username="wxid_lisi", nickname="李四", remark="李四 · 设计"),
                ContactInput(username="99887766@chatroom", nickname="liwechat 研发交流群", is_group=True),
            ],
        )

        run_id = store.begin_backup_run(
            source_type="demo_seed",
            account_id="demo_acc",
            source_path="demo://builtin",
        )

        img1_sha, img1_new = store.store_media_bytes(
            _make_demo_image((16, 130, 95), "liwechat Architecture"),
            kind="image",
            ext="jpg",
            original_name="architecture_sketch.jpg",
            width=640,
            height=400,
        )
        img2_sha, img2_new = store.store_media_bytes(
            _make_demo_image((45, 90, 160), "UI Preview Mockup"),
            kind="image",
            ext="jpg",
            original_name="ui_preview.jpg",
            width=640,
            height=400,
        )
        pdf_bytes = (
            b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
            + b"% Demo Contract PDF content for liwechat testing\n" * 40
        )
        pdf_sha, pdf_new = store.store_media_bytes(
            pdf_bytes,
            kind="file",
            ext="pdf",
            original_name="2026年度合作合同_终版.pdf",
            mime_type="application/pdf",
        )
        csv_bytes = "\ufeff日期,项目,金额\n2026-12-01,服务器,1200\n2026-12-10,备份硬盘,899\n".encode("utf-8")
        csv_sha, csv_new = store.store_media_bytes(
            csv_bytes,
            kind="file",
            ext="csv",
            original_name="报销明细_2026Q4.csv",
            mime_type="text/csv",
        )

        new_msgs = 0
        skipped_msgs = 0

        ins, skp = store.ingest_messages(
            "demo_acc",
            "wxid_zhangsan",
            [
                MessageInput(
                    timestamp=now - 45 * day,
                    msg_type="text",
                    sender_id="wxid_zhangsan",
                    server_id="d1001",
                    text_content="嗨，今年准备把微信聊天记录做个长期离线备份，顺便管好里面的 PDF 和图片。",
                ),
                MessageInput(
                    timestamp=now - 45 * day + 90,
                    msg_type="text",
                    sender_id="wxid_demo_me",
                    is_self=True,
                    server_id="d1002",
                    text_content="太好了！我们用 liwechat 把所有记录和文件统一存入 Vault，按 SHA-256 自动去重。",
                ),
                MessageInput(
                    timestamp=now - 20 * day,
                    msg_type="file",
                    sender_id="wxid_zhangsan",
                    server_id="d1003",
                    media_sha256=pdf_sha,
                    media_name="2026年度合作合同_终版.pdf",
                ),
                MessageInput(
                    timestamp=now - 20 * day + 120,
                    msg_type="quote",
                    sender_id="wxid_demo_me",
                    is_self=True,
                    server_id="d1004",
                    text_content="合同已收到，我打上「重要合同」标签方便以后一键导出。",
                    extra_json=json.dumps(
                        {"refer_displayname": "张三", "refer_content": "[文件] 2026年度合作合同_终版.pdf"},
                        ensure_ascii=False,
                    ),
                ),
                MessageInput(
                    timestamp=now - 3 * day,
                    msg_type="transfer",
                    sender_id="wxid_zhangsan",
                    server_id="d1005",
                    text_content="[转账] ¥1200.00",
                    extra_json=json.dumps({"amount": "¥1200.00"}, ensure_ascii=False),
                ),
            ],
            backup_run_id=run_id,
        )
        new_msgs += ins
        skipped_msgs += skp

        ins, skp = store.ingest_messages(
            "demo_acc",
            "wxid_lisi",
            [
                MessageInput(
                    timestamp=now - 30 * day,
                    msg_type="image",
                    sender_id="wxid_lisi",
                    server_id="d2001",
                    media_sha256=img2_sha,
                    media_name="ui_preview.jpg",
                ),
                MessageInput(
                    timestamp=now - 2 * day,
                    msg_type="link",
                    sender_id="wxid_lisi",
                    server_id="d2002",
                    text_content="离线备份最佳实践指南",
                    extra_json=json.dumps(
                        {
                            "title": "离线备份最佳实践指南",
                            "des": "3-2-1 备份原则与 SHA-256 完整性校验",
                            "url": "https://example.com/backup-guide",
                        },
                        ensure_ascii=False,
                    ),
                ),
            ],
            backup_run_id=run_id,
        )
        new_msgs += ins
        skipped_msgs += skp

        ins, skp = store.ingest_messages(
            "demo_acc",
            "99887766@chatroom",
            [
                MessageInput(
                    timestamp=now - 10 * day,
                    msg_type="system",
                    server_id="d3000",
                    text_content="张三邀请李四加入了群聊",
                ),
                MessageInput(
                    timestamp=now - 10 * day + 60,
                    msg_type="image",
                    sender_id="wxid_zhangsan",
                    server_id="d3001",
                    media_sha256=img1_sha,
                    media_name="architecture_sketch.jpg",
                ),
                MessageInput(
                    timestamp=now - 5 * day,
                    msg_type="file",
                    sender_id="wxid_demo_me",
                    is_self=True,
                    server_id="d3002",
                    media_sha256=csv_sha,
                    media_name="报销明细_2026Q4.csv",
                ),
                MessageInput(
                    timestamp=now - 1 * day,
                    msg_type="text",
                    sender_id="wxid_lisi",
                    server_id="d3003",
                    text_content="Web 管理界面和导出功能已经全部跑通，随时可以搜索历史记录。",
                ),
            ],
            backup_run_id=run_id,
        )
        new_msgs += ins
        skipped_msgs += skp

        new_media = sum(1 for f in (img1_new, img2_new, pdf_new, csv_new) if f)
        store.finish_backup_run(
            run_id,
            status="ok",
            new_messages=new_msgs,
            skipped_messages=skipped_msgs,
            new_media=new_media,
            high_water_ts=now - day,
            notes="demo seed complete",
        )

        store.assign_tag("重要合同", "conversation", "demo_acc:wxid_zhangsan", color="#f59e0b")
        store.assign_tag("工作群", "conversation", "demo_acc:99887766@chatroom", color="#6366f1")
        store.toggle_conversation_flag("demo_acc", "wxid_zhangsan", pinned=True)

        registered_backup = False
        if register_local_backup and Path(register_local_backup).is_dir():
            rep = scan_roam_backup(register_local_backup)
            store.register_raw_backup(rep)
            registered_backup = True

        return {
            "vault_dir": str(store.vault_dir),
            "new_messages": new_msgs,
            "skipped_messages": skipped_msgs,
            "new_media": new_media,
            "registered_backup": registered_backup,
        }
