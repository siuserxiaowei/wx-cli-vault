"""Safe rendering, XML parsing, and field redaction for WeChat message payloads.

All helpers in this module are pure string/data transformations with zero I/O.
Raw XML envelopes, DOCTYPE/ENTITY declarations, and explicit credential tokens
are never echoed back verbatim.
"""

from __future__ import annotations

import html
import re
from typing import Any, Iterable
from xml.etree import ElementTree as ET

HIDDEN = "[已隐藏]"
HIDDEN_ID = "[内部标识已隐藏]"

_MAX_XML_BYTES = 1_000_000
_MAX_FORWARD_DEPTH = 6
_MAX_FORWARD_ENTRIES = 50

PLACEHOLDER_TYPES = frozenset({3, 34, 42, 43, 47, 48, 50})

_TYPE_FALLBACKS: dict[int, str] = {
    3: "图片",
    34: "语音",
    42: "名片",
    43: "视频",
    47: "表情",
    48: "位置",
    49: "链接/文件",
    50: "通话",
    10000: "系统消息",
    10002: "撤回消息",
}

_ID_KEYS = frozenset(
    {
        "username",
        "sender_username",
        "chat_username",
        "owner_username",
        "account_username",
        "last_msg_sender",
        "wxid",
        "alias",
        "payer_username",
        "receiver_username",
        "transferid",
    }
)

_CREDENTIAL_KEY_RE = re.compile(
    r"^(?:(?:newformat)?(?:aeskey|fileid)|cdn(?:attach|thumb|video|midimg|bigimg|smallimg)?url|"
    r"(?:encrypt|decrypt|encryption|decryption|auth|access|api)[_-]?key|"
    r"(?:(?:access|refresh)[_-]?)?token|password|secret|salt|key)$",
    re.IGNORECASE,
)

_CREDENTIAL_INLINE_RE = re.compile(
    r"(?i)(?<![\w-])(?P<head>(?:(?:newformat)?(?:aeskey|fileid)|cdn(?:attach|thumb|video|midimg|bigimg|smallimg)?url|"
    r"(?:encrypt|decrypt|encryption|decryption|auth|access|api)[_-]?key|"
    r"(?:(?:access|refresh)[_-]?)?token|password|secret|salt|key)[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;<>\"'&]+)"
)

_WXID_RE = re.compile(r"(?i)(?<![\w])wxid_[A-Za-z0-9_-]+")
_ROOM_RE = re.compile(r"(?i)(?<![\w/\\.-])[A-Za-z0-9_.-]+@(?:chatroom|openim)\b")

ENVELOPE = re.compile(
    r"<\s*(?:[\w.-]+:)?(?:sysmsg|msg|appmsg|revokemsg|recordinfo|recorditem|voicemsg|videomsg|img|emoji)\b",
    re.IGNORECASE,
)
_XML_TAG_RE = re.compile(r"<\s*(?:[!?/]|[A-Za-z_][\w:.-]*(?:\s|/?>))")
_ESCAPED_LT_RE = re.compile(r"&(?:amp;)*(?:lt|#0*60|#x0*3c);", re.IGNORECASE)
_GROUP_SENDER_PREFIX_RE = re.compile(r"\A\s*[A-Za-z0-9_.-]+(?:@(?:chatroom|openim))?:\r?\n")
_DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_TRANSFER_STATE_LABELS = {"1": "发出", "3": "已收款", "4": "已退还"}
_TRANSFER_KEYS = (
    "paysubtype",
    "transferid",
    "payer_username",
    "receiver_username",
    "feedesc",
    "pay_memo",
    "invalidtime",
)


def redact_text(text: str, *, include_identifiers: bool = False) -> str:
    """Mask explicit credential assignments and optionally mask WeChat identifiers."""
    cleaned = _CREDENTIAL_INLINE_RE.sub(lambda m: m.group("head") + HIDDEN, text)
    if not include_identifiers:
        cleaned = _WXID_RE.sub(HIDDEN_ID, cleaned)
        cleaned = _ROOM_RE.sub(HIDDEN_ID, cleaned)
    return cleaned


def public_value(value: Any, *, include_identifiers: bool = False) -> Any:
    """Return a sanitized copy of nested dicts/lists/strings safe for display or export."""
    if isinstance(value, dict):
        known_ids = {
            val
            for key, val in value.items()
            if str(key).lower() in _ID_KEYS and isinstance(val, str) and val
        }
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            if low == "raw":
                continue
            if _CREDENTIAL_KEY_RE.fullmatch(low):
                sanitized[key] = HIDDEN if item else item
            elif not include_identifiers and low in _ID_KEYS:
                sanitized[key] = HIDDEN_ID if item else item
            elif not include_identifiers and isinstance(item, str) and item in known_ids:
                sanitized[key] = HIDDEN_ID
            else:
                sanitized[key] = public_value(item, include_identifiers=include_identifiers)
        return sanitized

    if isinstance(value, (list, tuple)):
        return [public_value(entry, include_identifiers=include_identifiers) for entry in value]

    if isinstance(value, str):
        if ENVELOPE.search(html.unescape(value)):
            return format_message_content(1, value)
        return redact_text(value, include_identifiers=include_identifiers)

    return value


def _tag_name(elem: ET.Element) -> str:
    return str(elem.tag).rsplit("}", 1)[-1].lower()


def _direct_child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _tag_name(child) == name:
            return child
    return None


def _first_descendant(elem: ET.Element, name: str) -> ET.Element | None:
    for node in elem.iter():
        if _tag_name(node) == name:
            return node
    return None


def _safe_leaf_text(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    raw = (elem.text or "").strip()
    decoded = html.unescape(raw)
    if _XML_TAG_RE.search(decoded) or _ESCAPED_LT_RE.search(decoded):
        return "[内嵌内容已隐藏]"
    return redact_text(raw, include_identifiers=True)


def _strip_prefix_and_unescape(content: str) -> str:
    original = content.lstrip("\ufeff").strip()
    body = _GROUP_SENDER_PREFIX_RE.sub("", original, count=1).strip()
    for _ in range(2):
        if _XML_TAG_RE.search(body):
            break
        nxt = html.unescape(body)
        if nxt == body:
            break
        body = nxt
    return body if _XML_TAG_RE.search(body) else original


def _safe_parse_xml(text: str) -> ET.Element | None:
    if len(text) > _MAX_XML_BYTES or _DTD_RE.search(text):
        return None
    try:
        return ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None


def _render_sysmsg(root: ET.Element, fallback: str) -> str:
    for tag in ("replacemsg", "plain"):
        txt = _safe_leaf_text(_first_descendant(root, tag))
        if txt:
            return txt
    tmpl = _safe_leaf_text(_first_descendant(root, "template"))
    if not tmpl:
        return fallback
    replacements: dict[str, str] = {}
    for node in root.iter():
        if _tag_name(node) != "link":
            continue
        key = node.attrib.get("name", "")
        if not re.fullmatch(r"[A-Za-z0-9_]+", key):
            continue
        if node.attrib.get("hidden") == "1":
            replacements[key] = ""
            continue
        nicks = [_safe_leaf_text(n) for n in node.iter() if _tag_name(n) == "nickname"]
        nicks = [n for n in nicks if n]
        title = _safe_leaf_text(_first_descendant(node, "title"))
        replacements[key] = "、".join(nicks) or title or "[成员]"
    return re.sub(r"\$([A-Za-z0-9_]+)\$", lambda m: replacements.get(m.group(1), "[内容]"), tmpl).strip()


def _extract_forward_lines(node: ET.Element, depth: int, remaining: list[int]) -> list[str]:
    if depth >= _MAX_FORWARD_DEPTH:
        return ["[更深层转发内容已省略]"]
    info = node if _tag_name(node) == "recordinfo" else _direct_child(node, "recordinfo")
    if info is None:
        parsed = _safe_parse_xml(_strip_prefix_and_unescape(node.text or ""))
        if parsed is not None and _tag_name(parsed) == "recordinfo":
            info = parsed
    if info is None:
        return ["[转发内容无法解析]"]
    datalist = _direct_child(info, "datalist")
    if datalist is None:
        return ["[无可读转发内容]"]
    out: list[str] = []
    for item in datalist:
        if _tag_name(item) != "dataitem":
            continue
        if remaining[0] <= 0:
            out.append("[其余转发内容已省略]")
            break
        remaining[0] -= 1
        src = _safe_leaf_text(_direct_child(item, "sourcename"))
        title = _safe_leaf_text(_direct_child(item, "datatitle"))
        desc = _safe_leaf_text(_direct_child(item, "datadesc"))
        line = desc or title or "[非文本转发消息]"
        out.append(f"{src}: {line}" if src else line)
        nested = _direct_child(item, "recorditem") or _direct_child(item, "recordinfo")
        if nested is not None:
            out.extend(_extract_forward_lines(nested, depth + 1, remaining))
    return out


def transfer_fields(content: str) -> dict[str, str] | None:
    """Extract direct `<wcpayinfo>` fields from a WeChat transfer XML message."""
    root = _safe_parse_xml(_strip_prefix_and_unescape(content))
    if root is None:
        return None
    apps = [root] if _tag_name(root) == "appmsg" else [c for c in root if _tag_name(c) == "appmsg"]
    if len(apps) != 1:
        return None
    pay_nodes = [c for c in apps[0] if _tag_name(c) == "wcpayinfo"]
    if len(pay_nodes) != 1:
        return None
    pay = pay_nodes[0]
    fields: dict[str, str] = {}
    for key in _TRANSFER_KEYS:
        matches = [c for c in pay if _tag_name(c) == key]
        if len(matches) > 1 or (matches and len(matches[0])):
            return None
        fields[key] = html.unescape((matches[0].text or "").strip()) if matches else ""
    return fields


def transfer_text(text: str, identifiers: Iterable[str] = ()) -> str:
    """Sanitize transfer amount/memo text, stripping markup and optionally specific IDs."""
    decoded = html.unescape(text or "")
    if _XML_TAG_RE.search(decoded) or _ESCAPED_LT_RE.search(decoded):
        return "[内嵌内容已隐藏]"
    id_list = sorted({item for item in identifiers if item}, key=len, reverse=True)
    for ident in id_list:
        decoded = decoded.replace(ident, HIDDEN_ID)
    return redact_text(decoded, include_identifiers=not bool(id_list))


def _render_transfer(app: ET.Element) -> str:
    pay = _direct_child(app, "wcpayinfo")
    if pay is None:
        return "[转账]"
    amount = transfer_text(_safe_leaf_text(_direct_child(pay, "feedesc"))) or "金额未知"
    memo = transfer_text(_safe_leaf_text(_direct_child(pay, "pay_memo")))
    state = _TRANSFER_STATE_LABELS.get(_safe_leaf_text(_direct_child(pay, "paysubtype")), "")
    parts = [f"[转账] {amount}"]
    if memo:
        parts.append(f"（备注：{memo}）")
    if state:
        parts.append(f" · {state}")
    return "".join(parts)


def format_message_content(local_type: int | None, content: str) -> str:
    """Convert raw WeChat message content into a safe, human-readable string."""
    try:
        raw_type = int(local_type or 0)
    except (TypeError, ValueError):
        raw_type = 0
    base = raw_type & 0xFFFFFFFF
    subtype = (raw_type >> 32) & 0xFFFFFFFF
    fallback = f"[{_TYPE_FALLBACKS.get(base, '消息')}]"

    if base in PLACEHOLDER_TYPES:
        if base == 34:
            m = re.search(r'voicelength=[\"\'](\d+)[\"\']', content or "")
            if m:
                return f"[语音，约 {int(m.group(1)) / 1000:.1f} 秒]"
        return fallback

    body = _strip_prefix_and_unescape(content or "")
    has_markup = bool(_XML_TAG_RE.search(body))
    if not has_markup:
        if base != 1 and _ESCAPED_LT_RE.search(body):
            return fallback
        cleaned = redact_text(body, include_identifiers=True)
        return cleaned or ("" if base == 1 else fallback)

    if base == 1 and not ENVELOPE.search(body) and not body.startswith("<?xml"):
        if re.search(
            r"<\s*(?:(?:newformat)?(?:aeskey|fileid)|cdn\w*url|\w*key|token|password|secret|salt)\b",
            body,
            re.IGNORECASE,
        ):
            return "[含敏感字段的内容已隐藏]"
        return redact_text(body, include_identifiers=True)

    root = _safe_parse_xml(body)
    if root is None:
        return fallback

    sysmsg = _first_descendant(root, "sysmsg")
    if sysmsg is not None or base in (10000, 10002):
        return _render_sysmsg(sysmsg if sysmsg is not None else root, fallback)

    app = _first_descendant(root, "appmsg")
    if app is None and base != 49:
        return fallback
    app = app if app is not None else root

    kind = _safe_leaf_text(_direct_child(app, "type"))
    title = (
        _safe_leaf_text(_direct_child(app, "title"))
        or _safe_leaf_text(_direct_child(app, "des"))
        or _safe_leaf_text(_direct_child(app, "filename"))
    )

    if kind == "2000" or subtype == 2000:
        return _render_transfer(app)

    if kind == "19":
        rec = _direct_child(app, "recorditem")
        forwarded = "\n".join(_extract_forward_lines(rec, 0, [_MAX_FORWARD_ENTRIES])) if rec is not None else ""
        header = f"[聊天记录] {title}".strip()
        return f"{header}\n{forwarded}".strip() if forwarded else header

    tag_label = "链接/文件"
    if kind in ("4", "5", "7", "92"):
        tag_label = "链接"
    elif kind in ("33", "36", "44"):
        tag_label = "小程序"
    elif kind == "6" or subtype == 6:
        tag_label = "文件"
    elif kind in ("51", "63") or subtype in (51, 63):
        tag_label = "视频号"
    elif kind in ("2001", "2003") or subtype in (2001, 2003):
        tag_label = "红包"

    return f"[{tag_label}] {title}".strip()
