"""v4.1 跨会话搜索：独立、可重建的 SQLite FTS5 索引与安全查询。"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from archive_compare import normalize_local_type, valid_server_id
from archive_schema import (
    ArchiveError, SHANGHAI, ensure_private_dir, iso_ts, now_iso,
)

INDEX_VERSION = 2
SEARCH_DB = "search.sqlite3"
MAX_QUERY_CHARS = 200
MAX_LIMIT = 200
MAX_OFFSET = 1_000_000
KINDS = {"text", "image", "quote", "call", "forward", "card", "system", "other"}

INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS docs (
  message_id INTEGER PRIMARY KEY,
  chat_id INTEGER NOT NULL,
  chat_key TEXT NOT NULL,
  server_id TEXT NOT NULL DEFAULT '',
  timestamp INTEGER NOT NULL,
  sender TEXT NOT NULL DEFAULT '',
  sender_username TEXT NOT NULL DEFAULT '',
  sender_role TEXT NOT NULL DEFAULT '',
  display_sender TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL DEFAULT '',
  local_type TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL DEFAULT '',
  reference_text TEXT NOT NULL DEFAULT '',
  forward_text TEXT NOT NULL DEFAULT '',
  card_text TEXT NOT NULL DEFAULT '',
  original_text TEXT NOT NULL DEFAULT '',
  media_text TEXT NOT NULL DEFAULT '',
  transcript_text TEXT NOT NULL DEFAULT '',
  media_kinds TEXT NOT NULL DEFAULT '',
  media_statuses TEXT NOT NULL DEFAULT '',
  search_text TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  source_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_docs_chat_time ON docs(chat_id, timestamp);
"""


def index_path(lib_dir) -> Path:
    return Path(lib_dir) / SEARCH_DB


def detect_fts() -> tuple[bool, bool]:
    """返回 (FTS5 可用, trigram 分词可用)。"""
    try:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
            fts5 = True
        except sqlite3.DatabaseError:
            fts5 = False
        try:
            if fts5:
                con.execute("CREATE VIRTUAL TABLE probe_tri USING fts5(text, tokenize='trigram')")
                trigram = True
            else:
                trigram = False
        except sqlite3.DatabaseError:
            trigram = False
        con.close()
        return fts5, trigram
    except sqlite3.DatabaseError:
        return False, False


def _connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=30)
    else:
        con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    return con


def _meta(con: sqlite3.Connection) -> dict:
    try:
        return {row["key"]: row["value"] for row in con.execute("SELECT key,value FROM meta")}
    except sqlite3.DatabaseError:
        return {}


def _set_meta(con: sqlite3.Connection, values: dict) -> None:
    for key, value in values.items():
        con.execute("INSERT INTO meta (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)))


def _text(value) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _kind(payload: dict) -> str:
    role = _text(payload.get("sender_role"))
    local_type = normalize_local_type(payload.get("local_type"))
    type_label = _text(payload.get("type"))
    card = payload.get("app_message") if isinstance(payload.get("app_message"), dict) else {}
    if role == "system" or (not role and local_type in ("10000", "10002")):
        return "system"
    if local_type == "50" or type_label in ("通话", "语音通话", "视频通话", "通话记录"):
        return "call"
    if "forwarded_messages" in payload or card.get("kind") == "chat_history":
        return "forward"
    if "image_export" in payload or type_label == "图片" or local_type == "3":
        return "image"
    if "reference" in payload or card.get("kind") == "quote":
        return "quote"
    if card:
        return "card"
    if type_label in ("", "文本", "文字"):
        return "text"
    return "other"


def _fields(payload: dict) -> dict:
    content = _text(payload.get("content"))
    reference = payload.get("reference") if isinstance(payload.get("reference"), dict) else {}
    reference_text = " ".join(part for part in (
        _text(reference.get("display_sender")), _text(reference.get("content"))) if part)
    forward_parts: list[str] = []
    for entry in payload.get("forwarded_messages") or []:
        if not isinstance(entry, dict):
            continue
        forward_parts.append(_text(entry.get("content")))
        ref = entry.get("reference") if isinstance(entry.get("reference"), dict) else {}
        if ref:
            forward_parts.append(_text(ref.get("content")))
    forward_text = "\n".join(part for part in forward_parts if part)
    card = payload.get("app_message") if isinstance(payload.get("app_message"), dict) else {}
    card_text = " ".join(_text(card.get(key)) for key in (
        "label", "title", "description", "source", "url", "file_name") if _text(card.get(key)))
    original_text = "\n".join(part for part in (content, reference_text, forward_text, card_text) if part)
    return {"content": content, "reference_text": reference_text, "forward_text": forward_text,
            "card_text": card_text, "original_text": original_text, "search_text": original_text}


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    try:
        return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    except sqlite3.DatabaseError:
        return False


def _media_maps(archive_con: sqlite3.Connection) -> dict[int, dict]:
    """读取消息媒体引用，生成搜索用文本、类型与状态集合。"""
    if not _table_exists(archive_con, "message_media"):
        return {}
    ready = set()
    if _table_exists(archive_con, "media_derivatives"):
        ready = {row[0] for row in archive_con.execute(
            "SELECT source_sha256 FROM media_derivatives WHERE status='ready' AND spec LIKE 'audio/wav%'")}
    rows = archive_con.execute(
        "SELECT mm.message_id,mm.kind,mm.original_name,mm.archive_status,mm.reason,"
        "mm.preferred_sha256,mo.container FROM message_media mm "
        "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 ORDER BY mm.id"
    ).fetchall()
    grouped: dict[int, dict] = {}
    for row in rows:
        kind = row["kind"] or ""
        archive_status = row["archive_status"] or ""
        container = (row["container"] or "").lower()
        if archive_status != "saved":
            playback = "missing" if archive_status == "missing" else (
                "failed" if archive_status == "failed" else "review")
        elif kind == "file":
            playback = "not_applicable"
        elif kind == "voice":
            if container in {"wav", "mp3", "ogg", "flac"}:
                playback = "playable"
            elif container in {"amr", "amr-wb"}:
                playback = "playable" if row["preferred_sha256"] in ready else "not_generated"
            else:
                playback = "unsupported"
        elif kind == "video":
            playback = "playable" if container == "mp4" else "unsupported"
        else:
            playback = "unsupported"
        item = grouped.setdefault(int(row["message_id"]), {
            "kinds": [], "statuses": [], "parts": []})
        if kind and kind not in item["kinds"]:
            item["kinds"].append(kind)
        for status in (archive_status, playback):
            if status and status not in item["statuses"]:
                item["statuses"].append(status)
        text = " ".join(part for part in (row["original_name"], kind, archive_status,
                                          row["reason"], container, playback) if part)
        if text:
            item["parts"].append(text)
    for item in grouped.values():
        item["media_text"] = "\n".join(item["parts"])
        item["media_kinds"] = ",".join(item["kinds"])
        item["media_statuses"] = ",".join(item["statuses"])
    return grouped


def _transcript_maps(archive_con: sqlite3.Connection) -> dict[int, str]:
    """读取人工修订优先的转写文本；AI 扩展表不存在时返回空。"""
    if not _table_exists(archive_con, "message_transcriptions"):
        return {}
    try:
        rows = archive_con.execute(
            "SELECT mm.message_id, COALESCE(NULLIF(mt.manual_text,''), mt.auto_text, '') AS text "
            "FROM message_transcriptions mt JOIN message_media mm ON mm.id=mt.message_media_id"
        ).fetchall()
    except sqlite3.DatabaseError:
        return {}
    return {int(row["message_id"]): (row["text"] or "") for row in rows if (row["text"] or "")}


def _source_hash(content_hash: str, media: dict | None, transcript: str) -> str:
    raw = "\0".join((content_hash or "",
                     (media or {}).get("media_text", ""),
                     (media or {}).get("media_kinds", ""),
                     (media or {}).get("media_statuses", ""),
                     transcript or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _doc_from_row(row, chat_key: str, media_map: dict | None = None,
                  transcript_map: dict | None = None) -> dict:
    try:
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            payload = {}
    except (ValueError, TypeError):
        payload = {}
    # 绝大多数消息只有正文；避免为每条普通文本构造引用/转发/卡片中间结构。
    media = (media_map or {}).get(int(row["id"])) or {}
    transcript = (transcript_map or {}).get(int(row["id"]), "")
    if (not payload.get("reference") and not payload.get("forwarded_messages")
            and not payload.get("app_message") and not media and not transcript):
        content = _text(payload.get("content"))
        fields = {"content": content, "reference_text": "", "forward_text": "",
                  "card_text": "", "original_text": content, "search_text": content}
    else:
        fields = _fields(payload)
    media_text = media.get("media_text", "")
    original_text = "\n".join(part for part in (fields.get("original_text", ""), media_text) if part)
    search_text = "\n".join(part for part in (original_text, transcript) if part)
    return {
        "message_id": row["id"], "chat_id": row["chat_id"], "chat_key": chat_key,
        "server_id": row["server_id"] or "", "timestamp": int(row["timestamp"]),
        "sender": _text(payload.get("sender")), "sender_username": _text(payload.get("sender_username")),
        "sender_role": _text(payload.get("sender_role")),
        "display_sender": _text(payload.get("display_sender")) or _text(payload.get("sender")) or "未记录的发送方",
        "type": _text(payload.get("type")), "local_type": _text(payload.get("local_type")),
        "kind": _kind(payload), "content_hash": row["content_hash"], **fields,
        "original_text": original_text, "media_text": media_text,
        "transcript_text": transcript, "media_kinds": media.get("media_kinds", ""),
        "media_statuses": media.get("media_statuses", ""), "search_text": search_text,
        "source_hash": _source_hash(row["content_hash"], media, transcript),
    }


_DOC_COLUMNS = ("message_id", "chat_id", "chat_key", "server_id", "timestamp", "sender",
                "sender_username", "sender_role", "display_sender", "type", "local_type", "kind",
                "content", "reference_text", "forward_text", "card_text", "original_text",
                "media_text", "transcript_text", "media_kinds", "media_statuses",
                "search_text", "content_hash", "source_hash")


def _insert_docs(con: sqlite3.Connection, docs: list[dict], fts_mode: str, *, fresh: bool = False) -> None:
    if not docs:
        return
    placeholders = ",".join("?" for _ in _DOC_COLUMNS)
    sql = f"INSERT OR REPLACE INTO docs ({','.join(_DOC_COLUMNS)}) VALUES ({placeholders})"
    con.executemany(sql, [tuple(doc[col] for col in _DOC_COLUMNS) for doc in docs])
    if fts_mode == "fts5-trigram":
        if not fresh:
            con.executemany("DELETE FROM docs_fts WHERE rowid=?", [(doc["message_id"],) for doc in docs])
        con.executemany("INSERT INTO docs_fts (rowid,search_text) VALUES (?,?)",
                        [(doc["message_id"], doc["search_text"]) for doc in docs])


def _delete_docs(con: sqlite3.Connection, ids: list[int], fts_mode: str) -> None:
    if not ids:
        return
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        marks = ",".join("?" for _ in batch)
        con.execute(f"DELETE FROM docs WHERE message_id IN ({marks})", batch)
        if fts_mode == "fts5-trigram":
            con.execute(f"DELETE FROM docs_fts WHERE rowid IN ({marks})", batch)


def _create_schema(con: sqlite3.Connection, fts_mode: str) -> None:
    con.executescript(INDEX_SCHEMA)
    if fts_mode == "fts5-trigram":
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(search_text, tokenize='trigram')")


def _chat_keys(archive_con: sqlite3.Connection) -> dict[int, str]:
    return {row["id"]: row["chat_id"] for row in archive_con.execute("SELECT id,chat_id FROM chats")}


def _all_docs(archive_con: sqlite3.Connection) -> list[dict]:
    keys = _chat_keys(archive_con)
    media_map = _media_maps(archive_con)
    transcript_map = _transcript_maps(archive_con)
    rows = archive_con.execute(
        "SELECT id,chat_id,server_id,timestamp,payload,content_hash FROM messages "
        "ORDER BY chat_id,timestamp,id"
    )
    return [_doc_from_row(row, keys.get(row["chat_id"], ""), media_map, transcript_map) for row in rows]


def _build_temp(archive_con: sqlite3.Connection, lib_dir: Path, *, now: str,
                chat_ids: list[int] | None = None) -> tuple[Path, dict]:
    fts5, trigram = detect_fts()
    fts_mode = "fts5-trigram" if fts5 and trigram else "like"
    temp = Path(lib_dir) / (".search_" + uuid.uuid4().hex + ".tmp")
    con = _connect(temp)
    try:
        _create_schema(con, fts_mode)
        keys = _chat_keys(archive_con)
        media_map = _media_maps(archive_con)
        transcript_map = _transcript_maps(archive_con)
        if chat_ids is None:
            rows = archive_con.execute(
                "SELECT id,chat_id,server_id,timestamp,payload,content_hash FROM messages "
                "ORDER BY chat_id,timestamp,id")
        else:
            marks = ",".join("?" for _ in chat_ids) or "NULL"
            rows = archive_con.execute(
                f"SELECT id,chat_id,server_id,timestamp,payload,content_hash FROM messages "
                f"WHERE chat_id IN ({marks}) ORDER BY chat_id,timestamp,id", chat_ids)
        batch: list[dict] = []
        for row in rows:
            batch.append(_doc_from_row(row, keys.get(row["chat_id"], ""), media_map, transcript_map))
            if len(batch) >= 1000:
                _insert_docs(con, batch, fts_mode, fresh=True)
                batch.clear()
        _insert_docs(con, batch, fts_mode, fresh=True)
        info = archive_con.execute("SELECT library_id,revision FROM library WHERE id=1").fetchone()
        _set_meta(con, {
            "index_version": INDEX_VERSION, "library_id": info["library_id"],
            "revision": info["revision"], "built_at": now, "fts_mode": fts_mode,
            "message_count": archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "chat_count": archive_con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
            "state": "ready",
        })
        con.commit()
        return temp, {"fts_mode": fts_mode}
    except Exception:
        con.close()
        temp.unlink(missing_ok=True)
        raise
    finally:
        try:
            con.close()
        except Exception:
            pass


def rebuild_index(archive_con: sqlite3.Connection, lib_dir, *, chat_ids: list[int] | None = None,
                  now: str | None = None) -> dict:
    """在临时库中重建后原子替换；失败时旧索引保留。"""
    lib_dir = Path(lib_dir)
    now = now or now_iso()
    started = time.perf_counter()
    temp, info = _build_temp(archive_con, lib_dir, now=now, chat_ids=chat_ids)
    target = index_path(lib_dir)
    try:
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return {"status": "ok", "operation": "reindex", "rebuilt": True, "mode": info["fts_mode"],
            "doc_count": archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}


def _index_meta_ok(meta: dict, info: dict) -> bool:
    return (meta.get("index_version") == str(INDEX_VERSION)
            and meta.get("library_id") == info["library_id"]
            and meta.get("state") == "ready"
            and meta.get("fts_mode") in {"fts5-trigram", "like"})


def sync_index(archive_con: sqlite3.Connection, lib_dir, *, now: str | None = None) -> dict:
    """增量同步索引；索引缺失/损坏/版本不符时重建。"""
    lib_dir = Path(lib_dir)
    now = now or now_iso()
    started = time.perf_counter()
    target = index_path(lib_dir)
    info = archive_con.execute("SELECT library_id,revision FROM library WHERE id=1").fetchone()
    if not target.is_file():
        result = rebuild_index(archive_con, lib_dir, now=now)
        result.update(changed=True, created=True)
        return result
    try:
        con = _connect(target)
    except sqlite3.DatabaseError:
        result = rebuild_index(archive_con, lib_dir, now=now)
        result.update(changed=True, created=True)
        return result
    try:
        meta = _meta(con)
        if not _index_meta_ok(meta, info):
            con.close()
            result = rebuild_index(archive_con, lib_dir, now=now)
            result.update(changed=True, created=True)
            return result
        fts_mode = meta["fts_mode"]
        current_count = archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        current_chats = archive_con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        doc_count = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        if (meta.get("revision") == str(info["revision"]) and doc_count == current_count
                and meta.get("message_count") == str(current_count)
                and meta.get("chat_count") == str(current_chats)):
            con.close()
            return {"status": "ok", "operation": "reindex", "rebuilt": False, "changed": False,
                    "mode": fts_mode, "doc_count": current_count,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
        existing = {row["message_id"]: (row["chat_id"], row["source_hash"])
                    for row in con.execute("SELECT message_id,chat_id,source_hash FROM docs")}
        keys = _chat_keys(archive_con)
        media_map = _media_maps(archive_con)
        transcript_map = _transcript_maps(archive_con)
        current = {}
        for row in archive_con.execute("SELECT id,chat_id,content_hash FROM messages"):
            current[row["id"]] = (
                row["chat_id"],
                _source_hash(row["content_hash"], media_map.get(row["id"]),
                             transcript_map.get(row["id"], "")),
            )
        deleted = [mid for mid in existing if mid not in current]
        changed_ids = [mid for mid, value in current.items() if existing.get(mid) != value]
        if not deleted and not changed_ids:
            if meta.get("revision") != str(info["revision"]):
                con.execute("BEGIN IMMEDIATE")
                _set_meta(con, {"revision": info["revision"], "built_at": now,
                                "message_count": len(current),
                                "chat_count": archive_con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]})
                con.commit()
            con.close()
            return {"status": "ok", "operation": "reindex", "rebuilt": False, "changed": False,
                    "mode": fts_mode, "doc_count": len(current),
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
        con.execute("BEGIN IMMEDIATE")
        _delete_docs(con, deleted, fts_mode)
        if changed_ids:
            marks = ",".join("?" for _ in changed_ids)
            rows = archive_con.execute(
                f"SELECT id,chat_id,server_id,timestamp,payload,content_hash FROM messages WHERE id IN ({marks})",
                changed_ids)
            docs = [_doc_from_row(row, keys.get(row["chat_id"], ""), media_map, transcript_map)
                    for row in rows]
            _insert_docs(con, docs, fts_mode)
        _set_meta(con, {"revision": info["revision"], "built_at": now,
                        "message_count": len(current),
                        "chat_count": archive_con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
                        "state": "ready"})
        con.commit()
        con.close()
        return {"status": "ok", "operation": "reindex", "rebuilt": False, "changed": True,
                "mode": fts_mode, "doc_count": len(current),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1)}
    except sqlite3.DatabaseError:
        try:
            con.close()
        except Exception:
            pass
        result = rebuild_index(archive_con, lib_dir, now=now)
        result.update(changed=True, created=True)
        return result


def ensure_index(archive_con: sqlite3.Connection, lib_dir, *, force: bool = False,
                 now: str | None = None) -> dict:
    if force:
        result = rebuild_index(archive_con, lib_dir, now=now)
        result.update(changed=True, created=True)
        return result
    return sync_index(archive_con, lib_dir, now=now)


def index_status(archive_con: sqlite3.Connection, lib_dir) -> dict:
    """只读检查索引状态；不创建、不修复索引。"""
    target = index_path(lib_dir)
    info = archive_con.execute("SELECT library_id,revision FROM library WHERE id=1").fetchone()
    message_count = archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    if not target.is_file():
        return {"exists": False, "state": "missing", "stale": True, "mode": "",
                "doc_count": 0, "message_count": message_count,
                "library_revision": info["revision"], "revision": None, "built_at": ""}
    try:
        con = _connect(target, readonly=True)
        try:
            meta = _meta(con)
            doc_count = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        finally:
            con.close()
    except sqlite3.DatabaseError:
        return {"exists": True, "state": "corrupt", "stale": True, "mode": "",
                "doc_count": 0, "message_count": message_count,
                "library_revision": info["revision"], "revision": None, "built_at": ""}
    stale = (not _index_meta_ok(meta, info) or meta.get("revision") != str(info["revision"])
             or doc_count != message_count)
    return {"exists": True, "state": "stale" if stale else "ready", "stale": stale,
            "mode": meta.get("fts_mode", ""), "doc_count": doc_count,
            "message_count": message_count, "library_revision": info["revision"],
            "revision": int(meta["revision"]) if str(meta.get("revision", "")).isdigit() else None,
            "built_at": meta.get("built_at", ""), "index_version": meta.get("index_version", "")}


def touch_index(archive_con: sqlite3.Connection, lib_dir, *, now: str | None = None) -> dict:
    """分类/标签等不改消息的写操作后，仅刷新索引的 revision。

    不重建、不比较全部文档；索引缺失、损坏或文档数不一致时保持原状，
    由后续 ``search``/``ensure_index`` 或 ``repair --search-index`` 处理。
    """
    target = index_path(lib_dir)
    info = archive_con.execute("SELECT library_id,revision FROM library WHERE id=1").fetchone()
    if not target.is_file():
        return {"status": "missing", "changed": False}
    try:
        con = _connect(target)
    except sqlite3.DatabaseError:
        return {"status": "corrupt", "changed": False}
    try:
        meta = _meta(con)
        if not _index_meta_ok(meta, info):
            return {"status": "stale", "changed": False}
        message_count = archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        chat_count = archive_con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
        doc_count = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        if (doc_count != message_count or meta.get("message_count") != str(message_count)
                or meta.get("chat_count") != str(chat_count)):
            return {"status": "stale", "changed": False}
        if meta.get("revision") == str(info["revision"]):
            return {"status": "ok", "changed": False, "mode": meta.get("fts_mode", ""),
                    "doc_count": doc_count}
        con.execute("BEGIN IMMEDIATE")
        _set_meta(con, {"revision": info["revision"]})
        con.commit()
        return {"status": "ok", "changed": True, "mode": meta.get("fts_mode", ""),
                "doc_count": doc_count}
    except sqlite3.DatabaseError:
        return {"status": "stale", "changed": False}
    finally:
        con.close()


def _terms(query: str) -> list[str]:
    return [part for part in re.split(r"\s+", query.strip()) if part]


def _fts_phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _snippet(text: str, terms: list[str], width: int = 220) -> str:
    if not text:
        return ""
    lower = text.casefold()
    positions = [lower.find(term.casefold()) for term in terms]
    positions = [pos for pos in positions if pos >= 0]
    if not positions:
        return text[:width] + ("…" if len(text) > width else "")
    start = max(0, min(positions) - 60)
    end = min(len(text), start + width)
    if end - start < width:
        start = max(0, end - width)
    return ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")


def _matched_fields(doc, terms: list[str]) -> list[str]:
    labels = (("content", "正文"), ("reference_text", "引用"), ("forward_text", "转发"),
              ("card_text", "卡片"), ("media_text", "媒体"), ("transcript_text", "转写"))
    found = []
    for key, label in labels:
        value = (doc[key] or "").casefold()
        if any(term.casefold() in value for term in terms):
            found.append(key)
    return found


def _focus(archive_con: sqlite3.Connection, row) -> str:
    server = valid_server_id(row["server_id"])
    if server:
        return server
    ordinal = archive_con.execute(
        "SELECT COUNT(*) FROM messages WHERE chat_id=? AND (timestamp<? OR (timestamp=? AND id<?))",
        (row["chat_id"], row["timestamp"], row["timestamp"], row["message_id"]),
    ).fetchone()[0]
    return f"row:{ordinal}"


def focus_for_message(archive_con: sqlite3.Connection, chat_db_id: int, message_id: int,
                      server_id: str | None, timestamp: int) -> str:
    """返回固定网页可定位的焦点：优先 server_id，否则用稳定序号 row:<n>。"""
    server = valid_server_id(server_id)
    if server:
        return server
    ordinal = archive_con.execute(
        "SELECT COUNT(*) FROM messages WHERE chat_id=? AND (timestamp<? OR (timestamp=? AND id<?))",
        (chat_db_id, int(timestamp), int(timestamp), int(message_id)),
    ).fetchone()[0]
    return f"row:{ordinal}"


def search(archive_con: sqlite3.Connection, lib_dir, *, query: str, chat_ids: list[int] | None = None,
           sender: str | None = None, type_: str | None = None, start: int | None = None,
           end: int | None = None, limit: int = 50, offset: int = 0, sort: str = "relevance",
           media_kind: str | None = None, media_status: str | None = None,
           source: str = "all", ensure: bool = True) -> dict:
    """跨会话搜索。chat_ids 为 None 表示全库；空列表表示无匹配。"""
    query = (query or "").strip()
    if not query:
        raise ArchiveError("search", "invalid_arguments", "搜索关键词不能为空", "传入 --query")
    if len(query) > MAX_QUERY_CHARS:
        raise ArchiveError("search", "invalid_arguments", "搜索关键词过长", f"最多 {MAX_QUERY_CHARS} 个字符")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > MAX_LIMIT:
        raise ArchiveError("search", "invalid_arguments", "结果数量不合法", f"limit 取 1–{MAX_LIMIT}")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or offset > MAX_OFFSET:
        raise ArchiveError("search", "invalid_arguments", "分页偏移不合法", "offset 取非负整数")
    if sort not in {"relevance", "time"}:
        raise ArchiveError("search", "invalid_arguments", "排序方式不合法", "使用 relevance 或 time")
    if source not in {"all", "original", "transcript"}:
        raise ArchiveError("search", "invalid_arguments", "搜索范围不合法", "使用 all/original/transcript")
    if media_kind is not None and media_kind not in {"voice", "video", "file"}:
        raise ArchiveError("search", "invalid_arguments", "媒体类型不合法", "使用 voice/video/file")
    if media_status is not None and media_status not in {
            "saved", "missing", "failed", "review", "not_requested",
            "playable", "unsupported", "not_generated", "not_applicable"}:
        raise ArchiveError("search", "invalid_arguments", "媒体状态不合法", "使用 saved/missing/failed/review/playable/unsupported")
    if start is not None and end is not None and start >= end:
        raise ArchiveError("search", "invalid_arguments", "时间范围无效", "开始时间必须早于结束时间")
    if chat_ids is not None and not chat_ids:
        idx = ensure_index(archive_con, lib_dir) if ensure else index_status(archive_con, lib_dir)
        return {"status": "ok", "operation": "search", "query": query, "total": 0,
                "limit": limit, "offset": offset, "mode": idx.get("mode", ""),
                "source": source, "results": [], "chat_counts": [], "index": idx}
    idx = ensure_index(archive_con, lib_dir) if ensure else index_status(archive_con, lib_dir)
    mode = idx.get("mode", "like")
    if mode not in {"fts5-trigram", "like"}:
        mode = "like"
    terms = _terms(query)
    use_fts = (source == "all" and mode == "fts5-trigram" and bool(terms)
               and all(len(term) >= 3 for term in terms))
    target = index_path(lib_dir)
    con = _connect(target, readonly=True)
    try:
        conditions: list[str] = []
        params: list = []
        from_sql = "docs d"
        if use_fts:
            from_sql = "docs d JOIN docs_fts f ON f.rowid=d.message_id"
            conditions.append("docs_fts MATCH ?")
            params.append(" AND ".join(_fts_phrase(term) for term in terms))
        else:
            text_column = "d.original_text" if source == "original" else (
                "d.transcript_text" if source == "transcript" else "d.search_text")
            for term in terms:
                conditions.append(f"{text_column} LIKE ? ESCAPE '\\'")
                params.append(_like_pattern(term))
        if chat_ids is not None:
            marks = ",".join("?" for _ in chat_ids)
            conditions.append(f"d.chat_id IN ({marks})")
            params.extend(chat_ids)
        if sender:
            conditions.append("(lower(d.sender_username)=lower(?) OR lower(d.display_sender)=lower(?) OR lower(d.sender)=lower(?))")
            params.extend([sender, sender, sender])
        if type_:
            if type_ in KINDS:
                conditions.append("d.kind=?")
                params.append(type_)
            else:
                conditions.append("(lower(d.type)=lower(?) OR lower(d.local_type)=lower(?))")
                params.extend([type_, type_])
        if start is not None:
            conditions.append("d.timestamp>=?")
            params.append(int(start))
        if end is not None:
            conditions.append("d.timestamp<?")
            params.append(int(end))
        if media_kind:
            conditions.append("instr(','||d.media_kinds||',', ','||?||',')>0")
            params.append(media_kind)
        if media_status:
            conditions.append("instr(','||d.media_statuses||',', ','||?||',')>0")
            params.append(media_status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        total = con.execute(f"SELECT COUNT(*) FROM {from_sql}{where}", params).fetchone()[0]
        chat_rows = con.execute(
            f"SELECT d.chat_id,COUNT(*) AS count FROM {from_sql}{where} GROUP BY d.chat_id ORDER BY count DESC",
            params).fetchall()
        order = "d.timestamp DESC,d.message_id DESC"
        if use_fts and sort == "relevance":
            order = "bm25(docs_fts),d.timestamp DESC,d.message_id DESC"
        rows = con.execute(
            f"SELECT d.* FROM {from_sql}{where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, limit, offset]).fetchall()
    finally:
        con.close()
    chats = {row["id"]: row for row in archive_con.execute("SELECT id,chat_id,name,username FROM chats")}
    chat_counts = []
    for row in chat_rows:
        chat = chats.get(row["chat_id"])
        chat_counts.append({"chat_id": chat["chat_id"] if chat else "", "chat": chat["name"] if chat else "",
                            "count": row["count"]})
    results = []
    for row in rows:
        doc = dict(row)
        chat = chats.get(doc["chat_id"])
        matched = _matched_fields(doc, terms)
        if matched:
            field = matched[0]
            snippet = _snippet(doc[field], terms)
        else:
            field = "search"
            snippet = _snippet(doc["search_text"], terms)
        results.append({
            "message_id": doc["message_id"], "chat_id": chat["chat_id"] if chat else doc["chat_key"],
            "chat": chat["name"] if chat else "", "chat_username": chat["username"] if chat else "",
            "server_id": doc["server_id"], "focus": _focus(archive_con, doc),
            "timestamp": doc["timestamp"], "time": iso_ts(doc["timestamp"]),
            "sender": doc["display_sender"], "display_sender": doc["display_sender"],
            "sender_username": doc["sender_username"], "sender_role": doc["sender_role"],
            "type": doc["type"], "kind": doc["kind"], "snippet": snippet,
            "matched_field": field, "matched_fields": matched,
            "media_kinds": doc["media_kinds"], "media_statuses": doc["media_statuses"],
            "has_transcript": bool(doc["transcript_text"]),
            "transcript_snippet": _snippet(doc["transcript_text"], terms) if doc["transcript_text"] else "",
        })
    return {"status": "ok", "operation": "search", "query": query, "total": total,
            "limit": limit, "offset": offset, "mode": "fts5-trigram" if use_fts else "like",
            "source": source, "results": results, "chat_counts": chat_counts, "index": idx}


def reindex(archive_con: sqlite3.Connection, lib_dir, *, chat_ids: list[int] | None = None,
            force: bool = False, now: str | None = None) -> dict:
    target = index_path(lib_dir)
    if force or not target.is_file():
        result = rebuild_index(archive_con, lib_dir, now=now)
        result.update(changed=True, created=True)
        return result
    if chat_ids:
        # 只重建指定会话：先完整建临时库，再替换对应 docs 与 FTS 行。
        temp, info = _build_temp(archive_con, lib_dir, now=now or now_iso(), chat_ids=chat_ids)
        try:
            con = _connect(target)
            try:
                con.execute("BEGIN IMMEDIATE")
                marks = ",".join("?" for _ in chat_ids)
                old_ids = [row[0] for row in con.execute(
                    f"SELECT message_id FROM docs WHERE chat_id IN ({marks})", chat_ids)]
                _delete_docs(con, old_ids, info["fts_mode"])
                src = _connect(temp, readonly=True)
                try:
                    docs = [dict(row) for row in src.execute(
                        f"SELECT * FROM docs WHERE chat_id IN ({marks})", chat_ids)]
                finally:
                    src.close()
                _insert_docs(con, docs, info["fts_mode"])
                lib_info = archive_con.execute("SELECT revision FROM library WHERE id=1").fetchone()
                _set_meta(con, {"revision": lib_info["revision"], "built_at": now or now_iso(),
                                "message_count": archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                                "chat_count": archive_con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
                                "state": "ready"})
                con.commit()
            finally:
                con.close()
        finally:
            temp.unlink(missing_ok=True)
        return {"status": "ok", "operation": "reindex", "rebuilt": True, "changed": True,
                "mode": info["fts_mode"], "doc_count": archive_con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]}
    return sync_index(archive_con, lib_dir, now=now)
