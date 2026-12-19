"""v4.2 资料库统计：资料库概览与单会话分布。

只读 SQL 聚合，不读取 messages.content / payload，不修改任何数据。
时间一律按北京时间（UTC+08:00）聚合；系统消息、未知身份与图片状态的口径见各函数说明。
"""
from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3

import archive_schema as schema
import archive_state as state
from archive_schema import ArchiveError, iso_ts, now_iso

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
UNKNOWN_SENDER = "未知"
UNKNOWN_DISPLAY = {"", "未知", "引用来源未知"}
UNKNOWN_TYPE = "未分类"

# 系统消息：显式 sender_role='system'；旧记录没有 role（''/unknown）且 local_type 为
# 10000/10002（按 archive_compare.normalize_local_type 的 & 0xFFFF 口径）也按系统处理。
_SYSTEM_SQL = (
    "(TRIM(COALESCE(sender_role,''))='system' OR ("
    "TRIM(COALESCE(sender_role,'')) IN ('','unknown') AND "
    "CASE WHEN TRIM(COALESCE(local_type,''))<>'' AND TRIM(local_type) NOT GLOB '*[^0-9]*' "
    "THEN (CAST(TRIM(local_type) AS INTEGER) & 65535) END IN (10000,10002)))"
)


def _file_bytes(path: Path) -> int:
    try:
        target = Path(path)
        return target.stat().st_size if target.is_file() else 0
    except OSError:
        return 0


def _dir_bytes(root: Path) -> int:
    """递归统计目录内普通文件字节数；目录缺失、无权限或链接均安全跳过。"""
    total = 0
    stack = [Path(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if hasattr(os.path, "isjunction") and os.path.isjunction(entry.path):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _storage(con: sqlite3.Connection, lib_dir) -> dict:
    """资料库占用分项。

    db_bytes 取 archive.sqlite3 主文件大小；objects_bytes 取 assets 表登记的对象字节数
    （SUM(assets.bytes)，不递归 objects 目录，避免与 DB 记录重复计算）；pages/recovery
    各自只递归遍历一次；search_bytes 取 search.sqlite3（不存在为 0）。
    total_bytes 为五项之和。
    """
    lib_dir = Path(lib_dir)
    db_bytes = _file_bytes(lib_dir / schema.LIBRARY_DB)
    objects_bytes = int(con.execute("SELECT COALESCE(SUM(bytes),0) FROM assets").fetchone()[0])
    pages_bytes = _dir_bytes(lib_dir / "pages")
    recovery_bytes = _dir_bytes(lib_dir / "recovery")
    search_bytes = _file_bytes(lib_dir / "search.sqlite3")
    return {
        "db_bytes": db_bytes,
        "objects_bytes": objects_bytes,
        "pages_bytes": pages_bytes,
        "recovery_bytes": recovery_bytes,
        "search_bytes": search_bytes,
        "total_bytes": db_bytes + objects_bytes + pages_bytes + recovery_bytes + search_bytes,
    }


def _image_counts(con: sqlite3.Connection, chat_id: int | None = None) -> dict:
    """按 state.best_asset_map 口径统计图片消息：可用优先于失败，失败优先于缺失。

    只统计 messages.is_image=1 的消息；没有任何 message_assets 记录的图片消息只计入
    image_total，不计入缺图/失败（与 best_asset_map 不返回该消息一致）。
    """
    where = "m.is_image=1"
    params: list = []
    if chat_id is not None:
        where += " AND m.chat_id=?"
        params.append(int(chat_id))
    row = con.execute(
        "WITH img AS ("
        " SELECT m.id AS message_id,"
        " MAX(CASE WHEN ma.asset_sha256 IS NOT NULL AND ma.variant IN ('original','thumbnail')"
        " THEN 1 ELSE 0 END) AS has_asset,"
        " MAX(CASE WHEN ma.variant='failed' THEN 1 ELSE 0 END) AS has_failed,"
        " MAX(CASE WHEN ma.variant='missing' THEN 1 ELSE 0 END) AS has_missing"
        " FROM messages m LEFT JOIN message_assets ma ON ma.message_id=m.id"
        f" WHERE {where} GROUP BY m.id)"
        " SELECT COUNT(*) AS image_total,"
        " COALESCE(SUM(has_asset),0) AS image_available,"
        " COALESCE(SUM(CASE WHEN has_asset=0 AND has_failed=1 THEN 1 ELSE 0 END),0) AS image_failed,"
        " COALESCE(SUM(CASE WHEN has_asset=0 AND has_failed=0 AND has_missing=1 THEN 1 ELSE 0 END),0) AS image_missing"
        " FROM img",
        params,
    ).fetchone()
    return {
        "image_total": int(row["image_total"] or 0),
        "image_available": int(row["image_available"] or 0),
        "image_missing": int(row["image_missing"] or 0),
        "image_failed": int(row["image_failed"] or 0),
    }


def _coverage_gap_count(con: sqlite3.Connection) -> int:
    """各会话 coverage_gaps 段数之和（与 state.coverage_gaps 的合并口径一致）。"""
    rows = con.execute(
        "SELECT chat_id,start_ts,end_ts FROM coverage ORDER BY chat_id,start_ts,end_ts"
    ).fetchall()
    grouped: dict[int, list[tuple[int, int]]] = {}
    for row in rows:
        grouped.setdefault(int(row["chat_id"]), []).append((row["start_ts"], row["end_ts"]))
    total = 0
    for intervals in grouped.values():
        merged = state.merge_intervals(intervals)
        total += sum(1 for index in range(len(merged) - 1) if merged[index + 1][0] > merged[index][1])
    return total


def overview(con: sqlite3.Connection, lib_dir) -> dict:
    """资料库概览；不包含正文、会话名或路径。"""
    info = schema.library_info(con)
    chats = con.execute(
        "SELECT COUNT(*) AS chat_count,"
        " COALESCE(SUM(CASE WHEN chat_type='group' THEN 1 ELSE 0 END),0) AS group_count,"
        " COALESCE(SUM(CASE WHEN chat_type='private' THEN 1 ELSE 0 END),0) AS private_count"
        " FROM chats"
    ).fetchone()
    messages = con.execute(
        "SELECT COUNT(*) AS message_count,"
        " COALESCE(SUM(forwarded_count),0) AS forwarded_count,"
        " COALESCE(SUM(unresolved_references),0) AS unresolved_reference_count,"
        " COALESCE(SUM(CASE WHEN NOT " + _SYSTEM_SQL +
        " AND TRIM(COALESCE(sender_username,''))='' THEN 1 ELSE 0 END),0) AS unresolved_sender_count,"
        " MIN(timestamp) AS earliest_ts, MAX(timestamp) AS latest_ts"
        " FROM messages"
    ).fetchone()
    images = _image_counts(con)
    media = state.media_counts(con)
    pending = con.execute("SELECT COUNT(*) FROM conflicts WHERE status='pending'").fetchone()[0]
    return {
        "library_id": info["library_id"],
        "alias": info.get("alias", "") or "",
        "format_version": int(info["format_version"]),
        "revision": int(info["revision"]),
        "generated_at": now_iso(),
        "chat_count": int(chats["chat_count"]),
        "group_count": int(chats["group_count"]),
        "private_count": int(chats["private_count"]),
        "message_count": int(messages["message_count"]),
        "forwarded_count": int(messages["forwarded_count"]),
        "image_total": images["image_total"],
        "image_available": images["image_available"],
        "image_missing": images["image_missing"],
        "image_failed": images["image_failed"],
        "media_total": media["media_total"], "media_saved": media["media_saved"],
        "media_missing": media["media_missing"], "media_failed": media["media_failed"],
        "media_review": media["media_review"],
        "pending_conflicts": int(pending),
        "known_gap_count": _coverage_gap_count(con),
        "unresolved_sender_count": int(messages["unresolved_sender_count"]),
        "unresolved_reference_count": int(messages["unresolved_reference_count"]),
        "earliest_message_at": iso_ts(messages["earliest_ts"]),
        "latest_message_at": iso_ts(messages["latest_ts"]),
        "storage": _storage(con, lib_dir),
    }


def _fill_months(month_counts: dict[str, int], earliest_ts, latest_ts) -> list[dict]:
    if earliest_ts is None or latest_ts is None:
        return []
    start = datetime.fromtimestamp(int(earliest_ts), schema.SHANGHAI)
    end = datetime.fromtimestamp(int(latest_ts), schema.SHANGHAI)
    year, month = start.year, start.month
    result = []
    while (year, month) <= (end.year, end.month):
        key = f"{year:04d}-{month:02d}"
        result.append({"month": key, "count": month_counts.get(key, 0)})
        month += 1
        if month > 12:
            month = 1
            year += 1
    return result


def _speaker_groups(con: sqlite3.Connection, chat_id: int) -> list[dict]:
    rows = con.execute(
        "SELECT sender_username, display_sender, COUNT(*) AS message_count,"
        " MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts,"
        " COALESCE(SUM(forwarded_count),0) AS forwarded_sum,"
        " COALESCE(SUM(unresolved_references),0) AS unresolved_sum"
        " FROM messages WHERE chat_id=? AND NOT " + _SYSTEM_SQL +
        " GROUP BY 1,2",
        (int(chat_id),),
    ).fetchall()
    grouped: dict[str, dict] = {}
    for row in rows:
        username = (row["sender_username"] or "").strip()
        display = (row["display_sender"] or "").strip()
        count = int(row["message_count"])
        if username:
            key, identity = username, "username"
        elif display in UNKNOWN_DISPLAY:
            key, identity = "unknown", "unknown"
        else:
            key, identity = "display_name:" + display, "display_name"
        group = grouped.get(key)
        if group is None:
            group = {"key": key, "identity_type": identity,
                     "sender_username": username if identity == "username" else "",
                     "display_name": display if identity == "display_name" else "",
                     "message_count": 0, "first_ts": row["first_ts"], "last_ts": row["last_ts"],
                     "forwarded_count": 0, "unresolved_references": 0, "names": {}}
            grouped[key] = group
        group["message_count"] += count
        group["forwarded_count"] += int(row["forwarded_sum"] or 0)
        group["unresolved_references"] += int(row["unresolved_sum"] or 0)
        group["first_ts"] = min(group["first_ts"], row["first_ts"])
        group["last_ts"] = max(group["last_ts"], row["last_ts"])
        if identity == "username" and display and display not in UNKNOWN_DISPLAY:
            group["names"][display] = group["names"].get(display, 0) + count
    return list(grouped.values())


def chat_stats(con: sqlite3.Connection, chat_id: int) -> dict:
    """单会话统计；chat_id 为 chats.id 整数。不输出正文。"""
    chat = con.execute("SELECT * FROM chats WHERE id=?", (int(chat_id),)).fetchone()
    if chat is None:
        raise ArchiveError("stats", "chat_not_found", "资料库中没有这个会话", "使用 status 查看已有会话")
    cid = int(chat["id"])
    # 非系统消息一次扫描同时得到发言人分组与总量；系统消息单独按小时/星期聚合，
    # 既用于 system_message_count，也用于从全体小时/星期分布中扣除。
    groups = _speaker_groups(con, cid)
    non_system_count = sum(group["message_count"] for group in groups)
    non_system_forwarded = sum(group["forwarded_count"] for group in groups)
    non_system_unresolved = sum(group["unresolved_references"] for group in groups)
    non_system_first = min((group["first_ts"] for group in groups), default=None)
    non_system_last = max((group["last_ts"] for group in groups), default=None)
    system_rows = con.execute(
        "SELECT CAST(((timestamp + 28800) % 86400) / 3600 AS INTEGER) AS hour,"
        " CAST((((timestamp + 28800) / 86400) + 3) % 7 AS INTEGER) AS weekday,"
        " COUNT(*) AS count, COALESCE(SUM(forwarded_count),0) AS forwarded_sum,"
        " COALESCE(SUM(unresolved_references),0) AS unresolved_sum,"
        " MIN(timestamp) AS first_ts, MAX(timestamp) AS last_ts"
        " FROM messages WHERE chat_id=? AND " + _SYSTEM_SQL + " GROUP BY 1,2",
        (cid,),
    ).fetchall()
    system_count = sum(int(row["count"]) for row in system_rows)
    system_forwarded = sum(int(row["forwarded_sum"]) for row in system_rows)
    system_unresolved = sum(int(row["unresolved_sum"]) for row in system_rows)
    system_first = min((row["first_ts"] for row in system_rows), default=None)
    system_last = max((row["last_ts"] for row in system_rows), default=None)
    message_count = non_system_count + system_count
    forwarded_count = non_system_forwarded + system_forwarded
    unresolved_reference_count = non_system_unresolved + system_unresolved
    starts = [value for value in (non_system_first, system_first) if value is not None]
    ends = [value for value in (non_system_last, system_last) if value is not None]
    earliest_ts = min(starts) if starts else None
    latest_ts = max(ends) if ends else None

    # 按月：按北京时间“日序号”分组（整数运算），再在 Python 汇总到月份并补齐缺失月份。
    day_rows = con.execute(
        "SELECT CAST((timestamp + 28800) / 86400 AS INTEGER) AS day, COUNT(*) AS count"
        " FROM messages WHERE chat_id=? GROUP BY day ORDER BY day",
        (cid,),
    ).fetchall()
    month_counts: dict[str, int] = {}
    for row in day_rows:
        month = (datetime(1970, 1, 1) + timedelta(days=int(row["day"]))).strftime("%Y-%m")
        month_counts[month] = month_counts.get(month, 0) + int(row["count"])
    monthly = _fill_months(month_counts, earliest_ts, latest_ts)

    speakers = []
    for group in groups:
        if group["identity_type"] == "username":
            names = group["names"]
            display = (sorted(names.items(), key=lambda item: (-item[1], item[0]))[0][0]
                       if names else group["sender_username"])
        elif group["identity_type"] == "unknown":
            display = UNKNOWN_SENDER
        else:
            display = group["display_name"]
        speakers.append({
            "key": group["key"],
            "display_sender": display,
            "sender_username": group["sender_username"],
            "identity_type": group["identity_type"],
            "message_count": group["message_count"],
            "share": round(group["message_count"] * 100.0 / non_system_count, 1) if non_system_count else 0.0,
            "first_at": iso_ts(group["first_ts"]),
            "last_at": iso_ts(group["last_ts"]),
        })
    speakers.sort(key=lambda item: (-item["message_count"], item["display_sender"], item["key"]))

    # 小时/星期：先对全部消息按北京时间整数运算分组，再扣除系统消息。
    hw_rows = con.execute(
        "SELECT CAST(((timestamp + 28800) % 86400) / 3600 AS INTEGER) AS hour,"
        " CAST((((timestamp + 28800) / 86400) + 3) % 7 AS INTEGER) AS weekday,"
        " COUNT(*) AS count FROM messages WHERE chat_id=? GROUP BY 1,2",
        (cid,),
    ).fetchall()
    hour_counts = {hour: 0 for hour in range(24)}
    weekday_counts = {day: 0 for day in range(7)}
    for row in hw_rows:
        hour_counts[int(row["hour"])] += int(row["count"])
        weekday_counts[int(row["weekday"])] += int(row["count"])
    for row in system_rows:
        hour_counts[int(row["hour"])] -= int(row["count"])
        weekday_counts[int(row["weekday"])] -= int(row["count"])
    active_hours = [{"hour": hour, "count": hour_counts.get(hour, 0)} for hour in range(24)]
    weekdays = [{"weekday": day, "label": WEEKDAY_LABELS[day], "count": weekday_counts.get(day, 0)}
                for day in range(7)]

    type_rows = con.execute(
        "SELECT type, COUNT(*) AS count FROM messages WHERE chat_id=? GROUP BY type", (cid,)
    ).fetchall()
    type_counts: dict[str, int] = {}
    for row in type_rows:
        raw_type = row["type"] or ""
        key = UNKNOWN_TYPE if not str(raw_type).strip() else raw_type
        type_counts[key] = type_counts.get(key, 0) + int(row["count"])
    types = [{"type": key, "count": count,
              "share": round(count * 100.0 / message_count, 1) if message_count else 0.0}
             for key, count in type_counts.items()]
    types.sort(key=lambda item: (-item["count"], item["type"]))

    images = _image_counts(con, cid)
    media = state.media_counts(con, cid)
    pending = int(con.execute(
        "SELECT COUNT(*) FROM conflicts WHERE chat_id=? AND status='pending'", (cid,)
    ).fetchone()[0])
    gaps = state.coverage_gaps(con, cid)
    coverage = [{"start": iso_ts(start), "end": iso_ts(end)}
                for start, end in state.coverage_intervals(con, cid)]
    return {
        "chat_id": chat["chat_id"],
        "name": chat["name"],
        "chat_type": chat["chat_type"],
        "message_count": message_count,
        "forwarded_count": forwarded_count,
        "system_message_count": system_count,
        "monthly": monthly,
        "speakers": speakers,
        "active_hours": active_hours,
        "weekdays": weekdays,
        "types": types,
        "image_total": images["image_total"],
        "image_available": images["image_available"],
        "image_missing": images["image_missing"],
        "image_failed": images["image_failed"],
        "media_total": media["media_total"], "media_saved": media["media_saved"],
        "media_missing": media["media_missing"], "media_failed": media["media_failed"],
        "media_review": media["media_review"],
        "pending_conflicts": pending,
        "unresolved_reference_count": unresolved_reference_count,
        "known_gaps": state.gaps_to_iso(gaps),
        "coverage": coverage,
        "generated_at": now_iso(),
    }


def cmd_stats(args) -> dict:
    """stats 命令实现；不打印，由 archive.main 统一输出 JSON。"""
    root = Path(args.root).expanduser() if getattr(args, "root", None) else schema.DEFAULT_LIBRARIES
    try:
        lib_dir, info = schema.resolve_library(root, getattr(args, "library", None))
        con = schema.open_library(lib_dir)
    except ArchiveError:
        raise
    except (sqlite3.DatabaseError, OSError) as exc:
        raise ArchiveError("stats", "stats_failed", "无法读取资料库统计", "请检查资料库完整性后重试") from exc
    try:
        result = {"status": "ok", "operation": "stats", "library_id": info["library_id"]}
        result["overview"] = overview(con, lib_dir)
        selector = getattr(args, "chat", None)
        if selector:
            chat = state.resolve_chat(con, selector)
            result["chat"] = chat_stats(con, chat["id"])
        return result
    except ArchiveError:
        raise
    except (sqlite3.DatabaseError, OSError) as exc:
        raise ArchiveError("stats", "stats_failed", "统计生成失败", "请检查资料库完整性后重试") from exc
    finally:
        con.close()
