"""v4.3 本地资料库与增量归档：导入/绑定/更新、搜索与阅读器、分类标签、统计、体检修复与恢复。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid

import archive_compare as compare
import archive_ingest as ingest
import archive_schema as schema
import archive_search as search
import archive_state as state
import archive_web as web
import first_export
import render_overview
from archive_schema import (
    ArchiveError, FORMAT_VERSION, LibraryBusy, LibrarySelectionError, SHANGHAI, ensure_private_dir,
    iso_ts, now_iso, parse_iso, safe_path,
)
from archive_state import ChatSelectionError
from check_env import VERSION
from export_paths import IMAGE_PATH


class AccountChoiceError(ArchiveError):
    def __init__(self, candidates: list[dict]):
        super().__init__("account_select", "needs_account_selection", "检测到多个账号目录，请确认目标账号",
                         "确认后使用 --db-dir 传入对应账号的 db_storage 目录", exit_code=2)
        self.candidates = candidates


def _now_ts() -> int:
    return int(time.time())


def _root(args) -> Path:
    return Path(args.root).expanduser() if getattr(args, "root", None) else schema.DEFAULT_LIBRARIES


def _context(args):
    root = _root(args)
    lib_dir, info = schema.resolve_library(root, getattr(args, "library", None))
    con = schema.open_library(lib_dir)
    return lib_dir, info, con


def _require_current_format(con: sqlite3.Connection) -> None:
    info = schema.library_info(con)
    if int(info["format_version"]) != schema.FORMAT_VERSION:
        raise ArchiveError("migration", "migration_required", "资料库格式版本较旧，需要先迁移",
                           "先运行 archive.py migrate --dry-run 查看，再运行 archive.py migrate")


# 桌面端等调用方可以注册协作式取消与进度回调；CLI 不注册时行为不变。
# 取消只在安全点检查：提交前取消会回滚当前事务；提交后取消只停止网页/索引等派生步骤。
_CALLBACK_STATE = threading.local()


def set_cancel_check(check) -> None:
    """注册返回 True 表示已请求取消的回调；传 None 清除。"""
    _CALLBACK_STATE.cancel_check = check


def set_progress_callback(callback) -> None:
    """注册进度回调 callback(value: float, detail: dict)；传 None 清除。"""
    _CALLBACK_STATE.progress_callback = callback


def clear_callbacks() -> None:
    _CALLBACK_STATE.cancel_check = None
    _CALLBACK_STATE.progress_callback = None


def _cancel_requested() -> bool:
    check = getattr(_CALLBACK_STATE, "cancel_check", None)
    if check is None:
        return False
    try:
        return bool(check())
    except Exception:
        return False


def _check_cancel(stage: str = "") -> None:
    if _cancel_requested():
        raise ArchiveError("cancelled", "cancelled", "操作已取消",
                           "提交前取消不会写入；提交后取消只停止后续网页/索引派生，可重新运行")


def _progress(value: float, detail: dict | None = None, **extra) -> None:
    callback = getattr(_CALLBACK_STATE, "progress_callback", None)
    if callback is None:
        return
    payload = dict(detail or {})
    payload.update(extra)
    try:
        callback(max(0.0, min(1.0, float(value))), payload)
    except Exception:
        pass


# 只有会改变消息/会话内容的写命令才自动同步搜索索引。migrate、repair、
# rebuild-page、category、tag 不改搜索文档；repair --search-index 自己负责
# 重建，失败时也不应被这里的自动重试掩盖。
WRITE_OPERATIONS = {"import", "bind", "update", "backfill", "retry-images", "retry-media", "resolve",
                    "first-export"}
MEDIA_KINDS = ("voice", "video", "file")


def _sync_search_after_write(args, result: dict) -> None:
    """写入提交后同步搜索索引；失败不回滚资料库，也不改变命令退出码。"""
    if not isinstance(result, dict):
        return
    operation = result.get("operation")
    if operation in {"category", "tag"}:
        # 分类/标签只改关联表，不改搜索文档；只刷新索引 revision，避免
        # 在 1M 规模上为一次改名重新比较全部文档。
        if result.get("status") != "ok" or result.get("write_status") != "committed":
            return
        try:
            lib_dir, info, con = _context(args)
            try:
                result["search_index"] = search.touch_index(con, lib_dir)
            finally:
                con.close()
        except Exception as exc:
            result["search_index"] = {"status": "stale", "changed": False,
                                      "error": getattr(exc, "error_code", "search_index_failed")}
        return
    if operation not in WRITE_OPERATIONS:
        return
    if result.get("dry_run"):
        return
    if result.get("status") not in {"complete", "partial", "restored", "ok"}:
        return
    if _cancel_requested():
        result["search_index"] = {"status": "stale", "changed": False,
                                  "error": "cancelled_after_commit"}
        return
    try:
        lib_dir, info, con = _context(args)
        try:
            index = search.sync_index(con, lib_dir)
            result["search_index"] = index
        finally:
            con.close()
    except Exception as exc:  # 索引是派生缓存，失败只提示，不否定已提交的数据
        result["search_index"] = {"status": "stale", "changed": False,
                                  "error": getattr(exc, "error_code", "search_index_failed")}


def _out(result: dict) -> dict:
    return result


def _feedback(result: dict) -> dict:
    keys = ("operation", "write_status", "content_status", "page_status", "counts", "images",
            "media", "library_id", "chat_id", "message", "message_count", "html_exported", "verified")
    return {key: result[key] for key in keys if key in result}


def _begin(con: sqlite3.Connection) -> None:
    con.commit()
    con.execute("BEGIN IMMEDIATE")


def _bump_revision(con: sqlite3.Connection, now: str) -> None:
    con.execute("UPDATE library SET revision=revision+1, updated_at=? WHERE id=1", (now,))


def _bump_content(con: sqlite3.Connection, chat_id: int, now: str) -> None:
    con.execute("UPDATE chats SET content_version=content_version+1, updated_at=? WHERE id=?", (now, chat_id))


def _new_chat(con: sqlite3.Connection, username: str, name: str, chat_type: str, now: str) -> int:
    cur = con.execute(
        "INSERT INTO chats (chat_id,username,name,chat_type,created_at,updated_at) VALUES (?,?,?,?,?,?)",
        (schema.new_id("chat_"), username, name, chat_type, now, now),
    )
    return cur.lastrowid


def _rename_chat(con: sqlite3.Connection, chat, name: str, now: str) -> bool:
    if not name or name == chat["name"]:
        return False
    old = json.loads(chat["old_names"] or "[]")
    if chat["name"] not in old:
        old.append(chat["name"])
    con.execute("UPDATE chats SET name=?,old_names=?,updated_at=? WHERE id=?",
                (name, json.dumps(old, ensure_ascii=False), now, chat["id"]))
    return True


def _add_aliases(con: sqlite3.Connection, chat_id: int, current_name: str,
                 names: list[str], now: str) -> list[str]:
    """把未成为当前名称的旧名/冲突名加入去重别名，不改变当前名称。"""
    row = con.execute("SELECT old_names FROM chats WHERE id=?", (chat_id,)).fetchone()
    try:
        old = json.loads(row["old_names"] or "[]") if row is not None else []
    except (TypeError, ValueError):
        old = []
    if not isinstance(old, list):
        old = []
    added: list[str] = []
    for name in names:
        if (isinstance(name, str) and name and name != current_name
                and name not in old and name not in added):
            old.append(name)
            added.append(name)
    if added:
        con.execute("UPDATE chats SET old_names=?,updated_at=? WHERE id=?",
                    (json.dumps(old, ensure_ascii=False), now, chat_id))
    return added


def _import_source_reused(con, chat_id: int, pkg: "ImportInput") -> bool:
    source = con.execute(
        "SELECT status FROM sources WHERE chat_id=? AND kind='import' AND digest=?",
        (chat_id, pkg.digest),
    ).fetchone()
    return source is not None and source["status"] == "complete"


def _source_meta(row) -> dict:
    try:
        meta = json.loads(row["meta"] or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _current_name_evidence(con, chat) -> int | None:
    """返回当前名称已获采纳的最新时间依据（声明区间终点，非导入执行时间）。

    新来源在 meta 中记录 chat_name/name_accepted；v4.3.1 及更早来源没有
    chat_name，按保守策略视作支持当前名称，并以其 range_end 计。若来源
    没有可用时间，再回退到 coverage 的最大终点。
    """
    times: list[int] = []
    for row in con.execute(
            "SELECT meta FROM sources WHERE chat_id=? AND status='complete'", (chat["id"],)):
        meta = _source_meta(row)
        end = meta.get("range_end")
        if not isinstance(end, int) or isinstance(end, bool) or end <= 0:
            continue
        if "chat_name" in meta:
            if not meta.get("name_accepted", True):
                continue
            if meta.get("chat_name") != chat["name"]:
                continue
        times.append(end)
    if times:
        return max(times)
    row = con.execute("SELECT MAX(end_ts) FROM coverage WHERE chat_id=?", (chat["id"],)).fetchone()
    end = row[0] if row is not None else None
    return int(end) if isinstance(end, int) and not isinstance(end, bool) and end > 0 else None


def _name_review(reason: str, message: str) -> dict:
    return {"reason": reason, "message": message}


def _plan_import_name(con, chat, group: list["ImportInput"]) -> dict:
    """把名称判定与消息/媒体写入分开；预览与应用共用此计划。

    只有尚未处理完的输入参与判定。以声明区间终点作为名称观察时间的保守
    代理，只有严格晚于库内当前名称依据、且该时刻名称唯一时才改名。
    """
    if chat is None:
        pending = list(group)
        initial = max(enumerate(pending), key=lambda pair: (pair[1].range_end, pair[0]))[1]
        name = initial.chat_name
        aliases: list[str] = []
        for pkg in pending:
            if pkg.chat_name != name and pkg.chat_name not in aliases:
                aliases.append(pkg.chat_name)
        max_end = max(pkg.range_end for pkg in pending)
        latest_names = {pkg.chat_name for pkg in pending if pkg.range_end == max_end}
        review = None
        if len(latest_names) > 1:
            review = _name_review("same_period_name_conflict",
                                  "同一时间依据下出现多个名称，已保留初始名称并加入别名，请复核")
        return {"action": "initial", "name": name, "aliases": aliases, "review": review,
                "pending": len(pending)}

    current = chat["name"]
    pending = [pkg for pkg in group if not _import_source_reused(con, chat["id"], pkg)]
    if not pending:
        return {"action": "none", "name": current, "aliases": [], "review": None, "pending": 0}
    differing: list[str] = []
    for pkg in pending:
        if pkg.chat_name != current and pkg.chat_name not in differing:
            differing.append(pkg.chat_name)
    if not differing:
        return {"action": "unchanged", "name": current, "aliases": [], "review": None,
                "pending": len(pending)}
    if chat["archive_start"] is not None or chat["continuous_until"] is not None:
        return {"action": "needs_review", "name": current, "aliases": differing,
                "review": _name_review("bound_chat_name_preserved",
                                       "会话已绑定微信，历史导入不改当前名称；新名称已加入别名，请用 update 核对本机当前名称"),
                "pending": len(pending)}
    max_end = max(pkg.range_end for pkg in pending)
    if max_end <= 0:
        return {"action": "needs_review", "name": current, "aliases": differing,
                "review": _name_review("name_time_unknown",
                                       "输入没有可用的名称时间依据，已保留当前名称并加入别名，请复核"),
                "pending": len(pending)}
    latest_names = {pkg.chat_name for pkg in pending if pkg.range_end == max_end}
    evidence = _current_name_evidence(con, chat)
    if evidence is None:
        if latest_names == {current}:
            return {"action": "unchanged", "name": current, "aliases": [], "review": None,
                    "pending": len(pending)}
        return {"action": "needs_review", "name": current, "aliases": differing,
                "review": _name_review("name_evidence_unknown",
                                       "资料库缺少当前名称的时间依据，已保留当前名称并加入别名，请复核"),
                "pending": len(pending)}
    if max_end < evidence:
        return {"action": "kept_historical", "name": current, "aliases": differing,
                "review": None, "pending": len(pending)}
    if max_end == evidence:
        if latest_names == {current}:
            return {"action": "unchanged", "name": current, "aliases": [], "review": None,
                    "pending": len(pending)}
        return {"action": "needs_review", "name": current, "aliases": differing,
                "review": _name_review("same_period_name_conflict",
                                       "同一时间依据下出现不同名称，已保留当前名称并加入别名，请复核"),
                "pending": len(pending)}
    if latest_names == {current}:
        return {"action": "unchanged", "name": current, "aliases": [], "review": None,
                "pending": len(pending)}
    if len(latest_names) > 1:
        return {"action": "needs_review", "name": current, "aliases": differing,
                "review": _name_review("same_period_name_conflict",
                                       "同一时间依据下出现多个名称，已保留当前名称并加入别名，请复核"),
                "pending": len(pending)}
    candidate = next(iter(latest_names))
    return {"action": "renamed", "name": candidate,
            "aliases": [name for name in differing if name != candidate],
            "review": None, "pending": len(pending)}


def _import_source_meta(pkg: "ImportInput", accepted: bool) -> str:
    return json.dumps({
        "range_start": pkg.range_start, "range_end": pkg.range_end,
        "message_count": len(pkg.messages), "chat_name": pkg.chat_name,
        "name_accepted": bool(accepted), "range_declared": bool(pkg.range_declared),
    }, ensure_ascii=False)


def _validate_import_groups(con, groups: dict[str, list["ImportInput"]]) -> None:
    """在预览和写入前核对整批输入的类型，避免部分写入或绕过预览后的库变化。"""
    for username, group in groups.items():
        first = group[0]
        if any(pkg.chat_type != first.chat_type for pkg in group):
            raise ArchiveError("import_validate", "chat_type_conflict", "同一会话的输入类型不一致", "核对输入文件")
        chat = con.execute("SELECT chat_type FROM chats WHERE username=?", (username,)).fetchone()
        if chat is not None and chat["chat_type"] != first.chat_type:
            raise ArchiveError(
                "import_validate", "chat_type_conflict",
                "会话类型与资料库已有记录不一致，已拒绝写入",
                "核对会话 ID 与导出类型；同名但不同标识的会话可独立建档",
            )


def _add_coverage(con, chat_id: int, kind: str, start: int, end: int, source_id, run_id, now: str) -> bool:
    if end <= start:
        return False
    if kind == "import" and source_id is not None:
        outside = con.execute(
            "SELECT 1 FROM observations o "
            "WHERE o.source_id=? AND (o.timestamp<? OR o.timestamp>=?) LIMIT 1",
            (source_id, start, end),
        ).fetchone()
        if outside is not None:
            raise ArchiveError("import_validate", "range_mismatch",
                               "消息时间超出输入声明的完整时间范围",
                               "核对导出范围或重新导出")
    exists = con.execute(
        "SELECT 1 FROM coverage WHERE chat_id=? AND kind=? AND start_ts=? AND end_ts=?",
        (chat_id, kind, start, end),
    ).fetchone()
    if exists:
        return False
    con.execute(
        "INSERT INTO coverage (chat_id,kind,start_ts,end_ts,source_id,run_id,created_at) VALUES (?,?,?,?,?,?,?)",
        (chat_id, kind, start, end, source_id, run_id, now),
    )
    return True


def _insert_run(con, operation: str, chat_id, start, end, now: str, recovery_id: str, counts: dict,
                status: str = "committed", page_status: str = "", message: str = "",
                stage: str = "", error_code: str = "") -> str:
    run_id = "run_" + uuid.uuid4().hex[:12]
    con.execute(
        "INSERT INTO runs (run_id,operation,chat_id,started_at,finished_at,status,stage,error_code,"
        "range_start,range_end,counts,recovery_id,page_status,message) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, operation, chat_id, now, now, status, stage, error_code, start, end,
         json.dumps(counts, ensure_ascii=False, separators=(",", ":")), recovery_id, page_status, message),
    )
    return run_id


def _record_failed_run(con, operation: str, chat_id, start, end, now: str, error: Exception) -> None:
    try:
        con.rollback()
        _insert_run(con, operation, chat_id, start, end, now, "", {}, status="failed",
                    stage=getattr(error, "stage", "archive"), error_code=getattr(error, "error_code", "archive_failed"),
                    message=str(error)[:300])
        con.commit()
    except sqlite3.DatabaseError:
        con.rollback()


def _recover_incomplete(con, lib_dir: Path, now: str) -> None:
    con.execute("UPDATE runs SET status='interrupted',finished_at=?,stage='interrupted' WHERE status='running'", (now,))
    con.commit()
    staging = Path(lib_dir) / "staging"
    if staging.is_dir():
        for child in staging.iterdir():
            if child.is_dir() and child.name.startswith("preview_"):
                shutil.rmtree(child, ignore_errors=True)


def _recovery_guard(con, lib_dir: Path, reason: str):
    """在已有资料变化前建立整库恢复点；返回 (id, 是否新建)。"""
    try:
        db_bytes = (Path(lib_dir) / schema.LIBRARY_DB).stat().st_size
    except OSError:
        db_bytes = 0
    _check_space(lib_dir, db_bytes + 1_048_576)
    if not schema.has_data(con):
        return "", False
    recovery_id = schema.create_recovery_point(con, lib_dir, reason)
    return recovery_id, True


def _check_space(lib_dir: Path, needed: int = 0) -> None:
    required = max(int(needed), 1_048_576)
    try:
        free = shutil.disk_usage(lib_dir).free
    except OSError:
        return
    if free < required:
        raise ArchiveError("output_write", "disk_space",
                           f"磁盘可用空间不足：至少需要 {required} 字节，当前可用 {free} 字节",
                           "清理空间后重试")


def _finish_recovery(con, lib_dir: Path, recovery_id: str, created: bool, changed: bool) -> str:
    if not created:
        return recovery_id
    if changed:
        schema.prune_recovery_points(lib_dir, keep=3)
        return recovery_id
    else:
        schema.delete_recovery_point(lib_dir, recovery_id)
        con.execute("UPDATE runs SET recovery_id='' WHERE recovery_id=?", (recovery_id,))
        con.commit()
        return ""


def _empty_counts() -> dict:
    return {"new": 0, "duplicate": 0, "enriched": 0, "conflict": 0,
            "suspected_duplicates": 0, "conflicts_created": 0}


def _add_counts(target: dict, source: dict) -> None:
    for key, value in source.items():
        if isinstance(value, int):
            target[key] = target.get(key, 0) + value


def _empty_images() -> dict:
    return {key: 0 for key in ingest.IMAGE_COUNT_KEYS.values()}


def _content_status(stats: dict) -> str:
    if (stats["pending_conflicts"] or stats["unresolved_reference_count"]
            or stats.get("image_missing") or stats.get("image_failed")
            or stats.get("media_missing") or stats.get("media_failed")
            or stats.get("media_review")):
        return "partial"
    return "complete"


def _parse_media_kinds(raw, *, default=()) -> set[str]:
    if raw is None:
        return set(default)
    if isinstance(raw, (set, list, tuple)):
        parts = [str(item).strip() for item in raw if str(item).strip()]
    else:
        parts = [part.strip() for part in str(raw).split(",") if part.strip()]
    invalid = [part for part in parts if part not in MEDIA_KINDS]
    if invalid:
        raise ArchiveError("arg_validate", "invalid_arguments",
                           "媒体类型不合法：" + "、".join(invalid),
                           "使用 voice,video,file，逗号分隔")
    return set(parts)


def _db_media_messages(con, chat_id: int, chat_username: str) -> list[dict]:
    """把库内消息投影为媒体关联矩阵需要的稳定字段；不读取任何外部来源。"""
    result = []
    for row in con.execute(
            "SELECT id,server_id,local_id,source_database,local_type,content,payload "
            "FROM messages WHERE chat_id=? ORDER BY id", (chat_id,)):
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        result.append({
            "id": row["id"], "chat_username": chat_username,
            "server_id": row["server_id"], "local_id": row["local_id"],
            "source_database": row["source_database"], "local_type": row["local_type"],
            "content": row["content"], "app_message": payload.get("app_message"),
        })
    return result


def _media_matrix_for_pkg(con, pkg, media_kinds: set[str]) -> tuple[dict, list[dict]]:
    import media_manifest
    chat = con.execute("SELECT * FROM chats WHERE username=?", (pkg.chat_username,)).fetchone()
    if chat is None:
        return {"rows": [], "summary": {}, "objects": {}}, []
    messages = _db_media_messages(con, chat["id"], chat["username"])
    candidates = [candidate for candidate in pkg.media_candidates if candidate.get("kind") in media_kinds]
    matrix = media_manifest.match_media(messages, candidates, hash_files=True)
    for row in matrix.get("rows", []):
        index = row.get("candidate_index")
        if isinstance(index, int) and 0 <= index < len(candidates):
            candidate = candidates[index]
            row["duration_ms"] = candidate.get("duration_ms")
            row["source_evidence"] = candidate.get("source_evidence") or ""
    return matrix, candidates


def _media_estimate(con, matrix: dict, candidates: list[dict] | None = None) -> dict:
    import media_probe
    import media_store
    existing = {row[0] for row in con.execute("SELECT sha256 FROM media_objects")}
    entries = []
    unknown_derivatives = 0
    for row in matrix.get("rows", []):
        if row.get("status") != "matched" or not row.get("sha256"):
            continue
        kind = row.get("kind") or ""
        source = row.get("source_path") or ""
        container = ""
        if source:
            try:
                container = media_probe.sniff_container(Path(source))
            except OSError:
                container = ""
        needs_derivative = kind == "voice" and container in {"amr", "amr-wb"}
        derivative_bytes = 0
        if needs_derivative:
            index = row.get("candidate_index")
            candidate = candidates[index] if (candidates and isinstance(index, int)
                                               and 0 <= index < len(candidates)) else {}
            duration = candidate.get("duration_ms")
            if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0:
                derivative_bytes = duration * 32 + 44
            else:
                unknown_derivatives += 1
        entries.append({
            "sha256": row["sha256"], "bytes": row.get("bytes") or 0,
            "kind": kind, "page_copy": True, "needs_derivative": needs_derivative,
            "derivative_bytes": derivative_bytes,
        })
    estimate = media_store.estimate_storage(entries, existing_shas=existing)
    estimate["derivative_unknown_count"] = unknown_derivatives
    return estimate


def _media_summary(matrix: dict) -> dict:
    summary = dict(matrix.get("summary") or {})
    by_kind = {kind: {"requested": 0, "saved": 0, "missing": 0, "failed": 0,
                      "review": 0, "playable": 0, "unsupported": 0} for kind in MEDIA_KINDS}
    for row in matrix.get("rows", []):
        kind = row.get("kind")
        if kind not in by_kind:
            continue
        status = row.get("status")
        entry = by_kind[kind]
        if row.get("message_id") is not None:
            entry["requested"] += 1
        if status == "matched":
            entry["saved"] += 1
        elif status in {"missing", "missing_source"}:
            entry["missing"] += 1
        elif status == "digest_mismatch":
            entry["failed"] += 1
        elif status in {"conflict", "kind_mismatch", "missing_message",
                        "message_ambiguous", "unverified_reference"}:
            entry["review"] += 1
    return {"matrix": summary, "by_kind": by_kind}


def _media_summary_applied(con, lib_dir: Path, chat_id: int, matrix: dict) -> dict:
    """应用后把库内播放副本状态合并进按类型汇总（原件状态与内播状态分开）。"""
    summary = _media_summary(matrix)
    try:
        import media_archive
        stats = media_archive.MediaArchive(lib_dir, con=con, commit=False).stats(chat_id)
    except Exception:
        return summary
    by_kind = (stats or {}).get("by_kind") or {}
    for kind in MEDIA_KINDS:
        source = by_kind.get(kind) or {}
        target = summary["by_kind"][kind]
        for key in ("requested", "saved", "missing", "failed", "review", "playable", "unsupported"):
            if isinstance(source.get(key), int):
                target[key] = source[key]
    return summary


def _media_would_change(con, matrix: dict) -> bool:
    for row in matrix.get("rows", []):
        message_id = row.get("message_id")
        kind = row.get("kind")
        if message_id is None or kind not in MEDIA_KINDS:
            continue
        status = row.get("status")
        desired = {"matched": "saved", "missing": "missing", "missing_source": "missing",
                   "digest_mismatch": "failed", "conflict": "review"}.get(status)
        if desired is None:
            continue
        existing = con.execute(
            "SELECT archive_status,preferred_sha256 FROM message_media "
            "WHERE message_id=? AND kind=? AND slot=?", (message_id, kind, row.get("slot", 0))).fetchone()
        if existing is None:
            return True
        if existing["archive_status"] != desired:
            return True
        if desired == "saved" and existing["preferred_sha256"] != row.get("sha256"):
            return True
    return False


def _preview_package_media(con, pkg, media_kinds: set[str]) -> dict:
    matrix, candidates = _media_matrix_for_pkg(con, pkg, media_kinds)
    return {
        "matrix": matrix,
        "summary": _media_summary(matrix),
        "estimate": _media_estimate(con, matrix, candidates),
        "would_change": _media_would_change(con, matrix),
        "requested_kinds": sorted(media_kinds),
    }


def _apply_package_media(con, lib_dir: Path, pkg, media_kinds: set[str], now: str) -> dict:
    if not pkg.media_candidates or not media_kinds:
        return {"matrix": {"rows": [], "summary": {}, "objects": {}},
                "summary": {"matrix": {}, "by_kind": {}},
                "counts": {"saved": 0, "missing": 0, "failed": 0, "review": 0,
                           "unresolved": 0, "objects_new": 0, "objects_dedup": 0,
                           "derivatives_ready": 0, "derivatives_failed": 0,
                           "kind_mismatch": 0},
                "changed": False, "requested_kinds": sorted(media_kinds)}
    import media_archive
    matrix, candidates = _media_matrix_for_pkg(con, pkg, media_kinds)
    changed = _media_would_change(con, matrix)
    archive = media_archive.MediaArchive(lib_dir, con=con, commit=False)
    counts = {"saved": 0, "missing": 0, "failed": 0, "review": 0,
              "unresolved": 0, "objects_new": 0, "objects_dedup": 0,
              "derivatives_ready": 0, "derivatives_failed": 0,
              "kind_mismatch": 0}
    for row in matrix.get("rows", []):
        _check_cancel("media")
        status = row.get("status")
        message_id = row.get("message_id")
        kind = row.get("kind")
        slot = row.get("slot", 0)
        original_name = row.get("original_name") or ""
        if not original_name:
            names = row.get("original_names")
            if isinstance(names, list) and names:
                original_name = str(names[0] or "")
        if status == "matched" and message_id is not None:
            index = row.get("candidate_index")
            candidate = candidates[index] if (isinstance(index, int)
                                               and 0 <= index < len(candidates)) else {}
            try:
                stored = archive.store_reference(
                    message_id, kind, slot, original_name,
                    source_path=Path(row["source_path"]),
                    expected_sha256=row.get("sha256"), expected_bytes=row.get("bytes"),
                    duration_ms=candidate.get("duration_ms"),
                    source_evidence=candidate.get("source_evidence") or "media_manifest",
                    now=now,
                )
            except Exception as exc:
                archive.record_failure(message_id, kind, slot, original_name, "failed",
                                       getattr(exc, "code", None) or "media_store_failed",
                                       bytes=int(row.get("bytes") or 0), now=now)
                counts["failed"] += 1
            else:
                counts["saved"] += 1
                counts["objects_new"] += 0 if stored.get("deduplicated") else 1
                counts["objects_dedup"] += 1 if stored.get("deduplicated") else 0
                playback = stored.get("playback") or {}
                if playback.get("playback_status") == "playable":
                    counts["derivatives_ready"] += 1
                elif playback.get("playback_status") == "failed":
                    counts["derivatives_failed"] += 1
        elif status in {"missing", "missing_source"} and message_id is not None:
            archive.record_failure(message_id, kind, slot, original_name, "missing",
                                   row.get("reason") or "source_missing",
                                   bytes=int(row.get("bytes") or 0), now=now)
            counts["missing"] += 1
        elif status == "digest_mismatch" and message_id is not None:
            archive.record_failure(message_id, kind, slot, original_name, "failed",
                                   row.get("reason") or "digest_mismatch",
                                   bytes=int(row.get("bytes") or 0), now=now)
            counts["failed"] += 1
        elif status == "conflict" and message_id is not None:
            archive.record_failure(message_id, kind, slot, original_name, "review",
                                   "multiple_candidates_different_content",
                                   bytes=0, now=now)
            counts["review"] += 1
        elif status == "kind_mismatch":
            counts["kind_mismatch"] += 1
        else:
            counts["unresolved"] += 1
    return {
        "matrix": matrix, "summary": _media_summary(matrix), "counts": counts,
        "changed": changed, "requested_kinds": sorted(media_kinds),
    }


# ---------------------------------------------------------------------------
# 旧 JSON 导入
# ---------------------------------------------------------------------------

class ImportInput:
    def __init__(self):
        self.json_path: Path | None = None
        self.data: dict = {}
        self.metadata: dict = {}
        self.messages: list = []
        self.report: dict | None = None
        self.verification = ""
        self.digest = ""
        self.image_files: dict = {}
        self.warnings: list = []
        self.images_requested = False
        self.media_candidates: list = []
        self.media_warnings: list = []
        self.media_declared = False
        self.chat_username = ""
        self.chat_name = ""
        self.chat_type = "group"
        self.range_start = 0
        self.range_end = 0
        self.range_declared = False


def _sniff_image(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return ""


def _image_target(base: Path, relative: str) -> Path | None:
    if not IMAGE_PATH.fullmatch(relative):
        return None
    target = base / relative
    current = base
    for part in Path(relative).parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
    return target


def _parse_message_time(item: dict) -> int:
    ts = item.get("timestamp")
    if isinstance(ts, str) and ts.strip().isdigit():
        ts = int(ts.strip())
    if isinstance(ts, int) and not isinstance(ts, bool):
        return ts
    value = item.get("time")
    if isinstance(value, str) and value:
        try:
            return int(parse_iso(value).timestamp())
        except ValueError:
            pass
    raise ValueError("消息缺少有效时间戳")


def _validate_message(item, index: int, chat_username: str) -> None:
    if not isinstance(item, dict):
        raise ValueError(f"第 {index + 1} 条消息不是对象")
    if "chat_username" in item and item["chat_username"] not in (None, "", chat_username):
        raise ValueError("消息会话 ID 与 metadata.chat_username 不一致")
    ts = _parse_message_time(item)
    item["timestamp"] = ts
    if not isinstance(item.get("content"), str):
        raise ValueError("消息缺少文本内容")
    for key in ("sender", "type"):
        if key in item and not isinstance(item[key], str):
            raise ValueError("消息字段类型不正确")
    server = item.get("server_id")
    if server is not None:
        server = str(server).strip()
        if server and not server.isdigit():
            raise ValueError("消息服务端 ID 应为数字字符串")
        item["server_id"] = server
    local = item.get("local_id")
    if local is not None and not isinstance(local, (int, str)):
        raise ValueError("消息本地 ID 类型不正确")
    forwarded = item.get("forwarded_messages")
    if forwarded is not None:
        if not isinstance(forwarded, list):
            raise ValueError("合并转发字段应为列表")
        for entry in forwarded:
            if not isinstance(entry, dict) or not isinstance(entry.get("content"), str):
                raise ValueError("合并转发明细结构损坏")
    reference = item.get("reference")
    if reference is not None and not isinstance(reference, dict):
        raise ValueError("引用字段应为对象")
    if "app_message" in item and not isinstance(item["app_message"], dict):
        raise ValueError("卡片字段应为对象")
    if "image_export" in item and not isinstance(item["image_export"], dict):
        raise ValueError("图片记录应为对象")


def load_import_input(path: Path) -> ImportInput:
    pkg = ImportInput()
    path = Path(path).expanduser()
    if path.is_symlink():
        raise ArchiveError("import_validate", "invalid_input", "输入路径不能是链接", "请使用普通文件或目录")
    if path.is_dir():
        json_path = path / "聊天记录.json"
    else:
        json_path = path
    if not json_path.is_file():
        raise ArchiveError("import_validate", "input_not_found", "找不到要导入的聊天记录 JSON", "传入导出目录或聊天记录.json")
    if json_path.is_symlink():
        raise ArchiveError("import_validate", "invalid_input", "输入文件不能是链接", "请使用普通文件")
    pkg.json_path = json_path.resolve()
    json_bytes = pkg.json_path.read_bytes()
    try:
        data = json.loads(json_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveError("import_validate", "invalid_json", "输入 JSON 无法解析", "确认文件完整且未损坏") from exc
    if not isinstance(data, dict) or not isinstance(data.get("metadata"), dict) or not isinstance(data.get("messages"), list):
        raise ArchiveError("import_validate", "invalid_structure", "输入 JSON 缺少 metadata 或 messages", "仅支持本工具导出的聊天记录 JSON")
    metadata, messages = data["metadata"], data["messages"]
    chat_username = metadata.get("chat_username")
    chat_name = metadata.get("chat")
    if not isinstance(chat_username, str) or not chat_username.strip():
        raise ArchiveError("import_validate", "missing_chat_username", "输入缺少会话 ID，无法可靠归档", "请使用包含 metadata.chat_username 的导出")
    if not isinstance(chat_name, str) or not chat_name.strip():
        raise ArchiveError("import_validate", "invalid_metadata", "输入缺少会话名称", "确认导出 metadata 完整")
    if metadata.get("message_count") != len(messages):
        raise ArchiveError("import_validate", "message_count_mismatch", "metadata.message_count 与消息条数不一致", "输入可能被修改或损坏")
    expanded = sum(len(item.get("forwarded_messages") or []) for item in messages if isinstance(item, dict))
    if "forwarded_message_count" in metadata and metadata["forwarded_message_count"] != expanded:
        raise ArchiveError("import_validate", "forwarded_count_mismatch", "合并转发条数与 metadata 不一致", "输入可能被修改或损坏")
    for index, item in enumerate(messages):
        try:
            _validate_message(item, index, chat_username)
        except ValueError as exc:
            raise ArchiveError("import_validate", "invalid_message", "消息结构损坏", str(exc)[:120]) from exc
    pkg.data, pkg.metadata, pkg.messages = data, metadata, messages
    pkg.chat_username, pkg.chat_name = chat_username, chat_name
    pkg.chat_type = metadata.get("chat_type") if metadata.get("chat_type") in {"group", "private"} else (
        "group" if chat_username.endswith("@chatroom") else "private")
    pkg.images_requested = bool((metadata.get("media_summary") or {}).get("images_requested")) if isinstance(metadata.get("media_summary"), dict) else False
    start_value, end_value = metadata.get("range_start_inclusive"), metadata.get("range_end_exclusive")
    pkg.range_declared = bool(start_value and end_value)
    try:
        if pkg.range_declared:
            pkg.range_start = int(parse_iso(start_value).timestamp())
            pkg.range_end = int(parse_iso(end_value).timestamp())
        else:
            times = [item["timestamp"] for item in messages]
            pkg.range_start = min(times) if times else 0
            pkg.range_end = max(times) + 1 if times else 0
    except (ValueError, TypeError, OverflowError) as exc:
        raise ArchiveError("import_validate", "invalid_time_range", "输入时间范围无效", "确认 metadata 时间字段") from exc
    if pkg.range_end < pkg.range_start:
        raise ArchiveError("import_validate", "invalid_time_range", "输入时间范围倒置", "确认 metadata 时间字段")
    if pkg.range_declared:
        for index, item in enumerate(messages):
            timestamp = item["timestamp"]
            if timestamp < pkg.range_start or timestamp >= pkg.range_end:
                raise ArchiveError(
                    "import_validate", "range_mismatch",
                    "消息时间超出输入声明的完整时间范围",
                    f"第 {index + 1} 条顶层消息不在 metadata.range_start_inclusive 至 range_end_exclusive 内；核对导出范围或重新导出",
                )

    report_path = pkg.json_path.parent / "验证报告.json"
    report_bytes = None
    if report_path.is_file():
        report_bytes = report_path.read_bytes()
        try:
            report = json.loads(report_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArchiveError("import_validate", "report_invalid", "同目录验证报告无法解析", "移走损坏的报告或重新导出") from exc
        if not isinstance(report, dict) or "json_sha256" not in report or "json_bytes" not in report:
            raise ArchiveError("import_validate", "report_invalid", "同目录验证报告缺少 JSON 摘要", "移走不匹配的报告或重新导出")
        if report.get("status") not in (None, "passed"):
            raise ArchiveError("import_validate", "report_not_passed", "原导出验证报告未通过", "先修复原导出或重新导出")
        if report["json_bytes"] != len(json_bytes) or report["json_sha256"] != hashlib.sha256(json_bytes).hexdigest():
            raise ArchiveError("import_validate", "report_mismatch", "JSON 与原验证报告摘要不一致", "输入可能被修改；请重新导出后再导入")
        if "message_count" in report and report["message_count"] != len(messages):
            raise ArchiveError("import_validate", "report_mismatch", "原验证报告的消息条数与 JSON 不一致", "输入可能被修改；请重新导出后再导入")
        pkg.report = report
        pkg.verification = "report_digest_match"
    else:
        pkg.verification = "structure_only"

    referenced: dict[str, list[dict]] = {}
    for item in messages:
        info = item.get("image_export")
        if not isinstance(info, dict) or info.get("status") != "exported":
            continue
        relative = info.get("relative_path")
        if not isinstance(relative, str) or not IMAGE_PATH.fullmatch(relative):
            raise ArchiveError("import_validate", "invalid_image_path", "图片路径不符合归档命名规则", "拒绝越界或链接路径")
        target = _image_target(pkg.json_path.parent, relative)
        if target is None:
            raise ArchiveError("import_validate", "invalid_image_path", "图片路径越界或为链接", "拒绝越界或链接路径")
        referenced.setdefault(relative, []).append(info)
    for relative, infos in sorted(referenced.items()):
        target = pkg.json_path.parent / relative
        if not target.exists():
            pkg.warnings.append({"code": "image_file_missing", "relative_path": relative})
            continue
        if not target.is_file():
            raise ArchiveError("import_validate", "invalid_image_path", "图片路径不是普通文件", "拒绝越界或链接路径")
        data_bytes = target.read_bytes()
        actual_sha = hashlib.sha256(data_bytes).hexdigest()
        for info in infos:
            sha256 = info.get("sha256")
            declared = info.get("bytes")
            variant = info.get("variant")
            if (not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256)
                    or not isinstance(declared, int) or isinstance(declared, bool) or declared <= 0
                    or variant not in {"original", "thumbnail"}):
                raise ArchiveError("import_validate", "invalid_image_metadata", "图片记录缺少有效摘要、大小或版本", "输入可能被修改或损坏")
            if len(data_bytes) != declared or actual_sha != sha256:
                raise ArchiveError("import_validate", "image_digest_mismatch", "图片文件与 JSON 记录的摘要或大小不一致", "输入可能被修改或损坏")
        ext = _sniff_image(data_bytes)
        if not ext or target.suffix.lower() != "." + ext:
            raise ArchiveError("import_validate", "invalid_image_format", "图片文件类型与扩展名不一致", "仅支持 JPEG、PNG、GIF、WEBP")
        pkg.image_files[relative] = {"path": target, "sha256": actual_sha, "bytes": len(data_bytes), "ext": ext}

    # v5.0 可选媒体清单：只接受输入目录内受控相对路径；不读取清单之外的目录。
    try:
        import media_manifest
        import media_store
        loaded_media = media_manifest.load_media_candidates(pkg.json_path.parent, data)
        media_candidates = loaded_media.get("candidates", [])
        media_warnings = loaded_media.get("warnings", [])
    except ImportError:
        media_candidates, media_warnings = [], []
    except Exception as exc:
        code = getattr(exc, "code", "invalid_media_manifest")
        raise ArchiveError("import_validate", code, str(exc)[:200],
                           "核对 media[] 的 kind、slot、relative_path、bytes 与 sha256") from exc
    pkg.media_candidates = media_candidates
    pkg.media_warnings = media_warnings
    pkg.media_declared = bool(media_candidates or isinstance(data.get("media"), list)
                              or isinstance((data.get("metadata") or {}).get("media"), list))

    digest = hashlib.sha256()
    digest.update(b"json\0")
    digest.update(json_bytes)
    if report_bytes is not None:
        digest.update(b"report\0")
        digest.update(report_bytes)
    for relative in sorted(referenced):
        digest.update(b"image\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        meta = pkg.image_files.get(relative)
        if meta is not None:
            digest.update(meta["path"].read_bytes())
        else:
            digest.update(b"<missing>")
    for candidate in sorted(media_candidates, key=lambda item: (
            str(item.get("kind")), int(item.get("slot") or 0),
            str(item.get("relative_path") or ""), str(item.get("original_name") or ""))):
        digest.update(b"media\0")
        digest.update(str(candidate.get("kind") or "").encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(candidate.get("slot") or 0).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(candidate.get("relative_path") or "").encode("utf-8"))
        digest.update(b"\0")
        source = candidate.get("source_path")
        if source and Path(source).is_file():
            try:
                digest.update(media_store.sha256_file(Path(source))[0].encode("ascii"))
            except OSError:
                digest.update(b"<unreadable>")
        else:
            digest.update(b"<missing>")
    pkg.digest = digest.hexdigest()
    return pkg


def _combined_digest(inputs: list[ImportInput]) -> str:
    return hashlib.sha256("|".join(pkg.digest for pkg in inputs).encode("ascii")).hexdigest()


def _input_summary(pkg: ImportInput) -> dict:
    return {
        "chat": pkg.chat_name, "chat_username": pkg.chat_username, "chat_type": pkg.chat_type,
        "message_count": len(pkg.messages), "range_start": iso_ts(pkg.range_start),
        "range_end": iso_ts(pkg.range_end), "verification": pkg.verification,
        "images_requested": pkg.images_requested, "image_files_found": len(pkg.image_files),
        "media_declared": pkg.media_declared, "media_candidates": len(pkg.media_candidates),
        "media_warnings": pkg.media_warnings,
        "warnings": pkg.warnings, "json_file": str(pkg.json_path),
    }


def _preview_import(con, lib_dir: Path, inputs: list[ImportInput], now: str,
                    media_kinds: set[str] | None = None) -> dict:
    preview_dir = Path(lib_dir) / "staging" / ("preview_" + uuid.uuid4().hex[:10])
    ensure_private_dir(preview_dir)
    if media_kinds is None:
        media_kinds = {candidate.get("kind") for pkg in inputs for candidate in pkg.media_candidates}
    existing_assets = {row[0]: row[1] for row in con.execute("SELECT sha256,bytes FROM assets")}
    revision = con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0]
    groups: dict[str, list[ImportInput]] = {}
    for pkg in inputs:
        groups.setdefault(pkg.chat_username, []).append(pkg)
    _validate_import_groups(con, groups)
    _begin(con)
    try:
        chats = []
        for username, group in groups.items():
            first = group[0]
            chat = con.execute("SELECT * FROM chats WHERE username=?", (username,)).fetchone()
            gaps_before = state.coverage_gaps(con, chat["id"]) if chat else []
            content_changed = False
            metadata_changed = False
            new_chat = chat is None
            plan = _plan_import_name(con, chat, group)
            aliases_added: list[str] = []
            if chat is None:
                chat_id = _new_chat(con, username, plan["name"], first.chat_type, now)
                chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
                aliases_added = _add_aliases(con, chat_id, plan["name"], plan["aliases"], now)
                content_changed = True
            else:
                chat_id = chat["id"]
                if plan["action"] == "renamed" and _rename_chat(con, chat, plan["name"], now):
                    content_changed = True
                    chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
                aliases_added = _add_aliases(con, chat_id, plan["name"], plan["aliases"], now)
                metadata_changed = bool(aliases_added)
            max_message_id = con.execute("SELECT COALESCE(MAX(id),0) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0]
            counts = _empty_counts()
            images = _empty_images()
            media_preview = {"matrix": {"rows": [], "summary": {}, "objects": {}},
                             "summary": {"matrix": {}, "by_kind": {}},
                             "estimate": {}, "would_change": False,
                             "requested_kinds": sorted(media_kinds)}
            sources_reused = 0
            for pkg in group:
                source = con.execute(
                    "SELECT * FROM sources WHERE chat_id=? AND kind='import' AND digest=?", (chat_id, pkg.digest),
                ).fetchone()
                if source is not None and source["status"] == "complete":
                    sources_reused += 1
                    _add_coverage(con, chat_id, "import", pkg.range_start, pkg.range_end, source["id"], None, now)
                    continue
                source_meta = _import_source_meta(pkg, pkg.chat_name == plan["name"])
                if source is None:
                    source_id = con.execute(
                        "INSERT INTO sources (chat_id,kind,digest,verification,origin,meta,status,created_at) "
                        "VALUES (?, 'import', ?, ?, ?, ?, 'pending', ?)",
                        (chat_id, pkg.digest, pkg.verification, pkg.json_path.name,
                         source_meta, now),
                    ).lastrowid
                else:
                    source_id = source["id"]
                    con.execute("DELETE FROM observations WHERE source_id=?", (source_id,))
                    con.execute("UPDATE sources SET status='pending',processed_at='',meta=? WHERE id=?",
                                (source_meta, source_id))
                result = ingest.ingest_messages(con, chat_id, pkg.messages, source_id=source_id, now=now)
                image_counts = ingest.apply_import_images(
                    con, preview_dir, chat_id, pkg.messages, result["results"], pkg.image_files,
                    pkg.images_requested, origin="import", now=now, durable=False)
                _add_counts(counts, result["counts"])
                _add_counts(images, image_counts)
                package_media = _preview_package_media(con, pkg, media_kinds)
                if package_media["would_change"]:
                    media_preview["would_change"] = True
                media_preview["matrix"]["rows"].extend(package_media["matrix"].get("rows", []))
                for key, value in package_media["matrix"].get("summary", {}).items():
                    if isinstance(value, int):
                        media_preview["matrix"]["summary"][key] = (
                            media_preview["matrix"]["summary"].get(key, 0) + value)
                media_preview["summary"] = _media_summary(media_preview["matrix"])
                for key, value in (package_media.get("estimate") or {}).items():
                    if isinstance(value, int) and not isinstance(value, bool):
                        media_preview["estimate"][key] = media_preview["estimate"].get(key, 0) + value
                media_preview["requested_kinds"] = sorted(media_kinds)
                con.execute("UPDATE sources SET status='complete',result=?,processed_at=? WHERE id=?",
                            (json.dumps({**result["counts"], **image_counts}, ensure_ascii=False), now, source_id))
                _add_coverage(con, chat_id, "import", pkg.range_start, pkg.range_end, source_id, None, now)
            gaps_after = state.coverage_gaps(con, chat_id)
            if [list(gap) for gap in gaps_after] != [list(gap) for gap in gaps_before]:
                content_changed = True
            if counts["new"] or counts["enriched"] or counts["conflict"] or images["images_added"] or images["images_upgraded"] or images["images_conflict"]:
                content_changed = True
            if media_preview["would_change"]:
                content_changed = True
            con.execute("UPDATE chats SET known_gaps=?,last_checked_at=?,updated_at=? WHERE id=?",
                        (state.gaps_to_json(gaps_after), now, now, chat_id))
            if content_changed:
                _bump_content(con, chat_id, now)
            chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            publication = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat_id,)).fetchone()
            page_would_update = content_changed or not web._page_healthy(con, lib_dir, chat, publication)
            new_payload_bytes = con.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(payload AS BLOB))),0) FROM messages WHERE chat_id=? AND id>?",
                (chat_id, max_message_id),
            ).fetchone()[0]
            new_asset_bytes = sum(row[1] for row in con.execute("SELECT sha256,bytes FROM assets") if row[0] not in existing_assets)
            chats.append({
                "chat_id": "new" if new_chat else chat["chat_id"], "name": chat["name"], "username": username,
                "new_chat": new_chat, "counts": counts, "images": images,
                "sources_reused": sources_reused,
                "gaps_before": state.gaps_to_iso(gaps_before), "gaps_after": state.gaps_to_iso(gaps_after),
                "content_changed": content_changed, "page_would_update": page_would_update,
                "metadata_changed": metadata_changed,
                "name_status": plan["action"], "name_review": plan["review"],
                "aliases_added": aliases_added,
                "estimated_new_bytes": (int(new_payload_bytes) + int(new_asset_bytes)
                                         + int((media_preview.get("estimate") or {}).get(
                                             "estimated_total_new_bytes", 0))),
                "media": media_preview,
                "estimated_media_bytes": int((media_preview.get("estimate") or {}).get(
                    "estimated_total_new_bytes", 0)),
                "message_count_after": con.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0],
            })
        con.rollback()
    except Exception:
        con.rollback()
        raise
    finally:
        shutil.rmtree(preview_dir, ignore_errors=True)
    warnings = [warning for pkg in inputs for warning in (pkg.warnings + pkg.media_warnings)]
    for chat in chats:
        if chat.get("name_review"):
            warnings.append({"code": "name_review", "chat_username": chat["username"],
                             "reason": chat["name_review"]["reason"]})
    return {
        "status": "preview", "library_revision": revision, "input_digest": _combined_digest(inputs),
        "inputs": [_input_summary(pkg) for pkg in inputs], "chats": chats,
        "warnings": warnings,
    }


def _store_preview(lib_dir: Path, preview: dict, extra: dict | None = None) -> str:
    preview_id = "preview_" + uuid.uuid4().hex[:16]
    folder = Path(lib_dir) / "staging" / "previews"
    ensure_private_dir(folder)
    record = {"preview_id": preview_id, "library_revision": preview["library_revision"],
              "input_digest": preview["input_digest"], "created_at": now_iso()}
    if extra:
        record.update(extra)
    (folder / (preview_id + ".json")).write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    preview["preview_id"] = preview_id
    return preview_id


def _load_preview(lib_dir: Path, preview_id: str) -> dict | None:
    if not re.fullmatch(r"preview_[a-f0-9]{16}", preview_id or ""):
        return None
    path = Path(lib_dir) / "staging" / "previews" / (preview_id + ".json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _apply_import_chat(con, lib_dir: Path, group: list[ImportInput], now: str, recovery_id: str,
                       media_kinds: set[str] | None = None) -> dict:
    first = group[0]
    _check_cancel("import")
    if media_kinds is None:
        media_kinds = {candidate.get("kind") for pkg in group for candidate in pkg.media_candidates}
    _validate_import_groups(con, {first.chat_username: group})
    _begin(con)
    try:
        chat = con.execute("SELECT * FROM chats WHERE username=?", (first.chat_username,)).fetchone()
        gaps_before = state.coverage_gaps(con, chat["id"]) if chat else []
        content_changed = False
        metadata_changed = False
        new_chat = chat is None
        plan = _plan_import_name(con, chat, group)
        aliases_added: list[str] = []
        if chat is None:
            chat_id = _new_chat(con, first.chat_username, plan["name"], first.chat_type, now)
            chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            aliases_added = _add_aliases(con, chat_id, plan["name"], plan["aliases"], now)
            content_changed = True
        else:
            chat_id = chat["id"]
            if plan["action"] == "renamed" and _rename_chat(con, chat, plan["name"], now):
                content_changed = True
                chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
            aliases_added = _add_aliases(con, chat_id, plan["name"], plan["aliases"], now)
            metadata_changed = bool(aliases_added)
        counts = _empty_counts()
        images = _empty_images()
        media_counts = {"saved": 0, "missing": 0, "failed": 0, "review": 0,
                        "unresolved": 0, "objects_new": 0, "objects_dedup": 0,
                        "derivatives_ready": 0, "derivatives_failed": 0,
                        "kind_mismatch": 0}
        media_changed = False
        media_matrix_rows: list[dict] = []
        sources_reused = 0
        processed_sources = 0
        coverage_added = False
        for pkg in group:
            _check_cancel("import")
            source = con.execute(
                "SELECT * FROM sources WHERE chat_id=? AND kind='import' AND digest=?", (chat_id, pkg.digest),
            ).fetchone()
            if source is not None and source["status"] == "complete":
                sources_reused += 1
                coverage_added = _add_coverage(con, chat_id, "import", pkg.range_start, pkg.range_end, source["id"], None, now) or coverage_added
                continue
            processed_sources += 1
            source_meta = _import_source_meta(pkg, pkg.chat_name == plan["name"])
            if source is None:
                source_id = con.execute(
                    "INSERT INTO sources (chat_id,kind,digest,verification,origin,meta,status,created_at) "
                    "VALUES (?, 'import', ?, ?, ?, ?, 'pending', ?)",
                    (chat_id, pkg.digest, pkg.verification, pkg.json_path.name,
                     source_meta, now),
                ).lastrowid
            else:
                source_id = source["id"]
                con.execute("DELETE FROM observations WHERE source_id=?", (source_id,))
                con.execute("UPDATE sources SET status='pending',processed_at='',meta=? WHERE id=?",
                            (source_meta, source_id))
            result = ingest.ingest_messages(con, chat_id, pkg.messages, source_id=source_id, now=now)
            image_counts = ingest.apply_import_images(
                con, lib_dir, chat_id, pkg.messages, result["results"], pkg.image_files,
                pkg.images_requested, origin="import", now=now)
            _add_counts(counts, result["counts"])
            _add_counts(images, image_counts)
            package_media = _apply_package_media(con, lib_dir, pkg, media_kinds, now)
            if package_media["changed"]:
                media_changed = True
            for key, value in package_media["counts"].items():
                if isinstance(value, int):
                    media_counts[key] = media_counts.get(key, 0) + value
            media_matrix_rows.extend(package_media["matrix"].get("rows", []))
            con.execute("UPDATE sources SET status='complete',result=?,processed_at=? WHERE id=?",
                        (json.dumps({**result["counts"], **image_counts}, ensure_ascii=False), now, source_id))
            coverage_added = _add_coverage(con, chat_id, "import", pkg.range_start, pkg.range_end, source_id, None, now) or coverage_added
            _progress(0.25 + 0.45 * min(1.0, processed_sources / max(1, len(group))),
                      {"stage": "import", "chat": first.chat_name, "processed": processed_sources})
        gaps_after = state.coverage_gaps(con, chat_id)
        if [list(gap) for gap in gaps_after] != [list(gap) for gap in gaps_before]:
            content_changed = True
        if counts["new"] or counts["enriched"] or counts["conflict"] or images["images_added"] or images["images_upgraded"] or images["images_conflict"]:
            content_changed = True
        if media_changed:
            content_changed = True
        con.execute("UPDATE chats SET known_gaps=?,last_checked_at=?,updated_at=? WHERE id=?",
                    (state.gaps_to_json(gaps_after), now, now, chat_id))
        if content_changed:
            _bump_content(con, chat_id, now)
        _bump_revision(con, now)
        run_id = _insert_run(con, "import", chat_id, first.range_start, first.range_end, now, recovery_id,
                             {**counts, **images, **{f"media_{key}": value
                                                     for key, value in media_counts.items()}},
                             status="committed")
        con.commit()
        _progress(0.78, {"stage": "import_committed", "chat": first.chat_name})
    except Exception:
        con.rollback()
        raise
    if _cancel_requested():
        # 提交后取消：数据已安全落盘，只跳过可重建的网页派生。
        page = {"page_status": "pending", "error": "cancelled"}
    else:
        page = web.publish_page(con, lib_dir, chat_id)
    con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?", (page["page_status"], now_iso(), run_id))
    con.commit()
    _progress(0.92, {"stage": "page", "chat": first.chat_name, "status": page["page_status"]})
    chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
    stats = state.chat_stats(con, chat_id)
    result = {
        "status": "complete" if page["page_status"] == "published" else "partial",
        "operation": "import", "library_id": schema.library_info(con)["library_id"],
        "chat_id": chat["chat_id"], "chat": chat["name"], "chat_username": chat["username"],
        "write_status": "committed" if (content_changed or metadata_changed) else "unchanged",
        "content_status": _content_status(stats),
        "page_status": page["page_status"], "counts": counts, "images": images,
        "media": {"counts": media_counts, "changed": media_changed,
                  "requested_kinds": sorted(media_kinds),
                  "summary": _media_summary_applied(con, lib_dir, chat_id,
                                                    {"rows": media_matrix_rows, "summary": {}})},
        "sources_reused": sources_reused, "new_chat": new_chat,
        "data_changed": bool(processed_sources or coverage_added or content_changed or metadata_changed),
        "name_status": plan["action"], "name_review": plan["review"],
        "aliases_added": aliases_added,
        "message_count": stats["message_count"], "pending_conflicts": stats["pending_conflicts"],
        "gaps": state.gaps_to_iso(stats["known_gaps"]),
        "page_file": page.get("page_file"), "reused_page": page.get("reused", False),
        "recovery_id": recovery_id,
    }
    if page["page_status"] != "published":
        result["message"] = "资料库已更新，网页待刷新"
        result["page_error"] = page.get("error")
    return result


def cmd_import(args) -> dict:
    if args.preview == args.apply:
        raise ArchiveError("arg_validate", "invalid_arguments", "请选择 --preview 或 --apply 之一", "先预览，确认后再应用")
    _check_cancel("import")
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        inputs = []
        for index, raw in enumerate(args.input):
            try:
                inputs.append(load_import_input(Path(raw)))
            except ArchiveError as exc:
                exc.reason = f"第 {index + 1} 份输入：{exc.reason}"
                raise
        if getattr(args, "no_media", False):
            media_kinds: set[str] = set()
        elif getattr(args, "include_media", None) is not None:
            media_kinds = _parse_media_kinds(args.include_media)
        else:
            media_kinds = {candidate.get("kind") for pkg in inputs
                           for candidate in pkg.media_candidates}
        now = now_iso()
        groups: dict[str, list[ImportInput]] = {}
        for pkg in inputs:
            groups.setdefault(pkg.chat_username, []).append(pkg)
        with schema.LibraryLock(lib_dir):
            _validate_import_groups(con, groups)
            _recover_incomplete(con, lib_dir, now)
            if args.preview:
                _check_cancel("import_preview")
                _progress(0.05, {"stage": "preview"})
                preview = _preview_import(con, lib_dir, inputs, now, media_kinds)
                _store_preview(lib_dir, preview, {"media_kinds": sorted(media_kinds)})
                preview["library_id"] = info["library_id"]
                _progress(1.0, {"stage": "preview_done"})
                return preview
            revision = con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0]
            digest = _combined_digest(inputs)
            if args.preview_id:
                record = _load_preview(lib_dir, args.preview_id)
                if (record is None or record.get("library_revision") != revision
                        or record.get("input_digest") != digest
                        or record.get("media_kinds") != sorted(media_kinds)):
                    preview = _preview_import(con, lib_dir, inputs, now, media_kinds)
                    _store_preview(lib_dir, preview, {"media_kinds": sorted(media_kinds)})
                    preview.update(status="needs_preview", library_id=info["library_id"],
                                   message="输入或资料库已变化，请重新确认预览")
                    return preview
            _check_space(lib_dir, sum(pkg.json_path.stat().st_size for pkg in inputs) * 2)
            recovery_id, recovery_created = _recovery_guard(con, lib_dir, "import")
            results = []
            any_changed = False
            for group in groups.values():
                if _cancel_requested():
                    results.append({"status": "cancelled", "operation": "import",
                                    "chat": group[0].chat_name,
                                    "error_code": "cancelled",
                                    "reason": "提交前已取消，未写入该会话"})
                    break
                try:
                    result = _apply_import_chat(con, lib_dir, group, now, recovery_id, media_kinds)
                    if result.get("data_changed"):
                        any_changed = True
                    results.append(result)
                except Exception as exc:
                    _record_failed_run(con, "import", None, group[0].range_start, group[0].range_end, now, exc)
                    results.append({"status": "failed", "operation": "import", "chat": group[0].chat_name,
                                    "error_code": getattr(exc, "error_code", "archive_failed"),
                                    "reason": str(exc)[:200]})
            final_recovery_id = _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
            for item in results:
                if item.get("status") in {"complete", "partial"}:
                    item["recovery_id"] = final_recovery_id
            overall = "complete"
            if any(item["status"] != "complete" for item in results):
                overall = "partial" if any(item["status"] in {"complete", "partial"} for item in results) else (
                    "cancelled" if any(item["status"] == "cancelled" for item in results) else "failed")
            output = {"status": overall, "operation": "import", "library_id": info["library_id"],
                      "chats": results, "recovery_id": final_recovery_id,
                      "counts": _sum_results(results, "counts"), "images": _sum_results(results, "images")}
            media_total: dict[str, int] = {}
            for item in results:
                for key, value in (item.get("media") or {}).get("counts", {}).items():
                    if isinstance(value, int):
                        media_total[key] = media_total.get(key, 0) + value
            output["media"] = {"counts": media_total}
            if any(item.get("page_status") == "pending" for item in results):
                output["message"] = "资料库已更新，网页待刷新"
            output["feedback"] = _feedback(output)
            _progress(1.0, {"stage": "import_done", "status": overall})
            return output
    finally:
        con.close()


def _sum_results(results: list[dict], key: str) -> dict:
    total: dict = {}
    for item in results:
        if isinstance(item.get(key), dict):
            _add_counts(total, item[key])
    return total


# ---------------------------------------------------------------------------
# 实时读取辅助
# ---------------------------------------------------------------------------

def _open_account(args, info: dict):
    import export_wechat
    db_dir = getattr(args, "db_dir", None)
    if db_dir:
        db_dir = Path(db_dir).expanduser()
    elif info.get("account_status") == "bound" and info.get("account_db_dir"):
        db_dir = Path(info["account_db_dir"])
    try:
        account = export_wechat.LocalAccount(db_dir)
    except export_wechat.AccountSelectionError as exc:
        raise AccountChoiceError(exc.candidates) from exc
    if info.get("account_status") == "bound" and info.get("account_username") and account.own_username != info["account_username"]:
        raise ArchiveError("account_bind", "account_mismatch", "当前账号与资料库绑定的账号不一致",
                           "使用该资料库对应的微信账号，或另建资料库")
    return account


def _bind_account(con, account, now: str) -> None:
    info = schema.library_info(con)
    if info["account_status"] == "bound":
        if account.own_username != info["account_username"]:
            raise ArchiveError("account_bind", "account_mismatch", "当前账号与资料库绑定的账号不一致",
                               "使用该资料库对应的微信账号，或另建资料库")
        if info["account_db_dir"] != str(account.root):
            con.execute("UPDATE library SET account_db_dir=?,updated_at=? WHERE id=1", (str(account.root), now))
        return
    con.execute(
        "UPDATE library SET account_status='bound',account_username=?,account_db_dir=?,updated_at=? WHERE id=1",
        (account.own_username, str(account.root), now),
    )


def _live_catalog(account, selectors: list[str]):
    import export_wechat
    contacts, catalog, unknown = account.catalog(selectors)
    return contacts, catalog, unknown


def _catalog_chat(catalog, username: str) -> dict:
    for chat in catalog:
        if chat["username"] == username:
            return {"username": chat["username"], "name": chat["name"], "type": chat["type"]}
    raise ArchiveError("chat_select", "chat_not_found_live", "本机没有该会话的消息表", "确认微信已登录且本机保存了该会话记录")


def _resolve_live_selector(catalog, selector: str) -> dict:
    import export_wechat
    try:
        chats = export_wechat.resolve_chats(catalog, [selector])
    except export_wechat.ChatSelectionError as exc:
        raise ChatSelectionError(selector, exc.candidates) from exc
    return {"username": chats[0]["username"], "name": chats[0]["name"], "type": chats[0]["type"]}


def _read_live(account, contacts, live_chat: dict, since: int, until: int, include_images: bool) -> list[dict]:
    import export_wechat
    output, _reports = export_wechat._read_messages(account, [live_chat], contacts, since, until, include_images)
    return output.get(live_chat["username"], [])


def _ingest_live(con, lib_dir: Path, chat_id: int, account, contacts, live_chat: dict, messages: list[dict],
                 *, since: int, until: int, images_enabled: bool, operation: str, now: str,
                 coverage_kind: str, advance_continuous: bool, run_id: str, source_digest: str) -> tuple[dict, dict]:
    meta = {"range_start": since, "range_end": until, "operation": operation,
            "chat_name": live_chat["name"], "name_accepted": True}
    source_id = con.execute(
        "INSERT INTO sources (chat_id,kind,digest,verification,origin,meta,status,created_at) "
        "VALUES (?, 'live', ?, 'live', ?, ?, 'pending', ?)",
        (chat_id, source_digest, operation, json.dumps(meta, ensure_ascii=False), now),
    ).lastrowid
    result = ingest.ingest_messages(con, chat_id, messages, source_id=source_id, now=now)
    if images_enabled:
        image_counts = ingest.apply_live_images(con, lib_dir, chat_id, account, live_chat["username"], messages,
                                                result["results"], origin=operation, now=now)
    else:
        image_counts = _empty_images()
    con.execute("UPDATE sources SET status='complete',result=?,processed_at=? WHERE id=?",
                (json.dumps({**result["counts"], **image_counts}, ensure_ascii=False), now, source_id))
    _add_coverage(con, chat_id, coverage_kind, since, until, source_id, None, now)
    if advance_continuous:
        con.execute("UPDATE chats SET continuous_until=MAX(COALESCE(continuous_until,0),?),updated_at=? WHERE id=?",
                    (until, now, chat_id))
    return result["counts"], image_counts


def _live_result(con, lib_dir: Path, chat_id: int, operation: str, counts: dict, images: dict,
                 page: dict, recovery_id: str, write_status: str, extra: dict | None = None) -> dict:
    chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
    stats = state.chat_stats(con, chat_id)
    result = {
        "status": "complete" if page["page_status"] == "published" else "partial",
        "operation": operation, "library_id": schema.library_info(con)["library_id"],
        "chat_id": chat["chat_id"], "chat": chat["name"], "chat_username": chat["username"],
        "write_status": write_status,
        "content_status": _content_status(stats),
        "page_status": page["page_status"], "counts": counts, "images": images,
        "message_count": stats["message_count"], "pending_conflicts": stats["pending_conflicts"],
        "gaps": state.gaps_to_iso(stats["known_gaps"]),
        "page_file": page.get("page_file"), "reused_page": page.get("reused", False),
        "recovery_id": recovery_id,
    }
    if page["page_status"] != "published":
        result["message"] = "资料库已更新，网页待刷新"
        result["page_error"] = page.get("error")
    if extra:
        result.update(extra)
    return result


def _parse_from(value: str | None, now_ts: int) -> int:
    if value is None:
        return now_ts - 30 * 86400
    raw = str(value).strip()
    if raw.lower() == "now":
        return now_ts
    if raw.lower() == "all":
        return 0
    match = re.fullmatch(r"(\d+)d", raw, re.I)
    if match:
        return now_ts - int(match.group(1)) * 86400
    try:
        return int(parse_iso(raw).timestamp())
    except ValueError as exc:
        raise ArchiveError("arg_validate", "invalid_arguments", "时间格式无效", "使用 ISO 时间、now、all 或 Nd") from exc


def _parse_ts(value: str) -> int:
    try:
        return int(parse_iso(value).timestamp())
    except (ValueError, TypeError) as exc:
        raise ArchiveError("arg_validate", "invalid_arguments", "时间格式无效", "使用 ISO 时间，例如 2026-12-01T00:00:00+08:00") from exc


def cmd_bind(args) -> dict:
    lib_dir, info, con = _context(args)
    now = now_iso()
    chat_id = None
    committed = False
    try:
        _require_current_format(con)
        selector = (args.chat or "").strip()
        if not selector:
            raise ArchiveError("arg_validate", "invalid_arguments", "会话选择不能为空", "使用 --chat 传入会话 ID 或准确名称")
        now_ts = _now_ts()
        since = _parse_from(args.from_value, now_ts)
        until = now_ts + 1
        if since > until:
            raise ArchiveError("arg_validate", "invalid_arguments", "归档起点不能晚于当前时间", "使用过去的时间、now 或 all")
        existing = state.resolve_chat(con, selector, allow_missing=True)
        if existing is not None:
            chat_id = existing["id"]
            if existing["archive_start"] is not None:
                raise ArchiveError("bind", "already_bound", "该会话已经绑定持续归档", "使用 update 更新，或 backfill 补查")
        with schema.LibraryLock(lib_dir):
            _recover_incomplete(con, lib_dir, now)
            account = _open_account(args, info)
            with account:
                contacts, catalog, _unknown = _live_catalog(account, [selector])
                if existing is not None:
                    live_chat = _catalog_chat(catalog, existing["username"])
                else:
                    live_chat = _resolve_live_selector(catalog, selector)
                    existing = con.execute("SELECT * FROM chats WHERE username=?", (live_chat["username"],)).fetchone()
                    if existing is not None and existing["archive_start"] is not None:
                        raise ArchiveError("bind", "already_bound", "该会话已经绑定持续归档", "使用 update 更新，或 backfill 补查")
                if existing is not None and existing["chat_type"] != live_chat["type"]:
                    raise ArchiveError("bind", "chat_identity_conflict", "会话类型与本机记录不一致", "核对准确会话 ID 后再绑定")
                images_enabled = bool(existing["images_enabled"] if existing is not None else 0) or bool(args.include_images)
                messages = _read_live(account, contacts, live_chat, since, until, images_enabled)
                recovery_id, recovery_created = _recovery_guard(con, lib_dir, "bind")
                any_changed = False
                try:
                    _begin(con)
                    gaps_before = state.coverage_gaps(con, existing["id"]) if existing is not None else []
                    new_chat = existing is None
                    if new_chat:
                        chat_id = _new_chat(con, live_chat["username"], live_chat["name"], live_chat["type"], now)
                        content_changed = True
                    else:
                        chat_id = existing["id"]
                        content_changed = _rename_chat(con, existing, live_chat["name"], now)
                    _bind_account(con, account, now)
                    con.execute(
                        "UPDATE chats SET archive_start=?,continuous_until=?,images_enabled=?,last_checked_at=?,updated_at=? WHERE id=?",
                        (since, until, 1 if images_enabled else 0, now, now, chat_id),
                    )
                    run_id = _insert_run(con, "bind", chat_id, since, until, now, recovery_id, {}, status="running")
                    counts, images = _ingest_live(
                        con, lib_dir, chat_id, account, contacts, live_chat, messages,
                        since=since, until=until, images_enabled=images_enabled, operation="bind", now=now,
                        coverage_kind="continuous", advance_continuous=False, run_id=run_id,
                        source_digest=run_id)
                    gaps_after = state.coverage_gaps(con, chat_id)
                    if [list(gap) for gap in gaps_after] != [list(gap) for gap in gaps_before]:
                        content_changed = True
                    if counts["new"] or counts["enriched"] or counts["conflict"] or images["images_added"] or images["images_upgraded"] or images["images_conflict"]:
                        content_changed = True
                    con.execute("UPDATE chats SET known_gaps=?,last_checked_at=?,updated_at=? WHERE id=?",
                                (state.gaps_to_json(gaps_after), now, now, chat_id))
                    if content_changed:
                        _bump_content(con, chat_id, now)
                    _bump_revision(con, now)
                    con.execute("UPDATE runs SET status='committed',counts=?,finished_at=? WHERE run_id=?",
                                (json.dumps({**counts, **images}, ensure_ascii=False), now, run_id))
                    con.commit()
                    committed = True
                    any_changed = True
                except Exception:
                    con.rollback()
                    raise
                finally:
                    _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
                page = web.publish_page(con, lib_dir, chat_id)
                con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?", (page["page_status"], now_iso(), run_id))
                con.commit()
                result = _live_result(con, lib_dir, chat_id, "bind", counts, images, page, recovery_id,
                                      "committed" if content_changed else "unchanged",
                                      {"archive_start": iso_ts(since), "continuous_until": iso_ts(until),
                                       "images_enabled": images_enabled, "new_chat": new_chat,
                                       "gaps_before": state.gaps_to_iso(gaps_before)})
                result["feedback"] = _feedback(result)
                return result
    except Exception as exc:
        if not committed and not isinstance(exc, (KeyboardInterrupt, SystemExit)):
            _record_failed_run(con, "bind", chat_id, None, None, now, exc)
        raise
    finally:
        con.close()


def cmd_update(args) -> dict:
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        if info["account_status"] != "bound":
            raise ArchiveError("update", "library_unbound", "资料库尚未绑定微信账号", "先使用 bind 绑定会话和账号")
        chats = [state.resolve_chat(con, selector) for selector in args.chat]
        for chat in chats:
            if chat["archive_start"] is None or chat["continuous_until"] is None:
                raise ArchiveError("update", "chat_not_bound", "该会话尚未绑定持续归档", "先使用 bind 建立归档")
        if args.lookback_days < 0:
            raise ArchiveError("arg_validate", "invalid_arguments", "回看天数不能为负数", "使用非负整数")
        if args.include_images and args.no_images:
            raise ArchiveError("arg_validate", "invalid_arguments", "--include-images 与 --no-images 不能同时使用", "只选择其一")
        with schema.LibraryLock(lib_dir):
            now = now_iso()
            _recover_incomplete(con, lib_dir, now)
            account = _open_account(args, info)
            with account:
                contacts, catalog, _unknown = _live_catalog(account, [chat["username"] for chat in chats])
                until = _now_ts() + 1
                recovery_id, recovery_created = _recovery_guard(con, lib_dir, "update")
                any_changed = False
                results = []
                for chat in chats:
                    chat_id = chat["id"]
                    try:
                        if until < chat["continuous_until"]:
                            raise ArchiveError("update", "clock_rollback", "系统时间早于上次核对进度，已暂停更新", "核对系统时钟后重试")
                        since = max(chat["archive_start"], chat["continuous_until"] - args.lookback_days * 86400)
                        live_chat = _catalog_chat(catalog, chat["username"])
                        if live_chat["type"] != chat["chat_type"]:
                            raise ArchiveError("update", "chat_identity_conflict", "会话类型与本机记录不一致", "核对准确会话 ID")
                        images_enabled = False if args.no_images else bool(chat["images_enabled"] or args.include_images)
                        messages = _read_live(account, contacts, live_chat, since, until, images_enabled)
                        _begin(con)
                        gaps_before = state.coverage_gaps(con, chat_id)
                        content_changed = _rename_chat(con, chat, live_chat["name"], now)
                        con.execute("UPDATE chats SET images_enabled=?,last_checked_at=?,updated_at=? WHERE id=?",
                                    (1 if images_enabled else 0, now, now, chat_id))
                        run_id = _insert_run(con, "update", chat_id, since, until, now, recovery_id, {}, status="running")
                        counts, images = _ingest_live(
                            con, lib_dir, chat_id, account, contacts, live_chat, messages,
                            since=since, until=until, images_enabled=images_enabled, operation="update", now=now,
                            coverage_kind="continuous", advance_continuous=True, run_id=run_id,
                            source_digest=run_id)
                        gaps_after = state.coverage_gaps(con, chat_id)
                        if [list(gap) for gap in gaps_after] != [list(gap) for gap in gaps_before]:
                            content_changed = True
                        if counts["new"] or counts["enriched"] or counts["conflict"] or images["images_added"] or images["images_upgraded"] or images["images_conflict"]:
                            content_changed = True
                        if images_enabled != bool(chat["images_enabled"]):
                            content_changed = True
                        con.execute("UPDATE chats SET known_gaps=?,updated_at=? WHERE id=?",
                                    (state.gaps_to_json(gaps_after), now, chat_id))
                        if content_changed:
                            _bump_content(con, chat_id, now)
                        _bump_revision(con, now)
                        con.execute("UPDATE runs SET status='committed',counts=?,finished_at=? WHERE run_id=?",
                                    (json.dumps({**counts, **images}, ensure_ascii=False), now, run_id))
                        con.commit()
                        any_changed = True
                    except Exception as exc:
                        _record_failed_run(con, "update", chat_id, None, None, now, exc)
                        results.append({"status": "failed", "operation": "update", "chat_id": chat["chat_id"],
                                        "chat": chat["name"], "error_code": getattr(exc, "error_code", "archive_failed"),
                                        "reason": str(exc)[:200]})
                        continue
                    page = web.publish_page(con, lib_dir, chat_id)
                    con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?", (page["page_status"], now_iso(), run_id))
                    con.commit()
                    result = _live_result(con, lib_dir, chat_id, "update", counts, images, page, recovery_id,
                                          "committed" if content_changed else "unchanged",
                                          {"coverage": {"start": iso_ts(since), "end": iso_ts(until)},
                                           "continuous_until": iso_ts(until), "lookback_days": args.lookback_days,
                                           "images_enabled": images_enabled})
                    results.append(result)
                _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
                output = {"status": "complete" if all(item["status"] == "complete" for item in results) else (
                    "partial" if any(item["status"] in {"complete", "partial"} for item in results) else "failed"),
                    "operation": "update", "library_id": info["library_id"], "chats": results,
                    "recovery_id": recovery_id, "counts": _sum_results(results, "counts"),
                    "images": _sum_results(results, "images")}
                if any(item.get("page_status") == "pending" for item in results):
                    output["message"] = "资料库已更新，网页待刷新"
                output["feedback"] = _feedback(output)
                return output
    finally:
        con.close()


def cmd_backfill(args) -> dict:
    lib_dir, info, con = _context(args)
    now = now_iso()
    chat_id = None
    committed = False
    try:
        _require_current_format(con)
        if info["account_status"] != "bound":
            raise ArchiveError("backfill", "library_unbound", "资料库尚未绑定微信账号", "先使用 bind 绑定会话和账号")
        chat = state.resolve_chat(con, args.chat)
        chat_id = chat["id"]
        if chat["archive_start"] is None:
            raise ArchiveError("backfill", "chat_not_bound", "该会话尚未绑定持续归档", "先使用 bind 建立归档")
        since, until = _parse_ts(args.start), _parse_ts(args.end)
        if since >= until:
            raise ArchiveError("arg_validate", "invalid_arguments", "补查开始时间必须早于结束时间", "核对 --start 与 --end")
        if until > _now_ts() + 1:
            raise ArchiveError("arg_validate", "invalid_arguments", "补查结束时间不能晚于当前时间", "使用已发生的时段")
        with schema.LibraryLock(lib_dir):
            _recover_incomplete(con, lib_dir, now)
            account = _open_account(args, info)
            with account:
                contacts, catalog, _unknown = _live_catalog(account, [chat["username"]])
                live_chat = _catalog_chat(catalog, chat["username"])
                if live_chat["type"] != chat["chat_type"]:
                    raise ArchiveError("backfill", "chat_identity_conflict", "会话类型与本机记录不一致", "核对准确会话 ID")
                images_enabled = bool(chat["images_enabled"] or args.include_images)
                messages = _read_live(account, contacts, live_chat, since, until, images_enabled)
                recovery_id, recovery_created = _recovery_guard(con, lib_dir, "backfill")
                any_changed = False
                try:
                    _begin(con)
                    gaps_before = state.coverage_gaps(con, chat["id"])
                    content_changed = _rename_chat(con, chat, live_chat["name"], now)
                    con.execute("UPDATE chats SET images_enabled=?,last_checked_at=?,updated_at=? WHERE id=?",
                                (1 if images_enabled else 0, now, now, chat["id"]))
                    run_id = _insert_run(con, "backfill", chat["id"], since, until, now, recovery_id, {}, status="running")
                    counts, images = _ingest_live(
                        con, lib_dir, chat["id"], account, contacts, live_chat, messages,
                        since=since, until=until, images_enabled=images_enabled, operation="backfill", now=now,
                        coverage_kind="backfill", advance_continuous=False, run_id=run_id,
                        source_digest=run_id)
                    gaps_after = state.coverage_gaps(con, chat["id"])
                    if [list(gap) for gap in gaps_after] != [list(gap) for gap in gaps_before]:
                        content_changed = True
                    if counts["new"] or counts["enriched"] or counts["conflict"] or images["images_added"] or images["images_upgraded"] or images["images_conflict"]:
                        content_changed = True
                    if images_enabled and not chat["images_enabled"]:
                        content_changed = True
                    con.execute("UPDATE chats SET known_gaps=?,updated_at=? WHERE id=?",
                                (state.gaps_to_json(gaps_after), now, chat["id"]))
                    if content_changed:
                        _bump_content(con, chat["id"], now)
                    _bump_revision(con, now)
                    con.execute("UPDATE runs SET status='committed',counts=?,finished_at=? WHERE run_id=?",
                                (json.dumps({**counts, **images}, ensure_ascii=False), now, run_id))
                    con.commit()
                    committed = True
                    any_changed = True
                except Exception:
                    con.rollback()
                    raise
                finally:
                    _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
                page = web.publish_page(con, lib_dir, chat["id"])
                con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?", (page["page_status"], now_iso(), run_id))
                con.commit()
                result = _live_result(con, lib_dir, chat["id"], "backfill", counts, images, page, recovery_id,
                                      "committed" if content_changed else "unchanged",
                                      {"coverage": {"start": iso_ts(since), "end": iso_ts(until)},
                                       "continuous_until": iso_ts(chat["continuous_until"])})
                result["feedback"] = _feedback(result)
                return result
    except Exception as exc:
        if not committed and not isinstance(exc, (KeyboardInterrupt, SystemExit)):
            _record_failed_run(con, "backfill", chat_id, None, None, now, exc)
        raise
    finally:
        con.close()


def cmd_retry_images(args) -> dict:
    lib_dir, info, con = _context(args)
    now = now_iso()
    chat_id = None
    committed = False
    try:
        _require_current_format(con)
        if info["account_status"] != "bound":
            raise ArchiveError("retry_images", "library_unbound", "资料库尚未绑定微信账号", "先使用 bind 绑定会话和账号")
        chat = state.resolve_chat(con, args.chat)
        chat_id = chat["id"]
        if not chat["images_enabled"] and not args.include_images:
            raise ArchiveError("retry_images", "images_disabled", "该会话未开启图片归档", "使用 --include-images 开启后重试")
        with schema.LibraryLock(lib_dir):
            _recover_incomplete(con, lib_dir, now)
            best = state.best_asset_map(con, chat["id"])
            rows = con.execute(
                "SELECT id,timestamp,payload FROM messages WHERE chat_id=? AND is_image=1 ORDER BY timestamp,id",
                (chat["id"],),
            ).fetchall()
            needy = []
            for row in rows:
                asset = best.get(row["id"])
                if asset is None or asset["status"] != "exported" or asset["variant"] != "original":
                    needy.append(row)
            if not needy:
                page = web.publish_page(con, lib_dir, chat["id"])
                result = _live_result(con, lib_dir, chat["id"], "retry-images", _empty_counts(), _empty_images(),
                                      page, "", "unchanged", {"needy_before": 0})
                result["feedback"] = _feedback(result)
                return result
            account = _open_account(args, info)
            with account:
                contacts, catalog, _unknown = _live_catalog(account, [chat["username"]])
                live_chat = _catalog_chat(catalog, chat["username"])
                since = min(row["timestamp"] for row in needy)
                until = max(row["timestamp"] for row in needy) + 1
                messages = _read_live(account, contacts, live_chat, since, until, True)
                recovery_id, recovery_created = _recovery_guard(con, lib_dir, "retry-images")
                any_changed = False
                try:
                    _begin(con)
                    needy_ids = {row["id"] for row in needy}
                    by_server = {}
                    by_source = {}
                    for row in rows:
                        payload = json.loads(row["payload"])
                        server = compare.valid_server_id(payload.get("server_id"))
                        if server:
                            by_server[server] = row["id"]
                        if payload.get("source_database") and payload.get("local_id"):
                            by_source[(payload["source_database"], str(payload["local_id"]))] = row["id"]
                    import image_export
                    counts = _empty_counts()
                    images = _empty_images()
                    content_changed = False
                    for item, result in image_export.iter_images(account, chat["username"], messages):
                        server = compare.valid_server_id(item.get("server_id"))
                        archived_id = by_server.get(server) if server else None
                        if archived_id is None and item.get("source_database") and item.get("local_id"):
                            archived_id = by_source.get((item["source_database"], str(item["local_id"])))
                        if archived_id not in needy_ids:
                            continue
                        code = ingest.apply_image_result(con, lib_dir, archived_id, result, origin="retry-images", now=now)
                        images[ingest.IMAGE_COUNT_KEYS.get(code, "images_ignored")] += 1
                    if images["images_added"] or images["images_upgraded"] or images["images_conflict"]:
                        content_changed = True
                    if args.include_images and not chat["images_enabled"]:
                        content_changed = True
                    if content_changed:
                        _bump_content(con, chat["id"], now)
                    con.execute("UPDATE chats SET images_enabled=?,last_checked_at=?,updated_at=? WHERE id=?",
                                (1, now, now, chat["id"]))
                    _bump_revision(con, now)
                    run_id = _insert_run(con, "retry-images", chat["id"], since, until, now, recovery_id,
                                         {**counts, **images}, status="committed")
                    con.commit()
                    committed = True
                    any_changed = True
                except Exception:
                    con.rollback()
                    raise
                finally:
                    _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
                page = web.publish_page(con, lib_dir, chat["id"])
                con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?", (page["page_status"], now_iso(), run_id))
                con.commit()
                result = _live_result(con, lib_dir, chat["id"], "retry-images", counts, images, page, recovery_id,
                                      "committed" if content_changed else "unchanged", {"needy_before": len(needy)})
                result["feedback"] = _feedback(result)
                return result
    except Exception as exc:
        if not committed and not isinstance(exc, (KeyboardInterrupt, SystemExit)):
            _record_failed_run(con, "retry-images", chat_id, None, None, now, exc)
        raise
    finally:
        con.close()


def _retry_media_plan(con, inputs: list[ImportInput], media_kinds: set[str],
                      target_chat=None, rebuild_derivatives: bool = False) -> dict:
    """只规划缺失/失败/待核对引用的补录；绝不插入消息或改变名称。"""
    chats: dict[int, dict] = {}
    for pkg in inputs:
        chat = con.execute("SELECT * FROM chats WHERE username=?", (pkg.chat_username,)).fetchone()
        if chat is None:
            continue
        if target_chat is not None and int(chat["id"]) != int(target_chat["id"]):
            continue
        matrix, candidates = _media_matrix_for_pkg(con, pkg, media_kinds)
        entry = chats.setdefault(int(chat["id"]), {
            "chat_id": chat["chat_id"], "chat_db_id": int(chat["id"]),
            "chat": chat["name"], "username": chat["username"],
            "rows": [], "counts": {"recoverable": 0, "still_missing": 0, "still_failed": 0,
                                   "still_review": 0, "derivative_rebuild": 0, "unchanged": 0},
        })
        for row in matrix.get("rows", []):
            message_id = row.get("message_id")
            kind = row.get("kind")
            slot = row.get("slot", 0)
            if message_id is None or kind not in MEDIA_KINDS:
                continue
            existing = con.execute(
                "SELECT mm.*,mo.container FROM message_media mm "
                "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
                "WHERE mm.message_id=? AND mm.kind=? AND mm.slot=?",
                (message_id, kind, slot)).fetchone()
            if existing is None:
                continue
            status = row.get("status")
            action = None
            if status == "matched":
                if existing["archive_status"] in {"missing", "failed", "review"}:
                    action = "recover"
                elif (rebuild_derivatives and existing["archive_status"] == "saved"
                      and kind == "voice" and (existing["container"] or "") in {"amr", "amr-wb"}):
                    ready = con.execute(
                        "SELECT 1 FROM media_derivatives WHERE source_sha256=? "
                        "AND status='ready' AND spec LIKE 'audio/wav%' LIMIT 1",
                        (existing["preferred_sha256"],)).fetchone()
                    if ready is None:
                        action = "rebuild-derivative"
                else:
                    action = "unchanged"
            elif status in {"missing", "missing_source"}:
                desired_reason = row.get("reason") or "source_missing"
                action = ("unchanged" if existing["archive_status"] == "missing"
                          and (existing["reason"] or "") == desired_reason else "still-missing")
            elif status == "digest_mismatch":
                desired_reason = row.get("reason") or "digest_mismatch"
                action = ("unchanged" if existing["archive_status"] == "failed"
                          and (existing["reason"] or "") == desired_reason else "still-failed")
            elif status == "conflict":
                action = ("unchanged" if existing["archive_status"] == "review"
                          else "still-review")
            else:
                action = "unchanged"
            if action == "unchanged":
                entry["counts"]["unchanged"] += 1
                continue
            index = row.get("candidate_index")
            candidate = candidates[index] if (isinstance(index, int)
                                               and 0 <= index < len(candidates)) else {}
            item = {
                "message_media_id": int(existing["id"]), "message_id": int(message_id),
                "kind": kind, "slot": int(slot), "original_name": row.get("original_name") or "",
                "current_status": existing["archive_status"], "current_reason": existing["reason"] or "",
                "current_sha256": existing["preferred_sha256"] or "",
                "container": existing["container"] or "",
                "action": action, "new_status": "saved" if action in {"recover", "rebuild-derivative"}
                else ("missing" if action == "still-missing" else
                      ("failed" if action == "still-failed" else "review")),
                "reason": row.get("reason") or "",
                "sha256": row.get("sha256") or "", "bytes": int(row.get("bytes") or 0),
                "source_path": row.get("source_path") or "",
                "duration_ms": candidate.get("duration_ms"),
                "source_evidence": candidate.get("source_evidence") or "retry_media_manifest",
            }
            entry["rows"].append(item)
            if action == "recover":
                entry["counts"]["recoverable"] += 1
            elif action == "rebuild-derivative":
                entry["counts"]["derivative_rebuild"] += 1
            elif action == "still-missing":
                entry["counts"]["still_missing"] += 1
            elif action == "still-failed":
                entry["counts"]["still_failed"] += 1
            elif action == "still-review":
                entry["counts"]["still_review"] += 1
    return {"chats": list(chats.values())}


def _retry_media_apply(con, lib_dir: Path, inputs: list[ImportInput], media_kinds: set[str],
                       target_chat, rebuild_derivatives: bool, now: str) -> dict:
    import media_archive
    plan = _retry_media_plan(con, inputs, media_kinds, target_chat, rebuild_derivatives)
    archive = media_archive.MediaArchive(lib_dir, con=con, commit=False)
    results = []
    for entry in plan["chats"]:
        counts = {"recovered": 0, "still_missing": 0, "still_failed": 0, "still_review": 0,
                  "derivative_rebuilt": 0, "failed": 0, "unchanged": 0}
        changed = False
        for item in entry["rows"]:
            action = item["action"]
            if action == "recover":
                try:
                    archive.store_reference(
                        item["message_id"], item["kind"], item["slot"], item["original_name"],
                        source_path=Path(item["source_path"]), expected_sha256=item["sha256"],
                        expected_bytes=item["bytes"], duration_ms=item.get("duration_ms"),
                        source_evidence=item.get("source_evidence") or "retry_media_manifest",
                        now=now)
                except Exception:
                    archive.record_failure(item["message_id"], item["kind"], item["slot"],
                                           item["original_name"], "failed", "retry_store_failed",
                                           bytes=item["bytes"], now=now)
                    counts["failed"] += 1
                    changed = True
                else:
                    counts["recovered"] += 1
                    changed = True
            elif action == "rebuild-derivative":
                try:
                    result = archive.generate_derivative(
                        item["current_sha256"], item["kind"],
                        item.get("container") or "amr", now=now)
                except Exception:
                    counts["failed"] += 1
                else:
                    if result.get("status") == "ready":
                        counts["derivative_rebuilt"] += 1
                        changed = True
                    else:
                        counts["failed"] += 1
            elif action == "still-missing":
                archive.record_failure(item["message_id"], item["kind"], item["slot"],
                                       item["original_name"], "missing",
                                       item["reason"] or "source_missing",
                                       bytes=item["bytes"], now=now)
                counts["still_missing"] += 1
                changed = True
            elif action == "still-failed":
                archive.record_failure(item["message_id"], item["kind"], item["slot"],
                                       item["original_name"], "failed",
                                       item["reason"] or "digest_mismatch",
                                       bytes=item["bytes"], now=now)
                counts["still_failed"] += 1
                changed = True
            elif action == "still-review":
                archive.record_failure(item["message_id"], item["kind"], item["slot"],
                                       item["original_name"], "review",
                                       "multiple_candidates_different_content",
                                       bytes=0, now=now)
                counts["still_review"] += 1
                changed = True
        results.append({"chat_id": entry["chat_id"], "chat_db_id": entry["chat_db_id"],
                        "chat": entry["chat"],
                        "username": entry["username"], "counts": counts, "changed": changed})
    return {"chats": results, "changed": any(item["changed"] for item in results)}


def cmd_retry_media(args) -> dict:
    if bool(args.preview) == bool(args.apply):
        raise ArchiveError("arg_validate", "invalid_arguments", "请选择 --preview 或 --apply 之一",
                           "先预览可补录项，确认后再应用")
    _check_cancel("retry_media")
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        inputs = []
        for index, raw in enumerate(args.input):
            try:
                inputs.append(load_import_input(Path(raw)))
            except ArchiveError as exc:
                exc.reason = f"第 {index + 1} 份输入：{exc.reason}"
                raise
        media_kinds = _parse_media_kinds(getattr(args, "kinds", None) or "voice,video,file")
        target_chat = state.resolve_chat(con, args.chat) if getattr(args, "chat", None) else None
        rebuild = bool(getattr(args, "rebuild_derivatives", False))
        now = now_iso()
        with schema.LibraryLock(lib_dir):
            _validate_import_groups(con, {pkg.chat_username: [pkg] for pkg in inputs})
            _recover_incomplete(con, lib_dir, now)
            revision = con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0]
            digest = _combined_digest(inputs)
            if args.preview:
                plan = _retry_media_plan(con, inputs, media_kinds, target_chat, rebuild)
                preview = {"status": "preview", "operation": "retry-media",
                           "library_id": info["library_id"], "library_revision": revision,
                           "input_digest": digest, "media_kinds": sorted(media_kinds),
                           "chat": target_chat["chat_id"] if target_chat else "",
                           "rebuild_derivatives": rebuild,
                           "chats": plan["chats"],
                           "counts": {key: sum(entry["counts"].get(key, 0) for entry in plan["chats"])
                                      for key in ("recoverable", "still_missing", "still_failed",
                                                  "still_review", "derivative_rebuild", "unchanged")}}
                _store_preview(lib_dir, preview, {"operation": "retry-media",
                                                  "media_kinds": sorted(media_kinds),
                                                  "chat": preview["chat"],
                                                  "rebuild_derivatives": rebuild})
                return preview
            if args.preview_id:
                record = _load_preview(lib_dir, args.preview_id)
                if (record is None or record.get("operation") != "retry-media"
                        or record.get("library_revision") != revision
                        or record.get("input_digest") != digest
                        or record.get("media_kinds") != sorted(media_kinds)
                        or record.get("chat") != (target_chat["chat_id"] if target_chat else "")
                        or bool(record.get("rebuild_derivatives")) != rebuild):
                    plan = _retry_media_plan(con, inputs, media_kinds, target_chat, rebuild)
                    preview = {"status": "needs_preview", "operation": "retry-media",
                               "library_id": info["library_id"], "library_revision": revision,
                               "input_digest": digest, "media_kinds": sorted(media_kinds),
                               "chat": target_chat["chat_id"] if target_chat else "",
                               "rebuild_derivatives": rebuild, "chats": plan["chats"],
                               "message": "输入或资料库已变化，请重新确认预览"}
                    _store_preview(lib_dir, preview, {"operation": "retry-media",
                                                      "media_kinds": sorted(media_kinds),
                                                      "chat": preview["chat"],
                                                      "rebuild_derivatives": rebuild})
                    return preview
            _check_space(lib_dir, sum(int(row.get("bytes") or 0) for pkg in inputs
                                      for row in pkg.media_candidates) + 1_048_576)
            recovery_id, recovery_created = _recovery_guard(con, lib_dir, "retry-media")
            result = _retry_media_apply(con, lib_dir, inputs, media_kinds, target_chat, rebuild, now)
            any_changed = bool(result["changed"])
            if any_changed:
                _bump_revision(con, now)
            final_recovery_id = _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
            # 媒体写入使用调用方事务；先提交，避免后续页面循环异常时回滚已报告的补录。
            con.commit()
            pages = []
            for entry in result["chats"]:
                chat = con.execute("SELECT * FROM chats WHERE id=?",
                                   (entry.get("chat_db_id", entry["chat_id"]),)).fetchone()
                if chat is None:
                    continue
                if any_changed:
                    _bump_content(con, chat["id"], now)
                run_id = _insert_run(con, "retry-media", chat["id"], None, None, now,
                                     final_recovery_id, entry["counts"], status="committed")
                con.commit()
                page = web.publish_page(con, lib_dir, chat["id"])
                con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?",
                            (page["page_status"], now_iso(), run_id))
                con.commit()
                pages.append({"chat_id": chat["chat_id"], "chat": chat["name"],
                              "page_status": page["page_status"], "page_file": page.get("page_file"),
                              "counts": entry["counts"]})
            total = {key: sum(entry["counts"].get(key, 0) for entry in result["chats"])
                     for key in ("recovered", "still_missing", "still_failed", "still_review",
                                 "derivative_rebuilt", "failed", "unchanged")}
            return {"status": "complete" if all(p["page_status"] == "published" for p in pages) else "partial",
                    "operation": "retry-media", "library_id": info["library_id"],
                    "write_status": "committed" if any_changed else "unchanged",
                    "counts": total, "chats": result["chats"], "pages": pages,
                    "recovery_id": final_recovery_id,
                    "message": "只补媒体，不新增消息、不改会话名称"}
    finally:
        con.close()


def cmd_rebuild_page(args) -> dict:
    _check_cancel("rebuild_page")
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        with schema.LibraryLock(lib_dir):
            now = now_iso()
            _recover_incomplete(con, lib_dir, now)
            chats = [state.resolve_chat(con, args.chat)] if args.chat else state.list_chats(con)
            if not chats:
                raise ArchiveError("rebuild_page", "chat_not_found", "资料库中还没有会话", "先导入旧记录或绑定会话")
            results = []
            for chat in chats:
                run_id = _insert_run(con, "rebuild-page", chat["id"], None, None, now, "", {}, status="running")
                con.commit()
                page = web.publish_page(con, lib_dir, chat["id"], force=True, replace_modified=args.replace_modified)
                con.execute("UPDATE runs SET status=?,page_status=?,finished_at=? WHERE run_id=?",
                            ("committed" if page["page_status"] == "published" else "partial",
                             page["page_status"], now_iso(), run_id))
                con.commit()
                results.append({"status": "complete" if page["page_status"] == "published" else "partial",
                                "operation": "rebuild-page", "chat_id": chat["chat_id"], "chat": chat["name"],
                                "page_status": page["page_status"], "page_file": page.get("page_file"),
                                "reused_page": page.get("reused", False), "error": page.get("error"),
                                "message": page.get("message", "")})
            output = {"status": "complete" if all(item["status"] == "complete" for item in results) else "partial",
                      "operation": "rebuild-page", "library_id": info["library_id"], "chats": results}
            if any(item["page_status"] == "pending" for item in results):
                output["message"] = "网页待刷新"
            output["feedback"] = _feedback(output)
            return output
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 冲突核对与解决
# ---------------------------------------------------------------------------

def _conflict_view(row) -> dict:
    original = json.loads(row["original"] or "{}")
    candidate = json.loads(row["candidate"] or "{}")
    view = {"id": row["id"], "chat_id": row["chat_id"], "message_id": row["message_id"],
            "kind": row["kind"], "reason": row["reason"], "status": row["status"],
            "decision": row["decision"], "created_at": row["created_at"], "resolved_at": row["resolved_at"],
            "candidate_hash": row["candidate_hash"]}
    if row["kind"] == "image":
        view["original_image"] = original.get("image", {})
        view["candidate_image"] = candidate.get("image", {})
    else:
        view["original"] = {key: original.get(key) for key in ("time", "sender", "display_sender", "sender_username", "type", "content", "server_id")}
        view["candidate"] = {key: candidate.get(key) for key in ("time", "sender", "display_sender", "sender_username", "type", "content", "server_id")}
    return view


def cmd_review(args) -> dict:
    lib_dir, info, con = _context(args)
    try:
        chat = state.resolve_chat(con, args.chat) if args.chat else None
        sql = "SELECT * FROM conflicts"
        params = []
        conditions = []
        if chat is not None:
            conditions.append("chat_id=?")
            params.append(chat["id"])
        if args.conflict is not None:
            conditions.append("id=?")
            params.append(args.conflict)
        if not args.all:
            conditions.append("status='pending'")
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        sql += " ORDER BY id"
        rows = con.execute(sql, params).fetchall()
        conflicts = [_conflict_view(row) for row in rows]
        return {"status": "ok", "operation": "review", "library_id": info["library_id"],
                "conflicts": conflicts, "pending_count": sum(1 for item in conflicts if item["status"] == "pending")}
    finally:
        con.close()


def cmd_resolve(args) -> dict:
    lib_dir, info, con = _context(args)
    try:
        _require_current_format(con)
        with schema.LibraryLock(lib_dir):
            now = now_iso()
            _recover_incomplete(con, lib_dir, now)
            conflict = con.execute("SELECT * FROM conflicts WHERE id=?", (args.conflict,)).fetchone()
            if conflict is None:
                raise ArchiveError("resolve", "conflict_not_found", "找不到待核对记录", "使用 review 查看冲突 ID")
            if conflict["status"] != "pending":
                raise ArchiveError("resolve", "conflict_not_pending", "该冲突已经处理过", "使用 review --all 查看处理决定")
            if conflict["kind"] == "image" and args.decision == "split":
                raise ArchiveError("arg_validate", "invalid_arguments", "图片冲突不支持拆分为独立记录", "选择保留原版或采用候选")
            recovery_id, recovery_created = _recovery_guard(con, lib_dir, "resolve")
            changed = False
            try:
                _begin(con)
                candidate = json.loads(conflict["candidate"])
                original = json.loads(conflict["original"])
                chat_id = conflict["chat_id"]
                message_id = conflict["message_id"]
                resolved_message_id = message_id
                if conflict["kind"] == "image":
                    variant = candidate.get("image", {}).get("variant")
                    original_sha = original.get("image", {}).get("sha256")
                    candidate_sha = candidate.get("image", {}).get("sha256")
                    current_sha = state.preferred_asset_sha(con, message_id, variant)
                    if args.decision == "keep-original":
                        if current_sha != original_sha:
                            raise ArchiveError("resolve", "conflict_stale",
                                               "该图片冲突已过期，当前首选图片已变化",
                                               "使用 review 查看最新冲突，不要用旧冲突覆盖当前选择")
                    elif current_sha not in {original_sha, candidate_sha}:
                        raise ArchiveError("resolve", "conflict_stale",
                                           "该图片冲突已过期，当前首选图片已变化",
                                           "使用 review 查看最新冲突，不要用旧冲突覆盖当前选择")
                    chosen = original_sha if args.decision == "keep-original" else candidate_sha
                    con.execute(
                        "UPDATE message_assets SET preferred=CASE WHEN asset_sha256=? THEN 1 ELSE 0 END,updated_at=? "
                        "WHERE message_id=? AND variant=?", (chosen, now, message_id, variant),
                    )
                elif args.decision == "adopt-candidate":
                    existing = con.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
                    if existing is None:
                        raise ArchiveError("resolve", "message_missing", "原消息已不存在", "使用 review 查看最新状态")
                    server_id = existing["server_id"] or compare.valid_server_id(candidate.get("server_id"))
                    ingest.update_message(con, message_id, candidate, server_id, now)
                elif args.decision == "split":
                    candidate = compare.normalize_message(candidate)
                    original_server = (compare.valid_server_id(original.get("server_id"))
                                       or compare.valid_server_id(candidate.get("server_id")) or "")
                    candidate["server_id"] = ""
                    new_id = ingest.insert_message(con, chat_id, candidate, now)
                    con.execute(
                        "INSERT INTO splits (conflict_id,chat_id,message_id,original_server_id,candidate_hash,created_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (conflict["id"], chat_id, new_id, original_server, conflict["candidate_hash"], now),
                    )
                    resolved_message_id = new_id
                con.execute(
                    "UPDATE conflicts SET status='resolved',decision=?,resolved_message_id=?,resolved_at=? WHERE id=?",
                    (args.decision, resolved_message_id, now, conflict["id"]),
                )
                _bump_content(con, chat_id, now)
                _bump_revision(con, now)
                run_id = _insert_run(con, "resolve", chat_id, None, None, now, recovery_id,
                                     {"decision": args.decision}, status="committed")
                con.commit()
                changed = True
            except Exception:
                con.rollback()
                raise
            finally:
                _finish_recovery(con, lib_dir, recovery_id, recovery_created, changed)
            page = web.publish_page(con, lib_dir, chat_id)
            con.execute("UPDATE runs SET page_status=?,finished_at=? WHERE run_id=?", (page["page_status"], now_iso(), run_id))
            con.commit()
            result = {"status": "complete" if page["page_status"] == "published" else "partial",
                      "operation": "resolve", "library_id": info["library_id"], "conflict_id": conflict["id"],
                      "decision": args.decision, "chat_id": chat_id, "resolved_message_id": resolved_message_id,
                      "write_status": "committed", "page_status": page["page_status"],
                      "page_file": page.get("page_file"), "recovery_id": recovery_id}
            if page["page_status"] != "published":
                result["message"] = "资料库已更新，网页待刷新"
                result["page_error"] = page.get("error")
            result["feedback"] = _feedback(result)
            return result
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 查看、校验、备份、恢复、另存
# ---------------------------------------------------------------------------

def cmd_migrate(args) -> dict:
    _check_cancel("migrate")
    lib_dir, info, con = _context(args)
    try:
        current = int(info["format_version"])
        pending = []
        if current == 1:
            pending.extend(["categories", "chat_categories", "tags", "chat_tags"])
        if current in {1, 2}:
            pending.extend(["media_objects", "message_media", "media_versions",
                            "media_derivatives", "media_preferences", "page_media"])
        pending.append("library.format_version=3")
        if current == schema.FORMAT_VERSION:
            return {"status": "ok", "operation": "migrate", "library_id": info["library_id"],
                    "dry_run": bool(args.dry_run), "needs_migration": False,
                    "current_format": current, "target_format": schema.FORMAT_VERSION,
                    "write_status": "unchanged", "pending_changes": [],
                    "recovery_id": "", "message": "资料库已是当前格式"}
        if current not in schema.SUPPORTED_FORMATS:
            raise ArchiveError("migration", "format_unsupported", "资料库格式版本不受支持", "请使用匹配版本")
        if args.dry_run:
            return {"status": "ok", "operation": "migrate", "library_id": info["library_id"],
                    "dry_run": True, "needs_migration": True, "current_format": current,
                    "target_format": schema.FORMAT_VERSION, "write_status": "unchanged",
                    "pending_changes": pending, "recovery_required": bool(schema.has_data(con)),
                    "backup_recommended": True,
                    "message": "将先建立恢复点，再新增所需表并升级到格式 3；不会改写已有消息与图片"}
        now = now_iso()
        with schema.LibraryLock(lib_dir):
            _recover_incomplete(con, lib_dir, now)
            info = schema.library_info(con)
            if int(info["format_version"]) == schema.FORMAT_VERSION:
                return {"status": "ok", "operation": "migrate", "library_id": info["library_id"],
                        "dry_run": False, "needs_migration": False,
                        "current_format": schema.FORMAT_VERSION, "target_format": schema.FORMAT_VERSION,
                        "write_status": "unchanged", "pending_changes": [], "recovery_id": ""}
            recovery_id, recovery_created = _recovery_guard(con, lib_dir, "migrate")
            changed = False
            run_id = ""
            try:
                _begin(con)
                schema.migrate_schema(con, commit=False)
                con.execute("UPDATE library SET revision=revision+1,updated_at=? WHERE id=1", (now,))
                run_id = _insert_run(con, "migrate", None, None, None, now, recovery_id,
                                     {"changed": 1, "from_format": current,
                                      "to_format": schema.FORMAT_VERSION}, status="committed")
                con.commit()
                changed = True
            except Exception as exc:
                con.rollback()
                _record_failed_run(con, "migrate", None, None, None, now, exc)
                raise
            finally:
                _finish_recovery(con, lib_dir, recovery_id, recovery_created, changed)
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ArchiveError("migration", "migration_verify_failed", "迁移后完整性检查未通过",
                                   "请从恢复点恢复或重新迁移")
            foreign = list(con.execute("PRAGMA foreign_key_check"))
            if foreign:
                raise ArchiveError("migration", "migration_verify_failed", "迁移后外键检查未通过",
                                   "请从恢复点恢复或重新迁移")
            return {"status": "ok", "operation": "migrate", "library_id": info["library_id"],
                    "dry_run": False, "needs_migration": True, "current_format": current,
                    "target_format": schema.FORMAT_VERSION, "write_status": "committed",
                    "pending_changes": pending, "recovery_id": recovery_id, "run_id": run_id,
                    "message": "资料库已升级到格式版本 3；旧版 v4.x 程序将无法打开此库，回退请用迁移前恢复点恢复到新目录"}
    finally:
        con.close()


def cmd_init(args) -> dict:
    root = _root(args)
    result = schema.init_library(root, args.alias or "")
    result["status"] = "created"
    result["notice"] = "资料库、图片、网页和备份均为本地明文；只保存本人或获授权记录，权限不等于加密。"
    result["estimated_initial_bytes"] = sum(
        path.stat().st_size for path in Path(result["library_dir"]).rglob("*") if path.is_file())
    return result


def cmd_list(args) -> dict:
    root = _root(args)
    if args.library:
        lib_dir, info, con = _context(args)
        try:
            category = getattr(args, "category", None)
            tag = getattr(args, "tag", None)
            tax = {}
            if int(info["format_version"]) >= 2:
                import archive_taxonomy as taxonomy
                if category or tag:
                    allowed = taxonomy.chat_ids_for_filters(con, category, tag)
                else:
                    allowed = None
                tax = taxonomy.chat_taxonomy_map(con)
            else:
                if category or tag:
                    raise ArchiveError("migration", "migration_required", "分类/标签需要先迁移资料库",
                                       "先运行 archive.py migrate")
                allowed = None
            chats = []
            for chat in state.list_chats(con):
                if allowed is not None and chat["id"] not in set(allowed):
                    continue
                stats = state.chat_stats(con, chat["id"])
                entry = tax.get(chat["id"], {"category": None, "tags": []})
                chats.append({
                    "chat_id": chat["chat_id"], "name": chat["name"], "chat_type": chat["chat_type"],
                    "message_count": stats["message_count"], "images_enabled": bool(chat["images_enabled"]),
                    "archive_start": iso_ts(chat["archive_start"]) if chat["archive_start"] is not None else "",
                    "continuous_until": iso_ts(chat["continuous_until"]) if chat["continuous_until"] is not None else "",
                    "last_checked_at": chat["last_checked_at"], "page_status": chat["page_status"],
                    "pending_conflicts": stats["pending_conflicts"], "known_gaps": state.gaps_to_iso(stats["known_gaps"]),
                    "category": entry.get("category"), "tags": entry.get("tags", []),
                })
            return {"status": "ok", "operation": "list", "library_id": info["library_id"],
                    "alias": info.get("alias", ""), "library_dir": str(lib_dir),
                    "account_status": info["account_status"], "chats": chats,
                    "categories": taxonomy.list_categories(con) if int(info["format_version"]) >= 2 else [],
                    "tags": taxonomy.list_tags(con) if int(info["format_version"]) >= 2 else []}
        finally:
            con.close()
    if getattr(args, "category", None) or getattr(args, "tag", None):
        raise ArchiveError("arg_validate", "invalid_arguments", "分类/标签筛选需要指定资料库",
                           "先使用 --library 指定资料库")
    libraries = schema.discover_libraries(root)
    return {"status": "ok", "operation": "list", "root": str(root), "libraries": [
        {"library_id": item["library_id"], "alias": item.get("alias", ""),
         "account_status": item["account_status"], "chat_count": item["chat_count"],
         "message_count": item["message_count"], "created_at": item["created_at"],
         "library_dir": item["library_dir"]} for item in libraries]}


def cmd_status(args) -> dict:
    lib_dir, info, con = _context(args)
    try:
        if args.chat:
            chat = state.resolve_chat(con, args.chat)
            stats = state.chat_stats(con, chat["id"])
            publication = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat["id"],)).fetchone()
            if int(info["format_version"]) >= 2:
                import archive_taxonomy as taxonomy
                chat_tax = taxonomy.chat_taxonomy(con, chat["id"])
            else:
                chat_tax = {"category": None, "tags": []}
            runs = [dict(row) for row in con.execute(
                "SELECT run_id,operation,started_at,finished_at,status,stage,error_code,page_status,counts,message "
                "FROM runs WHERE chat_id=? ORDER BY id DESC LIMIT 5",
                (chat["id"],)).fetchall()]
            return {"status": "ok", "operation": "status", "library_id": info["library_id"],
                    "library_dir": str(lib_dir), "account_status": info["account_status"],
                    "chat_id": chat["chat_id"], "chat": chat["name"], "chat_type": chat["chat_type"],
                    "message_count": stats["message_count"], "forwarded_count": stats["forwarded_count"],
                    "images_enabled": bool(chat["images_enabled"]),
                    "archive_start": iso_ts(chat["archive_start"]) if chat["archive_start"] is not None else "",
                    "continuous_until": iso_ts(chat["continuous_until"]) if chat["continuous_until"] is not None else "",
                    "last_checked_at": chat["last_checked_at"],
                    "coverage": [{"start": iso_ts(start), "end": iso_ts(end)} for start, end in state.coverage_intervals(con, chat["id"])],
                    "known_gaps": state.gaps_to_iso(stats["known_gaps"]),
                    "pending_conflicts": stats["pending_conflicts"],
                    "unresolved_sender_count": stats["unresolved_sender_count"],
                    "unresolved_reference_count": stats["unresolved_reference_count"],
                    "image_total": stats["image_total"], "image_available": stats["image_available"],
                    "image_missing": stats["image_missing"], "image_failed": stats["image_failed"],
                    "content_version": chat["content_version"],
                    "page_status": publication["status"] if publication else "none",
                    "published_version": publication["published_version"] if publication else 0,
                    "page_sha256": publication["page_sha256"] if publication else "",
                    "page_bytes": publication["page_bytes"] if publication else 0,
                    "page_published_at": publication["published_at"] if publication else "",
                    "page_last_error": publication["last_error"] if publication else "",
                    "page_file": str(web.page_dir(lib_dir, chat["chat_id"]) / schema.PAGE_NAME),
                    "recent_runs": runs, "recovery_points": schema.list_recovery_points(lib_dir),
                    "search_index": search.index_status(con, lib_dir),
                    "category": chat_tax["category"], "tags": chat_tax["tags"]}
        if int(info["format_version"]) >= 2:
            import archive_taxonomy as taxonomy
            tax = taxonomy.chat_taxonomy_map(con)
            categories = taxonomy.list_categories(con)
            tags = taxonomy.list_tags(con)
        else:
            tax, categories, tags = {}, [], []
        recent_runs = [dict(row) for row in con.execute(
            "SELECT run_id,operation,chat_id,started_at,finished_at,status,stage,error_code,page_status,counts,message "
            "FROM runs ORDER BY id DESC LIMIT 10").fetchall()]
        return {"status": "ok", "operation": "status", "library_id": info["library_id"],
                "alias": info.get("alias", ""), "library_dir": str(lib_dir),
                "account_status": info["account_status"], "format_version": info["format_version"],
                "revision": info["revision"], "chat_count": len(state.list_chats(con)),
                "chats": [{"chat_id": chat["chat_id"], "name": chat["name"], "message_count": chat["message_count"],
                           "last_checked_at": chat["last_checked_at"], "page_status": chat["page_status"],
                           "category": tax.get(chat["id"], {}).get("category"),
                           "tags": tax.get(chat["id"], {}).get("tags", [])}
                          for chat in state.list_chats(con)],
                "recent_runs": recent_runs, "recovery_points": schema.list_recovery_points(lib_dir),
                "search_index": search.index_status(con, lib_dir),
                "categories": categories, "tags": tags}
    finally:
        con.close()


def _verify_library(con, lib_dir: Path, chats: list) -> tuple[list[str], list[str], list[dict]]:
    problems: list[str] = []
    warnings: list[str] = []
    checked = []
    try:
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            problems.append("sqlite_integrity_check")
    except sqlite3.DatabaseError:
        problems.append("sqlite_integrity_check")
        return problems, warnings, checked
    info = schema.library_info(con)
    if info["format_version"] not in schema.SUPPORTED_FORMATS:
        problems.append("format_version")
    elif info["format_version"] != FORMAT_VERSION:
        warnings.append("format_outdated")
    for chat in chats:
        chat_id = chat["id"]
        for row in con.execute("SELECT id,payload,content_hash,server_id FROM messages WHERE chat_id=?", (chat_id,)):
            try:
                payload = json.loads(row["payload"])
                if compare.content_hash(payload) != row["content_hash"]:
                    problems.append(f"message_hash_mismatch:{row['id']}")
                if row["server_id"] is not None and compare.valid_server_id(row["server_id"]) is None:
                    problems.append(f"invalid_server_id:{row['id']}")
            except (ValueError, TypeError, KeyError):
                problems.append(f"message_payload_invalid:{row['id']}")
        gaps = state.coverage_gaps(con, chat_id)
        if json.loads(chat["known_gaps"] or "[]") != [[int(start), int(end)] for start, end in gaps]:
            problems.append(f"gaps_mismatch:{chat['chat_id']}")
        for row in con.execute("SELECT start_ts,end_ts FROM coverage WHERE chat_id=?", (chat_id,)):
            if row["end_ts"] <= row["start_ts"]:
                problems.append(f"coverage_invalid:{chat['chat_id']}")
        intervals = state.coverage_intervals(con, chat_id)
        if intervals:
            for row in con.execute("SELECT id,timestamp FROM messages WHERE chat_id=?", (chat_id,)):
                timestamp = int(row["timestamp"])
                if not any(start <= timestamp < end for start, end in intervals):
                    problems.append(f"message_outside_coverage:{row['id']}")
        for row in con.execute("SELECT id,status,decision,resolved_message_id FROM conflicts WHERE chat_id=?", (chat_id,)):
            if row["status"] == "resolved" and row["decision"] == "split" and row["resolved_message_id"] is None:
                problems.append(f"split_missing:{row['id']}")
        publication = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat_id,)).fetchone()
        page_status = publication["status"] if publication else "none"
        if publication is not None:
            directory = web.page_dir(lib_dir, chat["chat_id"])
            target = directory / schema.PAGE_NAME
            manifest = json.loads(publication["image_manifest"] or "[]")
            if publication["published_version"] < chat["content_version"] or publication["status"] == "pending":
                warnings.append(f"page_pending:{chat['chat_id']}")
            if publication["page_sha256"]:
                if not target.is_file():
                    warnings.append(f"page_missing:{chat['chat_id']}")
                elif web._file_sha(target) != publication["page_sha256"]:
                    warnings.append(f"page_modified:{chat['chat_id']}")
                else:
                    for item in manifest:
                        path = directory / item["relative_path"]
                        if not safe_path(directory, path) or not path.is_file():
                            warnings.append(f"page_image_missing:{chat['chat_id']}")
                            break
                        if path.stat().st_size != item["bytes"] or web._file_sha(path) != item["sha256"]:
                            warnings.append(f"page_image_mismatch:{chat['chat_id']}")
                            break
                    for item in web._page_media_rows(con, chat["id"]):
                        path = directory / item["relative_path"]
                        if not safe_path(directory, path) or not path.is_file():
                            warnings.append(f"page_media_missing:{chat['chat_id']}")
                            break
                        if (path.stat().st_size != item["bytes"]
                                or web._file_sha(path) != item["sha256"]):
                            warnings.append(f"page_media_mismatch:{chat['chat_id']}")
                            break
        checked.append({"chat_id": chat["chat_id"], "message_count": con.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0],
                        "page_status": page_status, "pending_conflicts": state.pending_conflict_count(con, chat_id),
                        "assets": con.execute("SELECT COUNT(*) FROM message_assets WHERE message_id IN (SELECT id FROM messages WHERE chat_id=?)", (chat_id,)).fetchone()[0]})
    known_objects: set[str] = set()
    for row in con.execute("SELECT sha256,bytes,ext,object_path FROM assets"):
        expected_path = f"objects/{row['sha256'][:2]}/{row['sha256']}.{row['ext']}"
        path = Path(lib_dir) / row["object_path"]
        known_objects.add(row["sha256"])
        try:
            if (row["object_path"] != expected_path
                    or not safe_path(Path(lib_dir) / "objects", path) or not path.is_file()):
                problems.append(f"asset_missing:{row['sha256'][:12]}")
                continue
            if path.stat().st_size != row["bytes"] or web._file_sha(path) != row["sha256"]:
                problems.append(f"asset_digest_mismatch:{row['sha256'][:12]}")
        except OSError:
            problems.append(f"asset_unreadable:{row['sha256'][:12]}")
    objects_root = Path(lib_dir) / "objects"
    known_media: set[str] = set()
    media_refs: set[str] = set()
    if int(info["format_version"]) >= 3 and schema._table_exists(con, "media_objects"):
        for row in con.execute("SELECT sha256,bytes,object_path FROM media_objects"):
            sha = row["sha256"]
            known_media.add(sha)
            expected_path = f"objects/media/{sha[:2]}/{sha}.bin"
            path = Path(lib_dir) / row["object_path"]
            try:
                if (row["object_path"] != expected_path
                        or not safe_path(objects_root, path) or not path.is_file()):
                    problems.append(f"media_object_missing:{sha[:12]}")
                    continue
                if path.stat().st_size != row["bytes"] or web._file_sha(path) != sha:
                    problems.append(f"media_object_digest_mismatch:{sha[:12]}")
            except OSError:
                problems.append(f"media_object_unreadable:{sha[:12]}")
        for row in con.execute(
                "SELECT id,preferred_sha256 FROM message_media "
                "WHERE archive_status='saved' AND preferred_sha256 IS NOT NULL"):
            sha = row["preferred_sha256"]
            media_refs.add(sha)
            if sha not in known_media:
                problems.append(f"message_media_missing_object:{row['id']}")
        for row in con.execute(
                "SELECT id,sha256 FROM media_derivatives WHERE status='ready'"):
            media_refs.add(row["sha256"])
            if row["sha256"] not in known_media:
                problems.append(f"derivative_missing_object:{row['id']}")
        for row in con.execute("SELECT sha256 FROM page_media"):
            media_refs.add(row["sha256"])
            if row["sha256"] not in known_media:
                problems.append("page_media_missing_object")
    if objects_root.is_dir():
        for path in sorted(objects_root.rglob("*")):
            if not path.is_file():
                continue
            if path.name.startswith(".tmp_"):
                continue
            relative = path.relative_to(objects_root).as_posix()
            if relative.startswith("media/"):
                match = re.fullmatch(r"media/([0-9a-f]{2})/([0-9a-f]{64})\.bin", relative)
                if match is None or match.group(1) != match.group(2)[:2] or match.group(2) not in known_media:
                    warnings.append(f"orphan_media_object:{relative[:48]}")
                continue
            match = re.fullmatch(r"([0-9a-f]{2})/([0-9a-f]{64})\.(jpg|png|gif|webp)", relative)
            if match is None or match.group(1) != match.group(2)[:2] or match.group(2) not in known_objects:
                warnings.append(f"orphan_object:{relative[:48]}")
    for row in con.execute("SELECT run_id FROM runs WHERE status='running'"):
        warnings.append(f"interrupted_run:{row['run_id']}")
    for row in con.execute("SELECT id FROM sources WHERE status!='complete'"):
        warnings.append(f"unfinished_source:{row['id']}")
    return problems, warnings, checked


def cmd_verify(args) -> dict:
    _check_cancel("verify")
    lib_dir, info, con = _context(args)
    try:
        chats = [state.resolve_chat(con, args.chat)] if args.chat else [dict(row) for row in con.execute("SELECT * FROM chats ORDER BY id")]
        problems, warnings, checked = _verify_library(con, lib_dir, chats)
        return {"status": "passed" if not problems else "failed", "operation": "verify",
                "library_id": info["library_id"], "format_version": info["format_version"],
                "problems": problems, "warnings": warnings, "chats": checked,
                "page_pending": sum(1 for item in warnings if item.startswith("page_pending:"))}
    finally:
        con.close()


LIBRARY_ID_RE = re.compile(r"lib_[0-9a-f]{8}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
RECOVERY_ID_RE = re.compile(r"rec_[0-9A-Za-z_]+")
MAX_MANIFEST_BYTES = 2_000_000
MAX_MANIFEST_OBJECTS = 100_000
MAX_DB_BYTES = 16 * 1024 ** 3
MEDIA_OBJECT_PATH_RE = re.compile(r"objects/media/([0-9a-f]{2})/([0-9a-f]{64})\.bin")


def _manifest_problems(manifest, *, kind: str, library_id: str | None = None) -> list[str]:
    """严格校验恢复清单；不信任任何路径、摘要或计数类型。"""
    if not isinstance(manifest, dict):
        return ["manifest_not_object"]
    problems: list[str] = []
    if manifest.get("kind") != kind:
        problems.append("manifest_kind")
    if kind == "backup" and manifest.get("status") != "verified":
        problems.append("manifest_status")
    if manifest.get("format_version") not in schema.SUPPORTED_FORMATS:
        problems.append("manifest_format")
    manifest_library = manifest.get("library_id")
    if not isinstance(manifest_library, str) or not LIBRARY_ID_RE.fullmatch(manifest_library):
        problems.append("manifest_library_id")
    elif library_id is not None and manifest_library != library_id:
        problems.append("manifest_library_mismatch")
    db_sha = manifest.get("db_sha256")
    if not isinstance(db_sha, str) or not SHA256_RE.fullmatch(db_sha):
        problems.append("manifest_db_sha256")
    db_bytes = manifest.get("db_bytes")
    if (not isinstance(db_bytes, int) or isinstance(db_bytes, bool)
            or db_bytes <= 0 or db_bytes > MAX_DB_BYTES):
        problems.append("manifest_db_bytes")
    for key in ("chat_count", "message_count", "asset_count"):
        value = manifest.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            problems.append(f"manifest_{key}")
    objects = manifest.get("objects")
    if not isinstance(objects, list) or len(objects) > MAX_MANIFEST_OBJECTS:
        problems.append("manifest_objects")
        return list(dict.fromkeys(problems))
    seen: set[str] = set()
    for item in objects:
        if not isinstance(item, dict):
            problems.append("manifest_object_entry")
            break
        sha = item.get("sha256")
        ext = item.get("ext")
        size = item.get("bytes")
        if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha) or sha in seen:
            problems.append("manifest_object_sha256")
            break
        if not isinstance(ext, str) or ext not in schema.OBJECT_EXTENSIONS:
            problems.append("manifest_object_ext")
            break
        if (not isinstance(size, int) or isinstance(size, bool)
                or size < 0 or size > MAX_DB_BYTES):
            problems.append("manifest_object_bytes")
            break
        seen.add(sha)
    if isinstance(manifest.get("asset_count"), int) and not isinstance(manifest.get("asset_count"), bool):
        if manifest["asset_count"] != len(objects):
            problems.append("manifest_asset_count")
    media_objects = manifest.get("media_objects", [])
    if manifest.get("format_version") == 3:
        if not isinstance(media_objects, list) or len(media_objects) > MAX_MANIFEST_OBJECTS:
            problems.append("manifest_media_objects")
            return list(dict.fromkeys(problems))
        seen_media: set[str] = set()
        for item in media_objects:
            if not isinstance(item, dict):
                problems.append("manifest_media_entry")
                break
            sha = item.get("sha256")
            size = item.get("bytes")
            path = item.get("object_path")
            if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha) or sha in seen_media:
                problems.append("manifest_media_sha256")
                break
            if (not isinstance(size, int) or isinstance(size, bool)
                    or size < 0 or size > MAX_DB_BYTES):
                problems.append("manifest_media_bytes")
                break
            match = MEDIA_OBJECT_PATH_RE.fullmatch(path) if isinstance(path, str) else None
            if match is None or match.group(2) != sha or match.group(1) != sha[:2]:
                problems.append("manifest_media_path")
                break
            if not isinstance(item.get("media_type"), str) or not isinstance(item.get("container"), str):
                problems.append("manifest_media_metadata")
                break
            seen_media.add(sha)
        if manifest.get("media_object_count") != len(media_objects):
            problems.append("manifest_media_object_count")
        if (not isinstance(manifest.get("message_media_count"), int)
                or isinstance(manifest.get("message_media_count"), bool)
                or manifest.get("message_media_count", -1) < 0):
            problems.append("manifest_message_media_count")
    elif media_objects:
        problems.append("manifest_media_unexpected")
    return list(dict.fromkeys(problems))


def _read_manifest(manifest_path: Path) -> dict:
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ArchiveError("restore", "backup_invalid", "备份清单缺失或为链接", "请使用普通文件形式的备份清单")
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        raise ArchiveError("restore", "backup_invalid", "备份清单无法读取", "备份可能已损坏") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ArchiveError("restore", "backup_invalid", "备份清单过大，已拒绝", "请核对备份来源")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArchiveError("restore", "backup_invalid", "备份清单无法解析", "备份可能已损坏") from exc
    if not isinstance(manifest, dict):
        raise ArchiveError("restore", "backup_invalid", "备份清单结构不合法", "备份可能已损坏")
    return manifest


def _verify_backup(backup_dir: Path, manifest: dict, objects_source: Path, *,
                   kind: str = "backup", library_id: str | None = None) -> list[str]:
    problems = _manifest_problems(manifest, kind=kind, library_id=library_id)
    if problems:
        return problems
    db_path = backup_dir / schema.LIBRARY_DB
    if not db_path.is_file() or db_path.is_symlink() or not safe_path(backup_dir, db_path):
        return ["backup_db_missing"]
    if db_path.stat().st_size != manifest["db_bytes"] or web._file_sha(db_path) != manifest["db_sha256"]:
        problems.append("backup_db_digest_mismatch")
    try:
        con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                problems.append("backup_db_integrity")
            row = con.execute("SELECT * FROM library WHERE id=1").fetchone()
            if (row is None or row["library_id"] != manifest["library_id"]
                    or int(row["format_version"]) != manifest["format_version"]
                    or int(row["format_version"]) not in schema.SUPPORTED_FORMATS):
                problems.append("backup_library_identity")
            counts = {"message_count": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                      "chat_count": con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
                      "asset_count": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]}
            for key, value in counts.items():
                if manifest.get(key) != value:
                    problems.append(f"backup_count_{key}")
            manifest_objects = {item["sha256"]: item for item in manifest["objects"]}
            for row in con.execute("SELECT sha256,bytes,ext FROM assets"):
                item = manifest_objects.get(row["sha256"])
                if item is None or item.get("bytes") != row["bytes"] or item.get("ext") != row["ext"]:
                    problems.append("backup_asset_manifest_mismatch")
                    break
            if manifest.get("format_version") == 3:
                media_manifest = {item["sha256"]: item for item in manifest.get("media_objects", [])}
                media_rows = [dict(row) for row in con.execute(
                    "SELECT sha256,bytes,media_type,container,codec,object_path FROM media_objects")]
                if manifest.get("media_object_count") != len(media_rows):
                    problems.append("backup_count_media_object")
                if manifest.get("message_media_count") != con.execute(
                        "SELECT COUNT(*) FROM message_media").fetchone()[0]:
                    problems.append("backup_count_message_media")
                for row in media_rows:
                    item = media_manifest.get(row["sha256"])
                    if (item is None or item.get("bytes") != row["bytes"]
                            or item.get("media_type") != row["media_type"]
                            or item.get("container") != row["container"]
                            or item.get("object_path") != row["object_path"]):
                        problems.append("backup_media_manifest_mismatch")
                        break
        finally:
            con.close()
    except sqlite3.DatabaseError:
        problems.append("backup_db_unreadable")
    for item in manifest["objects"]:
        path = objects_source / item["sha256"][:2] / f"{item['sha256']}.{item['ext']}"
        try:
            if (not safe_path(objects_source, path) or not path.is_file()
                    or path.stat().st_size != item["bytes"] or web._file_sha(path) != item["sha256"]):
                problems.append("backup_object_mismatch")
                break
        except OSError:
            problems.append("backup_object_unreadable")
            break
    for item in manifest.get("media_objects", []):
        path = objects_source / "media" / item["sha256"][:2] / f"{item['sha256']}.bin"
        try:
            if (not safe_path(objects_source, path) or not path.is_file()
                    or path.stat().st_size != item["bytes"]
                    or web._file_sha(path) != item["sha256"]):
                problems.append("backup_media_object_mismatch")
                break
        except OSError:
            problems.append("backup_media_object_unreadable")
            break
    return list(dict.fromkeys(problems))


def cmd_backup(args) -> dict:
    _check_cancel("backup")
    lib_dir, info, con = _context(args)
    try:
        with schema.LibraryLock(lib_dir):
            now = now_iso()
            _recover_incomplete(con, lib_dir, now)
            backup_dir = Path(args.output).expanduser().resolve()
            existed = backup_dir.exists()
            if existed:
                if not backup_dir.is_dir() or any(backup_dir.iterdir()):
                    raise ArchiveError("backup", "output_exists", "备份目录已存在且非空", "请指定新的空目录")
            else:
                ensure_private_dir(backup_dir)
            try:
                ensure_private_dir(backup_dir)
                ensure_private_dir(backup_dir / "objects")
                objects = [dict(row) for row in con.execute(
                    "SELECT a.sha256,a.bytes,a.ext,a.object_path FROM assets a "
                    "WHERE EXISTS (SELECT 1 FROM message_assets ma WHERE ma.asset_sha256=a.sha256) ORDER BY a.sha256")]
                media_objects = []
                message_media_count = 0
                if int(info["format_version"]) >= 3 and schema._table_exists(con, "media_objects"):
                    media_objects = [dict(row) for row in con.execute(
                        "SELECT sha256,bytes,media_type,container,codec,object_path "
                        "FROM media_objects ORDER BY sha256")]
                    message_media_count = con.execute(
                        "SELECT COUNT(*) FROM message_media").fetchone()[0]
                try:
                    db_bytes = (lib_dir / schema.LIBRARY_DB).stat().st_size
                except OSError:
                    db_bytes = 0
                _check_space(backup_dir, db_bytes + sum(item["bytes"] for item in objects)
                             + sum(item["bytes"] for item in media_objects) + 1_048_576)
                snapshot = backup_dir / schema.LIBRARY_DB
                schema._snapshot_db(con, snapshot)
                for item in objects:
                    source = lib_dir / item["object_path"]
                    if not source.is_file() or web._file_sha(source) != item["sha256"]:
                        raise ArchiveError("backup", "object_corrupt", "资料库图片对象缺失或损坏，无法备份", "先运行 verify 定位问题")
                    target = backup_dir / "objects" / item["sha256"][:2] / f"{item['sha256']}.{item['ext']}"
                    ensure_private_dir(target.parent)
                    shutil.copy2(source, target)
                for item in media_objects:
                    source = lib_dir / item["object_path"]
                    if not source.is_file() or web._file_sha(source) != item["sha256"]:
                        raise ArchiveError("backup", "media_object_corrupt",
                                           "资料库媒体对象缺失或损坏，无法备份", "先运行 verify 定位问题")
                    target = backup_dir / "objects" / "media" / item["sha256"][:2] / f"{item['sha256']}.bin"
                    ensure_private_dir(target.parent)
                    shutil.copy2(source, target)
                manifest = {
                    "kind": "backup", "status": "verified", "format_version": info["format_version"],
                    "library_id": info["library_id"], "created_at": now,
                    "db_sha256": web._file_sha(snapshot), "db_bytes": snapshot.stat().st_size,
                    "chat_count": con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
                    "message_count": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                    "asset_count": len(objects),
                    "objects": [{"sha256": item["sha256"], "bytes": item["bytes"], "ext": item["ext"]} for item in objects],
                    "media_object_count": len(media_objects),
                    "message_media_count": message_media_count,
                    "media_objects": [{"sha256": item["sha256"], "bytes": item["bytes"],
                                       "media_type": item["media_type"], "container": item["container"],
                                       "codec": item.get("codec") or "", "object_path": item["object_path"]}
                                      for item in media_objects],
                }
                problems = _verify_backup(backup_dir, manifest, backup_dir / "objects",
                                          kind="backup", library_id=info["library_id"])
                if problems:
                    raise ArchiveError("backup", "backup_verify_failed", "备份校验未通过", "请重试或检查磁盘空间")
                (backup_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                if existed:
                    for child in backup_dir.iterdir():
                        if child.is_dir():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
                else:
                    shutil.rmtree(backup_dir, ignore_errors=True)
                raise
            return {"status": "complete", "operation": "backup", "library_id": info["library_id"],
                    "backup_dir": str(backup_dir), "verified": True, "message_count": manifest["message_count"],
                    "chat_count": manifest["chat_count"], "asset_count": manifest["asset_count"],
                    "media_object_count": manifest["media_object_count"],
                    "message_media_count": manifest["message_media_count"],
                    "db_bytes": manifest["db_bytes"], "db_sha256": manifest["db_sha256"],
                    "manifest_file": str(backup_dir / "manifest.json")}
    finally:
        con.close()


def cmd_restore(args) -> dict:
    _check_cancel("restore")
    if bool(args.backup) == bool(args.recovery):
        raise ArchiveError("arg_validate", "invalid_arguments", "请指定 --backup 或 --recovery 之一", "恢复独立备份或本地恢复点")
    if args.backup:
        raw_backup = Path(args.backup).expanduser()
        if raw_backup.is_symlink():
            raise ArchiveError("restore", "backup_invalid", "备份目录不能是链接", "请使用普通目录形式的备份")
        backup_dir = raw_backup.resolve()
        if not backup_dir.is_dir():
            raise ArchiveError("restore", "backup_not_found", "找不到备份目录", "传入包含 manifest.json 的备份目录")
        manifest_path = backup_dir / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise ArchiveError("restore", "backup_not_found", "找不到备份清单", "传入包含 manifest.json 的备份目录")
        manifest = _read_manifest(manifest_path)
        if manifest.get("kind") != "backup" or manifest.get("status") != "verified":
            raise ArchiveError("restore", "backup_invalid", "备份未标记为已验证", "请重新生成备份")
        objects_source = backup_dir / "objects"
        if objects_source.is_symlink() or (manifest.get("objects") and not objects_source.is_dir()):
            raise ArchiveError("restore", "backup_invalid", "备份图片目录缺失或为链接", "请使用完整备份")
        if manifest.get("media_objects") and not (objects_source / "media").is_dir():
            raise ArchiveError("restore", "backup_invalid", "备份媒体目录缺失", "请使用完整备份")
        kind = "backup"
        expected_library_id = None
    else:
        if not isinstance(args.recovery, str) or not RECOVERY_ID_RE.fullmatch(args.recovery):
            raise ArchiveError("restore", "backup_invalid", "恢复点 ID 不合法", "使用 status 查看可用恢复点")
        source_root = Path(args.source_root).expanduser() if args.source_root else schema.DEFAULT_LIBRARIES
        lib_dir, info = schema.resolve_library(source_root, args.library)
        recovery_root = lib_dir / "recovery"
        backup_dir = recovery_root / args.recovery
        if (recovery_root.is_symlink() or backup_dir.is_symlink() or not backup_dir.is_dir()
                or not safe_path(recovery_root, backup_dir)):
            raise ArchiveError("restore", "recovery_not_found", "找不到恢复点", "使用 status 查看可用恢复点")
        manifest_path = backup_dir / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise ArchiveError("restore", "recovery_not_found", "找不到恢复点", "使用 status 查看可用恢复点")
        manifest = _read_manifest(manifest_path)
        if manifest.get("kind") != "recovery" or manifest.get("library_id") != info["library_id"]:
            raise ArchiveError("restore", "backup_invalid", "恢复点与资料库不匹配", "核对恢复点来源")
        objects_source = lib_dir / "objects"
        if objects_source.is_symlink() or not objects_source.is_dir():
            raise ArchiveError("restore", "backup_invalid", "资料库图片目录缺失或为链接", "请检查资料库完整性")
        kind = "recovery"
        expected_library_id = info["library_id"]
    if manifest.get("format_version") not in schema.SUPPORTED_FORMATS:
        raise ArchiveError("restore", "format_unsupported", "备份格式版本与当前程序不匹配", "请使用匹配版本恢复")
    problems = _verify_backup(backup_dir, manifest, objects_source, kind=kind, library_id=expected_library_id)
    if problems:
        raise ArchiveError("restore", "backup_invalid", "备份校验未通过，未改动任何资料库", "请使用另一个备份或恢复点")
    raw_root = _root(args).expanduser()
    if raw_root.is_symlink():
        raise ArchiveError("restore", "invalid_arguments", "恢复目标根目录不能是链接", "请使用普通本地目录")
    if raw_root.exists() and not raw_root.is_dir():
        raise ArchiveError("restore", "invalid_arguments", "恢复目标根目录不是目录", "请使用普通本地目录")
    destination_root = raw_root.resolve()
    library_id = manifest["library_id"]
    destination = destination_root / library_id
    if destination.exists():
        raise ArchiveError("restore", "destination_exists", "目标位置已存在同名资料库，恢复不会覆盖原库", "使用 --root 指定新的空目录")
    root_existed = destination_root.exists()
    ensure_private_dir(destination_root)
    ensure_private_dir(destination)
    ensure_private_dir(destination / "objects")
    if not safe_path(destination_root, destination):
        shutil.rmtree(destination, ignore_errors=True)
        raise ArchiveError("restore", "invalid_arguments", "恢复目标路径越界或为链接", "请使用普通本地目录")
    try:
        source_db = backup_dir / schema.LIBRARY_DB
        if not safe_path(backup_dir, source_db):
            raise ArchiveError("restore", "backup_invalid", "备份数据库路径不合法", "请使用完整备份")
        shutil.copy2(source_db, destination / schema.LIBRARY_DB)
        for item in manifest["objects"]:
            source = objects_source / item["sha256"][:2] / f"{item['sha256']}.{item['ext']}"
            target = destination / "objects" / item["sha256"][:2] / f"{item['sha256']}.{item['ext']}"
            if not safe_path(objects_source, source):
                raise ArchiveError("restore", "backup_invalid", "备份图片路径不合法", "请使用完整备份")
            ensure_private_dir(target.parent)
            shutil.copy2(source, target)
            if not safe_path(destination, target) or web._file_sha(target) != item["sha256"]:
                raise ArchiveError("restore", "restore_verify_failed", "试恢复后的图片校验未通过", "原资料库未被改动")
        for item in manifest.get("media_objects", []):
            source = objects_source / "media" / item["sha256"][:2] / f"{item['sha256']}.bin"
            target = destination / "objects" / "media" / item["sha256"][:2] / f"{item['sha256']}.bin"
            if not safe_path(objects_source, source):
                raise ArchiveError("restore", "backup_invalid", "备份媒体路径不合法", "请使用完整备份")
            ensure_private_dir(target.parent)
            shutil.copy2(source, target)
            if not safe_path(destination, target) or web._file_sha(target) != item["sha256"]:
                raise ArchiveError("restore", "restore_verify_failed", "试恢复后的媒体校验未通过", "原资料库未被改动")
        for name in ("pages", "recovery", "staging"):
            ensure_private_dir(destination / name)
        con = schema.open_library(destination)
        try:
            source_format = int(schema.library_info(con)["format_version"])
            if source_format != FORMAT_VERSION:
                schema.migrate_schema(con)
            chats = [dict(row) for row in con.execute("SELECT * FROM chats ORDER BY id")]
            problems, warnings, _checked = _verify_library(con, destination, chats)
            if problems:
                raise ArchiveError("restore", "restore_verify_failed", "试恢复后的资料库校验未通过", "原资料库未被改动")
            pages = []
            for chat in chats:
                page = web.publish_page(con, destination, chat["id"], force=True)
                bounds = con.execute("SELECT MIN(timestamp),MAX(timestamp) FROM messages WHERE chat_id=?",
                                     (chat["id"],)).fetchone()
                pages.append({"chat_id": chat["chat_id"], "chat": chat["name"],
                              "message_count": con.execute(
                                  "SELECT COUNT(*) FROM messages WHERE chat_id=?", (chat["id"],)).fetchone()[0],
                              "range_start": iso_ts(bounds[0]) if bounds[0] is not None else "",
                              "range_end": iso_ts(int(bounds[1]) + 1) if bounds[1] is not None else "",
                              "page_status": page["page_status"], "page_file": page.get("page_file")})
                if page["page_status"] != "published":
                    raise ArchiveError("restore", "page_rebuild_failed", "试恢复后重建网页失败", "原资料库未被改动")
            problems, warnings, _checked = _verify_library(con, destination, chats)
            if problems:
                raise ArchiveError("restore", "restore_verify_failed", "重建网页后的资料库校验未通过", "原资料库未被改动")
            return {"status": "restored", "operation": "restore", "verified": True,
                    "library_id": library_id, "library_dir": str(destination),
                    "source_format_version": source_format, "format_version": FORMAT_VERSION,
                    "message_count": manifest.get("message_count", 0), "chat_count": manifest.get("chat_count", 0),
                    "asset_count": manifest.get("asset_count", 0), "pages": pages,
                    "media_object_count": manifest.get("media_object_count", 0),
                    "message_media_count": manifest.get("message_media_count", 0),
                    "warnings": warnings, "message": "已恢复到新目录并重建网页；原资料库未被改动"}
        finally:
            con.close()
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        if not root_existed:
            try:
                destination_root.rmdir()
            except OSError:
                pass
        raise


def cmd_export(args) -> dict:
    _check_cancel("export")
    lib_dir, info, con = _context(args)
    try:
        chat = state.resolve_chat(con, args.chat)
        with schema.LibraryLock(lib_dir):
            media_kinds = _parse_media_kinds(getattr(args, "media", "") or "")
            result = web.export_chat(con, lib_dir, chat["id"], args.output,
                                     include_images=not args.no_images, include_html=not args.no_html,
                                     include_media=media_kinds)
            result["operation"] = "export"
            result["library_id"] = info["library_id"]
            result["feedback"] = _feedback(result)
            return result
    finally:
        con.close()


# ---------------------------------------------------------------------------
# v4.1 跨会话搜索与索引维护
# ---------------------------------------------------------------------------

def cmd_search(args) -> dict:
    lib_dir, info, con = _context(args)
    try:
        chat_ids = None
        if getattr(args, "chat", None):
            chat = state.resolve_chat(con, args.chat)
            chat_ids = [chat["id"]]
        category = getattr(args, "category", None)
        tag = getattr(args, "tag", None)
        if category or tag:
            if int(info["format_version"]) < 2:
                raise ArchiveError("migration", "migration_required", "分类/标签需要先迁移资料库",
                                   "先运行 archive.py migrate")
            import archive_taxonomy as taxonomy
            filtered = taxonomy.chat_ids_for_filters(con, category, tag)
            if filtered is not None:
                chat_ids = filtered if chat_ids is None else [cid for cid in chat_ids if cid in set(filtered)]
        start = _parse_ts(args.start) if getattr(args, "start", None) else None
        end = _parse_ts(args.end) if getattr(args, "end", None) else None
        result = search.search(
            con, lib_dir, query=args.query, chat_ids=chat_ids, sender=getattr(args, "sender", None),
            type_=getattr(args, "type", None), start=start, end=end,
            limit=args.limit, offset=args.offset, sort=args.sort,
            media_kind=getattr(args, "media_kind", None),
            media_status=getattr(args, "media_status", None),
            source=getattr(args, "source", "all") or "all",
        )
        if int(info["format_version"]) >= 2:
            import archive_taxonomy as taxonomy
            tax = taxonomy.chat_taxonomy_map(con)
            by_key = {row["chat_id"]: row["id"] for row in con.execute("SELECT id,chat_id FROM chats")}
            for item in result["results"]:
                entry = tax.get(by_key.get(item["chat_id"], -1), {"category": None, "tags": []})
                item["category"] = entry.get("category")
                item["tags"] = entry.get("tags", [])
            for item in result["chat_counts"]:
                entry = tax.get(by_key.get(item["chat_id"], -1), {"category": None, "tags": []})
                item["category"] = entry.get("category")
                item["tags"] = entry.get("tags", [])
        result["library_id"] = info["library_id"]
        return result
    finally:
        con.close()


def cmd_reindex(args) -> dict:
    _check_cancel("reindex")
    lib_dir, info, con = _context(args)
    try:
        chat_ids = None
        if getattr(args, "chat", None):
            chat_ids = [state.resolve_chat(con, selector)["id"] for selector in args.chat]
        result = search.reindex(con, lib_dir, chat_ids=chat_ids, force=args.force)
        result["library_id"] = info["library_id"]
        return result
    finally:
        con.close()


def cmd_serve(args) -> dict:
    import archive_reader
    return archive_reader.cmd_serve(args)


def cmd_category(args) -> dict:
    import archive_taxonomy
    return archive_taxonomy.cmd_category(args)


def cmd_tag(args) -> dict:
    import archive_taxonomy
    return archive_taxonomy.cmd_tag(args)


def cmd_stats(args) -> dict:
    import archive_stats
    return archive_stats.cmd_stats(args)


def cmd_checkup(args) -> dict:
    _check_cancel("checkup")
    import archive_checkup
    return archive_checkup.cmd_checkup(args)


def cmd_repair(args) -> dict:
    _check_cancel("repair")
    import archive_checkup
    return archive_checkup.cmd_repair(args)


# ---------------------------------------------------------------------------
# v6 首次导出：已有文件批次导出、手动选段与总览重建
# ---------------------------------------------------------------------------

def _first_state_dir(root: Path) -> Path:
    return Path(root) / "staging" / "first-export"


def _first_target_library(root: Path, selector: str | None):
    """返回 (lib_dir, info)；没有资料库时返回 (None, None)。"""
    if selector:
        lib_dir, info = schema.resolve_library(root, selector)
        return lib_dir, info
    found = schema.discover_libraries(root)
    if not found:
        return None, None
    if len(found) > 1:
        raise LibrarySelectionError([{"library_id": m["library_id"], "alias": m.get("alias", ""),
                                      "chat_count": m.get("chat_count", 0)} for m in found])
    return Path(found[0]["library_dir"]), found[0]


def _first_new_chat_preview(pkg) -> dict:
    """空库预览：不创建资料库，只按输入包计算新增与缺失项。"""
    import media_manifest
    matrix = media_manifest.match_media(pkg.messages, pkg.media_candidates, hash_files=False)
    media_summary = _media_summary(matrix)
    counts = _empty_counts()
    counts["new"] = len(pkg.messages)
    images = _empty_images()
    images["images_added"] = len(pkg.image_files or {})
    images["images_missing"] = sum(1 for warning in (pkg.warnings or [])
                                   if isinstance(warning, dict) and warning.get("code") == "image_file_missing")
    kinds = sorted({candidate.get("kind") for candidate in (pkg.media_candidates or [])
                    if candidate.get("kind")})
    return {
        "chat_id": "new", "name": pkg.chat_name, "username": pkg.chat_username,
        "new_chat": True, "counts": counts, "images": images,
        "sources_reused": 0, "gaps_before": [], "gaps_after": [],
        "content_changed": True, "page_would_update": True, "metadata_changed": False,
        "name_status": "new", "name_review": None, "aliases_added": [],
        "estimated_new_bytes": first_export.estimate_package_bytes(pkg),
        "media": {"summary": media_summary, "would_change": bool(pkg.media_candidates),
                  "requested_kinds": kinds},
        "estimated_media_bytes": sum(int(candidate.get("bytes") or 0)
                                     for candidate in (pkg.media_candidates or [])),
        "message_count_after": len(pkg.messages),
    }


def cmd_first_export(args) -> dict:
    if bool(args.preview) == bool(args.apply):
        raise ArchiveError("arg_validate", "invalid_arguments", "请选择 --preview 或 --apply 之一",
                           "先预览，确认后再应用")
    _check_cancel("first_export")
    root = _root(args)
    scan = first_export.scan_source(Path(args.input))
    all_chats = scan["chats"]
    if not all_chats:
        detail = "；".join(f"{item['folder']}：{item['reason']}" for item in scan["skipped"][:3])
        raise ArchiveError("first_export", "input_not_found", "来源目录中没有可导入的聊天记录",
                           detail or "请选择包含 聊天记录.json 的导出目录")
    selectors = [str(item) for item in (args.chat or []) if str(item)]
    if selectors:
        by_folder = {item["folder"]: item for item in all_chats}
        unknown = [name for name in selectors if name not in by_folder]
        if unknown:
            raise ArchiveError("first_export", "invalid_arguments", "所选会话不在来源目录中",
                               "重新选择来源中的会话")
        wanted = set(selectors)
        selected = [item for item in all_chats if item["folder"] in wanted]
    else:
        selected = list(all_chats)
    packages = []
    for item in selected:
        try:
            packages.append(load_import_input(Path(item["path"])))
        except ArchiveError as exc:
            exc.reason = f"{item['folder']}：{exc.reason}"
            raise
    digest = _combined_digest(packages)
    media_kinds = {candidate.get("kind") for pkg in packages
                   for candidate in (pkg.media_candidates or []) if candidate.get("kind")}
    now = now_iso()
    output_root = first_export.local_target(args.output)
    lib_dir, info = _first_target_library(root, args.library)
    new_library = lib_dir is None
    state_dir = _first_state_dir(root)

    if args.preview:
        _check_cancel("first_export")
        _progress(0.05, {"stage": "first_export"})
        revision = 0
        if new_library:
            chats_preview = [_first_new_chat_preview(pkg) for pkg in packages]
        else:
            con = schema.open_library(lib_dir)
            try:
                _require_current_format(con)
                with schema.LibraryLock(lib_dir):
                    _recover_incomplete(con, lib_dir, now)
                    revision = con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0]
                    preview = _preview_import(con, lib_dir, packages, now, media_kinds)
                    chats_preview = preview["chats"]
            finally:
                con.close()
        planned = first_export.unique_batch_dir(output_root, first_export.BATCH_PREFIX)
        free = first_export.free_space(output_root)
        estimated = sum(first_export.estimate_package_bytes(pkg) for pkg in packages)
        overview_chats = [{"folder": item["folder"], "chat": item["chat"],
                           "chat_username": item["chat_username"],
                           "message_count": item["message_count"]} for item in selected]
        warnings = []
        for item in selected:
            for warning in item.get("warnings") or []:
                if isinstance(warning, dict):
                    warnings.append({"folder": item["folder"], **warning})
            if item.get("no_reliable_id_count"):
                warnings.append({"folder": item["folder"], "code": "no_reliable_id",
                                 "message": f"{item['no_reliable_id_count']} 条消息缺少可靠消息标识，不会自动合并，重复导入需人工核对"})
        preview_id = "prev_" + secrets.token_hex(8)
        record = {
            "preview_id": preview_id, "kind": "first-export",
            "library_id": info["library_id"] if info else "",
            "library_dir": str(lib_dir) if lib_dir else "",
            "new_library": new_library, "alias": args.alias or "",
            "source": scan["source"], "folders": [item["folder"] for item in selected],
            "input_digest": digest, "library_revision": revision,
            "media_kinds": sorted(media_kinds),
            "output_root": str(output_root), "output_dir": str(planned),
            "overview_chats": overview_chats,
        }
        first_export.store_preview(state_dir, record)
        result = {
            "status": "preview", "operation": "first-export", "preview_id": preview_id,
            "library_id": info["library_id"] if info else "",
            "new_library": new_library, "alias": args.alias or "",
            "source": scan["source"], "source_chats": all_chats,
            "selected_folders": record["folders"], "skipped": scan["skipped"],
            "chats": chats_preview,
            "inputs": [_input_summary(pkg) for pkg in packages],
            "counts": _sum_results(chats_preview, "counts"),
            "output_dir": str(planned), "output_root": str(output_root),
            "free_bytes": free, "estimated_bytes": estimated,
            "space_ok": free > estimated + 16 * 1024 * 1024,
            "overview_chats": overview_chats, "warnings": warnings,
            "notice": "确认后将写入资料库，并在新的独立批次目录生成 TXT、JSON、HTML、验证报告与批次总览；批次总览只包含本次所选会话。",
        }
        _progress(1.0, {"stage": "preview_done"})
        return result

    record = first_export.load_preview(state_dir, args.preview_id)
    if record is None or record.get("kind") != "first-export":
        raise ArchiveError("first_export", "needs_preview", "预览已失效，请重新预览",
                           "重新生成预览后再确认", exit_code=2)
    if (record.get("source") != scan["source"]
            or record.get("folders") != [item["folder"] for item in selected]
            or record.get("input_digest") != digest
            or record.get("media_kinds") != sorted(media_kinds)
            or record.get("output_root") != str(output_root)
            or bool(record.get("new_library")) != new_library
            or (not new_library and record.get("library_id") != info["library_id"])):
        raise ArchiveError("first_export", "needs_preview", "来源、范围或资料库已变化，请重新预览",
                           "重新生成预览后再确认", exit_code=2)
    output_dir = Path(record["output_dir"])
    if output_dir.exists():
        raise ArchiveError("first_export", "output_exists", "输出目录已存在，请重新预览",
                           "重新预览会分配新的批次目录")
    _check_cancel("first_export")
    if new_library:
        created = schema.init_library(root, args.alias or "")
        lib_dir = Path(created["library_dir"])
        info = created
    con = schema.open_library(lib_dir)
    try:
        _require_current_format(con)
        with schema.LibraryLock(lib_dir):
            _recover_incomplete(con, lib_dir, now)
            revision = con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0]
            if not new_library and revision != record.get("library_revision"):
                raise ArchiveError("first_export", "needs_preview", "资料库已变化，请重新预览",
                                   "重新生成预览后再确认", exit_code=2)
            _check_space(lib_dir, sum(pkg.json_path.stat().st_size for pkg in packages) * 2)
            recovery_id, recovery_created = _recovery_guard(con, lib_dir, "import")
            results: list[dict] = []
            any_changed = False
            committed_any = False
            cancelled_before = False
            groups: dict[str, list] = {}
            for pkg in packages:
                groups.setdefault(pkg.chat_username, []).append(pkg)
            total_groups = max(1, len(groups))
            for index, group in enumerate(groups.values()):
                if _cancel_requested():
                    results.append({"status": "cancelled", "operation": "import",
                                    "chat": group[0].chat_name, "error_code": "cancelled",
                                    "reason": "提交前已取消，未写入该会话"})
                    cancelled_before = True
                    break
                try:
                    _progress(0.1 + 0.45 * index / total_groups,
                              {"stage": "first_export_import", "chat": group[0].chat_name})
                    item = _apply_import_chat(con, lib_dir, group, now, recovery_id, media_kinds)
                    committed_any = True
                    if item.get("data_changed"):
                        any_changed = True
                    results.append(item)
                except Exception as exc:
                    code = getattr(exc, "error_code", "archive_failed")
                    if code == "cancelled":
                        results.append({"status": "cancelled", "operation": "import",
                                        "chat": group[0].chat_name, "error_code": "cancelled",
                                        "reason": "提交前已取消，未写入该会话"})
                        if not committed_any:
                            cancelled_before = True
                        break
                    _record_failed_run(con, "import", None, group[0].range_start, group[0].range_end, now, exc)
                    results.append({"status": "failed", "operation": "import", "chat": group[0].chat_name,
                                    "chat_username": group[0].chat_username, "error_code": code,
                                    "reason": str(exc)[:200]})
            final_recovery_id = _finish_recovery(con, lib_dir, recovery_id, recovery_created, any_changed)
            for item in results:
                if item.get("status") in {"complete", "partial"}:
                    item["recovery_id"] = final_recovery_id
            if cancelled_before and not committed_any:
                return {"status": "cancelled", "operation": "first-export",
                        "library_id": info["library_id"], "new_library": new_library,
                        "write_status": "unchanged", "chats": results, "exports": [],
                        "validation": {"status": "skipped", "chats": []},
                        "overview": {"status": "skipped", "reason": "cancelled_before_commit"},
                        "output_dir": str(output_dir), "recovery_id": final_recovery_id,
                        "message": "已取消：提交前取消，未写入资料库"}
            exports: list[dict] = []
            overview = {"status": "skipped", "reason": "no_chats"}
            if not _cancel_requested():
                ensure_private_dir(output_dir)
                used: set[str] = set()
                exportable = [item for item in results
                              if item.get("status") in {"complete", "partial"} and item.get("chat_id")]
                for index, item in enumerate(exportable):
                    if _cancel_requested():
                        exports.append({"chat_id": item.get("chat_id"), "chat": item.get("chat"),
                                        "status": "cancelled", "reason": "提交后取消，未导出该会话"})
                        continue
                    _progress(0.6 + 0.25 * index / max(1, len(exportable)),
                              {"stage": "first_export_export", "chat": item.get("chat")})
                    folder_name = first_export.safe_folder_name(item.get("chat"), used)
                    target = output_dir / folder_name
                    try:
                        row = con.execute("SELECT id FROM chats WHERE chat_id=?", (item["chat_id"],)).fetchone()
                        if row is None:
                            raise ValueError("chat_missing")
                        exported = web.export_chat(con, lib_dir, row["id"], target,
                                                   include_images=True, include_html=True,
                                                   include_media=media_kinds)
                        exports.append({
                            "chat_id": item["chat_id"], "chat": item.get("chat"),
                            "folder": folder_name, "status": "complete",
                            "files": {"txt": exported.get("text_file"), "json": exported.get("json_file"),
                                      "html": exported.get("html_file"),
                                      "report": exported.get("validation_file")},
                            "message_count": exported.get("messages"),
                            "validation": {"status": "passed",
                                           "completeness": exported.get("completeness")},
                        })
                    except Exception as exc:
                        exports.append({"chat_id": item.get("chat_id"), "chat": item.get("chat"),
                                        "folder": folder_name, "status": "failed",
                                        "error_code": "export_failed",
                                        "reason": str(getattr(exc, "reason", "") or exc)[:200]})
                if _cancel_requested():
                    overview = {"status": "cancelled", "reason": "提交后取消，未生成总览"}
                elif any(entry["status"] == "complete" for entry in exports):
                    _progress(0.9, {"stage": "first_export_overview"})
                    try:
                        built = render_overview.build_overview(output_dir)
                        overview = {"status": "complete", "file": built["overview_file"],
                                    "chat_count": built["chat_count"], "message_count": built["message_count"],
                                    "html_sha256": built["html_sha256"], "skipped": built.get("skipped", [])}
                    except Exception as exc:
                        overview = {"status": "failed", "error_code": "overview_failed",
                                    "reason": str(getattr(exc, "reason", "") or exc)[:200],
                                    "hint": "会话文件与验证报告已保留；可只重建总览，无需重读来源"}
                else:
                    overview = {"status": "skipped", "reason": "no_exported_chats"}
            else:
                overview = {"status": "cancelled", "reason": "提交后取消，未生成独立导出与总览"}
            import_ok = any(item.get("status") in {"complete", "partial"} for item in results)
            import_failed = any(item.get("status") == "failed" for item in results)
            export_ok = any(entry["status"] == "complete" for entry in exports)
            export_failed = any(entry["status"] == "failed" for entry in exports)
            validation_chats = [{"chat": entry["chat"], **entry["validation"]}
                                for entry in exports if entry["status"] == "complete"]
            validation = {
                "status": ("passed" if validation_chats and all(v.get("status") == "passed" for v in validation_chats)
                           else "failed" if validation_chats else "skipped"),
                "chats": validation_chats,
            }
            if not import_ok:
                overall = "failed"
            elif (import_failed or export_failed or not export_ok
                  or overview["status"] != "complete" or _cancel_requested()):
                overall = "partial"
            else:
                overall = "complete"
            message = {
                "complete": "首次导出完成：资料库已更新，独立文件、验证报告与批次总览均已生成",
                "partial": "首次导出部分完成：已写入的内容保留；请查看会话文件、验证报告与总览状态",
                "failed": "首次导出失败：未写入可用的会话结果",
            }[overall]
            warnings = []
            for item in selected:
                for warning in item.get("warnings") or []:
                    if isinstance(warning, dict):
                        warnings.append({"folder": item["folder"], **warning})
                if item.get("no_reliable_id_count"):
                    warnings.append({"folder": item["folder"], "code": "no_reliable_id",
                                     "message": f"{item['no_reliable_id_count']} 条消息缺少可靠消息标识，不会自动合并，重复导入需人工核对"})
            args.library = info["library_id"]
            _progress(1.0, {"stage": "first_export_done", "status": overall})
            return {
                "status": overall, "operation": "first-export",
                "library_id": info["library_id"], "new_library": new_library,
                "write_status": "committed" if committed_any else "unchanged",
                "counts": _sum_results(results, "counts"),
                "chats": results, "exports": exports, "validation": validation,
                "overview": overview, "output_dir": str(output_dir),
                "overview_chats": record.get("overview_chats") or [],
                "recovery_id": final_recovery_id, "warnings": warnings,
                "message": message,
            }
    finally:
        con.close()


def cmd_manual_export(args) -> dict:
    if bool(args.preview) == bool(args.apply):
        raise ArchiveError("arg_validate", "invalid_arguments", "请选择 --preview 或 --apply 之一",
                           "先预览，确认后再应用")
    _check_cancel("manual_export")
    text_file = Path(args.text_file).expanduser()
    if first_export.is_link(text_file) or not text_file.is_file():
        raise ArchiveError("manual_export", "input_not_found", "找不到待导出的文字", "请重新粘贴并预览")
    try:
        text = text_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ArchiveError("manual_export", "invalid_input", "待导出的文字无法读取", "请重新粘贴并预览") from exc
    state_dir = (Path(args.state_dir).expanduser() if getattr(args, "state_dir", None)
                 else Path(schema.DEFAULT_LIBRARIES).parent / "staging" / "manual")
    if args.preview:
        _progress(0.1, {"stage": "manual_export"})
        result = first_export.preview_manual(text, args.chat, args.output, state_dir)
        _progress(1.0, {"stage": "preview_done"})
        return result
    _progress(0.3, {"stage": "manual_export"})
    result = first_export.apply_manual(text_file, args.chat, args.output, state_dir, args.preview_id)
    _progress(1.0, {"stage": "manual_export_done"})
    return result


def cmd_overview(args) -> dict:
    _check_cancel("overview_rebuild")
    _progress(0.1, {"stage": "overview_rebuild"})
    result = first_export.rebuild_overview(args.dir)
    _progress(1.0, {"stage": "overview_rebuild_done"})
    return result


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------

def _common(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--root", type=Path, default=default, help="资料库根目录；默认 %%LOCALAPPDATA%%\\wechat-chat-export\\libraries")
    parser.add_argument("--library", default=default, help="资料库 ID、别名或目录；只有一个库时可省略")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="archive.py", description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="建立新的本地资料库")
    _common(p)
    p.add_argument("--alias", default="", help="资料库别名")
    p.set_defaults(handler=cmd_init)

    p = sub.add_parser("migrate", help="把格式 1/2 资料库迁移到格式 3（先建恢复点）")
    _common(p)
    p.add_argument("--dry-run", action="store_true", help="只检查迁移计划，不修改资料库")
    p.set_defaults(handler=cmd_migrate)

    p = sub.add_parser("list", help="列出资料库或会话")
    _common(p)
    p.add_argument("--category", default=None, help="按分类筛选会话（需 --library）")
    p.add_argument("--tag", default=None, help="按标签筛选会话（需 --library）")
    p.set_defaults(handler=cmd_list)

    p = sub.add_parser("status", help="查看资料库、会话、覆盖与网页状态")
    _common(p)
    p.add_argument("--chat", default=None)
    p.set_defaults(handler=cmd_status)

    p = sub.add_parser("import", help="离线导入旧版聊天记录 JSON")
    _common(p)
    p.add_argument("--input", action="append", required=True, help="聊天记录.json 或其所在目录；可重复")
    p.add_argument("--preview", action="store_true", help="只预览变化，不写入资料库")
    p.add_argument("--apply", action="store_true", help="确认后写入资料库")
    p.add_argument("--preview-id", default=None, help="确认预览后传入，输入或资料库变化时会要求重新预览")
    p.add_argument("--include-media", default=None, help="本轮归档的媒体类型：voice,video,file，逗号分隔")
    p.add_argument("--no-media", action="store_true", help="本轮不归档任何媒体（保留已有媒体）")
    p.set_defaults(handler=cmd_import)

    p = sub.add_parser("bind", help="绑定微信账号和会话并完成首次归档")
    _common(p)
    p.add_argument("--chat", required=True)
    p.add_argument("--from", dest="from_value", default=None, help="起点：ISO 时间、now、all 或 Nd；默认最近 30 天")
    p.add_argument("--db-dir", type=Path, default=None)
    p.add_argument("--include-images", action="store_true")
    p.set_defaults(handler=cmd_bind)

    p = sub.add_parser("update", help="按已确认范围增量更新并自动维护网页")
    _common(p)
    p.add_argument("--chat", action="append", required=True)
    p.add_argument("--db-dir", type=Path, default=None)
    p.add_argument("--include-images", action="store_true")
    p.add_argument("--no-images", action="store_true", help="停止为该会话新增图片，不删除已有图片")
    p.add_argument("--lookback-days", type=int, default=7)
    p.set_defaults(handler=cmd_update)

    p = sub.add_parser("backfill", help="补查指定历史时段，不推进常规进度")
    _common(p)
    p.add_argument("--chat", required=True)
    p.add_argument("--start", required=True)
    p.add_argument("--end", required=True)
    p.add_argument("--db-dir", type=Path, default=None)
    p.add_argument("--include-images", action="store_true")
    p.set_defaults(handler=cmd_backfill)

    p = sub.add_parser("retry-images", help="仅重试已归档记录中仍缺的普通图片")
    _common(p)
    p.add_argument("--chat", required=True)
    p.add_argument("--db-dir", type=Path, default=None)
    p.add_argument("--include-images", action="store_true")
    p.set_defaults(handler=cmd_retry_images)

    p = sub.add_parser("retry-media", help="只补缺失/失败/待核对的语音、视频和文件附件")
    _common(p)
    p.add_argument("--input", action="append", required=True, help="含 media[] 的聊天记录 JSON 或目录；可重复")
    p.add_argument("--chat", default=None, help="只处理指定会话")
    p.add_argument("--kinds", default="voice,video,file", help="媒体类型，逗号分隔")
    p.add_argument("--preview", action="store_true", help="只预览可补录项，不写入")
    p.add_argument("--apply", action="store_true", help="确认后补录")
    p.add_argument("--preview-id", default=None, help="确认预览后传入")
    p.add_argument("--rebuild-derivatives", action="store_true", help="只重建缺失的语音播放副本")
    p.set_defaults(handler=cmd_retry_media)

    p = sub.add_parser("rebuild-page", help="离线从资料库重建固定网页")
    _common(p)
    p.add_argument("--chat", default=None)
    p.add_argument("--replace-modified", action="store_true", help="先保留被手工修改的网页副本，再替换")
    p.set_defaults(handler=cmd_rebuild_page)

    p = sub.add_parser("review", help="查看待核对的冲突")
    _common(p)
    p.add_argument("--chat", default=None)
    p.add_argument("--conflict", type=int, default=None)
    p.add_argument("--all", action="store_true")
    p.set_defaults(handler=cmd_review)

    p = sub.add_parser("resolve", help="处理一条待核对冲突")
    _common(p)
    p.add_argument("--conflict", type=int, required=True)
    p.add_argument("--decision", choices=["keep-original", "adopt-candidate", "split"], required=True)
    p.set_defaults(handler=cmd_resolve)

    p = sub.add_parser("export", help="把归档另存为独立 TXT、JSON、验证报告、网页和图片")
    _common(p)
    p.add_argument("--chat", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--no-images", action="store_true")
    p.add_argument("--no-html", action="store_true")
    p.add_argument("--media", default="", help="另存媒体类型：voice,video,file，逗号分隔；默认不复制大媒体")
    p.set_defaults(handler=cmd_export)

    p = sub.add_parser("search", help="跨会话搜索归档消息")
    _common(p)
    p.add_argument("--query", required=True, help="关键词；多个词以空格分隔")
    p.add_argument("--chat", default=None, help="限定会话（ID、username 或准确名称）")
    p.add_argument("--sender", default=None, help="发言人账号或显示名（精确匹配）")
    p.add_argument("--type", default=None, help="消息类型（text/image/quote/call/forward/card/system/other 或原始类型）")
    p.add_argument("--start", default=None, help="起始时间（含）")
    p.add_argument("--end", default=None, help="结束时间（不含）")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--sort", choices=["relevance", "time"], default="relevance")
    p.add_argument("--category", default=None, help="按分类筛选")
    p.add_argument("--tag", default=None, help="按标签筛选")
    p.add_argument("--media-kind", default=None, help="按媒体类型筛选：voice/video/file")
    p.add_argument("--media-status", default=None, help="按媒体状态筛选：saved/missing/failed/review/playable/unsupported")
    p.add_argument("--source", choices=["all", "original", "transcript"], default="all",
                   help="搜索范围：all 原文+转写，original 仅原文，transcript 仅转写")
    p.set_defaults(handler=cmd_search)

    p = sub.add_parser("reindex", help="重建或增量同步跨会话搜索索引")
    _common(p)
    p.add_argument("--chat", action="append", default=None, help="只重建指定会话；可重复")
    p.add_argument("--force", action="store_true", help="完整重建")
    p.set_defaults(handler=cmd_reindex)

    p = sub.add_parser("serve", help="启动本机只读阅读器（仅 127.0.0.1，随机令牌）")
    _common(p)
    p.add_argument("--port", type=int, default=0, help="监听端口；0 表示自动分配")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    p.set_defaults(handler=cmd_serve)

    p = sub.add_parser("category", help="分类管理：create/list/set/clear/rename/delete")
    _common(p, suppress=True)
    cat_sub = p.add_subparsers(dest="action", required=True)
    sp = cat_sub.add_parser("create", help="新建分类")
    _common(sp, suppress=True)
    sp.add_argument("name")
    sp.add_argument("--sort-order", type=int, default=None)
    sp.set_defaults(handler=cmd_category)
    sp = cat_sub.add_parser("list", help="列出分类")
    _common(sp, suppress=True)
    sp.set_defaults(handler=cmd_category)
    sp = cat_sub.add_parser("set", help="设置会话分类（单选）")
    _common(sp, suppress=True)
    sp.add_argument("--chat", required=True)
    sp.add_argument("--category", required=True)
    sp.set_defaults(handler=cmd_category)
    sp = cat_sub.add_parser("clear", help="清除会话分类")
    _common(sp, suppress=True)
    sp.add_argument("--chat", required=True)
    sp.set_defaults(handler=cmd_category)
    sp = cat_sub.add_parser("rename", help="重命名分类")
    _common(sp, suppress=True)
    sp.add_argument("old")
    sp.add_argument("new")
    sp.set_defaults(handler=cmd_category)
    sp = cat_sub.add_parser("delete", help="删除分类（只解除关联）")
    _common(sp, suppress=True)
    sp.add_argument("name")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(handler=cmd_category)

    p = sub.add_parser("tag", help="标签管理：create/list/attach/detach/delete")
    _common(p, suppress=True)
    tag_sub = p.add_subparsers(dest="action", required=True)
    sp = tag_sub.add_parser("create", help="新建标签")
    _common(sp, suppress=True)
    sp.add_argument("name")
    sp.set_defaults(handler=cmd_tag)
    sp = tag_sub.add_parser("list", help="列出标签")
    _common(sp, suppress=True)
    sp.set_defaults(handler=cmd_tag)
    sp = tag_sub.add_parser("attach", help="给会话加标签")
    _common(sp, suppress=True)
    sp.add_argument("--chat", required=True)
    sp.add_argument("--tag", required=True)
    sp.set_defaults(handler=cmd_tag)
    sp = tag_sub.add_parser("detach", help="解除会话标签")
    _common(sp, suppress=True)
    sp.add_argument("--chat", required=True)
    sp.add_argument("--tag", required=True)
    sp.set_defaults(handler=cmd_tag)
    sp = tag_sub.add_parser("delete", help="删除标签（只解除关联）")
    _common(sp, suppress=True)
    sp.add_argument("name")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(handler=cmd_tag)

    p = sub.add_parser("stats", help="资料库概览与单会话统计")
    _common(p)
    p.add_argument("--chat", default=None)
    p.add_argument("--json", action="store_true", help="输出 JSON（默认即为 JSON）")
    p.set_defaults(handler=cmd_stats)

    p = sub.add_parser("checkup", help="资料库体检：完整性、网页、索引、孤立文件与空间")
    _common(p)
    p.add_argument("--chat", action="append", default=None, help="只检查指定会话；可重复")
    p.add_argument("--deep", action="store_true", help="全量校验图片对象 SHA-256")
    p.add_argument("--json", action="store_true", help="输出 JSON（默认即为 JSON）")
    p.add_argument("--details", action="store_true", help="在本地输出中包含会话名/相对路径")
    p.set_defaults(handler=cmd_checkup)

    p = sub.add_parser("repair", help="安全修复：重建网页/搜索索引、清理过期临时文件")
    _common(p)
    p.add_argument("--pages", action="store_true", help="重建不健康网页并清理孤立页图")
    p.add_argument("--search-index", action="store_true", help="重建搜索索引")
    p.add_argument("--staging", action="store_true", help="清理过期预览与临时文件")
    p.add_argument("--media", action="store_true", help="重建缺失语音播放副本并清理孤立网页媒体副本")
    p.add_argument("--dry-run", action="store_true", help="只列出将处理项")
    p.add_argument("--apply", action="store_true", help="执行修复")
    p.add_argument("--replace-modified", action="store_true", help="重建时覆盖手工修改网页（先留副本）")
    p.set_defaults(handler=cmd_repair)

    p = sub.add_parser("verify", help="校验资料库、对象与网页摘要")
    _common(p)
    p.add_argument("--chat", default=None)
    p.set_defaults(handler=cmd_verify)

    p = sub.add_parser("backup", help="生成独立备份：数据库快照、全部图片和完整性清单")
    _common(p)
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(handler=cmd_backup)

    p = sub.add_parser("restore", help="从独立备份或本地恢复点试恢复到新目录并重建网页")
    p.add_argument("--root", type=Path, default=None, help="恢复目标根目录；不会覆盖已有资料库")
    p.add_argument("--source-root", type=Path, default=None, help="恢复点所在资料库的根目录")
    p.add_argument("--library", default=None, help="恢复点所属资料库的 ID、别名或目录")
    p.add_argument("--backup", default=None, help="独立备份目录")
    p.add_argument("--recovery", default=None, help="本地恢复点 ID")
    p.set_defaults(handler=cmd_restore)

    p = sub.add_parser("first-export", help="v6 首次导出：已有导出目录 → 资料库 + 隔离批次导出与总览")
    _common(p)
    p.add_argument("--input", required=True, help="已有导出目录（单个会话目录或包含多个会话子目录的根目录）")
    p.add_argument("--chat", action="append", default=None, help="按来源子目录名选择会话；可重复")
    p.add_argument("--output", type=Path, required=True, help="批次输出根目录；每次确认创建新的隔离批次子目录")
    p.add_argument("--alias", default="", help="新建资料库时的别名")
    p.add_argument("--preview", action="store_true", help="只预览，不写资料库也不创建输出目录")
    p.add_argument("--apply", action="store_true", help="确认后写入资料库并生成独立导出与批次总览")
    p.add_argument("--preview-id", default=None, help="确认预览后传入；来源、范围或资料库变化时要求重新预览")
    p.set_defaults(handler=cmd_first_export)

    p = sub.add_parser("manual-export", help="v6 手动选段导出（始终为部分记录，不写资料库、不支持增量）")
    p.add_argument("--text-file", type=Path, required=True, help="用户主动粘贴/导入的文字文件（UTF-8）")
    p.add_argument("--chat", required=True, help="会话名称（仅用于本次导出）")
    p.add_argument("--output", type=Path, required=True, help="批次输出根目录")
    p.add_argument("--state-dir", type=Path, default=None, help="预览元数据目录（不含正文）")
    p.add_argument("--preview", action="store_true", help="只预览，不写文件")
    p.add_argument("--apply", action="store_true", help="确认后写入新的隔离批次目录")
    p.add_argument("--preview-id", default=None, help="确认预览后传入")
    p.set_defaults(handler=cmd_manual_export)

    p = sub.add_parser("overview", help="只重建指定批次目录的总览网页（不重读来源）")
    p.add_argument("--dir", type=Path, required=True, help="包含会话导出子目录的批次目录")
    p.set_defaults(handler=cmd_overview)
    return parser


def _error_payload(exc: Exception) -> tuple[dict, int]:
    if isinstance(exc, ArchiveError):
        payload = {"status": "failed", "stage": exc.stage, "error_code": exc.error_code,
                   "reason": exc.reason, "hint": exc.hint}
        if isinstance(exc, (LibrarySelectionError, AccountChoiceError)):
            payload["status"] = "needs_library_selection" if isinstance(exc, LibrarySelectionError) else "needs_account_selection"
            payload["candidates"] = exc.candidates
        elif isinstance(exc, ChatSelectionError):
            payload["status"] = "needs_selection"
            payload["candidates"] = exc.candidates
        return payload, exc.exit_code
    if hasattr(exc, "stage") and hasattr(exc, "error_code"):
        payload = {"status": "failed", "stage": exc.stage, "error_code": exc.error_code,
                   "reason": getattr(exc, "reason", str(exc)), "hint": getattr(exc, "hint", "")}
        if hasattr(exc, "candidates"):
            payload["status"] = "needs_account_selection" if exc.stage == "account_select" else "needs_selection"
            payload["candidates"] = exc.candidates
        return payload, 2 if payload["status"].startswith("needs_") else 1
    return {"status": "failed", "stage": "archive", "error_code": "archive_failed",
            "reason": "归档操作失败", "hint": "请检查输入、目录权限与磁盘空间后重试"}, 1


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        result = args.handler(args)
        _sync_search_after_write(args, result)
    except Exception as exc:
        payload, code = _error_payload(exc)
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return code
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if result.get("status") == "failed":
        return 1
    if result.get("status") == "error":
        return 1
    if result.get("status") == "needs_preview":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
