"""v5.0 本地资料库的存储结构（格式 3）、私有目录、写锁、恢复点与对象存储。"""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid

from export_paths import safe_path

FORMAT_VERSION = 3
SUPPORTED_FORMATS = (1, 2, FORMAT_VERSION)
SHANGHAI = timezone(timedelta(hours=8))
LIBRARY_DB = "archive.sqlite3"
PAGE_NAME = "聊天记录.html"
OBJECT_EXTENSIONS = {"jpg", "png", "gif", "webp"}
DEFAULT_LIBRARIES = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "wechat-chat-export" / "libraries"


class ArchiveError(RuntimeError):
    """可公开的归档错误；reason 不包含正文、姓名、账号或绝对路径。"""

    def __init__(self, stage: str, error_code: str, reason: str, hint: str = "", *, exit_code: int = 1):
        super().__init__(reason)
        self.stage = stage
        self.error_code = error_code
        self.reason = reason
        self.hint = hint
        self.exit_code = exit_code


class LibrarySelectionError(ArchiveError):
    def __init__(self, candidates: list[dict]):
        super().__init__("library_select", "needs_library_selection", "存在多个资料库，请明确选择",
                         "使用 --library 传入库 ID 或别名", exit_code=2)
        self.candidates = candidates


class LibraryBusy(ArchiveError):
    def __init__(self):
        super().__init__("lock", "library_busy", "该资料库正在被另一个写任务使用",
                         "等待另一个归档任务结束后重试", exit_code=2)


def now_iso() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def iso_ts(ts: int | None) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(int(ts), SHANGHAI).isoformat()


def parse_iso(value: str) -> datetime:
    raw = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raw += "T00:00:00"
    result = datetime.fromisoformat(raw)
    return result.replace(tzinfo=SHANGHAI) if result.tzinfo is None else result


def new_id(prefix: str, length: int = 8) -> str:
    return prefix + uuid.uuid4().hex[:length]


def _current_sid() -> str:
    identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, check=True).stdout
    fields = next(csv.reader(identity.decode("utf-8", errors="replace").splitlines()), [])
    sid = fields[-1].strip() if fields else ""
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise RuntimeError("无法取得当前用户的 Windows SID")
    return sid


def lock_down(path: Path) -> None:
    """仅保留当前用户与 SYSTEM 的完全控制，拒绝继承其他主体。"""
    if sys.platform == "win32":
        sid = _current_sid()
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F",
             # Windows 新建目录常带 Administrators / OWNER RIGHTS 条目；移除它们，
             # 使实际 ACL 与文档一致（管理员仍可通过取得所有权访问，威胁模型已说明）。
             "/remove:g", "*S-1-5-32-544", "*S-1-3-4"],
            capture_output=True,
        )
        if result.returncode:
            raise RuntimeError("无法限定私有目录访问权限")
    else:
        os.chmod(path, 0o700)


# 同一进程内已确认私有的目录。对象目录按摘要前缀分片，图片多时逐张调用
# icacls 会成为导入/备份/恢复的主要瓶颈；新建子目录会继承已锁定父目录的
# 受限 ACL，因此只需在首次创建父目录时锁定一次。缓存带目录身份，目录被
# 删除重建后会重新锁定。
_PRIVATE_DIRS: dict[str, tuple[int, int]] = {}


def _cache_key(path: Path) -> str:
    # 已拒绝链接目录，使用 abspath 做缓存键即可；resolve() 在 Windows 上
    # 每次都会查询最终路径，图片多时开销明显。
    return os.path.normcase(os.path.abspath(str(path)))


def _dir_identity(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return int(stat.st_dev), int(stat.st_ino)


def ensure_private_dir(path: Path, *, create: bool = True, lock: bool = True) -> Path:
    path = Path(path)
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise RuntimeError("拒绝使用链接目录")
    created = not path.exists()
    if created:
        if not create:
            raise FileNotFoundError(path)
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise RuntimeError("目标不是目录")
    if lock:
        resolved = _cache_key(path)
        try:
            identity = _dir_identity(path)
        except OSError:
            identity = None
        if identity is not None and _PRIVATE_DIRS.get(resolved) == identity:
            return path
        if created and identity is not None:
            parent = path.parent
            try:
                parent_identity = _dir_identity(parent)
            except OSError:
                parent_identity = None
            if parent_identity is not None and _PRIVATE_DIRS.get(_cache_key(parent)) == parent_identity:
                _PRIVATE_DIRS[resolved] = identity
                return path
        lock_down(path)
        if identity is not None:
            _PRIVATE_DIRS[resolved] = identity
    return path


SCHEMA = """
CREATE TABLE IF NOT EXISTS library (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  library_id TEXT NOT NULL UNIQUE,
  format_version INTEGER NOT NULL,
  alias TEXT NOT NULL DEFAULT '',
  account_status TEXT NOT NULL DEFAULT 'unbound' CHECK (account_status IN ('unbound','bound')),
  account_username TEXT NOT NULL DEFAULT '',
  account_db_dir TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
  id INTEGER PRIMARY KEY,
  chat_id TEXT NOT NULL UNIQUE,
  username TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  old_names TEXT NOT NULL DEFAULT '[]',
  chat_type TEXT NOT NULL DEFAULT 'group',
  archive_start INTEGER,
  continuous_until INTEGER,
  images_enabled INTEGER NOT NULL DEFAULT 0,
  content_version INTEGER NOT NULL DEFAULT 0,
  known_gaps TEXT NOT NULL DEFAULT '[]',
  last_checked_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  server_id TEXT,
  timestamp INTEGER NOT NULL,
  sender TEXT NOT NULL DEFAULT '',
  sender_username TEXT NOT NULL DEFAULT '',
  sender_role TEXT NOT NULL DEFAULT 'unknown',
  display_sender TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL DEFAULT '',
  local_type TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  source_database TEXT NOT NULL DEFAULT '',
  local_id TEXT NOT NULL DEFAULT '',
  is_image INTEGER NOT NULL DEFAULT 0,
  forwarded_count INTEGER NOT NULL DEFAULT 0,
  unresolved_references INTEGER NOT NULL DEFAULT 0,
  payload TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_server ON messages(chat_id, server_id) WHERE server_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_messages_chat_time ON messages(chat_id, timestamp, id);
CREATE INDEX IF NOT EXISTS ix_messages_source ON messages(chat_id, source_database, local_id);

CREATE TABLE IF NOT EXISTS assets (
  sha256 TEXT PRIMARY KEY,
  bytes INTEGER NOT NULL,
  ext TEXT NOT NULL,
  object_path TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS message_assets (
  id INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  asset_sha256 TEXT REFERENCES assets(sha256),
  variant TEXT NOT NULL CHECK (variant IN ('original','thumbnail','missing','failed')),
  reason TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT '',
  preferred INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_message_assets_asset ON message_assets(message_id, variant, asset_sha256)
  WHERE asset_sha256 IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_message_assets_state ON message_assets(message_id)
  WHERE asset_sha256 IS NULL;
CREATE INDEX IF NOT EXISTS ix_message_assets_message ON message_assets(message_id);

CREATE TABLE IF NOT EXISTS page_images (
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  asset_sha256 TEXT NOT NULL REFERENCES assets(sha256),
  seq INTEGER NOT NULL,
  relative_path TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, asset_sha256),
  UNIQUE (chat_id, seq),
  UNIQUE (chat_id, relative_path)
);

CREATE TABLE IF NOT EXISTS publications (
  chat_id INTEGER PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
  published_version INTEGER NOT NULL DEFAULT 0,
  page_sha256 TEXT NOT NULL DEFAULT '',
  page_bytes INTEGER NOT NULL DEFAULT 0,
  published_at TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'none' CHECK (status IN ('none','pending','published')),
  last_error TEXT NOT NULL DEFAULT '',
  image_manifest TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('import','live')),
  digest TEXT NOT NULL,
  verification TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT '',
  meta TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','complete','failed')),
  result TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  processed_at TEXT NOT NULL DEFAULT '',
  UNIQUE (chat_id, kind, digest)
);

CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  local_id TEXT NOT NULL DEFAULT '',
  server_id TEXT NOT NULL DEFAULT '',
  timestamp INTEGER NOT NULL DEFAULT 0,
  message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  related_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('new','duplicate','enriched','conflict')),
  match_basis TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (source_id, seq)
);

CREATE TABLE IF NOT EXISTS conflicts (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  kind TEXT NOT NULL DEFAULT 'content',
  reason TEXT NOT NULL DEFAULT '',
  original TEXT NOT NULL DEFAULT '{}',
  candidate TEXT NOT NULL,
  candidate_hash TEXT NOT NULL,
  source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','resolved')),
  decision TEXT NOT NULL DEFAULT '',
  resolved_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  resolved_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (message_id, candidate_hash, kind)
);
CREATE INDEX IF NOT EXISTS ix_conflicts_chat ON conflicts(chat_id, status);

CREATE TABLE IF NOT EXISTS splits (
  id INTEGER PRIMARY KEY,
  conflict_id INTEGER NOT NULL REFERENCES conflicts(id),
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  original_server_id TEXT NOT NULL DEFAULT '',
  candidate_hash TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS coverage (
  id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('continuous','import','backfill')),
  start_ts INTEGER NOT NULL,
  end_ts INTEGER NOT NULL,
  source_id INTEGER REFERENCES sources(id) ON DELETE SET NULL,
  run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_coverage_chat ON coverage(chat_id, start_ts, end_ts);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL UNIQUE,
  operation TEXT NOT NULL,
  chat_id INTEGER REFERENCES chats(id) ON DELETE SET NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running','committed','failed','interrupted','partial')),
  stage TEXT NOT NULL DEFAULT '',
  error_code TEXT NOT NULL DEFAULT '',
  range_start INTEGER,
  range_end INTEGER,
  counts TEXT NOT NULL DEFAULT '{}',
  recovery_id TEXT NOT NULL DEFAULT '',
  page_status TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_runs_chat ON runs(chat_id, id);
"""

V2_SCHEMA = """
-- v4.2：分类（一个会话最多一个）与标签（多对多）。均为用户数据，随库备份/恢复。
CREATE TABLE IF NOT EXISTS categories (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_categories (
  chat_id INTEGER PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
  category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  assigned_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_chat_categories_category ON chat_categories(category_id);
CREATE TABLE IF NOT EXISTS tags (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_tags (
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, tag_id)
);
CREATE INDEX IF NOT EXISTS ix_chat_tags_tag ON chat_tags(tag_id);
"""

# v5.0：媒体原件、消息媒体引用、候选版本、播放副本、会话偏好与固定网页媒体副本。
# 只新增表，不修改 v4.x 的消息/图片表；格式 2 库可增量迁移到格式 3。
SCHEMA3 = """
CREATE TABLE IF NOT EXISTS media_objects (
  sha256 TEXT PRIMARY KEY,
  bytes INTEGER NOT NULL CHECK (bytes >= 0),
  media_type TEXT NOT NULL DEFAULT '',
  container TEXT NOT NULL DEFAULT '',
  codec TEXT NOT NULL DEFAULT '',
  object_path TEXT NOT NULL,
  probe_json TEXT NOT NULL DEFAULT '{}',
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
CREATE INDEX IF NOT EXISTS ix_message_media_kind_status ON message_media(kind, archive_status);
CREATE TABLE IF NOT EXISTS media_versions (
  id INTEGER PRIMARY KEY,
  message_media_id INTEGER NOT NULL REFERENCES message_media(id) ON DELETE CASCADE,
  sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  source_evidence TEXT NOT NULL DEFAULT '',
  selected INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_media_versions_reference ON media_versions(message_media_id);
CREATE TABLE IF NOT EXISTS media_derivatives (
  id INTEGER PRIMARY KEY,
  source_sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  spec TEXT NOT NULL,
  tool_version TEXT NOT NULL,
  sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  object_path TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK (status IN ('ready','failed','unsupported')),
  reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (source_sha256, spec, tool_version)
);
CREATE INDEX IF NOT EXISTS ix_media_derivatives_source ON media_derivatives(source_sha256);
CREATE TABLE IF NOT EXISTS media_preferences (
  chat_id INTEGER PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
  voice INTEGER NOT NULL DEFAULT 0,
  video INTEGER NOT NULL DEFAULT 0,
  file INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS page_media (
  chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
  message_media_id INTEGER NOT NULL REFERENCES message_media(id) ON DELETE CASCADE,
  relative_path TEXT NOT NULL,
  sha256 TEXT NOT NULL REFERENCES media_objects(sha256),
  bytes INTEGER NOT NULL CHECK (bytes >= 0),
  kind TEXT NOT NULL CHECK (kind IN ('voice','video','file')),
  created_at TEXT NOT NULL,
  PRIMARY KEY (chat_id, relative_path)
);
CREATE INDEX IF NOT EXISTS ix_page_media_chat ON page_media(chat_id);
"""

SCHEMA = SCHEMA + V2_SCHEMA + SCHEMA3


def connect(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_library(root: Path, alias: str = "") -> dict:
    root = Path(root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    library_id = new_id("lib_")
    final = root / library_id
    temp = root / (".init_" + uuid.uuid4().hex[:10])
    try:
        ensure_private_dir(temp)
        con = connect(temp / LIBRARY_DB)
        try:
            con.executescript(SCHEMA)
            stamp = now_iso()
            con.execute(
                "INSERT INTO library (id,library_id,format_version,alias,account_status,created_at,updated_at) "
                "VALUES (1,?,?,?,'unbound',?,?)", (library_id, FORMAT_VERSION, alias, stamp, stamp))
            con.execute(f"PRAGMA user_version={FORMAT_VERSION}")
            con.commit()
        finally:
            con.close()
        for name in ("objects", "pages", "recovery", "staging"):
            ensure_private_dir(temp / name)
        os.rename(temp, final)
        # 目录改名后路径缓存失效；重新确认新路径及其顶层子目录的私有 ACL。
        ensure_private_dir(final)
        for name in ("objects", "pages", "recovery", "staging"):
            ensure_private_dir(final / name)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    return {"library_id": library_id, "library_dir": str(final), "alias": alias,
            "format_version": FORMAT_VERSION, "account_status": "unbound"}


def open_library(lib_dir: Path) -> sqlite3.Connection:
    lib_dir = Path(lib_dir)
    db = lib_dir / LIBRARY_DB
    if not db.is_file():
        raise ArchiveError("library_open", "library_not_found", "资料库不存在", "请先运行 init 建立资料库")
    con = connect(db)
    try:
        row = con.execute("SELECT * FROM library WHERE id=1").fetchone()
        if row is None:
            raise ArchiveError("library_open", "library_corrupt", "资料库缺少库信息", "请从备份恢复")
        if int(row["format_version"]) > FORMAT_VERSION:
            raise ArchiveError("library_open", "format_too_new", "资料库格式版本比当前程序新",
                               "请升级工具后再打开，避免损坏资料库")
        if int(row["format_version"]) not in SUPPORTED_FORMATS:
            raise ArchiveError("library_open", "format_unsupported", "资料库格式版本不受支持", "请使用匹配版本")
        return con
    except Exception:
        con.close()
        raise


def open_library_readonly(lib_dir: Path) -> sqlite3.Connection:
    """只读打开资料库；阅读服务与搜索不得写 archive.sqlite3。"""
    lib_dir = Path(lib_dir)
    db = lib_dir / LIBRARY_DB
    if not db.is_file():
        raise ArchiveError("library_open", "library_not_found", "资料库不存在", "请先运行 init 建立资料库")
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA foreign_keys=ON")
        row = con.execute("SELECT * FROM library WHERE id=1").fetchone()
        if row is None:
            raise ArchiveError("library_open", "library_corrupt", "资料库缺少库信息", "请从备份恢复")
        if int(row["format_version"]) > FORMAT_VERSION:
            raise ArchiveError("library_open", "format_too_new", "资料库格式版本比当前程序新",
                               "请升级工具后再打开，避免损坏资料库")
        if int(row["format_version"]) not in SUPPORTED_FORMATS:
            raise ArchiveError("library_open", "format_unsupported", "资料库格式版本不受支持", "请使用匹配版本")
        return con
    except Exception:
        con.close()
        raise


def migrate_schema(con: sqlite3.Connection, *, commit: bool = True) -> None:
    """把格式 1 或 2 库原地升级到格式 3；调用方负责事务与恢复点。

    格式 1 先补齐分类/标签表（1 → 2），再补齐媒体表（2 → 3）。迁移只新增
    表和切换版本号，不改写既有消息、图片或分类数据；失败由调用方回滚。
    """
    info = library_info(con)
    version = int(info["format_version"])
    if version == FORMAT_VERSION:
        return
    if version not in SUPPORTED_FORMATS:
        raise ArchiveError("migration", "format_unsupported", "资料库格式版本不受支持", "请使用匹配版本")
    if version == 1:
        for statement in V2_SCHEMA.split(";"):
            if statement.strip():
                con.execute(statement)
        version = 2
    if version == 2:
        for statement in SCHEMA3.split(";"):
            if statement.strip():
                con.execute(statement)
        version = 3
    con.execute("UPDATE library SET format_version=?,updated_at=? WHERE id=1", (FORMAT_VERSION, now_iso()))
    con.execute(f"PRAGMA user_version={FORMAT_VERSION}")
    if commit:
        con.commit()


def library_info(con: sqlite3.Connection) -> dict:
    row = con.execute("SELECT * FROM library WHERE id=1").fetchone()
    return dict(row)


def discover_libraries(root: Path) -> list[dict]:
    root = Path(root).expanduser()
    if not root.is_dir():
        return []
    found = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.is_symlink() or not (child / LIBRARY_DB).is_file():
            continue
        try:
            con = open_library(child)
            try:
                info = library_info(con)
                info["library_dir"] = str(child.resolve())
                info["chat_count"] = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
                info["message_count"] = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                found.append(info)
            finally:
                con.close()
        except (ArchiveError, sqlite3.DatabaseError, OSError, ValueError):
            continue
    return found


def resolve_library(root: Path, selector: str | None) -> tuple[Path, dict]:
    root = Path(root).expanduser()
    if selector:
        candidate = Path(selector).expanduser()
        if candidate.is_dir() and (candidate / LIBRARY_DB).is_file():
            con = open_library(candidate)
            try:
                return candidate.resolve(), library_info(con)
            finally:
                con.close()
        matches = [info for info in discover_libraries(root)
                   if info["library_id"] == selector or (info.get("alias") and info["alias"].casefold() == selector.casefold())]
        if len(matches) == 1:
            return Path(matches[0]["library_dir"]), matches[0]
        if len(matches) > 1:
            raise LibrarySelectionError([{"library_id": m["library_id"], "alias": m.get("alias", ""),
                                          "chat_count": m.get("chat_count", 0)} for m in matches])
        raise ArchiveError("library_select", "library_not_found", "未找到指定资料库", "使用 list 查看已有资料库")
    found = discover_libraries(root)
    if not found:
        raise ArchiveError("library_select", "library_not_found", "尚未建立资料库", "请先运行 init 建立资料库")
    if len(found) > 1:
        raise LibrarySelectionError([{"library_id": m["library_id"], "alias": m.get("alias", ""),
                                      "chat_count": m.get("chat_count", 0)} for m in found])
    return Path(found[0]["library_dir"]), found[0]


class LibraryLock:
    """同一资料库同一时刻只允许一个写任务；进程退出时由系统释放锁。"""

    def __init__(self, lib_dir: Path):
        self.path = Path(lib_dir) / "library.lock"
        self.handle = None

    def __enter__(self):
        ensure_private_dir(self.path.parent)
        self.handle = open(self.path, "a+b")
        try:
            self.handle.seek(0)
            if self.handle.read(1) == b"":
                self.handle.write(b"\0")
                self.handle.flush()
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            self.handle = None
            raise LibraryBusy() from None
        return self

    def __exit__(self, *_exc):
        if self.handle is not None:
            try:
                self.handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self.handle.close()
            self.handle = None


def has_data(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM chats LIMIT 1").fetchone() is not None


def _referenced_assets(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        "SELECT a.sha256,a.bytes,a.ext,a.object_path FROM assets a "
        "WHERE EXISTS (SELECT 1 FROM message_assets ma WHERE ma.asset_sha256=a.sha256) ORDER BY a.sha256"
    ).fetchall()
    return [dict(row) for row in rows]


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _referenced_media_objects(con: sqlite3.Connection) -> list[dict]:
    """返回格式 3 中需要随恢复点保留的全部媒体对象（含播放副本）。"""
    if not _table_exists(con, "media_objects"):
        return []
    rows = con.execute(
        "SELECT sha256,bytes,media_type,container,codec,object_path FROM media_objects ORDER BY sha256"
    ).fetchall()
    return [dict(row) for row in rows]


def _snapshot_db(con: sqlite3.Connection, target: Path) -> None:
    destination = sqlite3.connect(str(target))
    try:
        con.backup(destination)
    finally:
        destination.close()


def _manifest_counts(con: sqlite3.Connection) -> dict:
    counts = {
        "chat_count": con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
        "message_count": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        "asset_count": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
    }
    if _table_exists(con, "media_objects"):
        counts["media_object_count"] = con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0]
        counts["message_media_count"] = con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0]
    return counts


def create_recovery_point(con: sqlite3.Connection, lib_dir: Path, reason: str) -> str:
    lib_dir = Path(lib_dir)
    recovery_root = lib_dir / "recovery"
    ensure_private_dir(recovery_root)
    recovery_id = "rec_" + datetime.now(SHANGHAI).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    folder = recovery_root / recovery_id
    ensure_private_dir(folder)
    try:
        _snapshot_db(con, folder / LIBRARY_DB)
        info = library_info(con)
        snapshot = folder / LIBRARY_DB
        manifest = {
            "kind": "recovery", "format_version": info["format_version"], "library_id": info["library_id"],
            "created_at": now_iso(), "reason": reason,
            "db_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
            "db_bytes": snapshot.stat().st_size,
            "objects": _referenced_assets(con),
            "media_objects": _referenced_media_objects(con), **_manifest_counts(con),
        }
        (folder / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return recovery_id
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def delete_recovery_point(lib_dir: Path, recovery_id: str) -> None:
    if not re.fullmatch(r"rec_[0-9A-Za-z_]+", recovery_id or ""):
        return
    folder = Path(lib_dir) / "recovery" / recovery_id
    if folder.is_dir() and safe_path(Path(lib_dir) / "recovery", folder):
        shutil.rmtree(folder, ignore_errors=True)


def prune_recovery_points(lib_dir: Path, keep: int = 3) -> list[str]:
    root = Path(lib_dir) / "recovery"
    if not root.is_dir():
        return []
    points = []
    for child in root.iterdir():
        if child.is_dir() and re.fullmatch(r"rec_[0-9A-Za-z_]+", child.name) and (child / "manifest.json").is_file():
            try:
                manifest = json.loads((child / "manifest.json").read_text(encoding="utf-8"))
                points.append((manifest.get("created_at", ""), child.stat().st_mtime_ns, child.name))
            except (OSError, ValueError):
                continue
    points.sort()
    removed = []
    for _created, _mtime, name in points[:-keep] if keep > 0 else points:
        delete_recovery_point(lib_dir, name)
        removed.append(name)
    return removed


def list_recovery_points(lib_dir: Path) -> list[dict]:
    root = Path(lib_dir) / "recovery"
    if not root.is_dir():
        return []
    result = []
    for child in sorted(root.iterdir()):
        manifest_path = child / "manifest.json"
        if not child.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        result.append({"recovery_id": child.name, "created_at": manifest.get("created_at", ""),
                       "reason": manifest.get("reason", ""), "message_count": manifest.get("message_count", 0),
                       "db_bytes": manifest.get("db_bytes", 0)})
    return result


def object_path(lib_dir: Path, sha256: str, ext: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{64}", sha256 or "") or ext not in OBJECT_EXTENSIONS:
        raise ValueError("图片摘要或格式不合法")
    return Path(lib_dir) / "objects" / sha256[:2] / f"{sha256}.{ext}"


def store_object(lib_dir: Path, data: bytes, sha256: str, ext: str, *, durable: bool = True) -> str:
    """按内容摘要写入不可覆盖的对象目录，返回相对路径。

    ``durable=False`` 仅用于可随时丢弃的预览暂存目录，跳过逐文件 fsync；
    正式资料库写入始终使用默认的持久化路径。
    """
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("图片摘要不一致")
    target = object_path(lib_dir, sha256, ext)
    ensure_private_dir(Path(lib_dir) / "objects")
    ensure_private_dir(target.parent)
    relative = f"objects/{sha256[:2]}/{sha256}.{ext}"
    if target.exists():
        if (target.is_symlink() or not target.is_file() or target.stat().st_size != len(data)
                or hashlib.sha256(target.read_bytes()).hexdigest() != sha256):
            raise RuntimeError("对象目录中的同名图片损坏")
        return relative
    if not durable:
        # 预览暂存目录随时会被整体删除，直接写入即可，无需临时文件/硬链接。
        try:
            with target.open("xb") as stream:
                stream.write(data)
                stream.flush()
        except FileExistsError:
            if (target.is_symlink() or not target.is_file() or target.stat().st_size != len(data)
                    or hashlib.sha256(target.read_bytes()).hexdigest() != sha256):
                raise RuntimeError("对象目录中的同名图片损坏")
        return relative
    temp = target.parent / (".tmp_" + uuid.uuid4().hex)
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        try:
            os.link(temp, target)
        except FileExistsError:
            if (target.is_symlink() or not target.is_file() or target.stat().st_size != len(data)
                    or hashlib.sha256(target.read_bytes()).hexdigest() != sha256):
                raise RuntimeError("对象目录中的同名图片损坏")
        except OSError:
            if not target.exists():
                with target.open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    if durable:
                        os.fsync(stream.fileno())
            elif (target.is_symlink() or not target.is_file() or target.stat().st_size != len(data)
                  or hashlib.sha256(target.read_bytes()).hexdigest() != sha256):
                raise RuntimeError("对象目录中的同名图片损坏")
    finally:
        temp.unlink(missing_ok=True)
    return relative


def read_object(lib_dir: Path, sha256: str, ext: str) -> bytes:
    path = object_path(lib_dir, sha256, ext)
    if not safe_path(Path(lib_dir) / "objects", path):
        raise ValueError("对象路径越界或为链接")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("对象摘要不一致")
    return data
