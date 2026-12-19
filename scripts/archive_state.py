"""资料库查询辅助：会话选择、覆盖区间、图片状态与统计。"""
from __future__ import annotations

import json
import sqlite3

from archive_compare import normalize_local_type
from archive_schema import ArchiveError, iso_ts


class ChatSelectionError(ArchiveError):
    def __init__(self, selector: str, candidates: list[dict]):
        super().__init__("chat_select", "needs_chat_selection", "需要确认要操作的会话",
                         "使用 status 查看会话 ID，再用 --chat 传入准确 ID", exit_code=2)
        self.selector = selector
        self.candidates = candidates


def _public_chat(row) -> dict:
    return {"chat_id": row["chat_id"], "username": row["username"], "name": row["name"],
            "chat_type": row["chat_type"], "message_count": row["message_count"],
            "last_checked_at": row["last_checked_at"], "page_status": row["page_status"]}


def list_chats(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.chat_id=c.id) AS message_count, "
        "COALESCE(p.status,'none') AS page_status "
        "FROM chats c LEFT JOIN publications p ON p.chat_id=c.id ORDER BY c.name COLLATE NOCASE, c.chat_id"
    ).fetchall()
    return [dict(row) for row in rows]


def resolve_chat(con: sqlite3.Connection, selector: str, *, allow_missing: bool = False):
    selector = (selector or "").strip()
    if not selector:
        raise ArchiveError("chat_select", "invalid_arguments", "会话选择不能为空", "使用 --chat 传入会话 ID 或准确名称")
    row = con.execute("SELECT * FROM chats WHERE chat_id=?", (selector,)).fetchone()
    if row is None:
        row = con.execute("SELECT * FROM chats WHERE username=?", (selector,)).fetchone()
    if row is None:
        matches = con.execute("SELECT * FROM chats WHERE lower(name)=lower(?)", (selector,)).fetchall()
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            raise ChatSelectionError(selector, [
                {"chat_id": m["chat_id"], "name": m["name"], "username": m["username"], "chat_type": m["chat_type"]}
                for m in matches])
    if row is None:
        matches = []
        for candidate in con.execute("SELECT * FROM chats"):
            try:
                old = json.loads(candidate["old_names"] or "[]")
            except ValueError:
                old = []
            if any(isinstance(name, str) and name.casefold() == selector.casefold() for name in old):
                matches.append(candidate)
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            raise ChatSelectionError(selector, [
                {"chat_id": m["chat_id"], "name": m["name"], "username": m["username"], "chat_type": m["chat_type"]}
                for m in matches])
    if row is None:
        if allow_missing:
            return None
        raise ArchiveError("chat_select", "chat_not_found", "资料库中没有这个会话", "使用 status 查看已有会话")
    return row


def merge_intervals(intervals) -> list[tuple[int, int]]:
    ordered = sorted((int(start), int(end)) for start, end in intervals if int(end) > int(start))
    merged: list[list[int]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def coverage_intervals(con: sqlite3.Connection, chat_id: int) -> list[tuple[int, int]]:
    rows = con.execute("SELECT start_ts,end_ts FROM coverage WHERE chat_id=?", (chat_id,)).fetchall()
    return merge_intervals([(row[0], row[1]) for row in rows])


def coverage_gaps(con: sqlite3.Connection, chat_id: int) -> list[tuple[int, int]]:
    merged = coverage_intervals(con, chat_id)
    return [(merged[index][1], merged[index + 1][0]) for index in range(len(merged) - 1)
            if merged[index + 1][0] > merged[index][1]]


def gaps_to_json(gaps) -> str:
    return json.dumps([[int(start), int(end)] for start, end in gaps], separators=(",", ":"))


def gaps_to_iso(gaps) -> list[dict]:
    return [{"start": iso_ts(start), "end": iso_ts(end)} for start, end in gaps]


def pending_conflict_count(con: sqlite3.Connection, chat_id: int) -> int:
    return con.execute("SELECT COUNT(*) FROM conflicts WHERE chat_id=? AND status='pending'", (chat_id,)).fetchone()[0]


def media_counts(con: sqlite3.Connection, chat_id: int | None = None) -> dict:
    """返回媒体引用计数；格式 1/2 库没有媒体表时返回全零，保持旧库可读。"""
    empty = {"media_total": 0, "media_saved": 0, "media_missing": 0,
             "media_failed": 0, "media_review": 0, "media_not_requested": 0,
             "media_requested": 0}
    try:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_media'"
        ).fetchone() is not None
    except sqlite3.DatabaseError:
        return empty
    if not exists:
        return empty
    where = " WHERE m.chat_id=?" if chat_id is not None else ""
    params = (chat_id,) if chat_id is not None else ()
    row = con.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(CASE WHEN mm.archive_status='saved' THEN 1 ELSE 0 END),0) AS saved,"
        " COALESCE(SUM(CASE WHEN mm.archive_status='missing' THEN 1 ELSE 0 END),0) AS missing,"
        " COALESCE(SUM(CASE WHEN mm.archive_status='failed' THEN 1 ELSE 0 END),0) AS failed,"
        " COALESCE(SUM(CASE WHEN mm.archive_status='review' THEN 1 ELSE 0 END),0) AS review,"
        " COALESCE(SUM(CASE WHEN mm.archive_status='not_requested' THEN 1 ELSE 0 END),0) AS not_requested,"
        " COALESCE(SUM(CASE WHEN mm.archive_status!='not_requested' THEN 1 ELSE 0 END),0) AS requested"
        " FROM message_media mm JOIN messages m ON m.id=mm.message_id" + where, params
    ).fetchone()
    return {
        "media_total": int(row["total"] or 0), "media_saved": int(row["saved"] or 0),
        "media_missing": int(row["missing"] or 0), "media_failed": int(row["failed"] or 0),
        "media_review": int(row["review"] or 0),
        "media_not_requested": int(row["not_requested"] or 0),
        "media_requested": int(row["requested"] or 0),
    }


def best_asset_map(con: sqlite3.Connection, chat_id: int) -> dict[int, dict]:
    rows = con.execute(
        "SELECT ma.message_id,ma.asset_sha256,ma.variant,ma.reason,ma.preferred,a.bytes,a.ext "
        "FROM message_assets ma JOIN messages m ON m.id=ma.message_id "
        "LEFT JOIN assets a ON a.sha256=ma.asset_sha256 WHERE m.chat_id=? ORDER BY ma.id",
        (chat_id,),
    ).fetchall()
    grouped: dict[int, list] = {}
    for row in rows:
        grouped.setdefault(row["message_id"], []).append(row)
    result: dict[int, dict] = {}
    for message_id, items in grouped.items():
        for variant in ("original", "thumbnail"):
            exported = [item for item in items if item["variant"] == variant and item["asset_sha256"]]
            if exported:
                # 首选标记优先；没有标记的旧数据取最新入库版本，不能退回最早版本。
                preferred = [item for item in exported if item["preferred"]] or exported
                chosen = preferred[-1]
                result[message_id] = {
                    "status": "exported", "variant": variant, "sha256": chosen["asset_sha256"],
                    "bytes": chosen["bytes"], "ext": chosen["ext"],
                    "conflict": len({item["asset_sha256"] for item in exported}) > 1,
                }
                break
        else:
            failed = [item for item in items if item["variant"] == "failed"]
            missing = [item for item in items if item["variant"] == "missing"]
            if failed:
                result[message_id] = {"status": "failed", "reason": failed[-1]["reason"] or "decode_failed"}
            elif missing:
                result[message_id] = {"status": "missing", "reason": missing[-1]["reason"] or "file_missing"}
    return result


def preferred_asset_sha(con: sqlite3.Connection, message_id: int, variant: str) -> str:
    """返回指定图片类型当前有效的首选摘要；与 best_asset_map 的优先级一致。"""
    rows = con.execute(
        "SELECT asset_sha256,preferred FROM message_assets "
        "WHERE message_id=? AND variant=? AND asset_sha256 IS NOT NULL ORDER BY id",
        (message_id, variant),
    ).fetchall()
    if not rows:
        return ""
    preferred = [row for row in rows if row["preferred"]] or rows
    return preferred[-1]["asset_sha256"] or ""


def chat_stats(con: sqlite3.Connection, chat_id: int) -> dict:
    row = con.execute(
        "SELECT COUNT(*) AS message_count, COALESCE(SUM(forwarded_count),0) AS forwarded_count, "
        "COALESCE(SUM(is_image),0) AS image_total, "
        "COALESCE(SUM(CASE WHEN sender_role!='system' AND sender_username='' THEN 1 ELSE 0 END),0) AS unresolved_sender_count, "
        "COALESCE(SUM(unresolved_references),0) AS unresolved_reference_count "
        "FROM messages WHERE chat_id=?", (chat_id,)
    ).fetchone()
    available = con.execute(
        "SELECT COUNT(DISTINCT ma.message_id) FROM message_assets ma JOIN messages m ON m.id=ma.message_id "
        "WHERE m.chat_id=? AND m.is_image=1 AND ma.asset_sha256 IS NOT NULL", (chat_id,)
    ).fetchone()[0]
    image_states = con.execute(
        "WITH img AS ("
        " SELECT m.id AS message_id,"
        " MAX(CASE WHEN ma.asset_sha256 IS NOT NULL AND ma.variant IN ('original','thumbnail')"
        " THEN 1 ELSE 0 END) AS has_asset,"
        " MAX(CASE WHEN ma.variant='failed' THEN 1 ELSE 0 END) AS has_failed,"
        " MAX(CASE WHEN ma.variant='missing' THEN 1 ELSE 0 END) AS has_missing"
        " FROM messages m LEFT JOIN message_assets ma ON ma.message_id=m.id"
        " WHERE m.chat_id=? AND m.is_image=1 GROUP BY m.id)"
        " SELECT COALESCE(SUM(CASE WHEN has_asset=0 AND has_failed=1 THEN 1 ELSE 0 END),0) AS image_failed,"
        " COALESCE(SUM(CASE WHEN has_asset=0 AND has_failed=0 AND has_missing=1 THEN 1 ELSE 0 END),0) AS image_missing"
        " FROM img", (chat_id,)
    ).fetchone()
    stats = dict(row)
    stats["image_available"] = available
    stats["image_missing"] = int(image_states["image_missing"] or 0)
    stats["image_failed"] = int(image_states["image_failed"] or 0)
    stats["pending_conflicts"] = pending_conflict_count(con, chat_id)
    stats["known_gaps"] = coverage_gaps(con, chat_id)
    stats.update(media_counts(con, chat_id))
    return stats


def is_image_item(item: dict) -> bool:
    return normalize_local_type(item.get("local_type")) == "3" or item.get("type") == "图片"


def unresolved_references(item: dict) -> int:
    entries = [item, *(item.get("forwarded_messages") or [])]
    return sum(1 for entry in entries if isinstance(entry, dict)
               and isinstance(entry.get("reference"), dict)
               and entry["reference"].get("source_status") in {"unknown", "ambiguous_displayname"})


def message_columns(item: dict) -> dict:
    """把规范化消息投影成 messages 表的列。"""
    return {
        "server_id": item.get("server_id") or None,
        "timestamp": int(item["timestamp"]),
        "sender": item.get("sender", ""),
        "sender_username": item.get("sender_username", ""),
        "sender_role": item.get("sender_role") or "unknown",
        "display_sender": item.get("display_sender", ""),
        "type": item.get("type", ""),
        "local_type": item.get("local_type", ""),
        "content": item.get("content", ""),
        "source_database": item.get("source_database", ""),
        "local_id": item.get("local_id", ""),
        "is_image": 1 if is_image_item(item) else 0,
        "forwarded_count": len(item.get("forwarded_messages") or []),
        "unresolved_references": unresolved_references(item),
    }
