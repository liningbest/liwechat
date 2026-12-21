"""Vault core — persistent, WeChat-version-independent local archive."""

from .media_cas import MediaCAS
from .schema import SCHEMA_VERSION, init_schema, tokenize_for_fts
from .store import ContactInput, MediaInput, MessageInput, VaultStats, VaultStore

__all__ = [
    "ContactInput",
    "MediaCAS",
    "MediaInput",
    "MessageInput",
    "SCHEMA_VERSION",
    "VaultStats",
    "VaultStore",
    "init_schema",
    "tokenize_for_fts",
]
