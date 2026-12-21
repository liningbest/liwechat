"""Small SQLite helpers shared by the connectors."""

from __future__ import annotations

from pathlib import Path


def sqlite_ro_uri(path: str | Path, *, immutable: bool = False) -> str:
    """Read-only SQLite URI for a file path, safe on macOS and Windows.

    ``f"file:{path}?mode=ro"`` breaks on Windows drive paths with backslashes and on any path
    containing ``?``, ``#`` or ``%`` (e.g. a drive named ``My#Drive``); ``Path.as_uri()``
    percent-encodes the path properly on every platform.
    """
    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    if immutable:
        uri += "&immutable=1"
    return uri
