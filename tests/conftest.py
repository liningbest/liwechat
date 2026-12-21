"""Shared test fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from liwechat.media import ios_zstd


@pytest.fixture(autouse=True)
def _isolate_ios_dict(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests independent of the developer's ~/.liwechat and of the bundled dictionary.

    Tests that exercise the bundled dictionary re-enable it explicitly with
    ``monkeypatch.setattr(ios_zstd, "USE_BUNDLED_IOS_DICT", True)``.
    """
    fake_home: Path = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(ios_zstd, "USE_BUNDLED_IOS_DICT", False)
