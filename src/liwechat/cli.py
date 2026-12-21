"""liwechat command-line interface."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .connectors.archive_import import import_liwechat_archive
from .connectors.ios_backup import IosWeChatImporter, discover_ios_backups
from .connectors.official_backup import scan_roam_backups
from .connectors.wechat_db import DecryptionError, WeChatV4Importer, load_keys_file
from .demo import seed_demo_vault
from .exporters import (
    ExportOptions,
    export_csv,
    export_html,
    export_html_zip,
    export_json_archive,
    export_markdown,
    export_txt,
    load_export_bundle,
)
from .mcp_server import McpServer
from .media.indexer import index_vault_content
from .media.transcribe import transcribe_vault_voices
from .platform import KeyExtractionError, SandboxPermissionError, get_platform_adapter
from .platform.env_check import find_default_keys_file
from .vault import VaultStore

app = typer.Typer(
    name="liwechat",
    help="Local-first WeChat chat history, media, and official backup archive manager.",
    no_args_is_help=True,
)
console = Console()


def _default_vault_dir() -> Path:
    env = os.environ.get("LIWECHAT_VAULT")
    if env:
        return Path(env).expanduser()
    return Path("~/.liwechat/vault").expanduser()


def _fmt_bytes(num: int | None) -> str:
    if num is None:
        return "-"
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024
    return f"{num} B"


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return str(ts)


@app.command("init")
def cmd_init(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Initialize a local liwechat Vault (vault.db + media/ CAS)."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        console.print(f"[green]✓[/green] Vault initialized at [bold]{store.vault_dir}[/bold]")


@app.command("scan-backup")
def cmd_scan_backup(
    path: Path = typer.Argument(..., help="Path to a WeChat 4.x official Roam backup folder (or parent Backup/ dir)."),
    register: bool = typer.Option(False, "--register", help="Register the scan result in the Vault."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    as_json: bool = typer.Option(False, "--json", help="Print structured JSON output."),
) -> None:
    """Inspect a WeChat 4.x official RMFH backup directory read-only."""
    try:
        reports = scan_roam_backups(path)
    except (FileNotFoundError, PermissionError, OSError) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1)

    if register:
        vdir = vault or _default_vault_dir()
        with VaultStore(vdir) as store:
            for report in reports:
                store.register_raw_backup(report)

    if as_json:
        payload = reports[0].to_dict() if len(reports) == 1 else [r.to_dict() for r in reports]
        console.print_json(json.dumps(payload, ensure_ascii=False))
        return

    for report in reports:
        table = Table(title="WeChat 4.x Official Roam Backup Report", show_header=False)
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Root Path", report.root_path)
        table.add_row("Format", report.format)
        table.add_row("Account Hint", report.account_hint or "-")
        table.add_row("Package Name", report.package_name or "-")
        table.add_row("Device Name", report.device_name or "-")
        table.add_row("Chats (wxids)", ", ".join(report.chat_wxids) or "-")
        table.add_row("Backup Time", _fmt_ts(report.backup_ts))
        table.add_row("Time Span", f"{_fmt_ts(report.min_ts)}  ~  {_fmt_ts(report.max_ts)}")
        table.add_row("Files / Media", f"{report.file_count} total / {report.media_file_count} media")
        table.add_row("Total Size", _fmt_bytes(report.total_size_bytes))
        status_str = (
            f"[green]OK[/green] ({report.integrity_detail})"
            if report.integrity_ok
            else f"[red]FAIL[/red] ({report.integrity_detail})"
        )
        table.add_row("RMFH/RMFT Integrity", status_str)
        console.print(table)
        if report.corrupt_files:
            console.print("[red]Corrupt files:[/red]")
            for cf in report.corrupt_files[:20]:
                console.print(f"  - {cf}")
    if register:
        console.print(f"[green]✓[/green] Registered {len(reports)} backup(s) in Vault: {vault or _default_vault_dir()}")


@app.command("backups")
def cmd_backups(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """List registered official backup archives and Vault sync runs."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        raws = store.list_raw_backups()
        runs = store.list_backup_runs()

    if as_json:
        typer.echo(json.dumps({"raw_backups": raws, "backup_runs": runs}, ensure_ascii=False, indent=2))
        return

    rt = Table(title=f"Registered Official Backups ({len(raws)})")
    rt.add_column("ID", style="dim")
    rt.add_column("Package")
    rt.add_column("Device")
    rt.add_column("Time Span")
    rt.add_column("Size")
    rt.add_column("Media")
    rt.add_column("Integrity")
    for r in raws:
        rt.add_row(
            str(r["id"]),
            r["package_name"] or "-",
            r["device_name"] or "-",
            f"{_fmt_ts(r['min_ts'])[:10]} ~ {_fmt_ts(r['max_ts'])[:10]}",
            _fmt_bytes(r["total_size_bytes"]),
            str(r["media_file_count"]),
            "[green]OK[/green]" if r["integrity_ok"] else "[red]FAIL[/red]",
        )
    console.print(rt)

    st = Table(title=f"Vault Sync Runs ({len(runs)})")
    st.add_column("ID", style="dim")
    st.add_column("Source")
    st.add_column("Account")
    st.add_column("Status")
    st.add_column("New Msgs")
    st.add_column("Skipped")
    st.add_column("New Media")
    st.add_column("Finished")
    for r in runs:
        st.add_row(
            str(r["id"]),
            r["source_type"],
            r["account_id"] or "-",
            r["status"],
            str(r["new_messages"]),
            str(r["skipped_messages"]),
            str(r["new_media"]),
            _fmt_ts(r["finished_at"]),
        )
    console.print(st)


@app.command("discover")
def cmd_discover(
    root: Optional[Path] = typer.Option(None, "--root", help="Custom xwechat_files or account directory."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Discover local WeChat accounts (v4 and v3)."""
    adapter = get_platform_adapter()
    try:
        accounts = adapter.discover_accounts(custom_root=root)
    except SandboxPermissionError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(json.dumps([a.to_dict() for a in accounts], ensure_ascii=False, indent=2))
        return

    if not accounts:
        console.print("[yellow]No WeChat accounts found.[/yellow]")
        return

    table = Table(title=f"Discovered WeChat Accounts ({len(accounts)})")
    table.add_column("Version")
    table.add_column("Account ID")
    table.add_column("Message DBs")
    table.add_column("Contact DB")
    table.add_column("Path")
    for a in accounts:
        table.add_row(
            a.version,
            a.account_id,
            str(len(a.message_dbs)),
            "yes" if a.contact_db else "no",
            str(a.account_dir),
        )
    console.print(table)


@app.command("sync")
def cmd_sync(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    source: Optional[Path] = typer.Option(None, "--source", help="Custom WeChat root or account folder."),
    keys_path: Optional[Path] = typer.Option(None, "--keys", help="Path to keys.json (salt->key map)."),
    account: Optional[str] = typer.Option(None, "--account", help="Substring match for account_id."),
) -> None:
    """Incrementally decrypt and sync a WeChat account into the Vault."""
    adapter = get_platform_adapter()
    try:
        accounts = adapter.discover_accounts(custom_root=source)
    except SandboxPermissionError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1)

    if account:
        accounts = [a for a in accounts if account in a.account_id]
    if not accounts:
        console.print("[red]✗[/red] No matching WeChat account found.")
        raise typer.Exit(code=1)
    if len(accounts) > 1:
        console.print("[red]✗[/red] Multiple accounts found; pass --account to disambiguate.")
        for a in accounts:
            console.print(f"  - {a.account_id} ({a.version})")
        raise typer.Exit(code=1)

    layout = accounts[0]
    keys: dict[str, str] = {}
    if keys_path:
        keys = load_keys_file(keys_path)
    else:
        default_keys = find_default_keys_file()
        if default_keys is not None:
            console.print(f"[dim]• 自动加载密钥: {default_keys}[/dim]")
            keys = load_keys_file(default_keys)
        # Check if DBs are encrypted before attempting live-process key extraction.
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
                console.print(f"[red]✗[/red] {exc}")
                raise typer.Exit(code=1)

    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        importer = WeChatV4Importer(layout=layout, vault=store, keys=keys, adapter=adapter)
        try:
            summary = importer.sync()
        except DecryptionError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)

    console.print(
        f"[green]✓[/green] Sync complete (run #{summary['run_id']}): "
        f"contacts={summary['contacts_synced']}, "
        f"new_messages={summary['new_messages']}, "
        f"skipped={summary['skipped_messages']}, "
        f"new_media={summary['new_media']}"
    )


@app.command("stats")
def cmd_stats(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Show summary statistics for the local Vault."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        st = store.get_stats()

    if as_json:
        typer.echo(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
        return

    table = Table(title="Vault Statistics", show_header=False)
    table.add_column("Metric", style="cyan")
    table.add_column("Value")
    table.add_row("Vault Path", st.vault_dir)
    table.add_row("Accounts", str(st.accounts))
    table.add_row("Contacts", str(st.contacts))
    table.add_row("Conversations", str(st.conversations))
    table.add_row("Messages", str(st.messages))
    table.add_row("Media Assets", str(st.media_assets))
    table.add_row("Media Size", _fmt_bytes(st.total_media_bytes))
    for k, v in sorted(st.media_by_kind.items()):
        table.add_row(f"  - {k}", str(v))
    table.add_row("Sync Runs", str(st.backup_runs))
    table.add_row("Official Backups", str(st.raw_backups))
    console.print(table)


@app.command("search")
def cmd_search(
    query: str = typer.Argument(..., help="Search keyword (supports Chinese and English)."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    chat: Optional[str] = typer.Option(None, "--chat", help="Filter by chat_id."),
    msg_type: Optional[str] = typer.Option(None, "--type", help="Filter by msg_type."),
    limit: int = typer.Option(30, "--limit", help="Maximum results."),
    respect_ai_policy: bool = typer.Option(False, "--respect-ai-policy", help="Filter out chats blocked in AI privacy policy."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Full-text search across messages, filenames, OCR text, documents, and voice transcripts."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        hits = store.search_messages(
            query,
            chat_id=chat,
            msg_type=msg_type,
            limit=limit,
            respect_ai_policy=respect_ai_policy,
        )

    if as_json:
        typer.echo(json.dumps(hits, ensure_ascii=False, indent=2))
        return

    table = Table(title=f"Search Results for '{query}' ({len(hits)})")
    table.add_column("Time", style="dim")
    table.add_column("Chat")
    table.add_column("Type")
    table.add_column("Content")
    for h in hits:
        content = h.get("text_content") or h.get("media_name") or ""
        table.add_row(
            _fmt_ts(h["timestamp"]),
            h.get("chat_title") or h["chat_id"],
            h["msg_type"],
            content[:120],
        )
    console.print(table)


@app.command("media")
def cmd_media(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    kind: Optional[str] = typer.Option(None, "--kind", help="Filter: image|video|file|voice."),
    chat: Optional[str] = typer.Option(None, "--chat", help="Filter by chat_id."),
    query: Optional[str] = typer.Option(None, "--query", help="Filter by filename or transcript."),
    sort: str = typer.Option("time", "--sort", help="time|size"),
    limit: int = typer.Option(50, "--limit", help="Maximum results."),
    respect_ai_policy: bool = typer.Option(False, "--respect-ai-policy", help="Filter out chats blocked in AI privacy policy."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Browse images, videos, voice clips, and file attachments in the Vault."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        items = store.list_media(
            kind=kind,
            chat_id=chat,
            query=query,
            sort=sort,
            limit=limit,
            respect_ai_policy=respect_ai_policy,
        )

    if as_json:
        typer.echo(json.dumps(items, ensure_ascii=False, indent=2))
        return

    table = Table(title=f"Media & Files ({len(items)})")
    table.add_column("Time", style="dim")
    table.add_column("Kind")
    table.add_column("Chat")
    table.add_column("Name")
    table.add_column("Size")
    table.add_column("SHA-256", style="dim")
    for it in items:
        table.add_row(
            _fmt_ts(it["timestamp"]),
            it["kind"],
            it.get("chat_title") or it["chat_id"],
            it.get("media_name") or it.get("original_name") or "-",
            _fmt_bytes(it.get("size_bytes")),
            it["sha256"][:12],
        )
    console.print(table)


@app.command("verify")
def cmd_verify(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Verify SQLite integrity and SHA-256 checksums of all stored media blobs."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        res = store.verify_integrity()

    if as_json:
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        if not res["ok"]:
            raise typer.Exit(code=1)
        return

    if res["ok"]:
        console.print(
            f"[green]✓[/green] Integrity OK — DB: ok, media checked: {res['media_checked']}"
        )
    else:
        console.print(
            f"[red]✗[/red] Integrity FAILED — DB ok: {res['db_ok']}, "
            f"bad media: {res['media_bad_count']}/{res['media_checked']}"
        )
        for bad in res["media_bad"][:20]:
            console.print(f"  - {bad['rel_path']}: {bad['error']}")
        raise typer.Exit(code=1)


def _parse_date_arg(val: str | None, end_of_day: bool = False) -> int | None:
    if not val:
        return None
    dt = datetime.datetime.strptime(val, "%Y-%m-%d")
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())


@app.command("export")
def cmd_export(
    chat_id: str = typer.Argument(..., help="Conversation chat_id (e.g. wxid_... or ...@chatroom)."),
    fmt: str = typer.Option("html", "--format", "-f", help="html|html-zip|md|csv|txt|json-zip"),
    output: Path = typer.Option(..., "--output", "-o", help="Output file path."),
    account: Optional[str] = typer.Option(None, "--account", help="Account ID (auto-picked if only one)."),
    start: Optional[str] = typer.Option(None, "--start", help="Start date YYYY-MM-DD."),
    end: Optional[str] = typer.Option(None, "--end", help="End date YYYY-MM-DD."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Export a conversation from the Vault to HTML, HTML ZIP, Markdown, CSV, TXT, or JSON ZIP."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        acc_id = account
        if not acc_id:
            accs = store.list_accounts()
            if not accs:
                console.print("[red]✗[/red] Vault has no accounts.")
                raise typer.Exit(code=1)
            acc_id = accs[0]["account_id"]

        opts = ExportOptions(
            account_id=acc_id,
            chat_id=chat_id,
            start_ts=_parse_date_arg(start, end_of_day=False),
            end_ts=_parse_date_arg(end, end_of_day=True),
        )
        fmt_l = fmt.lower()
        if fmt_l == "json-zip":
            export_json_archive(
                store,
                output,
                account_id=acc_id,
                chat_id=chat_id,
                start_ts=opts.start_ts,
                end_ts=opts.end_ts,
                include_media=True,
            )
        else:
            bundle = load_export_bundle(store, opts, stream=True)
            if fmt_l == "html":
                export_html(bundle, output, self_contained=True)
            elif fmt_l == "html-zip":
                export_html_zip(bundle, output)
            elif fmt_l == "md":
                export_markdown(bundle, output)
            elif fmt_l == "csv":
                export_csv(bundle, output)
            elif fmt_l == "txt":
                export_txt(bundle, output)
            else:
                console.print(f"[red]✗[/red] Unsupported format: {fmt}")
                raise typer.Exit(code=1)

    console.print(f"[green]✓[/green] Exported to [bold]{output.resolve()}[/bold]")


@app.command("import-archive")
def cmd_import_archive(
    path: Path = typer.Argument(..., help="Path to liwechat_archive_v1 .zip/folder or another Vault directory."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Target Vault directory path."),
) -> None:
    """Import a portable liwechat archive or merge another Vault idempotently."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        res = import_liwechat_archive(path, store)
    console.print(
        f"[green]✓[/green] Imported ({res['source_type']}, run #{res['run_id']}): "
        f"new_messages={res['new_messages']}, skipped={res['skipped_messages']}, new_media={res['new_media']}"
    )


@app.command("transcribe")
def cmd_transcribe(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    model: str = typer.Option("small", "--model", help="Whisper model size (tiny|base|small|medium)."),
    language: str = typer.Option("zh", "--language", help="Audio language code."),
) -> None:
    """Offline transcribe stored voice messages using optional faster-whisper."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        try:
            res = transcribe_vault_voices(store, model_size=model, language=language)
        except RuntimeError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    console.print(
        f"[green]✓[/green] Transcribed {res['processed']} audio assets "
        f"(re-indexed {res['updated_messages']} messages, skipped {res['skipped']})."
    )


@app.command("demo")
def cmd_demo(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Target Vault directory path."),
) -> None:
    """Seed a sample Chinese demo Vault (and register ./test_backup if present)."""
    vdir = vault or _default_vault_dir()
    local_bak = Path.cwd() / "test_backup"
    res = seed_demo_vault(vdir, register_local_backup=local_bak if local_bak.is_dir() else None)
    console.print(
        f"[green]✓[/green] Demo Vault ready at [bold]{res['vault_dir']}[/bold] "
        f"(new_messages={res['new_messages']}, new_media={res['new_media']}, "
        f"registered_backup={res['registered_backup']})"
    )


@app.command("serve")
def cmd_serve(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host."),
    port: int = typer.Option(8765, "--port", help="Bind port."),
    token: Optional[str] = typer.Option(None, "--token", help="Access token (auto-generated if omitted)."),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open browser automatically."),
) -> None:
    """Launch the local FastAPI + React Web management UI."""
    import secrets
    import threading
    import webbrowser
    import uvicorn
    from .server import create_app

    vdir = vault or _default_vault_dir()
    access_token = token or secrets.token_urlsafe(24)
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback:
        console.print(
            f"[yellow]! 警告：正在绑定到非本机地址 {host}，已强制启用访问令牌校验，请勿在不可信网络中暴露。[/yellow]"
        )
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    base_url = f"http://{display_host}:{port}/"
    launch_url = f"{base_url}#token={access_token}"
    if no_open:
        console.print(f"[green]✓[/green] Starting liwechat Web UI at [bold]{base_url}[/bold] (vault: {vdir})")
        console.print(f"[dim]  One-time access fragment: #token={access_token}[/dim]")
    else:
        console.print(f"[green]✓[/green] Starting liwechat Web UI at [bold]{base_url}[/bold] (vault: {vdir})")
        threading.Timer(0.8, lambda: webbrowser.open(launch_url)).start()
    allowed_hosts = None if is_loopback else ["*"]
    uvicorn.run(
        create_app(vdir, access_token=access_token, allowed_hosts=allowed_hosts),
        host=host,
        port=port,
        log_level="info",
    )


@app.command("desktop")
def cmd_desktop(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    port: Optional[int] = typer.Option(None, "--port", help="Preferred local port (auto-picks if busy)."),
) -> None:
    """Launch LiWeChat as a native desktop application window (pywebview)."""
    from .desktop import run_desktop_app

    vdir = vault or _default_vault_dir()
    run_desktop_app(vdir, port=port)


@app.command("discover-ios")
def cmd_discover_ios(
    root: Optional[Path] = typer.Option(None, "--root", help="Custom MobileSync/Backup directory."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Discover local Finder/iTunes iPhone backups containing WeChat."""
    try:
        backups = discover_ios_backups(root)
    except PermissionError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(json.dumps([b.to_dict() for b in backups], ensure_ascii=False, indent=2))
        return

    if not backups:
        console.print("[yellow]No iPhone backups found.[/yellow]")
        return

    table = Table(title=f"Discovered iPhone Backups ({len(backups)})")
    table.add_column("Device")
    table.add_column("iOS")
    table.add_column("Last Backup")
    table.add_column("Encrypted")
    table.add_column("WeChat Accts")
    table.add_column("Path")
    for b in backups:
        table.add_row(
            b.device_name or b.udid[:12],
            b.product_version or "-",
            _fmt_ts(b.last_backup_ts),
            "[red]yes[/red]" if b.is_encrypted else "[green]no[/green]",
            str(len(b.account_hashes)),
            b.path,
        )
    console.print(table)


@app.command("import-ios")
def cmd_import_ios(
    path: Path = typer.Argument(..., help="Path to an unencrypted iPhone Finder backup or unpacked iOS WeChat folder."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    account: Optional[str] = typer.Option(None, "--account", help="Substring match for iOS account hash."),
) -> None:
    """Import unencrypted iPhone WeChat history and media directly into the Vault (no SIP / no key)."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        try:
            res = IosWeChatImporter(path, store, account=account).sync()
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    console.print(
        f"[green]✓[/green] Imported iPhone backup (run #{res['run_id']}, account={res['account_id']}): "
        f"contacts={res['contacts_synced']}, new_messages={res['new_messages']}, "
        f"skipped={res['skipped_messages']}, new_media={res['new_media']}"
    )


@app.command("conversations")
def cmd_conversations(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    query: Optional[str] = typer.Option(None, "--query", help="Filter by title or preview."),
    tag: Optional[str] = typer.Option(None, "--tag", help="Filter by tag name."),
    limit: int = typer.Option(100, "--limit", help="Maximum results."),
    respect_ai_policy: bool = typer.Option(False, "--respect-ai-policy", help="Filter out chats blocked in AI privacy policy."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """List conversations stored in the Vault."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        convs = store.list_conversations(
            query=query,
            tag=tag,
            limit=limit,
            respect_ai_policy=respect_ai_policy,
        )

    if as_json:
        typer.echo(json.dumps(convs, ensure_ascii=False, indent=2))
        return

    table = Table(title=f"Conversations ({len(convs)})")
    table.add_column("Account", style="dim")
    table.add_column("Chat ID")
    table.add_column("Title")
    table.add_column("Msgs")
    table.add_column("Media")
    table.add_column("Last Time", style="dim")
    for c in convs:
        table.add_row(
            c["account_id"],
            c["chat_id"],
            c.get("title") or c["chat_id"],
            str(c["msg_count"]),
            str(c["media_count"]),
            _fmt_ts(c.get("last_ts")),
        )
    console.print(table)


@app.command("messages")
def cmd_messages(
    chat_id: str = typer.Argument(..., help="Conversation chat_id."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    account: Optional[str] = typer.Option(None, "--account", help="Optional account_id."),
    start: Optional[str] = typer.Option(None, "--start", help="Start date YYYY-MM-DD."),
    end: Optional[str] = typer.Option(None, "--end", help="End date YYYY-MM-DD."),
    limit: int = typer.Option(50, "--limit", help="Maximum messages."),
    respect_ai_policy: bool = typer.Option(False, "--respect-ai-policy", help="Enforce AI privacy policy."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Read messages from a conversation."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        target = store.find_conversation_by_chat_id(chat_id, account_id=account)
        if not target:
            console.print(f"[red]✗[/red] Conversation not found: {chat_id}")
            raise typer.Exit(code=1)
        if respect_ai_policy and store.is_chat_blocked_for_ai(target["account_id"], target["chat_id"]):
            console.print("[red]✗[/red] Blocked by AI privacy policy.")
            raise typer.Exit(code=1)
        rows, total = store.list_messages(
            target["account_id"],
            target["chat_id"],
            start_ts=_parse_date_arg(start, False),
            end_ts=_parse_date_arg(end, True),
            limit=limit,
            order="desc",
        )
        rows.reverse()

    if as_json:
        typer.echo(json.dumps({"account_id": target["account_id"], "chat_id": chat_id, "total": total, "items": rows}, ensure_ascii=False, indent=2))
        return

    for m in rows:
        content = m.get("text_content") or m.get("media_name") or f"[{m['msg_type']}]"
        console.print(f"[dim]{_fmt_ts(m['timestamp'])}[/dim] [bold]{m.get('sender_name')}[/bold]: {content}")


@app.command("digest")
def cmd_digest(
    date: Optional[str] = typer.Option(None, "--date", help="Single date YYYY-MM-DD."),
    days: int = typer.Option(1, "--days", help="Look back N days when --date is omitted."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    respect_ai_policy: bool = typer.Option(False, "--respect-ai-policy", help="Filter out chats blocked in AI privacy policy."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Build a structured daily/multi-day chat digest."""
    now_dt = datetime.datetime.now()
    if date:
        s_ts = _parse_date_arg(date, False) or 0
        e_ts = _parse_date_arg(date, True) or int(now_dt.timestamp())
    else:
        start_dt = (now_dt - datetime.timedelta(days=max(1, days) - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        s_ts = int(start_dt.timestamp())
        e_ts = int(now_dt.timestamp())

    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        data = store.get_digest(s_ts, e_ts, respect_ai_policy=respect_ai_policy)

    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return

    console.print(
        f"[bold]Digest[/bold] {_fmt_ts(s_ts)} ~ {_fmt_ts(e_ts)}: "
        f"{data['total_messages']} messages across {data['active_conversations']} conversations, "
        f"{len(data['files_shared'])} files, {len(data['transfers'])} transfers"
    )
    for c in data["conversations"][:15]:
        console.print(f"  • [cyan]{c['title']}[/cyan] ({c['message_count']} msgs)")


@app.command("index-content")
def cmd_index_content(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    images: bool = typer.Option(True, "--images/--no-images", help="Run macOS Vision OCR on unindexed images."),
    files: bool = typer.Option(True, "--files/--no-files", help="Extract text from PDF/DOCX/XLSX/TXT files."),
    limit: int = typer.Option(200, "--limit", help="Maximum assets to process."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Offline index images (macOS Vision OCR) and documents into Vault FTS5."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        res = index_vault_content(store, index_images=images, index_files=files, limit=limit)

    if as_json:
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return

    console.print(
        f"[green]✓[/green] Indexed: images={res['images_processed']} (text={res['images_with_text']}), "
        f"files={res['files_processed']} (text={res['files_with_text']}), "
        f"reindexed_msgs={res['messages_reindexed']}"
    )


@app.command("merge-accounts")
def cmd_merge_accounts(
    source_account_id: str = typer.Argument(..., help="Source account_id (will be merged into target)."),
    target_account_id: str = typer.Argument(..., help="Target account_id to keep."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Merge two accounts (e.g. iPhone ios_* into Mac wxid_*) with automatic message deduplication."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir) as store:
        try:
            res = store.merge_accounts(source_account_id, target_account_id)
        except ValueError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)

    if as_json:
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return

    console.print(
        f"[green]✓[/green] Merged {res['source_account_id']} -> {res['target_account_id']}: "
        f"moved={res['moved_messages']}, deduplicated={res['deduplicated_messages']}, "
        f"contacts={res['merged_contacts']}"
    )


@app.command("mcp")
def cmd_mcp(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Run the strictly read-only local MCP server over stdio."""
    vdir = vault or _default_vault_dir()
    McpServer(vdir).run_stdio()


@app.command("setup")
def cmd_setup(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    cli: bool = typer.Option(False, "--cli", help="Install global liwechat CLI into ~/.local/bin."),
    skills: bool = typer.Option(False, "--skills", help="Install SKILL.md into detected Agent skill directories."),
    mcp: Optional[str] = typer.Option(
        None, "--mcp", help="Auto-configure MCP client: claude_desktop | cursor | antigravity."
    ),
    install_all: bool = typer.Option(False, "--all", help="Install CLI + all detected Agent Skills."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON output."),
) -> None:
    """Check or install global CLI, Agent Skills, MCP client configs, and optional extensions."""
    from .integrations import (
        get_all_integrations_status,
        install_all_detected_skills,
        install_cli,
        install_mcp_client,
        install_recommended_bundle,
    )

    vdir = vault or _default_vault_dir()
    did_action = False
    try:
        if install_all:
            install_recommended_bundle(vdir)
            did_action = True
        else:
            if cli:
                install_cli()
                did_action = True
            if skills:
                install_all_detected_skills()
                did_action = True
        if mcp:
            install_mcp_client(mcp, vdir)
            did_action = True
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1)

    status = get_all_integrations_status(vdir)
    if as_json:
        typer.echo(json.dumps(status, ensure_ascii=False, indent=2))
        return

    if did_action:
        console.print("[green]✓[/green] 集成安装已完成")

    cli_st = status["cli"]
    console.print(
        f"CLI: {'[green]已安装[/green]' if cli_st['installed'] else '[yellow]未安装[/yellow]'} "
        f"({cli_st['target_path']})"
    )
    table = Table(title="Agent Skills & MCP 客户端状态")
    table.add_column("类型")
    table.add_column("名称")
    table.add_column("状态")
    table.add_column("路径")
    for s in status["skills"]["targets"]:
        state = "已安装" if s["installed"] else ("已检测到" if s["detected"] else "未检测到")
        table.add_row("Skill", s["name"], state, s["target_path"])
    for m in status["mcp_clients"]:
        if m["up_to_date"]:
            state = "已接入"
        elif m["installed"]:
            state = "需更新"
        elif m["detected"]:
            state = "未接入"
        else:
            state = "未检测到"
        table.add_row("MCP", m["name"], state, m["config_path"])
    for ext in status["extensions"]["items"]:
        state = "已安装" if ext["installed"] else ("未安装" if not ext["builtin"] else "缺失")
        table.add_row("扩展", ext["name"], state, ext["command"] or "内置")
    console.print(table)


@app.command("rebuild-fts")
def cmd_rebuild_fts(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Rebuild compact rowid-based FTS5 index, add large-table indexes, and fill unnamed group titles."""
    from .vault.schema import ensure_large_table_indexes, rebuild_fts_by_rowid

    vdir = vault or _default_vault_dir()
    with VaultStore(vdir, ensure_schema=False) as store:
        fts_res = rebuild_fts_by_rowid(store.conn)
        store._fts_uses_rowid = True
        ensure_large_table_indexes(store.conn)
        renamed = store.refresh_unnamed_group_titles()
    console.print(
        f"[green]✓[/green] FTS5 重建完成：索引 {fts_res['indexed']} 条，"
        f"跳过乱码 {fts_res['skipped_garbled']} 条，补全无名群 {renamed} 个。"
    )


@app.command("vacuum")
def cmd_vacuum(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    force: bool = typer.Option(False, "--force", help="Skip safety disk space margin check."),
) -> None:
    """Run SQLite VACUUM to reclaim freelist space (with disk-space pre-check)."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir, ensure_schema=False) as store:
        try:
            res = store.vacuum_database(min_free_bytes=0 if force else None)
        except RuntimeError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    console.print(
        f"[green]✓[/green] VACUUM 完成："
        f"{res['before_size_bytes'] / 1024**2:.1f} MB → {res['after_size_bytes'] / 1024**2:.1f} MB "
        f"(释放 {res['saved_bytes'] / 1024**2:.1f} MB)"
    )


@app.command("clean-media")
def cmd_clean_media(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Delete without asking for confirmation."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Only show what would be deleted."),
) -> None:
    """Delete media that no message or avatar uses, plus leftover temp / duplicate / cache files."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir, ensure_schema=False) as store:
        pre = store.scan_unused_media()
        console.print(
            f"无引用媒体 {pre['unused_assets']:,} 个（{pre['unused_asset_bytes'] / 1024**3:.2f} GB）；"
            f"临时文件 {pre['tmp_files']:,}、重复副本 {pre['stray_files']:,}、过期预览缓存 {pre['cache_files']:,} 个；"
            f"合计 {pre['total_files']:,} 个，{pre['total_bytes'] / 1024**3:.2f} GB。"
        )
        for item in pre["unused_by_ext"][:8]:
            console.print(f"  .{item['ext']}: {item['count']:,} 个，{item['bytes'] / 1024**2:.1f} MB")
        if pre["total_files"] == 0:
            console.print("[green]✓[/green] 没有需要清理的文件。")
            return
        if dry_run:
            return
        if not yes and not typer.confirm("删除后无法恢复，确定删除以上文件吗？", default=False):
            console.print("已取消。")
            raise typer.Exit(code=1)
        res = store.clean_unused_media()
    console.print(
        f"[green]✓[/green] 已删除无引用媒体 {res['deleted_assets']:,} 个，"
        f"临时/重复/缓存文件 {res['deleted_tmp_files'] + res['deleted_stray_files'] + res['deleted_cache_files']:,} 个；"
        f"磁盘实际多出 {res['disk_freed_bytes'] / 1024**3:.2f} GB。"
    )
    for err in res["errors"]:
        console.print(f"[yellow]![/yellow] {err}")


@app.command("install-ios-dict")
def cmd_install_ios_dict(
    path: Path = typer.Argument(..., help="Path to MsgDict.zstd or iOS WeChat .ipa file."),
) -> None:
    """Extract, validate, and install the iOS WeChat ZSTD dictionary (~/.liwechat/ios_msg_dict.zstd)."""
    from .media.ios_zstd import install_ios_zstd_dict

    try:
        st = install_ios_zstd_dict(path)
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(code=1)
    console.print(
        f"[green]✓[/green] 已安装字典：{st['path']} (dict_id={st['dict_id']}, {st['size_bytes']} bytes)"
    )


@app.command("repair-ios")
def cmd_repair_ios(
    backup_path: Path = typer.Argument(..., help="Path to unencrypted iPhone Finder backup directory."),
    account: Optional[str] = typer.Option(None, "--account", help="Account hash substring."),
    allow_without_dict: bool = typer.Option(
        False, "--allow-without-dict", help="Repair group media senders even without MsgDict.zstd."
    ),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Repair compressed iOS messages, garbled senders, and group media senders."""
    from .connectors.ios_backup import repair_ios_zstd_messages

    vdir = vault or _default_vault_dir()
    with VaultStore(vdir, ensure_schema=False) as store:
        try:
            res = repair_ios_zstd_messages(
                store,
                backup_path,
                account=account,
                allow_without_dict=allow_without_dict,
            )
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    console.print(
        f"[green]✓[/green] 修复完成：消息 {res['repaired_messages']} 条，"
        f"补挂文件 {res['linked_files']} 个，涉及 {res['affected_conversations']} 个会话。"
    )


@app.command("backfill-ios-files")
def cmd_backfill_ios_files(
    backup_path: Path = typer.Argument(..., help="Path to unencrypted iPhone Finder backup directory."),
    account: Optional[str] = typer.Option(None, "--account", help="Account hash substring."),
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Attach files from iPhone backup OpenData/ without requiring MsgDict.zstd."""
    from .connectors.ios_backup import backfill_ios_opendata_files

    vdir = vault or _default_vault_dir()
    with VaultStore(vdir, ensure_schema=False) as store:
        try:
            res = backfill_ios_opendata_files(store, backup_path, account=account)
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    console.print(
        f"[green]✓[/green] OpenData 补导完成：补挂 {res['attached_messages']} 个文件消息，"
        f"新增 {res['new_files']} 个文件，涉及 {res['affected_conversations']} 个会话。"
    )


@app.command("backfill-thumbnails")
def cmd_backfill_thumbnails(
    vault: Optional[Path] = typer.Option(None, "--vault", help="Vault directory path."),
) -> None:
    """Mark already-imported tiny thumbnail images as media_status='thumbnail'."""
    vdir = vault or _default_vault_dir()
    with VaultStore(vdir, ensure_schema=False) as store:
        res = store.backfill_thumbnail_status()
    console.print(f"[green]✓[/green] 已标记历史缩略图消息：{res['updated_messages']} 条。")


if __name__ == "__main__":
    app()
