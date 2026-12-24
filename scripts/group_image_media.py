"""Local macOS WeChat chat image attachment lookup and offline OCR helpers.

Image attachment layout on WeChat 4.x macOS:
  msg/attach/<md5(chat_username)>/<YYYY-MM>/Img/<md5>[_h|_t].dat

This module performs strictly read-only local filesystem lookups and local OCR
(Apple Vision when PyObjC is available, falling back to local `tesseract` CLI).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

_MD5_HEX_BYTES_RE = re.compile(rb"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")
_DAT_NAME_RE = re.compile(r"(?i)^([0-9a-f]{32})(?:_([a-z0-9]+))?\.dat$")


def extract_image_md5(packed_info_data: bytes | bytearray | memoryview | None) -> str | None:
    """Extract the 32-char lowercase hex image hash stored in `packed_info_data`."""
    if not packed_info_data:
        return None
    raw = bytes(packed_info_data)
    match = _MD5_HEX_BYTES_RE.search(raw)
    if match:
        return match.group(1).decode("ascii").lower()
    return None


def _dat_priority(path: Path) -> tuple[int, str]:
    """Prefer original image, then high-resolution (_h), then thumbnail (_t)."""
    m = _DAT_NAME_RE.match(path.name)
    suffix = (m.group(2) or "").lower() if m else ""
    rank = {"": 0, "h": 1, "m": 2, "t": 3}.get(suffix, 2)
    return (rank, path.name)


class AttachmentFinder:
    """Bounded, per-chat lazy indexer for WeChat `msg/attach/<chat_md5>` directories."""

    def __init__(
        self,
        root: Path,
        *,
        max_seconds_per_chat: float = 15.0,
        max_files_per_chat: int = 300_000,
    ) -> None:
        self.root = Path(root)
        self.max_seconds_per_chat = max_seconds_per_chat
        self.max_files_per_chat = max_files_per_chat
        self._cache: dict[str, dict[str, list[Path]]] = {}
        self.gaps: list[dict[str, str]] = []

    def find(self, chat_username: str, md5_hex: str) -> list[Path]:
        if not md5_hex or not re.fullmatch(r"[0-9a-fA-F]{32}", md5_hex):
            return []
        chat_hash = hashlib.md5(chat_username.encode("utf-8")).hexdigest()
        if chat_hash not in self._cache:
            self._cache[chat_hash] = self._scan_chat(chat_hash)
        paths = self._cache[chat_hash].get(md5_hex.lower(), [])
        return sorted(paths, key=_dat_priority)

    def _scan_chat(self, chat_hash: str) -> dict[str, list[Path]]:
        chat_dir = self.root / chat_hash
        index: dict[str, list[Path]] = {}
        if chat_dir.is_symlink():
            self.gaps.append({"chat_hash": chat_hash, "reason": "symlink-chat-directory"})
            return index
        if not chat_dir.is_dir():
            return index

        deadline = time.monotonic() + self.max_seconds_per_chat
        seen = 0

        def _on_walk_error(err: OSError) -> None:
            self.gaps.append({"chat_hash": chat_hash, "reason": type(err).__name__})

        try:
            current_month = time.strftime("%Y-%m")
            months = sorted(
                (p for p in chat_dir.iterdir() if not p.is_symlink() and p.is_dir()),
                key=lambda p: (p.name != current_month, p.name),
            )
            for month_dir in months:
                for cur, dirs, files in os.walk(month_dir, followlinks=False, onerror=_on_walk_error):
                    dirs[:] = [d for d in dirs if not (Path(cur) / d).is_symlink()]
                    for fname in files:
                        seen += 1
                        if seen > self.max_files_per_chat or time.monotonic() > deadline:
                            self.gaps.append({"chat_hash": chat_hash, "reason": "scan-budget-exceeded"})
                            return index
                        m = _DAT_NAME_RE.match(fname)
                        if not m:
                            continue
                        fpath = Path(cur) / fname
                        if not fpath.is_symlink():
                            index.setdefault(m.group(1).lower(), []).append(fpath)
        except OSError as err:
            self.gaps.append({"chat_hash": chat_hash, "reason": type(err).__name__})
        return index


def _clean_ocr_lines(text: str) -> str:
    return "\n".join(line.strip() for line in (text or "").splitlines() if line.strip())


def ocr_with_macos_vision(image_path: Path) -> dict[str, str]:
    """Recognize text using macOS Apple Vision (requires PyObjC Vision/Foundation)."""
    try:
        from Foundation import NSURL  # type: ignore
        from Vision import VNImageRequestHandler, VNRecognizeTextRequest  # type: ignore

        req = VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLevel_(0)  # Accurate level for CJK + Latin
        req.setUsesLanguageCorrection_(True)
        req.setRecognitionLanguages_(["zh-Hans", "en-US"])
        handler = VNImageRequestHandler.alloc().initWithURL_options_(
            NSURL.fileURLWithPath_(str(image_path)), None
        )
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            return {"engine": "Vision", "text": "", "error": str(err)}
        lines: list[str] = []
        for obs in req.results() or []:
            best = obs.topCandidates_(1)
            if best:
                lines.append(str(best[0].string()))
        return {"engine": "Vision", "text": _clean_ocr_lines("\n".join(lines))}
    except Exception as exc:
        return {"engine": "Vision", "text": "", "error": type(exc).__name__}


def ocr_with_tesseract(image_path: Path) -> dict[str, str]:
    """Recognize text using local `tesseract` binary (zh + en if chi_sim is installed)."""
    cmd = shutil.which("tesseract")
    if not cmd:
        for candidate in ("/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
            if Path(candidate).is_file():
                cmd = candidate
                break
    if not cmd:
        return {"engine": "Tesseract", "text": "", "error": "tesseract_not_found"}

    langs = "eng"
    try:
        probe = subprocess.run([cmd, "--list-langs"], capture_output=True, text=True, timeout=5)
        avail = {line.strip() for line in (probe.stdout + "\n" + probe.stderr).splitlines()}
        if "chi_sim" in avail:
            langs = "chi_sim+eng"
    except Exception:
        pass

    try:
        proc = subprocess.run(
            [cmd, str(image_path), "stdout", "-l", langs],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return {"engine": "Tesseract", "text": "", "error": (proc.stderr or "").strip()[:160] or f"exit_{proc.returncode}"}
        return {"engine": "Tesseract", "text": _clean_ocr_lines(proc.stdout)}
    except Exception as exc:
        return {"engine": "Tesseract", "text": "", "error": type(exc).__name__}


def ocr_image_with_local_engine(image_path: Path) -> dict[str, str]:
    """Run local offline OCR: prefer macOS Vision, fall back to Tesseract."""
    path = Path(image_path)
    vision = ocr_with_macos_vision(path)
    if not vision.get("error"):
        return vision
    tess = ocr_with_tesseract(path)
    if not tess.get("error"):
        return tess
    return {
        "engine": "none",
        "text": "",
        "error": f"Vision({vision.get('error')}); Tesseract({tess.get('error')})",
    }
