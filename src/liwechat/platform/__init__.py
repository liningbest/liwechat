"""Platform adapter factory."""

from __future__ import annotations

import sys

from .base import AccountLayout, KeyExtractionError, PlatformAdapter, SandboxPermissionError
from .macos import MacOSPlatformAdapter
from .windows import WindowsPlatformAdapter


def get_platform_adapter() -> PlatformAdapter:
    """Return the platform adapter matching the current operating system."""
    if sys.platform == "darwin":
        return MacOSPlatformAdapter()
    if sys.platform == "win32":
        return WindowsPlatformAdapter()
    return MacOSPlatformAdapter()


__all__ = [
    "AccountLayout",
    "KeyExtractionError",
    "MacOSPlatformAdapter",
    "PlatformAdapter",
    "SandboxPermissionError",
    "WindowsPlatformAdapter",
    "get_platform_adapter",
]
