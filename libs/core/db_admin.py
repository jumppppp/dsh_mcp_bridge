"""Maintenance commands for the bridge state database (``python main.py db ...``).

Read-only stats by default; ``vacuum`` rewrites the file and therefore requires
``--yes``. Never call vacuum while another bridge process is writing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

from .config import runtime_config


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(path), timeout=30.0, isolation_level=None)


def stats(path: Path) -> dict:
    conn = _connect(path)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        auto = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        rows = conn.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(data)), 0) FROM events").fetchone()
        agents = conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
        wal = Path(str(path) + "-wal")
        return {
            "path": str(path),
            "size_mb": round(pages * page_size / 1048576, 2),
            "page_size": page_size,
            "pages": pages,
            "freelist_mb": round(free * page_size / 1048576, 2),
            "auto_vacuum": auto,
            "wal_mb": round(wal.stat().st_size / 1048576, 2) if wal.is_file() else 0,
            "events": rows[0],
            "event_data_mb": round(rows[1] / 1048576, 2),
            "agents": agents,
        }
    finally:
        conn.close()


def checkpoint(path: Path) -> dict:
    conn = _connect(path)
    try:
        return {"wal_checkpoint": conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()}
    finally:
        conn.close()


def vacuum(path: Path, yes: bool) -> dict:
    if not yes:
        raise SystemExit("vacuum 会重写整个数据库并短暂加锁；确认后加 --yes")
    before = stats(path)
    conn = _connect(path)
    try:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")
        conn.execute("PRAGMA optimize")
        result = {"incremental_vacuum": conn.execute("PRAGMA incremental_vacuum").fetchall()}
    finally:
        conn.close()
    after = stats(path)
    return {"before": before, "after": after, **result}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    action = argv[0] if argv else "stats"
    path = Path(runtime_config().database)
    if not path.is_file():
        print("database not found: " + str(path), file=sys.stderr)
        return 2
    try:
        if action == "stats":
            result = stats(path)
        elif action == "checkpoint":
            result = checkpoint(path)
        elif action == "vacuum":
            result = vacuum(path, "--yes" in argv)
        else:
            print("usage: python main.py db [stats|checkpoint|vacuum --yes]", file=sys.stderr)
            return 2
    except SystemExit as error:
        print(str(error), file=sys.stderr)
        return 2
    except sqlite3.Error as error:
        print("sqlite error: " + str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
