"""资料库格式 2 → 3 的最小迁移原型与回滚验证辅助。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3


SHANGHAI = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


SCHEMA3 = """
CREATE TABLE IF NOT EXISTS media_objects (
  sha256 TEXT PRIMARY KEY,
  bytes INTEGER NOT NULL CHECK (bytes >= 0),
  media_type TEXT NOT NULL DEFAULT '',
  container TEXT NOT NULL DEFAULT '',
  codec TEXT NOT NULL DEFAULT '',
  object_path TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_media (
  id INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('voice','video','file')),
  slot INTEGER NOT NULL DEFAULT 0 CHECK (slot >= 0),
  original_name TEXT NOT NULL DEFAULT '',
  archive_status TEXT NOT NULL CHECK (archive_status IN ('not_requested','saved','missing','failed','review')),
  reason TEXT NOT NULL DEFAULT '',
  preferred_sha256 TEXT REFERENCES media_objects(sha256),
  bytes INTEGER NOT NULL DEFAULT 0 CHECK (bytes >= 0),
  duration_ms INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (message_id, kind, slot)
);
CREATE INDEX IF NOT EXISTS ix_message_media_message ON message_media(message_id);
CREATE TABLE IF NOT EXISTS media_versions (
  id INTEGER PRIMARY KEY,
  message_media_id INTEGER NOT NULL REFERENCES message_media(id) ON DELETE CASCADE,
  sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  source_evidence TEXT NOT NULL DEFAULT '',
  selected INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_derivatives (
  id INTEGER PRIMARY KEY,
  source_sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  spec TEXT NOT NULL,
  tool_version TEXT NOT NULL,
  sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  object_path TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ready','failed','unsupported')),
  reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (source_sha256, spec, tool_version)
);
CREATE TABLE IF NOT EXISTS media_preferences (
  chat_id INTEGER PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
  voice INTEGER NOT NULL DEFAULT 0,
  video INTEGER NOT NULL DEFAULT 0,
  file INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
"""


def _connect(lib_dir: Path) -> sqlite3.Connection:
    # 原型阅读器在同一进程的 HTTP 线程中只读查询；正式实现应为每个请求
    # 使用独立只读连接，原型阶段先允许跨线程读取同一只读连接。
    con = sqlite3.connect(str(Path(lib_dir) / "archive.sqlite3"), timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def format_version(lib_dir: Path) -> int:
    con = _connect(lib_dir)
    try:
        row = con.execute("SELECT format_version FROM library WHERE id=1").fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        con.close()


def table_exists(lib_dir: Path, name: str) -> bool:
    con = _connect(lib_dir)
    try:
        return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    finally:
        con.close()


def migrate_v2_to_v3(lib_dir: Path, *, simulate_failure: bool = False) -> dict:
    """只新增格式 3 表并切换版本；失败事务回滚，原格式 2 可继续使用。"""
    con = _connect(lib_dir)
    try:
        row = con.execute("SELECT format_version,library_id FROM library WHERE id=1").fetchone()
        if row is None:
            raise RuntimeError("library_missing")
        if int(row["format_version"]) != 2:
            raise RuntimeError(f"expected_format_2_got_{row['format_version']}")
        con.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA3.split(";"):
                if statement.strip():
                    con.execute(statement)
            con.execute("UPDATE library SET format_version=3,revision=revision+1,updated_at=? WHERE id=1",
                        (now_iso(),))
            con.execute("PRAGMA user_version=3")
            if simulate_failure:
                raise RuntimeError("simulated_migration_failure")
            con.commit()
        except Exception:
            con.rollback()
            raise
        return {"from": 2, "to": 3, "library_id": row["library_id"]}
    finally:
        con.close()


def open_v3(lib_dir: Path) -> sqlite3.Connection:
    con = _connect(lib_dir)
    try:
        row = con.execute("SELECT format_version FROM library WHERE id=1").fetchone()
        if row is None or int(row[0]) != 3:
            raise RuntimeError("not_format_3")
        return con
    except Exception:
        con.close()
        raise


def verify_v3(lib_dir: Path) -> dict:
    con = open_v3(lib_dir)
    try:
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        foreign = [tuple(row) for row in con.execute("PRAGMA foreign_key_check")]
        counts = {
            "messages": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "chats": con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
            "media_objects": con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0],
            "message_media": con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0],
            "media_versions": con.execute("SELECT COUNT(*) FROM media_versions").fetchone()[0],
            "media_derivatives": con.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0],
        }
        return {"status": "passed" if integrity == "ok" and not foreign else "failed",
                "integrity": integrity, "foreign_key_problems": foreign, "counts": counts}
    finally:
        con.close()
