"""Read-only lookup of DSH session files on disk.

Exposes only paths/metadata. This module never reads session contents,
never writes, never deletes and never starts/stops anything.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .dsh_pack import dsh_home

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")

SAFETY_NOTE = (
    "本操作只返回 DSH 会话在磁盘上的原始路径/文件信息，不读取、不修改、不删除任何文件。"
    "如需对会话文件做操作：以生产环境为准，先备份（复制会话目录/文件并记录校验值）并建立可回滚预案，"
    "确认失败可恢复后再执行；直接改坏会话文件会影响对应会话。"
)


def _files(directory: Path) -> list[dict]:
    rows = []
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return rows
    for entry in entries[:200]:
        if not entry.is_file():
            continue
        try:
            stat = entry.stat()
        except OSError:
            continue
        rows.append({
            "name": entry.name,
            "path": str(entry),
            "size": stat.st_size,
            "mtime": stat.st_mtime,
        })
    return rows


def resolve_session_files(session_id: str) -> dict:
    """Locate the on-disk folder/files for one DSH session (read-only)."""
    sid = str(session_id or "").strip()
    if not _SESSION_ID_RE.match(sid) or sid in (".", "..") or ".." in sid:
        raise ValueError("Invalid session_id (allowed: letters, digits, . _ -)")

    root = Path(dsh_home()) / "sessions"
    matches: list[Path] = []
    if root.is_dir():
        try:
            buckets = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            buckets = []
        for bucket in buckets:
            candidate = bucket / sid
            if bucket.is_dir() and candidate.is_dir():
                matches.append(candidate)
        direct = root / sid
        if direct.is_dir() and direct not in matches:
            matches.insert(0, direct)

    files: list[dict] = []
    primary = None
    for directory in matches:
        rows = _files(directory)
        files.extend(rows)
        if primary is None:
            preferred = next((r for r in rows if r["name"] == "session.v4.jsonl.zstd"), None)
            if preferred is None:
                preferred = next((r for r in rows if r["name"].startswith("session.") and ".jsonl" in r["name"]), None)
            if preferred is not None:
                primary = preferred["path"]

    return {
        "session_id": sid,
        "found": bool(matches),
        "dsh_home": str(dsh_home()),
        "sessions_root": str(root),
        "session_dir": str(matches[0]) if matches else None,
        "session_file": primary,
        "path": primary or (str(matches[0]) if matches else None),
        "matches": [str(m) for m in matches],
        "files": files,
        "note": SAFETY_NOTE,
    }
