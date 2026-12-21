"""Throw-away LiWeChat server for the browser (Playwright) tests in ``web/e2e``.

Builds synthetic iPhone backups and a small vault with orphaned media in
``<system temp>/liwechat-e2e-<port>``, serves the built web UI (``web/dist``) on 127.0.0.1 with a
fixed access token, and deletes that folder on exit (and, should a run be killed hard, at the
start of the next run). It never touches ``~/.liwechat``.

    uv run python tests/e2e/fixture_server.py --port 18797
"""

from __future__ import annotations

import argparse
import atexit
import json
import shutil
import signal
import sqlite3
import sys
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TESTS_DIR))

import uvicorn  # noqa: E402
from test_clean_unused_media import _build_vault  # noqa: E402
from test_ios_backup import _build_synthetic_ios_backup  # noqa: E402

from liwechat.server import create_app  # noqa: E402

TOKEN = "e2e-token"


def build_fixtures(root: Path) -> dict[str, str]:
    good = _build_synthetic_ios_backup(root / "single")

    multi_parent = root / "multi"
    first = _build_synthetic_ios_backup(multi_parent)
    second = multi_parent / "00008110-0099887766554433"
    shutil.copytree(first, second)

    # Passes the pre-import check (every file exists) but its chat database is corrupt, so the
    # background import job fails: exercises the failure banner.
    broken = _build_synthetic_ios_backup(root / "broken")
    conn = sqlite3.connect(str(broken / "Manifest.db"))
    fid = conn.execute("SELECT fileID FROM Files WHERE relativePath LIKE '%message_1.sqlite'").fetchone()[0]
    conn.close()
    (broken / fid[:2] / fid).write_bytes(b"this is not a database" * 64)

    vault = root / "vault"
    _build_vault(vault)
    return {
        "root": str(root),
        "vault": str(vault),
        "single_parent": str(root / "single"),
        "single_backup": str(good.resolve()),
        "multi_parent": str(multi_parent),
        "multi_first": str(first.resolve()),
        "multi_second": str(second.resolve()),
        "broken_backup": str(broken.resolve()),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18797)
    ap.add_argument("--manifest", type=Path, help="write fixture paths here as JSON")
    args = ap.parse_args()

    root = Path(tempfile.gettempdir()) / f"liwechat-e2e-{args.port}"
    shutil.rmtree(root, ignore_errors=True)  # leftovers of a run that was killed hard
    root.mkdir(parents=True)
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    # Turn SIGTERM (how Playwright and `uv run` stop the server) into a normal exit so the
    # cleanup above runs.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    fixtures = build_fixtures(root)
    fixtures["token"] = TOKEN
    if args.manifest:
        args.manifest.write_text(json.dumps(fixtures, ensure_ascii=False, indent=2))

    app = create_app(Path(fixtures["vault"]), access_token=TOKEN)
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
