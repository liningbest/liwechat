"""Native desktop window wrapper for LiWeChat using ``pywebview`` + Uvicorn."""

from __future__ import annotations

import argparse
import os
import secrets
import socket
import threading
import time
import urllib.request
from pathlib import Path

import uvicorn

from .server import create_app


def _pick_free_port(preferred: int = 8765) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", preferred))
            return int(sock.getsockname()[1])
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.1)
    return False


def _rotate_app_log(max_bytes: int = 5 * 1024 * 1024, backups: int = 3) -> None:
    """Keep ~/.liwechat/app.log bounded (5 MB x 3 backups)."""
    log_path = Path.home() / ".liwechat" / "app.log"
    try:
        if not log_path.is_file() or log_path.stat().st_size < max_bytes:
            return
        for i in range(backups - 1, 0, -1):
            src = log_path.with_name(f"app.log.{i}")
            dst = log_path.with_name(f"app.log.{i + 1}")
            if src.is_file():
                os.replace(src, dst)
        os.replace(log_path, log_path.with_name("app.log.1"))
    except OSError:
        pass


def run_desktop_app(vault_dir: Path | str, port: int | None = None) -> None:
    """Start the embedded FastAPI server and open a native ``pywebview`` window."""
    import webview  # type: ignore[import-not-found]

    _rotate_app_log()
    chosen_port = _pick_free_port(port or 8765)
    access_token = secrets.token_urlsafe(24)
    url = f"http://127.0.0.1:{chosen_port}"
    app = create_app(vault_dir, access_token=access_token)
    config = uvicorn.Config(app, host="127.0.0.1", port=chosen_port, log_level="warning")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        if not _wait_for_server(f"{url}/api/health", timeout=30.0):
            raise RuntimeError(f"Embedded server failed to start at {url}")

        webview.create_window(
            title="LiWeChat — 微信聊天记录与备份管理",
            url=f"{url}/#token={access_token}",
            width=1280,
            height=820,
            min_size=(980, 660),
        )
        webview.start()
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="LiWeChat desktop window")
    default_vault = os.environ.get("LIWECHAT_VAULT") or "~/.liwechat/vault"
    parser.add_argument("--vault", default=default_vault, help="Vault directory path")
    parser.add_argument("--port", type=int, default=None, help="Preferred local port")
    args = parser.parse_args()
    run_desktop_app(Path(args.vault).expanduser(), port=args.port)


if __name__ == "__main__":
    main()
