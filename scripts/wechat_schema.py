"""SQLite table and column helpers for macOS WeChat 4.x message databases."""

from __future__ import annotations

import hashlib
from typing import Iterable

_COLUMN_CANDIDATES: dict[str, tuple[str, ...]] = {
    "local_id": ("local_id", "id"),
    "server_id": ("server_id",),
    "local_type": ("local_type", "type"),
    "create_time": ("create_time", "timestamp"),
    "real_sender_id": ("real_sender_id", "sender_id"),
    "message_content": ("message_content", "content"),
    "compress_content": ("compress_content",),
    "compression_flag": ("WCDB_CT_message_content",),
}


def message_table(chat_username: str) -> str:
    """Return the WeChat 4.x per-chat table name `Msg_<md5(username)>`."""
    digest = hashlib.md5(chat_username.encode("utf-8")).hexdigest()
    return f"Msg_{digest}"


def message_columns(available_columns: Iterable[str], *, legacy_mac: bool = False) -> dict[str, str]:
    """Resolve logical message fields to the actual column names present in a table."""
    present = set(available_columns)
    resolved: dict[str, str] = {}
    for logical, candidates in _COLUMN_CANDIDATES.items():
        search = candidates
        if legacy_mac and logical == "local_id":
            search = (*candidates, "rowid")
        for col in search:
            if col in present or (legacy_mac and col == "rowid"):
                resolved[logical] = col
                break
    return resolved
