#!/usr/bin/env python3
"""Unified high-level WeChat workflow layer built on top of pandorafuture/wx-cli.

Reuses wx-cli's single config (keys.toml) and cache (db_storage) with zero duplicate
plaintext vaults. Adds high-value workflows inspired by yichen-wechat-local-vault:
  - freshness / refresh   : compare live WeChat DB/WAL mtimes against wx-cli cache
  - unread                : unread conversations summary
  - members               : chatroom owner, announcement, and member list
  - stats                 : message count, type breakdown, top senders, 24h distribution
  - favorites             : favorite.db parser (text/image/article/note/video_channel)
  - moments               : sns.db parser (timeline posts by contact/keyword/date)
  - pending               : awaiting-reply, @me, quote-me, name mention, @all, transfers,
                            red packets, missed calls (+ --previous / --since last)
  - transfers             : multi-currency transfer ledger & totals with dedup/conflict check
  - digest-source         : group digest workspace (sources/*.json|.md, profiles/, imgs/)
  - images                : exact packed_info_data hash lookup, wx-cli decode-image, local OCR
  - doctor-keys           : safe key & SIP diagnostics (never prints raw secret keys)

By default raw identifiers (username/wxid) are preserved so Agents can feed them directly
to `wx-cli`. Pass `--redact-identifiers` before a subcommand when exporting externally.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from message_display import (  # noqa: E402
    ENVELOPE,
    PLACEHOLDER_TYPES,
    format_message_content,
    public_value,
    redact_text,
    transfer_fields,
    transfer_text,
)
from wechat_schema import (  # noqa: E402
    message_columns as shared_message_columns,
    message_table as shared_message_table,
)

try:
    import zstandard as _zstd

    ZSTD_DECODER = _zstd.ZstdDecompressor()
except Exception:
    ZSTD_DECODER = None

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# Default True per user preference: keep wxid/username visible for direct Agent calls.
REDACT_IDENTIFIERS: ContextVar[bool] = ContextVar("redact_identifiers", default=False)

WECHAT_CONTAINER_BASE = Path(
    "~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
).expanduser()

TYPE_LABELS = {
    1: "文本",
    3: "图片",
    34: "语音",
    42: "名片",
    43: "视频",
    47: "表情",
    48: "位置",
    49: "链接/文件",
    50: "通话",
    10000: "系统",
    10002: "撤回",
}

FAVORITE_TYPE_MAP = {
    1: "text",
    2: "image",
    3: "voice",
    4: "video",
    5: "article",
    6: "location",
    7: "music",
    8: "file",
    14: "chatlog",
    16: "note",
    18: "note",
    19: "note",
    20: "video_channel",
}
FAVORITE_TYPE_FILTERS = {
    "text": (1,),
    "image": (2,),
    "voice": (3,),
    "video": (4,),
    "article": (5,),
    "location": (6,),
    "file": (8,),
    "note": (16, 18, 19),
    "video_channel": (20,),
}

FRESH_REQUIRED_DBS = (
    "contact/contact.db",
    "session/session.db",
    "message/message_0.db",
)
PENDING_MAX_WINDOW_DAYS = 14
PENDING_TRANSFER_LOOKBACK_DAYS = 3
PENDING_PRIVATE_TAIL = 30
PENDING_SHOWN_TAIL = 8
PENDING_TEXT_LIMIT = 300
PENDING_STALE_HOURS = 2
PENDING_CAPS = {
    "at_all_per_group": 2,
    "at_all_total": 30,
    "mention_per_group": 3,
    "mention_total": 30,
    "hits_total": 80,
}
TRANSFER_SETTLE_DAYS = 3
TRANSFER_OWNER_SESSIONS = 50
TRANSFER_TYPE = (2000 << 32) | 49
RED_PACKET_TYPE = (2001 << 32) | 49
QUOTE_SUBTYPE = 57
PAT_SUBTYPE = 62
CALL_TYPE = 50
SYSTEM_TYPES = {10000, 10002}
SYSTEM_ACCOUNTS = {
    "brandsessionholder",
    "brandservicesessionholder",
    "notifymessage",
    "filehelper",
    "weixin",
    "fmessage",
    "floatbottle",
    "medianote",
    "newsapp",
    "qqmail",
    "qmessage",
    "tmessage",
    "mphelper",
    "qqsafe",
    "voip",
    "voipapp",
    "masssendapp",
    "feedsapp",
    "blogapp",
    "qqfriend",
    "officialaccounts",
    "helper_entry",
    "exmail_tool",
    "userexperience_alarm",
    "notification_messages",
}
ACK_TEXT = re.compile(
    r"^(?:好的?|好滴|好嘞|嗯+|哦+|噢+|ok|okk|收到|谢谢|感谢|多谢|哈+|嘿+|行|可以|没问题|👌|👍|🙏|"
    r"\[[^\]]{1,6}\])+[!！。~～.]*$",
    re.I,
)
PENDING_COUNT_LABELS = [
    ("private_pending", "私聊待回复"),
    ("private_pending_new", "其中本期新增"),
    ("at_me", "@我"),
    ("quote_me", "引用我"),
    ("name_mention", "提到我"),
    ("at_all", "@所有人"),
    ("pending_to_me", "待收转账"),
    ("refunded_to_me", "已退还转账"),
    ("pending_from_me", "转出未收"),
    ("red_packets", "私聊红包"),
    ("missed_calls", "未接来电"),
]
TRANSFER_DIRECTIONS = {
    "in": "转入",
    "out": "转出",
    "others": "他人之间",
    "unknown": "方向未知",
    "self": "本人之间",
}
TRANSFER_CURRENCIES = {
    "￥": "CNY",
    "¥": "CNY",
    "CNY": "CNY",
    "RMB": "CNY",
    "人民币": "CNY",
    "元": "CNY",
    "USD": "USD",
    "US$": "USD",
    "HKD": "HKD",
    "HK$": "HKD",
    "EUR": "EUR",
    "€": "EUR",
    "GBP": "GBP",
    "£": "GBP",
    "JPY": "JPY",
}
TRANSFER_NUMBER = r"(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.[0-9]{1,2})?"


# ---------------------------------------------------------------------------
# wx-cli discovery & refresh
# ---------------------------------------------------------------------------


def _expand(path_str: str) -> Path:
    return Path(path_str).expanduser()


def find_wx_cli() -> str:
    found = shutil.which("wx-cli")
    if found:
        return found
    candidate = Path.home() / ".local/bin/wx-cli"
    if candidate.exists():
        return str(candidate)
    raise SystemExit("找不到 wx-cli 可执行文件，请先确认 ~/.local/bin/wx-cli 已安装")


def wx_cli_paths() -> dict[str, Path]:
    wx_cli = find_wx_cli()
    proc = subprocess.run([wx_cli, "paths", "--json"], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            raw = json.loads(proc.stdout)
            return {k: _expand(v) for k, v in raw.items() if isinstance(v, str)}
        except json.JSONDecodeError:
            pass
    return {
        "config_dir": Path.home() / "Library/Application Support/wx-cli/config",
        "keys_file": Path.home() / "Library/Application Support/wx-cli/config/keys.toml",
        "cache_root": Path.home() / "Library/Caches/wx-cli",
    }


def load_keys_meta(keys_file: Path) -> dict[str, dict]:
    """Load non-secret metadata from keys.toml (never returns raw key hex)."""
    if not keys_file.exists():
        return {}
    try:
        data = tomllib.loads(keys_file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, dict] = {}
    for acct_dir, info in (data.get("accounts") or {}).items():
        if not isinstance(info, dict):
            continue
        out[acct_dir] = {
            "account_dir": acct_dir,
            "account_id": str(info.get("account_id") or acct_dir),
            "base_wxid": str(info.get("base_wxid") or re.sub(r"_[0-9a-f]{4}$", "", acct_dir)),
            "nickname": str(info.get("nickname") or ""),
            "wechat_version": str(info.get("wechat_version") or ""),
            "extracted_at": str(info.get("extracted_at") or ""),
            "has_raw_key": bool(info.get("data_key")),
            "has_image_key": bool(info.get("image_key")),
        }
    return out


def resolve_account_context(account: str | None = None, *, require_cache: bool = True) -> dict:
    paths = wx_cli_paths()
    cache_root = paths.get("cache_root", Path.home() / "Library/Caches/wx-cli")
    keys_file = paths.get("keys_file", Path.home() / "Library/Application Support/wx-cli/config/keys.toml")
    meta = load_keys_meta(keys_file)

    candidates: list[dict] = []
    if cache_root.exists():
        for child in sorted(cache_root.iterdir()):
            db_storage = child / "db_storage"
            if child.is_dir() and db_storage.is_dir():
                m = meta.get(child.name, {})
                candidates.append(
                    {
                        "account_dir": child.name,
                        "base_wxid": m.get("base_wxid") or re.sub(r"_[0-9a-f]{4}$", "", child.name),
                        "nickname": m.get("nickname") or "",
                        "has_raw_key": bool(m.get("has_raw_key")),
                        "db_storage": db_storage,
                    }
                )

    chosen: dict | None = None
    if account:
        for item in candidates:
            if account in (item["account_dir"], item["base_wxid"], item["nickname"]):
                chosen = item
                break
        if chosen is None and account in meta:
            m = meta[account]
            chosen = {
                "account_dir": m["account_dir"],
                "base_wxid": m["base_wxid"],
                "nickname": m["nickname"],
                "has_raw_key": m["has_raw_key"],
                "db_storage": cache_root / m["account_dir"] / "db_storage",
            }
    elif candidates:
        # Prefer the account that has a raw key saved, then newest session.db mtime
        def _sort_key(item: dict) -> tuple[int, float]:
            sess = item["db_storage"] / "session/session.db"
            mtime = sess.stat().st_mtime if sess.exists() else 0.0
            return (1 if item["has_raw_key"] else 0, mtime)

        chosen = max(candidates, key=_sort_key)
    elif meta:
        first = next(iter(meta.values()))
        chosen = {
            "account_dir": first["account_dir"],
            "base_wxid": first["base_wxid"],
            "nickname": first["nickname"],
            "has_raw_key": first["has_raw_key"],
            "db_storage": cache_root / first["account_dir"] / "db_storage",
        }

    if chosen is None:
        raise SystemExit(
            "未找到可用的 wx-cli 账号缓存或密钥。请先运行 `wx-cli status` 和 `wx-cli decrypt --incremental`。"
        )
    if require_cache and not chosen["db_storage"].exists():
        raise SystemExit(
            f"账号 {chosen['account_dir']} 还没有解密缓存 ({chosen['db_storage']})。"
            "请先运行 `wx-cli decrypt --incremental`。"
        )

    source_dir = WECHAT_CONTAINER_BASE / chosen["account_dir"]
    chosen["source_dir"] = source_dir if source_dir.exists() else None
    chosen["source_db_storage"] = (source_dir / "db_storage") if (source_dir / "db_storage").exists() else None
    chosen["keys_file"] = keys_file
    chosen["cache_root"] = cache_root
    return chosen


def run_incremental_refresh(ctx: dict) -> dict:
    wx_cli = find_wx_cli()
    cmd = [wx_cli, "decrypt", "--incremental", "--account", ctx["account_dir"]]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
    }


def _file_mtime(path: Path) -> float:
    return path.stat().st_mtime if path.exists() else 0.0


def _source_newest_mtime(source_db_path: Path) -> float:
    mt = _file_mtime(source_db_path)
    wal = Path(str(source_db_path) + "-wal")
    return max(mt, _file_mtime(wal))


def check_freshness(ctx: dict) -> dict:
    db_storage: Path = ctx["db_storage"]
    source_db_storage: Path | None = ctx.get("source_db_storage")
    now = time.time()
    cache_mtimes: dict[str, float] = {}
    stale: list[dict] = []
    gaps: list[str] = []

    check_list = list(FRESH_REQUIRED_DBS) + ["favorite/favorite.db", "sns/sns.db"]
    if db_storage.exists() and (db_storage / "message").exists():
        for p in sorted((db_storage / "message").glob("message_*.db")):
            rel = f"message/{p.name}"
            if rel not in check_list:
                check_list.append(rel)

    for rel in check_list:
        cpath = db_storage / rel
        cm = _file_mtime(cpath)
        cache_mtimes[rel] = cm
        if rel in FRESH_REQUIRED_DBS and cm == 0.0:
            gaps.append(f"缺少缓存库: {rel}")
            continue
        if source_db_storage is not None:
            spath = source_db_storage / rel
            if spath.exists():
                sm = _source_newest_mtime(spath)
                if sm > cm + 1.0:
                    lag_sec = int(sm - cm)
                    stale.append(
                        {
                            "db": rel,
                            "source_mtime": fmt_minute(sm),
                            "cache_mtime": fmt_minute(cm) if cm else "missing",
                            "lag_seconds": lag_sec,
                        }
                    )

    newest_cache = max((m for m in cache_mtimes.values() if m > 0), default=0.0)
    core_cache = min((cache_mtimes.get(rel, 0.0) for rel in FRESH_REQUIRED_DBS if cache_mtimes.get(rel, 0.0) > 0), default=0.0)
    age_minutes = int((now - core_cache) / 60) if core_cache else None
    is_stale = bool(stale) or bool(gaps) or (core_cache > 0 and (now - core_cache) > PENDING_STALE_HOURS * 3600)

    if stale:
        gaps.append(f"发现 {len(stale)} 个数据库（含 WAL）比 wx-cli 缓存更新，查询时将自动执行增量刷新（或手动运行 `wx-cli decrypt --incremental`）")
    if core_cache and (now - core_cache) > PENDING_STALE_HOURS * 3600:
        gaps.append(f"核心缓存已超过 {PENDING_STALE_HOURS} 小时（约 {age_minutes} 分钟未刷新）")

    return {
        "account_dir": ctx["account_dir"],
        "cache_db_storage": str(db_storage),
        "source_db_storage": str(source_db_storage) if source_db_storage else "",
        "core_cache_time": fmt_minute(core_cache) if core_cache else "",
        "newest_cache_time": fmt_minute(newest_cache) if newest_cache else "",
        "core_cache_ts": int(core_cache) if core_cache else 0,
        "age_minutes": age_minutes,
        "is_stale": is_stale,
        "stale_dbs": stale,
        "gaps": gaps,
    }


def maybe_refresh(ctx: dict, refresh: bool = False, *, no_refresh: bool = False) -> dict | None:
    """Auto-refresh stale wx-cli cache by default so queries always reflect latest WeChat data.

    Pass `no_refresh=True` (via `--no-refresh`) to read the existing cache snapshot without
    running `wx-cli decrypt --incremental`. Pass `refresh=True` (via `--refresh`) to force
    an incremental decrypt even if mtimes look fresh.
    """
    if no_refresh:
        return None
    if not refresh:
        info = check_freshness(ctx)
        if not info["is_stale"]:
            return None
        # Only skip auto-refresh when there is no live source DB to decrypt from.
        if not info.get("source_db_storage"):
            return None
        if not info.get("stale_dbs") and not any(g.startswith("缺少缓存库:") for g in info.get("gaps", [])):
            # Cache is older than threshold by wall-clock, but no source DB/WAL changed.
            return None
    res = run_incremental_refresh(ctx)
    if not res["ok"]:
        raise SystemExit(f"增量刷新失败: {res['stderr'] or res['stdout']}")
    return res


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def fmt_minute(ts: int | float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def fmt_sec(ts: int | float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")


def safe_name(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", (value or "").strip()).strip("_.")
    return (cleaned or "unnamed")[:64]


def clip(text: str, limit: int = PENDING_TEXT_LIMIT) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def display_text(text: str, limit: int = PENDING_TEXT_LIMIT) -> str:
    return clip(format_message_content(1, text), limit)


def chat_key(username: str) -> str:
    return hashlib.md5(username.encode("utf-8")).hexdigest()[:10]


def xml_field(text: str, tag: str) -> str:
    match = re.search(rf"<{tag}>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</{tag}>", text, re.S)
    return html.unescape(match.group(1)).strip() if match else ""


def is_private_chat(username: str) -> bool:
    return (
        bool(username)
        and "@chatroom" not in username
        and not username.startswith(("gh_", "@"))
        and username not in SYSTEM_ACCOUNTS
    )


def parse_time(value: str | None, *, end_of_day: bool = False) -> int | None:
    if not value:
        return None
    s = value.strip()
    if not s:
        return None
    if re.fullmatch(r"\d{9,11}", s):
        return int(s)
    now = datetime.now()
    low = s.lower()
    if low == "now":
        return int(now.timestamp())
    if low == "today":
        dt = now.replace(hour=23 if end_of_day else 0, minute=59 if end_of_day else 0, second=59 if end_of_day else 0, microsecond=0)
        return int(dt.timestamp())
    if low == "yesterday":
        dt = (now - timedelta(days=1)).replace(hour=23 if end_of_day else 0, minute=59 if end_of_day else 0, second=59 if end_of_day else 0, microsecond=0)
        return int(dt.timestamp())
    rel = re.fullmatch(r"(\d+)([smhdw])", low)
    if rel:
        num, unit = int(rel.group(1)), rel.group(2)
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        return int(now.timestamp()) - num * mult
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.strptime(s, "%Y-%m-%d")
        if end_of_day:
            dt = dt.replace(hour=23, minute=59, second=59)
        return int(dt.timestamp())
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
        try:
            return int(datetime.strptime(s, fmt).timestamp())
        except ValueError:
            pass
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        raise SystemExit(
            f"无法解析时间: {value!r}。支持格式：Unix 秒、相对时间(30d/12h/90m/2w)、today/yesterday/now、2026-12-01、2026-12-01T08:00"
        )


def output(data, fmt: str, render=None) -> None:
    if REDACT_IDENTIFIERS.get():
        data = public_value(data, include_identifiers=False)
    else:
        data = public_value(data, include_identifiers=True)
    if fmt == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(render(data) if render else data)


def write_private_output(path: Path, body, fmt: str, render=None) -> None:
    data = public_value(body, include_identifiers=not REDACT_IDENTIFIERS.get())
    text = json.dumps(data, ensure_ascii=False, indent=2) if fmt == "json" else (render(data) if render else str(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write(text.rstrip() + "\n")
    os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# SQLite helpers (strictly read-only on wx-cli cache)
# ---------------------------------------------------------------------------


def connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def table_exists(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}


def split_msg_type(local_type: int | None) -> tuple[int, int]:
    if local_type is None:
        return 0, 0
    val = int(local_type)
    return val & 0xFFFFFFFF, (val >> 32) & 0xFFFFFFFF


def type_label(local_type: int | None) -> str:
    base, sub = split_msg_type(local_type)
    if base == 49:
        return {
            4: "链接",
            5: "链接",
            6: "文件",
            19: "聊天记录",
            33: "小程序",
            36: "小程序",
            51: "视频号",
            57: "引用",
            62: "拍一拍",
            63: "视频号",
            2000: "转账",
            2001: "红包",
            2003: "红包",
        }.get(sub, "链接/文件")
    return TYPE_LABELS.get(base, f"type={base}")


def decode_value(value, compression_flag=None) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    data = bytes(value)
    if (data.startswith(ZSTD_MAGIC) or compression_flag == 4) and ZSTD_DECODER:
        try:
            data = ZSTD_DECODER.decompress(data, max_output_size=1_000_000)
        except Exception:
            return "[压缩消息解码失败]"
    try:
        return data.decode("utf-8", errors="replace")
    except Exception:
        return "[二进制内容]"


def parse_sender_prefix(content: str) -> tuple[str, str]:
    if ":\n" not in content:
        return "", content
    sender, text = content.split(":\n", 1)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?:@openim)?", sender):
        return sender, text
    return "", content


def load_contacts(db_storage: Path) -> tuple[dict[str, dict], dict[int, str]]:
    contact_db = db_storage / "contact/contact.db"
    if not contact_db.exists():
        return {}, {}
    contacts: dict[str, dict] = {}
    id_to_username: dict[int, str] = {}
    with closing(connect_ro(contact_db)) as con:
        if not table_exists(con, "contact"):
            return {}, {}
        for row in con.execute("SELECT * FROM contact"):
            item = dict(row)
            username = str(item.get("username") or "")
            if not username:
                continue
            cid = item.get("id")
            if cid is not None:
                try:
                    id_to_username[int(cid)] = username
                except (TypeError, ValueError):
                    pass
            nick = str(item.get("nick_name") or "")
            remark = str(item.get("remark") or "")
            alias = str(item.get("alias") or "")
            display = remark or nick or alias or username
            contacts[username] = {
                "username": username,
                "display_name": display,
                "remark": remark,
                "nick_name": nick,
                "alias": alias,
                "description": str(item.get("description") or ""),
                "avatar_url": str(item.get("small_head_url") or item.get("big_head_url") or ""),
                "is_group": "@chatroom" in username,
                "is_subscription": username.startswith("gh_"),
                "local_type": item.get("local_type"),
                "chat_room_notify": item.get("chat_room_notify"),
            }
    return contacts, id_to_username


def display_name(username: str, contacts: dict[str, dict]) -> str:
    return contacts.get(username, {}).get("display_name") or username


def resolve_chat(query: str, contacts: dict[str, dict]) -> dict | None:
    if query in contacts:
        return contacts[query]
    if query.startswith("wxid_") or "@chatroom" in query or query.startswith("gh_") or query == "filehelper":
        return {
            "username": query,
            "display_name": contacts.get(query, {}).get("display_name", query),
            "is_group": "@chatroom" in query,
        }
    q = query.lower()
    exact = [c for c in contacts.values() if q == c["display_name"].lower() or q == c["remark"].lower() or q == c["nick_name"].lower()]
    if exact:
        exact.sort(key=lambda c: (not c["is_group"], c["username"]))
        return exact[0]
    fuzzy = [
        c
        for c in contacts.values()
        if any(q in str(c.get(field) or "").lower() for field in ("display_name", "remark", "nick_name", "alias", "username"))
    ]
    return fuzzy[0] if fuzzy else None


def message_dbs(db_storage: Path) -> list[Path]:
    msg_dir = db_storage / "message"
    if not msg_dir.exists():
        return []
    return sorted(p for p in msg_dir.glob("message_*.db") if re.fullmatch(r"message_\d+\.db", p.name))


def message_table(username: str) -> str:
    return shared_message_table(username)


def load_name2id(con: sqlite3.Connection) -> dict[int, str]:
    mapping: dict[int, str] = {}
    if not table_exists(con, "Name2Id"):
        return mapping
    try:
        for row in con.execute("SELECT rowid, user_name FROM Name2Id"):
            if row["user_name"]:
                mapping[int(row["rowid"])] = str(row["user_name"])
    except sqlite3.Error:
        return {}
    return mapping


def session_rows(db_storage: Path, contacts: dict[str, dict], *, only_unread: bool = False, limit: int | None = None) -> list[dict]:
    sess_db = db_storage / "session/session.db"
    if not sess_db.exists():
        return []
    rows: list[dict] = []
    with closing(connect_ro(sess_db)) as con:
        if not table_exists(con, "SessionTable"):
            return []
        where = "WHERE unread_count > 0" if only_unread else ""
        sql = (
            f"SELECT username, unread_count, summary, last_timestamp, sort_timestamp, is_hidden "
            f"FROM SessionTable {where} ORDER BY COALESCE(sort_timestamp, last_timestamp, 0) DESC"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        for row in con.execute(sql):
            username = str(row["username"] or "")
            if not username or username.startswith("@placeholder_"):
                continue
            ts = int(row["sort_timestamp"] or row["last_timestamp"] or 0)
            summary = decode_value(row["summary"])
            if ENVELOPE.search(html.unescape(summary)):
                summary = format_message_content(1, summary)
            rows.append(
                {
                    "username": username,
                    "display_name": display_name(username, contacts),
                    "is_group": "@chatroom" in username,
                    "unread": int(row["unread_count"] or 0),
                    "is_hidden": bool(row["is_hidden"]),
                    "timestamp": ts,
                    "time": fmt_minute(ts),
                    "summary": clip(summary, 160),
                }
            )
    return rows


# ---------------------------------------------------------------------------
# Commands: freshness, refresh, unread, members, stats, favorites, moments
# ---------------------------------------------------------------------------


def command_freshness(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account, require_cache=False)
    info = check_freshness(ctx)
    if args.format == "json":
        output(info, "json")
    else:
        lines = [
            f"账号: {info['account_dir']}",
            f"缓存目录: {info['cache_db_storage']}",
            f"核心缓存时间: {info['core_cache_time'] or '无'}（约 {info['age_minutes']} 分钟前）" if info["age_minutes"] is not None else "核心缓存时间: 无",
            f"状态: {'需要刷新 ⚠️' if info['is_stale'] else '新鲜 ✅'}",
        ]
        for s in info["stale_dbs"]:
            lines.append(f"  - 落后: {s['db']}（源 {s['source_mtime']} > 缓存 {s['cache_mtime']}，差 {s['lag_seconds']}s）")
        for g in info["gaps"]:
            lines.append(f"  ! {g}")
        print("\n".join(lines))


def command_refresh(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account, require_cache=False)
    res = run_incremental_refresh(ctx)
    info = check_freshness(ctx)
    payload = {"refresh": res, "freshness": info}
    if args.format == "json":
        output(payload, "json")
    else:
        print("增量刷新成功 ✅" if res["ok"] else f"增量刷新失败 ❌: {res['stderr']}")
        if res["stdout"]:
            print(res["stdout"])
        print(f"核心缓存时间: {info['core_cache_time']}｜状态: {'仍有缺口' if info['is_stale'] else '新鲜 ✅'}")
        for g in info["gaps"]:
            print(f"  ! {g}")
    if not res["ok"]:
        sys.exit(1)


def command_unread(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    contacts, _ = load_contacts(ctx["db_storage"])
    rows = session_rows(ctx["db_storage"], contacts, only_unread=True, limit=args.limit)
    data = {"count": len(rows), "total_unread": sum(r["unread"] for r in rows), "unread": rows}

    def render(shown: dict) -> str:
        if not shown["unread"]:
            return "当前没有未读会话"
        lines = [f"未读会话 {shown['count']} 个（共 {shown['total_unread']} 条未读）"]
        for r in shown["unread"]:
            kind = "群" if r["is_group"] else "私"
            lines.append(f"- [{kind}] {r['display_name']} ({r['username']}) · 未读 {r['unread']} · {r['time']} · {r['summary']}")
        return "\n".join(lines)

    output(data, args.format, render)


def command_members(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    db_storage = ctx["db_storage"]
    contacts, _ = load_contacts(db_storage)
    group = resolve_chat(args.group, contacts)
    if not group or not group.get("is_group"):
        raise SystemExit(f"找不到群聊: {args.group}")

    owner_username = ""
    owner_name = ""
    announcement = ""
    members: list[dict] = []
    contact_db = db_storage / "contact/contact.db"
    with closing(connect_ro(contact_db)) as con:
        room = con.execute("SELECT id FROM contact WHERE username=?", (group["username"],)).fetchone()
        if room:
            room_id = room["id"]
            if table_exists(con, "chat_room"):
                owner_row = con.execute("SELECT owner FROM chat_room WHERE id=?", (room_id,)).fetchone()
                if owner_row and owner_row["owner"]:
                    owner_username = str(owner_row["owner"])
                    owner_name = display_name(owner_username, contacts)
            if table_exists(con, "chat_room_info_detail"):
                detail_row = con.execute(
                    "SELECT announcement_ FROM chat_room_info_detail WHERE username_=?", (group["username"],)
                ).fetchone()
                if detail_row and detail_row["announcement_"]:
                    announcement = str(detail_row["announcement_"]).strip()
            if table_exists(con, "chatroom_member"):
                ids = [r["member_id"] for r in con.execute("SELECT member_id FROM chatroom_member WHERE room_id=?", (room_id,))]
                if ids:
                    # Batch to respect SQLite variable limit
                    for i in range(0, len(ids), 500):
                        chunk = ids[i : i + 500]
                        ph = ",".join("?" for _ in chunk)
                        for r in con.execute(
                            f"SELECT username, nick_name, remark, alias FROM contact WHERE id IN ({ph})", chunk
                        ):
                            uname = str(r["username"] or "")
                            members.append(
                                {
                                    "username": uname,
                                    "display_name": r["remark"] or r["nick_name"] or r["alias"] or uname,
                                    "remark": str(r["remark"] or ""),
                                    "nick_name": str(r["nick_name"] or ""),
                                    "alias": str(r["alias"] or ""),
                                    "is_owner": uname == owner_username,
                                }
                            )

    if not members:
        st = collect_stats(db_storage, group, contacts, None, None)
        members = [
            {"display_name": s["name"], "username": s["sender_username"], "message_count": s["count"], "is_owner": False}
            for s in st["top_senders"]
        ]

    members.sort(key=lambda m: (not m.get("is_owner", False), m.get("display_name", "")))
    data = {
        "group": group["display_name"],
        "username": group["username"],
        "owner": owner_name,
        "owner_username": owner_username,
        "announcement": announcement,
        "member_count": len(members),
        "members": members,
    }

    def render(shown: dict) -> str:
        lines = [f"{shown['group']} ({shown['username']}) 群成员（{shown['member_count']} 人）"]
        if shown.get("owner"):
            lines.append(f"群主: {shown['owner']} ({shown['owner_username']})")
        if shown.get("announcement"):
            lines.append(f"公告: {clip(shown['announcement'], 200)}")
        for idx, m in enumerate(shown["members"][: args.limit], 1):
            suffix = " [群主]" if m.get("is_owner") else ""
            cnt = f" - {m['message_count']}条" if "message_count" in m else ""
            lines.append(f"{idx}. {m['display_name']} ({m['username']}){suffix}{cnt}")
        if shown["member_count"] > args.limit:
            lines.append(f"... 共 {shown['member_count']} 人（可用 --limit 调大查看）")
        return "\n".join(lines)

    output(data, args.format, render)


def find_chat_tables(db_storage: Path, username: str) -> list[tuple[Path, str]]:
    table = message_table(username)
    hits: list[tuple[Path, str]] = []
    for path in message_dbs(db_storage):
        with closing(connect_ro(path)) as con:
            if table_exists(con, table):
                hits.append((path, table))
    return hits


def collect_stats(
    db_storage: Path, chat: dict, contacts: dict[str, dict], start_ts: int | None, end_ts: int | None
) -> dict:
    total = 0
    type_counts: dict[str, int] = {}
    sender_counts: dict[str, int] = {}
    sender_usernames: dict[str, str] = {}
    hourly = {h: 0 for h in range(24)}
    for db_path, table in find_chat_tables(db_storage, chat["username"]):
        with closing(connect_ro(db_path)) as con:
            name2id = load_name2id(con)
            cols = shared_message_columns(table_columns(con, table), legacy_mac=True)
            clauses, params = [], []
            if start_ts is not None:
                clauses.append(f"{cols['create_time']} >= ?")
                params.append(start_ts)
            if end_ts is not None:
                clauses.append(f"{cols['create_time']} <= ?")
                params.append(end_ts)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            for row in con.execute(
                f"SELECT {cols['local_type']} AS local_type, COUNT(*) AS count FROM [{table}] {where} GROUP BY {cols['local_type']}",
                params,
            ):
                label = type_label(row["local_type"])
                cnt = int(row["count"] or 0)
                type_counts[label] = type_counts.get(label, 0) + cnt
                total += cnt
            for row in con.execute(
                f"SELECT {cols['real_sender_id']} AS sender_id, COUNT(*) AS count FROM [{table}] {where} GROUP BY {cols['real_sender_id']}",
                params,
            ):
                sid = row["sender_id"]
                suser = name2id.get(int(sid), "") if sid is not None else ""
                sname = display_name(suser, contacts) if suser else str(sid)
                sender_counts[sname] = sender_counts.get(sname, 0) + int(row["count"] or 0)
                sender_usernames.setdefault(sname, suser)
            for row in con.execute(
                f"SELECT cast(strftime('%H', {cols['create_time']}, 'unixepoch', 'localtime') as integer) AS hour, "
                f"COUNT(*) AS count FROM [{table}] {where} GROUP BY hour",
                params,
            ):
                if row["hour"] is not None:
                    hourly[int(row["hour"])] += int(row["count"] or 0)
    return {
        "total": total,
        "type_breakdown": dict(sorted(type_counts.items(), key=lambda x: x[1], reverse=True)),
        "top_senders": [
            {"name": name, "sender_username": sender_usernames.get(name, ""), "count": count}
            for name, count in sorted(sender_counts.items(), key=lambda x: x[1], reverse=True)[:15]
        ],
        "hourly": hourly,
    }


def command_stats(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    contacts, _ = load_contacts(ctx["db_storage"])
    chat = resolve_chat(args.chat, contacts)
    if not chat:
        raise SystemExit(f"找不到聊天对象: {args.chat}")
    st = collect_stats(
        ctx["db_storage"], chat, contacts, parse_time(args.since), parse_time(args.until, end_of_day=True)
    )
    data = {"chat": chat["display_name"], "username": chat["username"], "is_group": chat.get("is_group", False), **st}

    def render(shown: dict) -> str:
        lines = [f"{shown['chat']} ({shown['username']}) 统计", f"消息总数: {shown['total']}", "", "消息类型:"]
        for label, cnt in shown["type_breakdown"].items():
            pct = cnt / shown["total"] * 100 if shown["total"] else 0
            lines.append(f"  {label}: {cnt} ({pct:.1f}%)")
        lines.extend(["", "发言排行:"])
        for item in shown["top_senders"][:10]:
            lines.append(f"  {item['name']}: {item['count']}")
        lines.extend(["", "24小时分布:"])
        mx = max(shown["hourly"].values()) if shown["hourly"] else 0
        for h in range(24):
            cnt = shown["hourly"].get(h, 0)
            bar = "#" * (int(cnt / mx * 24) if mx else 0)
            lines.append(f"  {h:02d}:00 | {bar} {cnt}")
        return "\n".join(lines)

    output(data, args.format, render)


def parse_favorite(content: str, fav_type: int) -> str:
    if not content:
        return ""
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", content, re.I):
        return "[安全跳过: 不支持的 XML]"
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return "[无法解析收藏 XML]"
    item = root if root.tag == "favitem" else root.find(".//favitem")
    if item is None:
        return ""
    if fav_type == 1:
        return (item.findtext("desc") or "").strip()
    if fav_type == 2:
        return "[图片收藏]"
    if fav_type == 5:
        title = (item.findtext(".//pagetitle") or "").strip()
        desc = (item.findtext(".//pagedesc") or "").strip()
        link = (item.findtext(".//link") or "").strip()
        out = f"{title} - {desc}" if desc else title
        return f"{out} ({link})" if link else out
    if fav_type in (16, 18, 19):
        return (item.findtext("desc") or item.findtext(".//title") or "").strip() or "[笔记]"
    if fav_type == 20:
        nickname = (item.findtext(".//nickname") or "").strip()
        desc = (item.findtext(".//desc") or "").strip()
        return " ".join(p for p in (nickname, desc) if p) or "[视频号]"
    return (item.findtext("desc") or item.findtext(".//title") or "").strip() or f"[收藏 type={fav_type}]"


def command_favorites(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    fav_db = ctx["db_storage"] / "favorite/favorite.db"
    if not fav_db.exists():
        raise SystemExit(f"找不到 favorite.db: {fav_db}")
    contacts, _ = load_contacts(ctx["db_storage"])
    where, params = [], []
    if args.type:
        type_ids = FAVORITE_TYPE_FILTERS[args.type]
        ph = ",".join("?" for _ in type_ids)
        where.append(f"type IN ({ph})")
        params.extend(type_ids)
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    kw_lower = args.query.lower() if args.query else ""
    rows: list[dict] = []
    with closing(connect_ro(fav_db)) as con:
        if not table_exists(con, "fav_db_item"):
            raise SystemExit("favorite.db 中没有 fav_db_item")
        sql = f"SELECT local_id, type, update_time, content, fromusr, realchatname FROM fav_db_item {where_sql} ORDER BY update_time DESC"
        if not kw_lower:
            sql += " LIMIT ?"
            params.append(args.limit)
        for row in con.execute(sql, params):
            ts = int(row["update_time"] or 0)
            ft = int(row["type"] or 0)
            fromusr = str(row["fromusr"] or "")
            chatusr = str(row["realchatname"] or "")
            summary = parse_favorite(row["content"] or "", ft)
            if kw_lower and kw_lower not in summary.lower():
                continue
            rows.append(
                {
                    "id": row["local_id"],
                    "type": FAVORITE_TYPE_MAP.get(ft, f"type={ft}"),
                    "timestamp": ts,
                    "time": fmt_minute(ts),
                    "summary": redact_text(summary, include_identifiers=not REDACT_IDENTIFIERS.get()),
                    "from": display_name(fromusr, contacts) if fromusr else "",
                    "sender_username": fromusr,
                    "source_chat": display_name(chatusr, contacts) if chatusr else "",
                    "chat_username": chatusr,
                }
            )
            if len(rows) >= args.limit:
                break
    data = {"count": len(rows), "favorites": rows}

    def render(shown: dict) -> str:
        if not shown["favorites"]:
            return "没有找到匹配收藏"
        blocks = []
        for r in shown["favorites"]:
            entry = f"[{r['time']}] [{r['type']}] {clip(r['summary'], 240)}"
            if r["from"]:
                entry += f"\n  来自: {r['from']} ({r['sender_username']})"
            if r["source_chat"]:
                entry += f"\n  聊天: {r['source_chat']} ({r['chat_username']})"
            blocks.append(entry)
        return "\n\n".join(blocks)

    output(data, args.format, render)


def _xml_text(root: ET.Element, path: str) -> str:
    node = root.find(path)
    return (node.text or "").strip() if node is not None else ""


def parse_moment(content: str, tid: str, db_user: str) -> dict:
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", content, re.I):
        return {"tid": tid, "username": db_user, "time": "", "timestamp": 0, "content": "[安全跳过: 不支持的 XML]", "media": [], "links": []}
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        root = ET.fromstring(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", content))
    tl = root.find("TimelineObject") if root.tag != "TimelineObject" else root
    if tl is None:
        tl = root
    media = [{"type": _xml_text(m, "type"), "url": _xml_text(m, "url"), "thumb": _xml_text(m, "thumb")} for m in tl.findall(".//media")]
    links = []
    for path in ("ContentObject/contentUrl", ".//url"):
        for n in tl.findall(path):
            if n.text and n.text.strip():
                links.append(n.text.strip())
    ct = _xml_text(tl, "createTime")
    ts = int(ct) if ct.isdigit() else 0
    return {
        "tid": tid,
        "username": _xml_text(tl, "username") or db_user,
        "nickname": _xml_text(tl, "nickname"),
        "timestamp": ts,
        "time": fmt_minute(ts),
        "content": _xml_text(tl, "contentDesc"),
        "type": _xml_text(tl, "ContentObject/contentStyle") or _xml_text(tl, "ContentObject/contentSubStyle"),
        "media_count": len(media),
        "media": media,
        "links": sorted(set(links)),
    }


def command_moments(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    sns_db = ctx["db_storage"] / "sns/sns.db"
    if not sns_db.exists():
        raise SystemExit(f"找不到 sns.db: {sns_db}")
    contacts, _ = load_contacts(ctx["db_storage"])
    usernames = set(args.username or [])
    if args.name:
        q = args.name.lower()
        for item in contacts.values():
            if any(q in str(item.get(f) or "").lower() for f in ("username", "display_name", "remark", "nick_name", "alias")):
                usernames.add(item["username"])
    start_ts = parse_time(args.since)
    end_ts = parse_time(args.until, end_of_day=True)
    posts: list[dict] = []
    scanned = 0
    kw_lower = args.keyword.lower() if args.keyword else ""
    with closing(connect_ro(sns_db)) as con:
        if usernames:
            ph = ",".join("?" for _ in usernames)
            cur = con.execute(
                f"SELECT tid, user_name, content FROM SnsTimeLine WHERE user_name IN ({ph}) ORDER BY tid DESC",
                tuple(usernames),
            )
        else:
            # Always walk newest-first by tid (SQLite PK); stop early once past start_ts
            # instead of running an unordered LIKE ... LIMIT 1000 that misses recent posts
            # and falsely matches XML wrapper tags like <SnsDataItem>.
            cur = con.execute("SELECT tid, user_name, content FROM SnsTimeLine ORDER BY tid DESC")
        max_scan = 20000 if (kw_lower or start_ts) else max(args.limit * 5, 100)
        for row in cur:
            if not row["content"]:
                continue
            scanned += 1
            if scanned > max_scan:
                break
            try:
                post = parse_moment(row["content"], str(row["tid"]), str(row["user_name"]))
            except Exception as exc:
                post = {"tid": str(row["tid"]), "username": str(row["user_name"]), "time": "", "timestamp": 0, "content": f"[无法解析 XML: {exc}]", "media_count": 0, "media": [], "links": []}
            ts = post["timestamp"]
            if start_ts and ts and ts < start_ts:
                if not usernames:
                    # tid is monotonically decreasing in createTime order; safe to stop after brief slack
                    if scanned > 200:
                        break
                continue
            if start_ts and not ts:
                continue
            if end_ts and (not ts or ts > end_ts):
                continue
            post["display_name"] = display_name(post["username"], contacts)
            if kw_lower:
                hay = " ".join(
                    [
                        post.get("content") or "",
                        post.get("nickname") or "",
                        post.get("display_name") or "",
                        " ".join(post.get("links") or []),
                    ]
                ).lower()
                if kw_lower not in hay:
                    continue
            posts.append(post)
            if not end_ts and len(posts) >= args.limit and not usernames:
                # Already newest-first; once limit is reached we can return immediately
                break
    posts.sort(key=lambda p: p["timestamp"], reverse=True)
    posts = posts[: args.limit]
    data = {"count": len(posts), "scanned": scanned, "moments": posts}

    def render(shown: dict) -> str:
        if not shown["moments"]:
            return "没有找到匹配朋友圈"
        lines = []
        for p in shown["moments"]:
            suffix = []
            if p.get("media_count"):
                suffix.append(f"{p['media_count']}个媒体")
            if p.get("links"):
                suffix.append(f"{len(p['links'])}个链接")
            header = f"[{p['time']}] {p.get('display_name') or p['username']} ({p['username']})"
            if suffix:
                header += f" ({'，'.join(suffix)})"
            lines.append(header)
            lines.append(p.get("content") or "[无文字内容]")
            for lk in p.get("links", [])[:3]:
                lines.append(f"  link: {lk}")
            lines.append("")
        return "\n".join(lines).rstrip()

    output(data, args.format, render)


# ---------------------------------------------------------------------------
# VaultScan (for pending, transfers, digest-source, images)
# ---------------------------------------------------------------------------


class VaultScan:
    def __init__(self, ctx: dict) -> None:
        self.ctx = ctx
        self.db_storage: Path = ctx["db_storage"]
        self.contacts, _ = load_contacts(self.db_storage)
        if not self.contacts:
            raise SystemExit("联系人库为空或缺失，请先运行 `wx-cli decrypt --incremental`")
        self.me = ""
        self.my_names: set[str] = set()
        self.dbs: list[tuple[sqlite3.Connection, set[str], dict[int, str]]] = []
        for path in message_dbs(self.db_storage):
            con = connect_ro(path)
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")}
            self.dbs.append((con, tables, load_name2id(con)))

    def close(self) -> None:
        for con, _, _ in self.dbs:
            con.close()

    def fetch(
        self,
        username: str,
        *,
        start: int | None = None,
        end: int | None = None,
        last: int | None = None,
        limit: int | None = None,
        local_type: int | None = None,
        local_type_base: int | None = None,
        include_packed: bool = False,
    ) -> list[dict]:
        table = message_table(username)
        rows: list[dict] = []
        for index, (con, tables, name2id) in enumerate(self.dbs):
            if table not in tables:
                continue
            avail = table_columns(con, table)
            cols = shared_message_columns(avail, legacy_mac=True)
            for k, name in (("source", "source"), ("source_flag", "WCDB_CT_source"), ("packed_info_data", "packed_info_data"), ("sort_seq", "sort_seq")):
                if name in avail:
                    cols[k] = name
            if "create_time" not in cols:
                continue
            clauses, params = [], []
            # Use WeChat 4.x covering indexes on sort_seq (and (local_type, sort_seq))
            # instead of full-table scanning and sorting by unindexed create_time.
            has_sort_seq = "sort_seq" in cols
            order_col = cols["sort_seq"] if has_sort_seq else cols["create_time"]
            if start is not None:
                if has_sort_seq:
                    clauses.append(f"{cols['sort_seq']} >= ?")
                    params.append(start * 1000)
                else:
                    clauses.append(f"{cols['create_time']} >= ?")
                    params.append(start)
            if end is not None:
                if has_sort_seq:
                    clauses.append(f"{cols['sort_seq']} <= ?")
                    params.append(end * 1000 + 999)
                else:
                    clauses.append(f"{cols['create_time']} <= ?")
                    params.append(end)
            if local_type is not None and "local_type" in cols:
                clauses.append(f"{cols['local_type']} = ?")
                params.append(local_type)
            if local_type_base is not None and "local_type" in cols:
                clauses.append(f"({cols['local_type']} & 4294967295) = ?")
                params.append(local_type_base)
            want = ["local_id", "server_id", "local_type", "create_time", "real_sender_id", "message_content", "compress_content", "compression_flag", "source", "source_flag", "sort_seq"]
            if include_packed:
                want.append("packed_info_data")
            select = ", ".join(f"{cols.get(k, 'NULL')} AS {k}" for k in want)
            sql = f"SELECT {select} FROM [{table}]"
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += f" ORDER BY {order_col} DESC"
            cap = last or limit
            if cap:
                sql += " LIMIT ?"
                params.append(cap)
            for r in con.execute(sql, params):
                rows.append(self._message(r, name2id, index, include_packed=include_packed))
        rows.sort(key=lambda m: (m["ts"], m["db"], m["local_id"]))
        if last:
            return rows[-last:]
        if limit:
            return rows[-limit:]
        return rows

    def _message(self, row: sqlite3.Row, name2id: dict[int, str], db_index: int, *, include_packed: bool = False) -> dict:
        content = decode_value(row["message_content"], row["compression_flag"]) or decode_value(row["compress_content"], row["compression_flag"])
        prefix, body = parse_sender_prefix(content)
        try:
            sender = name2id.get(int(row["real_sender_id"]), "")
        except (TypeError, ValueError):
            sender = ""
        base, sub = split_msg_type(row["local_type"])
        item = {
            "db": db_index,
            "local_id": int(row["local_id"] or 0),
            "server_id": int(row["server_id"] or 0),
            "sort_seq": int(row["sort_seq"] or 0),
            "ts": int(row["create_time"] or 0),
            "local_type": row["local_type"],
            "base": base,
            "sub": sub,
            "sender": sender or prefix,
            "body": body,
            "source": decode_value(row["source"], row["source_flag"]),
        }
        if include_packed:
            item["packed_info_data"] = row["packed_info_data"]
        return item

    def identify_self(self, tails: dict[str, list[dict]], *, allow_unknown: bool = False) -> None:
        base_wxid = self.ctx.get("base_wxid") or ""
        if base_wxid and base_wxid in self.contacts:
            self.me = base_wxid
        else:
            speakers: Counter[str] = Counter()
            for username, messages in tails.items():
                speakers.update({m["sender"] for m in messages if m["sender"] and m["sender"] != username})
            if speakers:
                ranked = speakers.most_common()
                if allow_unknown and len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
                    return
                self.me = ranked[0][0]
            elif allow_unknown:
                return
            else:
                raise SystemExit("无法确认本账号：keys.toml 未匹配且最近私聊里没有本人发言")
        c = self.contacts.get(self.me, {})
        self.my_names = {n for n in (c.get("nick_name"), c.get("remark")) if n and len(n) >= 2}

    def name_of(self, username: str, fallback: str = "未知成员") -> str:
        if username and self.me and username == self.me:
            return "我"
        name = self.contacts.get(username, {}).get("display_name") or ""
        if not name or name == username:
            return username or fallback
        return display_text(name) if ENVELOPE.search(html.unescape(name)) else name

    def contact_kind(self, username: str) -> str:
        if username.endswith("@openim"):
            return "企业微信"
        return "好友" if self.contacts.get(username, {}).get("local_type") == 1 else "非好友"

    def group_muted(self, username: str) -> bool:
        return self.contacts.get(username, {}).get("chat_room_notify") == 0

    def readable(self, msg: dict) -> str:
        body = msg["body"]
        if msg["local_type"] == TRANSFER_TYPE:
            amount, memo = xml_field(body, "feedesc"), xml_field(body, "pay_memo")
            text = f"[转账] {amount}" + (f"（备注：{memo}）" if memo else "")
        elif msg["base"] == CALL_TYPE:
            text = "[通话] " + xml_field(body, "msg")
        elif msg["base"] == 49 and msg["sub"] == QUOTE_SUBTYPE:
            text = xml_field(body, "title")
            refer = re.search(r"<refermsg>(.*?)</refermsg>", body, re.S)
            if refer:
                block = refer.group(1)
                qt = xml_field(block, "type") or "1"
                quoted = format_message_content(int(qt) if qt.isdigit() else 49, xml_field(block, "content"))
                text += f"（引用 {xml_field(block, 'displayname') or '某人'}：{clip(quoted, 80)}）"
        else:
            text = format_message_content(msg["local_type"], body)
        return display_text(text)

    def at_list(self, msg: dict) -> set[str]:
        raw = xml_field(msg["source"], "atuserlist") if "atuserlist" in msg["source"] else ""
        return {item.strip() for item in raw.split(",") if item.strip()}

    def quotes_me(self, msg: dict) -> bool:
        if not (msg["base"] == 49 and msg["sub"] == QUOTE_SUBTYPE):
            return False
        refer = re.search(r"<refermsg>(.*?)</refermsg>", msg["body"], re.S)
        return bool(refer) and xml_field(refer.group(1), "chatusr") == self.me

    def view(self, msg: dict) -> dict:
        return {
            "local_id": msg["local_id"],
            "server_id": msg["server_id"],
            "sort_seq": msg["sort_seq"],
            "time": fmt_minute(msg["ts"]),
            "ts": msg["ts"],
            "type": type_label(msg["local_type"]),
            "from": self.name_of(msg["sender"]),
            "sender_username": msg["sender"],
            "text": self.readable(msg),
        }


# ---------------------------------------------------------------------------
# pending command
# ---------------------------------------------------------------------------


def load_previous_pending(value: str | None) -> dict:
    if not value:
        return {}
    path = Path(value).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise SystemExit(f"无法读取 --previous 指定的 JSON: {path}")
    return data


def pending_window(value: str, until: int, previous: dict) -> tuple[int, str]:
    if value == "last":
        last = (previous.get("window") or {}).get("until")
        if not isinstance(last, int):
            raise SystemExit("--since last 需要用 --previous 指定上次的 pending JSON")
        since, how = last, "接上次检查"
    elif re.fullmatch(r"\d+[hd]", value):
        since = until - int(value[:-1]) * (3600 if value.endswith("h") else 86400)
        how = f"近 {value}"
    else:
        since, how = parse_time(value) or 0, "指定起点"
    floor = until - PENDING_MAX_WINDOW_DAYS * 86400
    if since < floor:
        since, how = floor, how + f"（超过 {PENDING_MAX_WINDOW_DAYS} 天，已截断）"
    return since, how


def low_signal(messages: list[dict]) -> bool:
    for m in messages:
        if m["base"] == 47 or m["base"] in SYSTEM_TYPES or (m["base"] == 49 and m["sub"] == PAT_SUBTYPE):
            continue
        if m["base"] == 1 and ACK_TEXT.match(re.sub(r"\s+", "", m["body"] or "")):
            continue
        return False
    return True


def _pending_private(scan: VaultScan, sessions: list[dict], tails: dict[str, list[dict]], since: int, floor: int, seen: set[tuple]) -> list[dict]:
    items = []
    for s in sessions:
        uname = s["username"]
        tail = tails.get(uname)
        if tail is None:
            continue
        cut = max(
            (i for i, m in enumerate(tail) if (m["sender"] == scan.me and m["base"] not in SYSTEM_TYPES) or (m["base"] == CALL_TYPE and "通话时长" in m["body"])),
            default=-1,
        )
        waiting = [m for m in tail[cut + 1 :] if m["sender"] != scan.me and m["base"] != 10002]
        if not waiting or waiting[-1]["ts"] < floor:
            continue
        key = chat_key(uname)
        items.append(
            {
                "chat": scan.name_of(uname, "未知联系人"),
                "username": uname,
                "chat_key": key,
                "kind": scan.contact_kind(uname),
                "unread": s["unread"],
                "waiting_count": len(waiting),
                "waiting_since": fmt_minute(waiting[0]["ts"]),
                "last_time": fmt_minute(waiting[-1]["ts"]),
                "last_ts": waiting[-1]["ts"],
                "new_in_window": waiting[-1]["ts"] >= since,
                "seen_before": (key, waiting[-1]["ts"]) in seen,
                "low_signal": low_signal(waiting),
                "messages": [scan.view(m) for m in waiting[-PENDING_SHOWN_TAIL:]],
            }
        )
    items.sort(key=lambda item: (item["low_signal"], -item["last_ts"]))
    return items


def _unnamed_group(scan: VaultScan, messages: list[dict]) -> str:
    counts = Counter(m["sender"] for m in messages if m["sender"] and m["sender"] != scan.me)
    names = [scan.name_of(u) for u, _ in counts.most_common(3)]
    return f"未命名群（{'、'.join(names)} 等）" if names else "未命名群"


def _pending_groups(scan: VaultScan, sessions: list[dict], since: int, until: int) -> dict[str, list[dict]]:
    hits: dict[str, list[dict]] = {"at_me": [], "quote_me": [], "name_mention": [], "at_all": []}
    for s in sessions:
        uname = s["username"]
        if "@chatroom" not in uname or s["timestamp"] < since:
            continue
        muted = scan.group_muted(uname)
        messages = scan.fetch(uname, start=since, end=until)
        group = scan.name_of(uname, "")
        if group == uname:
            group = _unnamed_group(scan, messages)
        my_times = [m["ts"] for m in messages if m["sender"] == scan.me]
        at_all_here = mention_here = 0
        for idx, msg in enumerate(messages):
            if msg["sender"] == scan.me:
                continue
            ats = scan.at_list(msg)
            text = scan.readable(msg)
            if scan.me in ats:
                kind = "at_me"
            elif scan.quotes_me(msg):
                kind = "quote_me"
            elif "notify@all" in ats or text.startswith("@所有人"):
                kind = "at_all"
            elif msg["base"] == 1 and any(n in text for n in scan.my_names):
                kind = "name_mention"
            else:
                continue
            if kind == "at_all":
                at_all_here += 1
                if at_all_here > PENDING_CAPS["at_all_per_group"]:
                    continue
            if kind == "name_mention":
                mention_here += 1
                if mention_here > PENDING_CAPS["mention_per_group"]:
                    continue
            item = {"chat": group, "username": uname, **scan.view(msg), "muted_group": muted}
            if kind != "at_all":
                item["you_spoke_after"] = any(ts > msg["ts"] for ts in my_times)
                ctx_msgs = [m for m in messages[max(0, idx - 3) : idx] if m["base"] not in SYSTEM_TYPES]
                item["context"] = [scan.view(m) for m in ctx_msgs]
            hits[kind].append(item)
    limits = {"at_all": PENDING_CAPS["at_all_total"], "name_mention": PENDING_CAPS["mention_total"]}
    for kind, items in hits.items():
        items.sort(key=lambda item: (item["muted_group"], -item["ts"]))
        del items[limits.get(kind, PENDING_CAPS["hits_total"]) :]
    return hits


def _pending_money_and_calls(scan: VaultScan, sessions: list[dict], since: int, until: int) -> tuple[dict, list[dict]]:
    lookback = min(since, until - PENDING_TRANSFER_LOOKBACK_DAYS * 86400)
    transfers: dict[str, dict] = {}
    red_packets, calls = [], []
    for s in sessions:
        uname = s["username"]
        if s["timestamp"] < lookback:
            continue
        chat = scan.name_of(uname, "未知会话")
        for msg in scan.fetch(uname, start=lookback, end=until, local_type=TRANSFER_TYPE):
            body = msg["body"]
            tid = xml_field(body, "transferid") or f"{chat_key(uname)}-{msg['ts']}"
            entry = transfers.setdefault(tid, {"chat": chat, "username": uname, "states": {}})
            state = xml_field(body, "paysubtype")
            entry["states"][state] = {"ts": msg["ts"], "sender": msg["sender"]}
            if state == "1":
                inv = xml_field(body, "invalidtime")
                entry.update(
                    {
                        "payer": xml_field(body, "payer_username") or msg["sender"],
                        "receiver": xml_field(body, "receiver_username"),
                        "amount": xml_field(body, "feedesc"),
                        "memo": xml_field(body, "pay_memo"),
                        "invalid": int(inv) if inv.isdigit() else 0,
                    }
                )
        if not is_private_chat(uname) or s["timestamp"] < since:
            continue
        window = scan.fetch(uname, start=since, end=until)
        my_times = [m["ts"] for m in window if m["sender"] == scan.me]
        for idx, msg in enumerate(window):
            if msg["sender"] == scan.me:
                continue
            if msg["local_type"] == RED_PACKET_TYPE:
                opened = any(m["base"] == 10000 and "领取" in m["body"] for m in window[idx + 1 :])
                red_packets.append({"chat": chat, "username": uname, **scan.view(msg), "opened_hint": opened})
            elif msg["base"] == CALL_TYPE and "通话时长" not in msg["body"]:
                calls.append({"chat": chat, "username": uname, **scan.view(msg), "you_contacted_after": any(ts > msg["ts"] for ts in my_times)})
    now = time.time()
    money: dict[str, list[dict]] = {"pending_to_me": [], "refunded_to_me": [], "pending_from_me": [], "red_packets": red_packets}
    for entry in transfers.values():
        states = entry["states"]
        if "1" not in states:
            continue
        settled = bool({"3", "4"} & set(states))
        view = {
            "chat": entry["chat"],
            "username": entry["username"],
            "amount": display_text(entry["amount"]),
            "memo": display_text(entry["memo"], 80),
            "time": fmt_minute(states["1"]["ts"]),
        }
        if entry["receiver"] == scan.me:
            view["from"] = scan.name_of(entry["payer"], "对方")
            if not settled:
                view["expires"] = fmt_minute(entry["invalid"]) if entry["invalid"] else ""
                view["maybe_expired"] = bool(entry["invalid"]) and entry["invalid"] < now
                money["pending_to_me"].append(view)
            elif "4" in states and states["4"]["ts"] >= since and (
                states["4"]["sender"] != scan.me or (entry["invalid"] and states["4"]["ts"] >= entry["invalid"])
            ):
                view["refunded_at"] = fmt_minute(states["4"]["ts"])
                money["refunded_to_me"].append(view)
        elif entry["payer"] == scan.me and not settled:
            view["to"] = scan.name_of(entry["receiver"], "对方")
            money["pending_from_me"].append(view)
    return money, calls


def _render_pending_text(data: dict) -> str:
    w, counts, fresh = data["window"], data["counts"], data["freshness"]
    lines = [
        f"# 待处理消息候选（{w['since_text']} → {w['until_text']}）",
        "",
        f"- 账号: {fresh['account_dir']}｜核心缓存时间: {fresh['core_cache_time']}",
        f"- 窗口: {w['how']}；私聊待回复回看 {data['pending_days']} 天，转账回看 {PENDING_TRANSFER_LOOKBACK_DAYS} 天",
        "- 数据状态: " + ("；".join(fresh["gaps"]) if fresh["gaps"] else "新鲜 ✅"),
        "- 统计: " + "｜".join(f"{label} {counts[k]}" for k, label in PENDING_COUNT_LABELS),
        "- 说明: 候选只是信号，需结合上下文判断；图片/语音内容不可见。",
        "",
        f"## 1. 私聊：对方最后发言、我还没回（近 {data['pending_days']} 天）",
    ]
    if not data["private_pending"]:
        lines.append("无")
    for item in data["private_pending"]:
        tags = [item["kind"], f"未读 {item['unread']}" if item["unread"] else "已读", f"待回 {item['waiting_count']} 条"]
        if item["seen_before"]:
            tags.append("上期已列出")
        if not item["new_in_window"]:
            tags.append("本期无新消息")
        if item["low_signal"]:
            tags.append("疑似客套/表情")
        lines.append(f"### {item['chat']} ({item['username']})（{'，'.join(tags)}；最后 {item['last_time']}）")
        lines.extend(f"- {m['time']} {m['text']}" for m in item["messages"])
        if item["waiting_count"] > len(item["messages"]):
            lines.append(f"- …更早还有 {item['waiting_count'] - len(item['messages'])} 条（自 {item['waiting_since']} 起）")
        lines.append("")
    for key, title in (
        ("at_me", "## 2. 群里 @我"),
        ("quote_me", "## 3. 群里引用我的消息"),
        ("name_mention", "## 4. 群里提到我的名字（未 @）"),
        ("at_all", f"## 5. @所有人（每群最多 {PENDING_CAPS['at_all_per_group']} 条）"),
    ):
        lines.append(title)
        items = data["groups"][key]
        if not items:
            lines.append("无")
        for item in items:
            flags = ["免打扰群" if item["muted_group"] else "提醒群"]
            if "you_spoke_after" in item:
                flags.append("之后我在该群发过言" if item["you_spoke_after"] else "之后我未在该群发言")
            lines.append(f"- {item['time']}【{item['chat']}】{item['from']}：{item['text']}（{'，'.join(flags)}）")
            for c in item.get("context", []):
                lines.append(f"  - 上文 {c['time'][11:]} {c['from']}：{clip(c['text'], 120)}")
        lines.append("")
    money = data["money"]
    lines.append("## 6. 钱")
    if not any(money.values()):
        lines.append("无")
    for item in money["pending_to_me"]:
        memo = f"，备注 {item['memo']}" if item["memo"] else ""
        expiry = f"，{'可能已过期' if item['maybe_expired'] else '截止'} {item['expires']}" if item.get("expires") else ""
        lines.append(f"- 待我收款：{item['from']} 在【{item['chat']}】{item['time']} 转 {item['amount']}{memo}{expiry}")
    for item in money["refunded_to_me"]:
        lines.append(f"- 已过期退还（我没收）：{item['from']} 在【{item['chat']}】{item['time']} 转 {item['amount']}，{item['refunded_at']} 退回")
    for item in money["pending_from_me"]:
        lines.append(f"- 我转出、对方未收：给 {item['to']}（【{item['chat']}】{item['time']}）{item['amount']}")
    for item in money["red_packets"]:
        lines.append(f"- 私聊红包：{item['chat']} {item['time']}（{'疑似已领取' if item['opened_hint'] else '未见领取记录'}）")
    lines.extend(["", "## 7. 未接/拒接来电"])
    if not data["missed_calls"]:
        lines.append("无")
    for item in data["missed_calls"]:
        lines.append(f"- {item['time']} {item['chat']}：{item['text']}（{'之后我联系过对方' if item['you_contacted_after'] else '之后我未联系对方'}）")
    return "\n".join(lines).rstrip()


def command_pending(args: argparse.Namespace) -> None:
    if args.pending_days < 1:
        raise SystemExit("--pending-days 至少为 1")
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    fresh = check_freshness(ctx)
    now = time.time()
    until = int(min(fresh["core_cache_ts"], now)) if fresh["core_cache_ts"] else int(now)
    previous = load_previous_pending(args.previous)
    since, how = pending_window(args.since, until, previous)
    seen = {(item.get("chat_key"), item.get("last_ts")) for item in previous.get("private_pending") or [] if isinstance(item, dict)}

    scan = VaultScan(ctx)
    try:
        sessions = session_rows(ctx["db_storage"], scan.contacts)
        floor = until - args.pending_days * 86400
        tails = {
            s["username"]: scan.fetch(s["username"], end=until, last=PENDING_PRIVATE_TAIL)
            for s in sessions
            if is_private_chat(s["username"]) and s["timestamp"] >= floor
        }
        scan.identify_self(tails)
        private = _pending_private(scan, sessions, tails, since, floor, seen)
        groups = _pending_groups(scan, sessions, since, until)
        money, calls = _pending_money_and_calls(scan, sessions, since, until)
    finally:
        scan.close()

    counts = {
        "private_pending": len(private),
        "private_pending_new": sum(1 for item in private if item["new_in_window"] and not item["seen_before"]),
        **{k: len(v) for k, v in groups.items()},
        **{k: len(v) for k, v in money.items()},
        "missed_calls": len(calls),
    }
    data = {
        "generated_at": fmt_minute(now),
        "window": {"since": since, "until": until, "since_text": fmt_minute(since), "until_text": fmt_minute(until), "how": how},
        "pending_days": args.pending_days,
        "freshness": fresh,
        "counts": counts,
        "private_pending": private,
        "groups": groups,
        "money": money,
        "missed_calls": calls,
    }
    if not args.output:
        output(data, args.format, _render_pending_text)
        return
    path = Path(args.output).expanduser()
    write_private_output(path, data, args.format, _render_pending_text)
    summary = {"output": str(path), "window": data["window"], "freshness_gaps": fresh["gaps"], "counts": counts}
    output(
        summary,
        args.format,
        lambda s: "\n".join(
            [
                f"窗口：{s['window']['since_text']} → {s['window']['until_text']}（{s['window']['how']}）",
                "统计：" + "｜".join(f"{label} {s['counts'][k]}" for k, label in PENDING_COUNT_LABELS),
                *(["数据缺口：" + "；".join(s["freshness_gaps"])] if s["freshness_gaps"] else []),
                f"完整结果：{s['output']}",
            ]
        ),
    )


# ---------------------------------------------------------------------------
# transfers command
# ---------------------------------------------------------------------------


def transfer_money(text: str) -> tuple[Decimal | None, str | None]:
    currencies = "|".join(re.escape(c) for c in TRANSFER_CURRENCIES)
    m = re.fullmatch(rf"\s*(?:({currencies})\s*({TRANSFER_NUMBER})|({TRANSFER_NUMBER})\s*({currencies}))\s*", text or "")
    if not m:
        return None, None
    currency = TRANSFER_CURRENCIES[m[1] or m[4]]
    value = Decimal((m[2] or m[3]).replace(",", ""))
    if value <= 0 or (currency == "JPY" and value != value.to_integral_value()):
        return None, None
    return value, currency


def _transfer_status(entry: dict, until: int) -> tuple[str, int]:
    states, inv = entry["states"], entry["invalid"]
    if entry.get("conflict") or entry.get("missing_id") or len(entry.get("usernames", ())) > 1:
        return "状态未知", 0
    sent = states["1"]["ts"]
    events = [(ev["ts"], st) for st, ev in states.items() if st != "1" and sent <= ev["ts"] <= until]
    if events:
        latest = max(ts for ts, _ in events)
        latest_states = {st for ts, st in events if ts == latest}
        if len(latest_states) != 1:
            return "状态未知", latest
        st = latest_states.pop()
        if st == "3":
            return "已收款", latest
        if st == "4":
            accepted = any(s == "3" for _, s in events)
            return ("超时退还" if inv and latest >= inv and not accepted else "已退还"), latest
        return "状态未知", latest
    if inv and inv <= until:
        return "已过期未收", 0
    return "待收款", 0


def _transfer_total_text(values: dict[str, Decimal], *, signed: bool = False) -> str:
    parts = []
    for c, v in sorted(values.items() or [("CNY", Decimal(0))]):
        sign = ("+" if v >= 0 else "-") if signed else ""
        amt = f"￥{abs(v):,.2f}" if c == "CNY" else f"{c} {abs(v):,.2f}"
        parts.append(sign + amt)
    return " / ".join(parts)


def command_transfers(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    start, end = parse_time(args.since), parse_time(args.until, end_of_day=True)
    if start is not None and end is not None and start > end:
        raise SystemExit("--since 晚于 --until")
    fresh = check_freshness(ctx)
    now = time.time()
    until = int(min(fresh["core_cache_ts"], now)) if fresh["core_cache_ts"] else int(now)

    scan = VaultScan(ctx)
    try:
        sessions = session_rows(ctx["db_storage"], scan.contacts)
        private = [s["username"] for s in sessions if is_private_chat(s["username"])][:TRANSFER_OWNER_SESSIONS]
        scan.identify_self({u: scan.fetch(u, end=until, last=PENDING_PRIVATE_TAIL) for u in private}, allow_unknown=True)
        if not scan.me:
            fresh["gaps"].append("无法确认本账号，所有转账方向未知，未计入收支合计")
        if args.chat:
            chats = []
            for q in args.chat:
                c = resolve_chat(q, scan.contacts)
                if not c:
                    raise SystemExit(f"找不到聊天对象: {q}")
                chats.append(c["username"])
        else:
            tables = set().union(*(t for _, t, _ in scan.dbs)) if scan.dbs else set()
            known = dict.fromkeys([*scan.contacts, *(s["username"] for s in sessions)])
            chats = [u for u in known if message_table(u) in tables]

        margin = TRANSFER_SETTLE_DAYS * 86400
        fetch_end = min(end + margin, until) if end is not None else until
        entries: dict[tuple, dict] = {}
        unmatched = 0
        for uname in sorted(set(chats)):
            msgs = scan.fetch(uname, end=fetch_end, local_type=TRANSFER_TYPE)
            msgs.sort(key=lambda m: (m["ts"], m["db"], m["local_id"], m["body"]))
            for idx, m in enumerate(msgs):
                if m["ts"] > fetch_end:
                    continue
                fields = transfer_fields(m["body"])
                if fields is None:
                    unmatched += int((start is None or m["ts"] >= start) and (end is None or m["ts"] <= end))
                    continue
                tid = fields["transferid"]
                key = ("id", tid) if tid else ("unlinked", uname, idx)
                entry = entries.setdefault(
                    key,
                    {"username": uname, "states": {}, "invalid": 0, "missing_id": not tid, "conflict": False, "identifiers": {tid}, "usernames": set(), "initiated_at": []},
                )
                entry["usernames"].add(uname)
                st = fields["paysubtype"]
                entry["identifiers"].update((uname, fields["payer_username"], fields["receiver_username"], m["sender"]))
                if st == "1":
                    entry["initiated_at"].append(m["ts"])
                    inv = fields["invalidtime"]
                    init = {
                        "payer": fields["payer_username"] or m["sender"],
                        "receiver": fields["receiver_username"],
                        "amount": fields["feedesc"],
                        "memo": fields["pay_memo"],
                        "invalid": int(inv) if re.fullmatch(r"[0-9]{1,10}", inv) else 0,
                    }
                    if "1" in entry["states"]:
                        entry["conflict"] |= any(entry[k] != v for k, v in init.items())
                        if m["ts"] >= entry["states"]["1"]["ts"]:
                            continue
                    entry.update(init)
                    entry["username"] = uname
                elif st in entry["states"] and m["ts"] < entry["states"][st]["ts"]:
                    continue
                entry["states"][st] = {"ts": m["ts"], "sender": m["sender"]}

        rows: list[dict] = []
        for entry in entries.values():
            states = entry["states"]
            first = min(ev["ts"] for ev in states.values())
            if "1" not in states:
                if (start is None or first >= start) and (end is None or first <= end):
                    unmatched += 1
                continue
            sent = states["1"]["ts"]
            if (start is not None and sent < start) or (end is not None and sent > end):
                if entry["conflict"] or len(entry["usernames"]) > 1:
                    unmatched += int(any((start is None or ts >= start) and (end is None or ts <= end) for ts in entry["initiated_at"]))
                continue
            cross_chat = len(entry["usernames"]) > 1
            payer, receiver = entry["payer"], entry["receiver"]
            if entry["conflict"] or cross_chat or not scan.me or not payer or not receiver:
                direction, other = "unknown", ""
            elif payer == receiver == scan.me:
                direction, other = "self", scan.me
            elif receiver == scan.me:
                direction, other = "in", payer
            elif payer == scan.me:
                direction, other = "out", receiver
            else:
                direction, other = "others", ""
            status, settled = _transfer_status(entry, fetch_end)
            amount, currency = transfer_money(entry["amount"])
            issues = []
            if entry["missing_id"]:
                issues.append("缺少转账 ID，无法关联收款或退款")
            if entry["conflict"]:
                issues.append("同 ID 发起内容冲突，不计入合计")
            if cross_chat:
                issues.append("跨会话 ID 重复，不计入合计")
            if direction == "unknown":
                issues.append("本人或交易双方身份不明，不计入合计")
            if amount is None:
                issues.append("金额或币种无法确认，不计入合计")
            safe = lambda txt: clip(transfer_text(txt, entry["identifiers"] if REDACT_IDENTIFIERS.get() else ()), 120)
            rows.append(
                {
                    "ts": sent,
                    "time": fmt_minute(sent),
                    "chat": "、".join(scan.name_of(u, "未知会话") for u in sorted(entry["usernames"])),
                    "username": entry["username"],
                    "direction": TRANSFER_DIRECTIONS[direction],
                    "counterpart": scan.name_of(other, "对方") if other else f"{scan.name_of(payer, '某人')} → {scan.name_of(receiver, '某人')}",
                    "amount": safe(entry["amount"]) or "金额未知",
                    "amount_value": str(amount) if amount is not None else None,
                    "currency": currency,
                    "memo": safe(entry["memo"]),
                    "status": status,
                    "issues": issues,
                    "settled_at": fmt_minute(settled),
                    "expires": fmt_minute(entry["invalid"]) if status == "待收款" and entry["invalid"] else "",
                }
            )
        rows.sort(key=lambda r: r["ts"])
    finally:
        scan.close()

    buckets = {
        "received": ("转入", "已收款"),
        "paid": ("转出", "已收款"),
        "pending_in": ("转入", "待收款"),
        "pending_out": ("转出", "待收款"),
    }
    totals, sums = {}, {}
    for k, (d, st) in buckets.items():
        picked = [r for r in rows if r["direction"] == d and r["status"] == st]
        vals: dict[str, Decimal] = {}
        unk = 0
        for r in picked:
            if r["amount_value"] is None or not r["currency"]:
                unk += 1
                continue
            vals[r["currency"]] = vals.get(r["currency"], Decimal(0)) + Decimal(r["amount_value"])
        sums[k] = vals
        totals[k] = {"count": len(picked), "amount": _transfer_total_text(vals), "unknown_amount": unk, "by_currency": {c: f"{v:.2f}" for c, v in sorted(vals.items())}}
    net = {c: sums["received"].get(c, Decimal(0)) - sums["paid"].get(c, Decimal(0)) for c in sums["received"].keys() | sums["paid"].keys()}
    totals["net"] = _transfer_total_text(net, signed=True)
    totals["net_by_currency"] = {c: f"{v:.2f}" for c, v in sorted(net.items())}
    totals["unclassified"] = sum(r["direction"] not in ("转入", "转出") or r["status"] == "状态未知" for r in rows)
    totals["returned"] = sum(1 for r in rows if r["status"] in ("已退还", "超时退还", "已过期未收"))
    if unmatched:
        fresh["gaps"].append(f"{unmatched} 组转账消息无法解析或缺少发起消息")

    data = {
        "range": {"start": fmt_minute(start) if start else "最早", "end": fmt_minute(end) if end else "最新"},
        "chats": "全部会话" if not args.chat else "、".join(args.chat),
        "data_until": fmt_minute(until),
        "count": len(rows),
        "totals": totals,
        "gaps": fresh["gaps"],
        "transfers": rows,
        "note": "仅覆盖聊天里的转账消息，不是微信支付完整账单。",
    }

    def render(shown: dict) -> str:
        t = shown["totals"]
        lines = [
            f"# 微信转账（{shown['range']['start']} → {shown['range']['end']}，{shown['chats']}）",
            f"数据截至 {shown['data_until']}，共 {shown['count']} 笔（{shown['note']}）",
            f"转入已收 {t['received']['count']} 笔 {t['received']['amount']}｜转出被收 {t['paid']['count']} 笔 {t['paid']['amount']}｜净额 {t['net']}",
            f"待我收 {t['pending_in']['count']} 笔 {t['pending_in']['amount']}｜待对方收 {t['pending_out']['count']} 笔 {t['pending_out']['amount']}｜退还/过期 {t['returned']} 笔",
        ]
        for g in shown["gaps"]:
            lines.append(f"⚠ {g}")
        lines.append("")
        for r in shown["transfers"]:
            memo = f"（备注：{r['memo']}）" if r["memo"] else ""
            status = r["status"] + (f" {r['settled_at']}" if r["settled_at"] else "")
            lines.append(f"- {r['time']} {r['direction']} {r['counterpart']} {r['amount']}{memo} · {status}")
            for iss in r["issues"]:
                lines.append(f"  注意：{iss}")
        if not shown["transfers"]:
            lines.append("这段时间没有转账")
        return "\n".join(lines).rstrip()

    output(data, args.format, render)


# ---------------------------------------------------------------------------
# digest-source command
# ---------------------------------------------------------------------------


def command_digest_source(args: argparse.Namespace) -> None:
    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    scan = VaultScan(ctx)
    try:
        group = resolve_chat(args.group, scan.contacts)
        if not group or not group.get("is_group"):
            raise SystemExit(f"找不到群聊: {args.group}")
        data_root = Path(args.data_root).expanduser() if args.data_root else Path.home() / "Documents/wechat-digests"
        folder = data_root / f"{safe_name(group['username'])}-{safe_name(group['display_name'])}"
        for sub in ("profiles", "profiles-roast", "imgs", "sources"):
            (folder / sub).mkdir(parents=True, exist_ok=True)

        start_ts = parse_time(args.since)
        if args.since_last:
            hist_path = folder / "history.json"
            if hist_path.exists():
                try:
                    hist = json.loads(hist_path.read_text(encoding="utf-8"))
                    last_ts = (hist.get("last_digest") or {}).get("last_message_timestamp")
                    if last_ts:
                        start_ts = int(last_ts) + 1
                except Exception:
                    pass
        end_ts = parse_time(args.until, end_of_day=True)
        msgs = scan.fetch(group["username"], start=start_ts, end=end_ts, limit=args.limit)
        scan.identify_self({}, allow_unknown=True)
        rows = [scan.view(m) for m in msgs]
    finally:
        scan.close()

    counts: dict[str, int] = {}
    usable = 0
    for r in rows:
        if r["type"] in ("系统", "撤回"):
            continue
        usable += 1
        s = r["from"] or "未知"
        counts[s] = counts.get(s, 0) + 1
    leaderboard = [{"name": n, "count": c} for n, c in sorted(counts.items(), key=lambda x: x[1], reverse=True)[:10]]
    active = [{"name": n, "count": c} for n, c in sorted(counts.items(), key=lambda x: x[1], reverse=True) if c >= 3]
    last_msg_ts = max((r["ts"] for r in rows), default=0)
    range_label = f"{(args.since or 'earliest')[:10]}_{(args.until or 'latest')[:10]}" if (args.since or args.until) else datetime.now().strftime("%Y-%m-%d")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    src_json = folder / "sources" / f"{stamp}-{safe_name(range_label)}.json"
    src_md = folder / "sources" / f"{stamp}-{safe_name(range_label)}.md"

    stats = {"message_count": usable, "leaderboard": leaderboard, "active_senders": active, "last_message_timestamp": last_msg_ts}
    payload = {
        "group": {"name": group["display_name"], "username": group["username"]},
        "range": {"since": args.since or "", "until": args.until or "", "since_last": args.since_last},
        "stats": stats,
        "messages": rows,
        "notes": {
            "image_content_is_opaque": True,
            "image_description_extension": str(folder / "imgs/{message_id}.txt"),
            "profiles_dir": str(folder / "profiles"),
            "profiles_roast_dir": str(folder / "profiles-roast"),
            "history_file": str(folder / "history.json"),
        },
    }
    md_lines = [
        f"# {group['display_name']} 群聊精华素材 · {range_label}",
        "",
        f"- 群 ID: {group['username']}",
        f"- 有效消息数: {usable}（总抓取 {len(rows)}）",
        "",
        "## 发言排行",
        *[f"{i}. {it['name']}: {it['count']} 条" for i, it in enumerate(leaderboard, 1)],
        "",
        "## 群友画像候选（>=3 条）",
        *([f"- {it['name']}: {it['count']} 条" for it in active] or ["- 无"]),
        "",
        "## 消息素材",
        "",
        *[f"- id={r['local_id']} time={r['time']} sender={r['from']} type={r['type']} content={r['text']}" for r in rows],
    ]
    write_private_output(src_json, payload, "json")
    write_private_output(src_md, "\n".join(md_lines), "text")

    result = {
        "folder": str(folder),
        "source_json": str(src_json),
        "source_markdown": str(src_md),
        "message_count": len(rows),
        "usable_count": usable,
        "last_message_timestamp": last_msg_ts,
        "next_step": "基于 sources/*.md 生成日报/精华；用户确认后再更新 history.json 中的 last_digest.last_message_timestamp。",
    }
    output(result, args.format, lambda d: "\n".join(f"{k}: {v}" for k, v in d.items()))


# ---------------------------------------------------------------------------
# images command (exact packed_info_data match + wx-cli decode-image + OCR)
# ---------------------------------------------------------------------------


def _run_local_ocr(img_path: Path) -> dict:
    from group_image_media import ocr_image_with_local_engine

    return ocr_image_with_local_engine(img_path)


def _decode_with_wx_cli(dat_path: Path, data_dir: Path, out_dir: Path, stem: str) -> tuple[Path | None, str]:
    wx_cli = find_wx_cli()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{stem}.png"
    proc = subprocess.run(
        [wx_cli, "decode-image", str(dat_path), "-d", str(data_dir), "-o", str(target)],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0 and target.exists() and target.stat().st_size > 0:
        return target, ""
    for ext in ("png", "jpg", "jpeg", "webp", "gif", "heic", "avif"):
        alt = out_dir / f"{stem}.{ext}"
        if alt.exists() and alt.stat().st_size > 0:
            return alt, ""
    err = (proc.stderr or proc.stdout or "").strip()
    return None, clip(err, 160) if err else f"decode-image exit {proc.returncode}"


def command_images(args: argparse.Namespace) -> None:
    from group_image_media import AttachmentFinder, extract_image_md5

    ctx = resolve_account_context(args.account)
    maybe_refresh(ctx, args.refresh, no_refresh=args.no_refresh)
    source_dir: Path | None = ctx.get("source_dir")
    attach_dir = (source_dir / "msg/attach") if source_dir and (source_dir / "msg/attach").exists() else None
    local_ids = {int(x) for x in args.local_id} if args.local_id else None

    scan = VaultScan(ctx)
    try:
        chat = resolve_chat(args.chat, scan.contacts)
        if not chat:
            raise SystemExit(f"找不到聊天对象: {args.chat}")
        msgs = scan.fetch(
            chat["username"],
            start=parse_time(args.since),
            end=parse_time(args.until, end_of_day=True),
            limit=args.limit,
            local_type_base=3,
            include_packed=True,
        )
        scan.identify_self({}, allow_unknown=True)
        finder = AttachmentFinder(attach_dir) if attach_dir else None

        out_dir = Path(args.out_dir).expanduser() if args.out_dir else (Path.home() / "Library/Caches/wx-cli/decoded-images" / safe_name(chat["username"]))
        items: list[dict] = []
        for m in msgs:
            if local_ids and m["local_id"] not in local_ids:
                continue
            packed = m.get("packed_info_data") or b""
            img_hash = extract_image_md5(bytes(packed)) if packed else None
            dat_paths = finder.find(chat["username"], img_hash) if (finder and img_hash) else []
            item: dict = {
                "local_id": m["local_id"],
                "server_id": m["server_id"],
                "time": fmt_minute(m["ts"]),
                "from": scan.name_of(m["sender"]),
                "sender_username": m["sender"],
                "packed_md5": img_hash or "",
                "dat_files": [str(p) for p in dat_paths],
            }
            if args.decode and dat_paths and source_dir:
                decoded, decode_err = _decode_with_wx_cli(dat_paths[0], source_dir, out_dir, f"{m['local_id']}_{img_hash or 'img'}")
                item["decoded_path"] = str(decoded) if decoded else ""
                if decode_err:
                    item["decode_error"] = decode_err
                if args.ocr and decoded:
                    item["ocr"] = _run_local_ocr(decoded)
            elif args.ocr and dat_paths and source_dir:
                with tempfile.TemporaryDirectory(prefix="wx-vault-ocr-") as td:
                    decoded, decode_err = _decode_with_wx_cli(dat_paths[0], source_dir, Path(td), f"{m['local_id']}")
                    if decode_err:
                        item["decode_error"] = decode_err
                    elif decoded:
                        item["ocr"] = _run_local_ocr(decoded)
            items.append(item)
        gaps = finder.gaps if finder else (["未找到微信附件目录 msg/attach"] if not attach_dir else [])
    finally:
        scan.close()

    data = {"chat": chat["display_name"], "username": chat["username"], "count": len(items), "gaps": gaps, "images": items}

    def render(shown: dict) -> str:
        lines = [f"{shown['chat']} ({shown['username']}) 图片（{shown['count']} 条）"]
        for g in shown["gaps"]:
            lines.append(f"⚠ {g}")
        for it in shown["images"]:
            status = f"附件 {len(it['dat_files'])}" if it["dat_files"] else "未找到本地附件"
            lines.append(f"- id={it['local_id']} {it['time']} {it['from']} · md5={it['packed_md5'] or '无'} · {status}")
            if it.get("decoded_path"):
                lines.append(f"  解码: {it['decoded_path']}")
            if it.get("decode_error"):
                lines.append(f"  解码失败: {it['decode_error']}")
            if it.get("ocr"):
                txt = clip(it["ocr"].get("text", ""), 200) or f"(空/错误: {it['ocr'].get('error', '')})"
                lines.append(f"  OCR({it['ocr'].get('engine', '')}): {txt}")
        return "\n".join(lines)

    output(data, args.format, render)


# ---------------------------------------------------------------------------
# doctor-keys command (safe diagnostics — never prints raw key hex)
# ---------------------------------------------------------------------------


def command_doctor_keys(args: argparse.Namespace) -> None:
    paths = wx_cli_paths()
    keys_file = paths.get("keys_file", Path.home() / "Library/Application Support/wx-cli/config/keys.toml")
    meta = load_keys_meta(keys_file)
    sip_proc = subprocess.run(["csrutil", "status"], capture_output=True, text=True)
    sip_out = (sip_proc.stdout or sip_proc.stderr).strip()
    sip_disabled = "disabled" in sip_out.lower()

    legacy_path = Path.home() / ".config/wechat-keys.json"
    legacy_keys = []
    if legacy_path.exists():
        try:
            legacy_keys = sorted(json.loads(legacy_path.read_text(encoding="utf-8")).keys())
        except Exception:
            legacy_keys = ["<unreadable>"]

    local_accounts = []
    if WECHAT_CONTAINER_BASE.exists():
        for child in sorted(WECHAT_CONTAINER_BASE.iterdir()):
            if child.is_dir() and (child / "db_storage").exists():
                m = meta.get(child.name)
                local_accounts.append(
                    {
                        "account_dir": child.name,
                        "nickname": m["nickname"] if m else "",
                        "has_wx_cli_raw_key": bool(m and m["has_raw_key"]),
                        "key_source": m["wechat_version"] if m else "",
                        "extracted_at": m["extracted_at"] if m else "",
                    }
                )

    tips = []
    missing = [a["account_dir"] for a in local_accounts if not a["has_wx_cli_raw_key"]]
    if missing:
        if sip_disabled:
            tips.append(f"以下账号尚无 wx-cli 密钥: {', '.join(missing)}。直接运行 `wx-cli key extract --timeout 120` 即可。")
        else:
            tips.append("SIP 当前为开启状态，`wx-cli key extract`（LLDB）会报 kern_return=5。")
            tips.append("选项 A：重启进入 Recovery Mode 执行 `csrutil disable`，再跑 `wx-cli key extract`。")
            tips.append("选项 B：已有 32 字节 raw_key 的话直接 `wx-cli key set <account_id> <hex_key>`（无需关 SIP）。")
            tips.append("选项 C：参考 yichen-wechat-local-vault 的 Frida 签名副本提取脚本作为备用。")
    if legacy_keys:
        tips.append(f"检测到旧版 ~/.config/wechat-keys.json（{len(legacy_keys)} 个分库 key），仅供旧脚本兼容；日常统一复用 wx-cli 的 keys.toml。")

    data = {
        "sip_status": sip_out,
        "sip_disabled": sip_disabled,
        "wx_cli_keys_file": str(keys_file),
        "accounts": local_accounts,
        "legacy_yichen_keys_file_exists": legacy_path.exists(),
        "legacy_yichen_key_names": legacy_keys,
        "recommendations": tips,
    }

    def render(shown: dict) -> str:
        lines = [
            f"SIP: {shown['sip_status']}",
            f"wx-cli 密钥文件: {shown['wx_cli_keys_file']}",
            "",
            "本机账号状态:",
        ]
        for a in shown["accounts"]:
            mark = "✅" if a["has_wx_cli_raw_key"] else "✗"
            extra = f" ({a['nickname']}, {a['key_source']}, {a['extracted_at']})" if a["has_wx_cli_raw_key"] else " (无密钥)"
            lines.append(f"  {mark} {a['account_dir']}{extra}")
        if shown["legacy_yichen_keys_file_exists"]:
            lines.append(f"\n旧版 yichen keys: 存在 ({', '.join(shown['legacy_yichen_key_names'])})")
        if shown["recommendations"]:
            lines.append("\n建议:")
            lines.extend(f"  - {t}" for t in shown["recommendations"])
        return "\n".join(lines)

    output(data, args.format, render)


# ---------------------------------------------------------------------------
# CLI parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wx_vault.py",
        description="Unified WeChat workflow layer over pandorafuture/wx-cli (reusing single keys.toml & cache).",
    )
    parser.add_argument("--account", help="Override account dir or base wxid")
    parser.add_argument(
        "--redact-identifiers",
        action="store_true",
        help="Mask username/wxid in output (default keeps raw identifiers for Agent calls)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def _add_common(p: argparse.ArgumentParser, *, refresh: bool = True) -> None:
        p.add_argument("--format", choices=("text", "json"), default="text")
        if refresh:
            p.add_argument(
                "--refresh",
                action="store_true",
                help="Force `wx-cli decrypt --incremental` even if cache looks fresh",
            )
            p.add_argument(
                "--no-refresh",
                action="store_true",
                help="Skip automatic freshness refresh and read existing cache snapshot as-is",
            )

    p_fresh = sub.add_parser("freshness", help="Check whether wx-cli cache lags behind live WeChat DB/WAL")
    _add_common(p_fresh, refresh=False)
    p_fresh.set_defaults(func=command_freshness)

    p_ref = sub.add_parser("refresh", help="Run incremental refresh via `wx-cli decrypt --incremental`")
    _add_common(p_ref, refresh=False)
    p_ref.set_defaults(func=command_refresh)

    p_unread = sub.add_parser("unread", help="List unread conversations")
    p_unread.add_argument("--limit", type=int, default=50)
    _add_common(p_unread)
    p_unread.set_defaults(func=command_unread)

    p_mem = sub.add_parser("members", help="List chatroom owner, announcement, and members")
    p_mem.add_argument("group", help="Group name or chatroom ID")
    p_mem.add_argument("--limit", type=int, default=100)
    _add_common(p_mem)
    p_mem.set_defaults(func=command_members)

    p_stats = sub.add_parser("stats", help="Message count, type breakdown, top senders, 24h distribution")
    p_stats.add_argument("chat", help="Contact or group name/ID")
    p_stats.add_argument("--since")
    p_stats.add_argument("--until")
    _add_common(p_stats)
    p_stats.set_defaults(func=command_stats)

    p_fav = sub.add_parser("favorites", help="Query WeChat favorites")
    p_fav.add_argument("--type", choices=tuple(FAVORITE_TYPE_FILTERS.keys()))
    p_fav.add_argument("--query")
    p_fav.add_argument("--limit", type=int, default=30)
    _add_common(p_fav)
    p_fav.set_defaults(func=command_favorites)

    p_mom = sub.add_parser("moments", help="Query WeChat Moments (sns.db)")
    p_mom.add_argument("--name", help="Contact display name / remark / nickname")
    p_mom.add_argument("--username", action="append", help="Exact wxid/username (repeatable)")
    p_mom.add_argument("--keyword", help="Keyword filter")
    p_mom.add_argument("--since")
    p_mom.add_argument("--until")
    p_mom.add_argument("--limit", type=int, default=30)
    _add_common(p_mom)
    p_mom.set_defaults(func=command_moments)

    p_pend = sub.add_parser("pending", help="Find awaiting-reply DMs, @me, quotes, transfers, red packets, missed calls")
    p_pend.add_argument("--since", default="48h", help="48h, 7d, last, or date")
    p_pend.add_argument("--pending-days", type=int, default=7)
    p_pend.add_argument("--previous", help="Previous pending JSON for continuation")
    p_pend.add_argument("--output", "-o", help="Write full output to private 0600 file and print summary")
    _add_common(p_pend)
    p_pend.set_defaults(func=command_pending)

    p_tr = sub.add_parser("transfers", help="Multi-currency transfer ledger and totals")
    p_tr.add_argument("--chat", action="append", help="Filter to specific chat(s)")
    p_tr.add_argument("--since")
    p_tr.add_argument("--until")
    _add_common(p_tr)
    p_tr.set_defaults(func=command_transfers)

    p_dig = sub.add_parser("digest-source", help="Create group digest source pack (sources/, profiles/, imgs/)")
    p_dig.add_argument("group", help="Group name or chatroom ID")
    p_dig.add_argument("--since")
    p_dig.add_argument("--until")
    p_dig.add_argument("--since-last", action="store_true")
    p_dig.add_argument("--data-root", help="Digest archive root (default: ~/Documents/wechat-digests)")
    p_dig.add_argument("--limit", type=int, default=2000)
    _add_common(p_dig)
    p_dig.set_defaults(func=command_digest_source)

    p_img = sub.add_parser("images", help="Locate chat images via packed_info_data md5, decode via wx-cli, optional OCR")
    p_img.add_argument("chat", help="Contact or group name/ID")
    p_img.add_argument("--since")
    p_img.add_argument("--until")
    p_img.add_argument("--local-id", action="append")
    p_img.add_argument("--limit", type=int, default=20)
    p_img.add_argument("--decode", action="store_true")
    p_img.add_argument("--ocr", action="store_true")
    p_img.add_argument("--out-dir")
    _add_common(p_img)
    p_img.set_defaults(func=command_images)

    p_dk = sub.add_parser("doctor-keys", help="Diagnose SIP, wx-cli keys, and legacy yichen keys (no secrets printed)")
    _add_common(p_dk, refresh=False)
    p_dk.set_defaults(func=command_doctor_keys)

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    REDACT_IDENTIFIERS.set(bool(args.redact_identifiers))
    args.func(args)


if __name__ == "__main__":
    main()
