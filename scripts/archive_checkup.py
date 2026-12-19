"""v4.3 归档体检与安全修复：聚合只读检查、可重建项修复、故障隔离。

设计约束：
- ``checkup`` 只读，不写任何文件；默认输出不含正文、会话名或路径，
  ``details=True`` 时才在 ``details`` 中给出会话名与相对路径。
- ``repair`` 只处理可重建/可证明安全的项目：不健康网页、搜索索引、
  过期预览与临时文件、未被引用的页面图片副本；绝不删除正式消息、
  图片对象、冲突、恢复点或备份。
- ``repair(dry_run=True)`` 不写任何文件、不建恢复点、不写 runs。
- ``repair`` 的 ``pages`` / ``search_index`` / ``staging`` 三个范围都未指定时，
  默认全部执行（与 ``archive.py repair --dry-run`` 的默认一致）。
- 命令行入口 ``cmd_checkup`` / ``cmd_repair`` 由 archive.py 接线；
  本模块不 import archive.py，避免循环导入。
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import uuid

import archive_compare as compare
import archive_schema as schema
import archive_search as search
import archive_state as state
import archive_web as web
from archive_schema import ArchiveError, SHANGHAI, iso_ts, now_iso, parse_iso, safe_path
from export_paths import IMAGE_PATH

CHECKUP_OPERATION = "checkup"
REPAIR_OPERATION = "repair"
PREVIEW_TTL_DAYS = 7
DETAILS_LIMIT = 200
RECENT_RUN_LIMIT = 5
RUN_ACTIONS_LIMIT = 50
SHA256_RE = re.compile(r"[0-9a-f]{64}")

CHECK_LABELS = {
    "sqlite_integrity": "数据库完整性",
    "format_version": "格式版本",
    "message_integrity": "消息摘要与标识",
    "coverage": "覆盖区间与缺口",
    "pending_review": "待核对事项",
    "images_missing_failed": "缺图与失败图片",
    "image_objects": "图片对象",
    "orphan_objects": "孤立图片对象",
    "page_health": "网页健康",
    "search_index": "搜索索引",
    "runs_sources": "任务与来源",
    "orphan_files": "孤立文件与临时文件",
    "space_recovery": "空间与恢复点",
    "media_missing_failed": "媒体缺失、失败与待核对",
    "media_objects": "媒体对象与播放副本",
    "media_orphans": "孤立媒体对象与网页副本",
}


# ---------------------------------------------------------------------------
# 通用小助手
# ---------------------------------------------------------------------------

def _check(check_id: str, severity: str, count: int, message: str, hint: str = "", *,
           chat_ids=None, details=None, **extra) -> dict:
    """构造一条检查结果；details 只在调用方明确要求时传入。"""
    item = {"id": check_id, "severity": severity, "count": int(count),
            "message": message, "hint": hint}
    if chat_ids:
        item["chat_ids"] = sorted({str(value) for value in chat_ids})
    if details:
        item["details"] = list(details[:DETAILS_LIMIT])
        if len(details) > DETAILS_LIMIT:
            item["details_truncated"] = True
    for key, value in extra.items():
        item[key] = value
    return item


def _relative_display(lib_dir, path) -> str:
    """相对 lib_dir 的 POSIX 路径；越界或链接目标一律不输出绝对路径。"""
    try:
        resolved = Path(path).resolve()
        return resolved.relative_to(Path(lib_dir).resolve()).as_posix()
    except (OSError, ValueError):
        return "<invalid>"


def _is_safe_relative_text(text) -> bool:
    if not isinstance(text, str) or not text or "\\" in text or ":" in text:
        return False
    candidate = Path(text)
    if candidate.is_absolute():
        return False
    parts = candidate.parts
    if not parts or any(part in {"..", "."} for part in parts):
        return False
    return True


def _file_size(path) -> int:
    try:
        return int(Path(path).stat().st_size)
    except OSError:
        return 0


def _dir_size(path) -> int:
    root = Path(path)
    if not root.is_dir():
        return 0
    total = 0
    try:
        for child in root.rglob("*"):
            try:
                if child.is_file():
                    total += child.stat().st_size
            except OSError:
                continue
    except OSError:
        return total
    return total


def _format_bytes(value) -> str:
    size = float(max(0, int(value or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _unlink(path) -> None:
    """删除单个文件（测试可替换的薄封装）。"""
    os.unlink(path)


def _rmtree(path) -> None:
    """删除目录；符号链接只删除链接本身（测试可替换的薄封装）。"""
    target = Path(path)
    if target.is_symlink():
        os.unlink(target)
    else:
        shutil.rmtree(target)


def _is_page_temp(name: str) -> bool:
    return (name.startswith(".page_") and name.endswith(".tmp")) or name.startswith(".img_")


def _is_staging_temp(name: str) -> bool:
    return name.startswith(".tmp_") or name.endswith(".tmp")


def _page_temp_paths(pages_root: Path) -> list[Path]:
    if not pages_root.is_dir():
        return []
    return [path for path in sorted(pages_root.rglob("*"))
            if path.is_file() and _is_page_temp(path.name)]


def _staging_preview_dirs(staging_root: Path) -> list[Path]:
    if not staging_root.is_dir():
        return []
    return [child for child in sorted(staging_root.iterdir())
            if child.name.startswith("preview_") and (child.is_dir() or child.is_symlink())]


def _staging_preview_records(staging_root: Path) -> list[Path]:
    previews = staging_root / "previews"
    if not previews.is_dir():
        return []
    return [path for path in sorted(previews.iterdir())
            if path.is_file() and path.suffix.lower() == ".json"]


def _staging_temp_paths(staging_root: Path) -> list[Path]:
    if not staging_root.is_dir():
        return []
    result = []
    for path in sorted(staging_root.rglob("*")):
        if not path.is_file() or not _is_staging_temp(path.name):
            continue
        try:
            relative = path.relative_to(staging_root)
        except ValueError:
            continue
        # preview_* 临时目录整体清理，目录内文件不重复列出。
        if relative.parts and relative.parts[0].startswith("preview_"):
            continue
        result.append(path)
    return result


def _preview_problem(path: Path, now: datetime) -> str:
    """返回 preview_expired / preview_corrupt；未过期且完好返回空串。"""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return "preview_corrupt"
    if not isinstance(record, dict):
        return "preview_corrupt"
    created = record.get("created_at")
    if not isinstance(created, str) or not created.strip():
        return "preview_corrupt"
    try:
        stamp = parse_iso(created)
        if now - stamp > timedelta(days=PREVIEW_TTL_DAYS):
            return "preview_expired"
    except (TypeError, ValueError, OverflowError):
        return "preview_corrupt"
    return ""


def _root(args) -> Path:
    root = getattr(args, "root", None)
    return Path(root).expanduser() if root else schema.DEFAULT_LIBRARIES


def _require_format_two(con: sqlite3.Connection) -> None:
    info = schema.library_info(con)
    if int(info["format_version"]) != schema.FORMAT_VERSION:
        raise ArchiveError("migration", "migration_required", "资料库格式版本较旧，需要先迁移",
                           "先运行 archive.py migrate --dry-run 查看，再运行 archive.py migrate")


# ---------------------------------------------------------------------------
# 网页健康诊断（checkup 与 repair 共用）
# ---------------------------------------------------------------------------

def _page_issues(con, lib_dir, chat, pub) -> list[dict]:
    """逐项诊断一个会话的网页；健康时返回空列表。"""
    issues: list[dict] = []
    directory = web.page_dir(lib_dir, chat["chat_id"])
    target = directory / schema.PAGE_NAME

    def add(code: str, severity: str, **extra):
        entry = {"code": code, "severity": severity}
        entry.update(extra)
        issues.append(entry)

    if pub is None:
        add("page_missing", "error", path=_relative_display(lib_dir, target))
        return issues

    status = pub["status"]
    if status == "pending":
        add("page_pending", "warning")
    elif status == "none":
        add("page_missing", "error", path=_relative_display(lib_dir, target))

    if pub["published_version"] < chat["content_version"]:
        add("page_stale", "warning")
    elif pub["published_version"] > chat["content_version"]:
        add("page_version_mismatch", "warning")

    if not target.is_file():
        add("page_missing", "error", path=_relative_display(lib_dir, target))
    else:
        try:
            size = target.stat().st_size
            if pub["page_sha256"]:
                if size != pub["page_bytes"] or web._file_sha(target) != pub["page_sha256"]:
                    add("page_modified", "error", path=_relative_display(lib_dir, target))
            else:
                add("page_sha_missing", "error", path=_relative_display(lib_dir, target))
        except OSError:
            add("page_unreadable", "error", path=_relative_display(lib_dir, target))

    try:
        manifest = json.loads(pub["image_manifest"] or "[]")
    except (TypeError, ValueError):
        manifest = None
    if not isinstance(manifest, list):
        add("page_manifest_invalid", "error")
    else:
        for item in manifest:
            if not isinstance(item, dict):
                add("page_manifest_invalid", "error")
                continue
            relative = item.get("relative_path")
            expected_sha = item.get("sha256")
            expected_bytes = item.get("bytes")
            if (not isinstance(relative, str) or not IMAGE_PATH.fullmatch(relative)
                    or not isinstance(expected_sha, str) or not SHA256_RE.fullmatch(expected_sha)
                    or not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool)
                    or expected_bytes < 0):
                add("page_manifest_invalid", "error")
                continue
            path = directory / relative
            try:
                if not safe_path(directory, path) or not path.is_file():
                    add("page_image_missing", "error", path=_relative_display(lib_dir, path))
                elif path.stat().st_size != expected_bytes or web._file_sha(path) != expected_sha:
                    add("page_image_mismatch", "error", path=_relative_display(lib_dir, path))
            except OSError:
                add("page_image_missing", "error", path=_relative_display(lib_dir, path))
    for item in web._page_media_rows(con, chat["id"]):
        relative = item.get("relative_path")
        expected_sha = item.get("sha256")
        expected_bytes = item.get("bytes")
        if (not isinstance(relative, str) or not web.MEDIA_PATH_RE.fullmatch(relative)
                or not isinstance(expected_sha, str) or not SHA256_RE.fullmatch(expected_sha)
                or not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool)
                or expected_bytes < 0):
            add("page_media_manifest_invalid", "error")
            continue
        path = directory / relative
        try:
            if not safe_path(directory, path) or not path.is_file():
                add("page_media_missing", "error", path=_relative_display(lib_dir, path))
            elif path.stat().st_size != expected_bytes or web._file_sha(path) != expected_sha:
                add("page_media_mismatch", "error", path=_relative_display(lib_dir, path))
        except OSError:
            add("page_media_missing", "error", path=_relative_display(lib_dir, path))
    return issues


def _page_is_modified(lib_dir, chat, pub) -> bool:
    """与 archive_web.publish_page 的 page_modified 判定保持一致。"""
    target = web.page_dir(lib_dir, chat["chat_id"]) / schema.PAGE_NAME
    try:
        if not target.is_file():
            return False
        if pub is None or not pub["page_sha256"]:
            return True
        return web._file_sha(target) != pub["page_sha256"]
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 各项只读检查
# ---------------------------------------------------------------------------

def _check_sqlite_integrity(con, *, details) -> dict:
    problems: list[dict] = []
    try:
        rows = con.execute("PRAGMA integrity_check").fetchall()
        values = [str(row[0]) for row in rows]
        if values != ["ok"]:
            for value in values:
                if value != "ok":
                    problems.append({"kind": "integrity", "detail": value[:200]})
    except sqlite3.DatabaseError:
        problems.append({"kind": "integrity", "detail": "database_error"})
    try:
        for row in con.execute("PRAGMA foreign_key_check").fetchall():
            problems.append({"kind": "foreign_key", "table": str(row[0]),
                             "rowid": row[1], "parent": str(row[2])})
    except sqlite3.DatabaseError:
        problems.append({"kind": "foreign_key", "detail": "database_error"})
    count = len(problems)
    breakdown = {"integrity": sum(1 for item in problems if item["kind"] == "integrity"),
                 "foreign_key": sum(1 for item in problems if item["kind"] == "foreign_key")}
    if count == 0:
        return _check("sqlite_integrity", "info", 0,
                      "数据库完整性检查通过（integrity_check 与 foreign_key_check）", "",
                      breakdown=breakdown)
    return _check("sqlite_integrity", "error", count, f"数据库完整性检查发现 {count} 项问题",
                  "从备份或恢复点恢复；不要继续写入资料库",
                  details=problems if details else None, breakdown=breakdown)


def _check_format_version(info, *, details) -> dict:
    if info is None:
        return _check("format_version", "error", 1, "无法读取资料库格式版本", "从备份或恢复点恢复")
    try:
        version = int(info["format_version"])
    except (KeyError, TypeError, ValueError):
        version = None
    if version == schema.FORMAT_VERSION:
        return _check("format_version", "info", 0,
                      f"资料库格式版本为 {version}（当前版本）", "")
    if version == 1:
        return _check("format_version", "error", 1, "资料库格式版本为 1，需要迁移到格式 3",
                      "先运行 archive.py migrate --dry-run 查看，再运行 archive.py migrate")
    if version == 2:
        return _check("format_version", "error", 1, "资料库格式版本为 2，需要迁移到格式 3",
                      "先运行 archive.py migrate --dry-run 查看，再运行 archive.py migrate")
    shown = version if version is not None else "未知"
    return _check("format_version", "error", 1, f"资料库格式版本不受支持（{shown}）",
                  "请使用匹配版本的工具，或从备份恢复")


def _check_message_integrity(con, chats, *, details) -> dict:
    count = 0
    affected: list[str] = []
    items: list[dict] = []
    breakdown: dict[str, int] = {}
    for chat in chats:
        public = str(chat["chat_id"])
        rows = con.execute(
            "SELECT id,payload,content_hash,server_id FROM messages WHERE chat_id=? ORDER BY id",
            (chat["id"],))
        for row in rows:
            problems: list[str] = []
            parsed = True
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                parsed = False
                problems.append("payload_unparseable")
            if parsed:
                if not isinstance(payload, dict):
                    problems.append("payload_not_object")
                else:
                    try:
                        if compare.content_hash(payload) != row["content_hash"]:
                            problems.append("content_hash_mismatch")
                    except (TypeError, ValueError, KeyError, AttributeError):
                        problems.append("payload_invalid")
            if row["server_id"] is not None and compare.valid_server_id(row["server_id"]) is None:
                problems.append("invalid_server_id")
            if problems:
                count += 1
                if public not in affected:
                    affected.append(public)
                for code in problems:
                    breakdown[code] = breakdown.get(code, 0) + 1
                items.append({"chat_id": public, "chat": chat["name"],
                              "message_id": row["id"], "problems": problems})
    if count == 0:
        return _check("message_integrity", "info", 0,
                      "消息摘要、服务端 ID 与内容结构检查通过", "", breakdown=breakdown)
    return _check("message_integrity", "error", count,
                  f"发现 {count} 条消息的摘要、服务端 ID 或内容结构异常",
                  "从备份或恢复点恢复；不要手工修改数据库",
                  chat_ids=affected, details=items if details else None, breakdown=breakdown)


def _check_coverage(con, chats, *, details) -> dict:
    issues: list[dict] = []
    affected: list[str] = []
    breakdown: dict[str, int] = {}
    for chat in chats:
        public = str(chat["chat_id"])
        chat_issues: list[dict] = []
        try:
            recorded = json.loads(chat["known_gaps"] or "[]")
        except (TypeError, ValueError):
            recorded = None
        expected = [[int(start), int(end)] for start, end in state.coverage_gaps(con, chat["id"])]
        if recorded is None:
            chat_issues.append({"code": "known_gaps_invalid", "severity": "error"})
        elif recorded != expected:
            chat_issues.append({"code": "gaps_mismatch", "severity": "error",
                                "recorded": recorded, "expected": expected})
        # 记录一致但确实存在的已知缺口：不是错误，作为 warning 提示用户可补查。
        for gap_start, gap_end in expected:
            chat_issues.append({"code": "known_gap", "severity": "warning",
                                "start": iso_ts(gap_start), "end": iso_ts(gap_end)})
        for row in con.execute(
                "SELECT id,start_ts,end_ts FROM coverage WHERE chat_id=? AND end_ts<=start_ts",
                (chat["id"],)):
            chat_issues.append({"code": "coverage_invalid", "severity": "error",
                                "coverage_id": row["id"],
                                "start": iso_ts(row["start_ts"]), "end": iso_ts(row["end_ts"])})
        archive_start = chat["archive_start"]
        continuous_until = chat["continuous_until"]
        max_end = con.execute(
            "SELECT MAX(end_ts) FROM coverage WHERE chat_id=? AND kind='continuous'",
            (chat["id"],)).fetchone()[0]
        if (archive_start is not None and continuous_until is not None
                and int(continuous_until) < int(archive_start)):
            chat_issues.append({"code": "continuous_rollback", "severity": "error",
                                "archive_start": iso_ts(archive_start),
                                "continuous_until": iso_ts(continuous_until)})
        if max_end is not None:
            if continuous_until is None:
                chat_issues.append({"code": "continuous_missing", "severity": "warning",
                                    "coverage_end": iso_ts(max_end)})
            elif int(continuous_until) < int(max_end):
                chat_issues.append({"code": "continuous_behind_coverage", "severity": "warning",
                                    "continuous_until": iso_ts(continuous_until),
                                    "coverage_end": iso_ts(max_end)})
        if chat_issues:
            affected.append(public)
            for issue in chat_issues:
                breakdown[issue["code"]] = breakdown.get(issue["code"], 0) + 1
                issues.append({"chat_id": public, "chat": chat["name"], **issue})
    count = len(issues)
    if count == 0:
        return _check("coverage", "info", 0, "覆盖区间、已知缺口与连续进度一致", "",
                      breakdown=breakdown)
    error_count = sum(1 for issue in issues if issue["severity"] == "error")
    warning_count = count - error_count
    severity = "error" if error_count else "warning"
    gap_count = breakdown.get("known_gap", 0)
    if error_count == 0 and warning_count == gap_count:
        message = f"存在 {gap_count} 段已知缺口（覆盖区间与 known_gaps 一致）"
        hint = "已知缺口来自未覆盖的时段，可运行 archive.py backfill 补查；不要手工修改 known_gaps"
    else:
        message = f"发现 {count} 项覆盖区间或连续进度问题（错误 {error_count}、警告 {warning_count}）"
        hint = "覆盖与缺口由归档流程维护；不要手工修改数据库，必要时从恢复点恢复"
    return _check("coverage", severity, count,
                  message, hint,
                  chat_ids=affected, details=issues if details else None, breakdown=breakdown)


def _check_pending_review(con, chats, *, details) -> dict:
    total_conflicts = total_sender = total_reference = 0
    affected: list[str] = []
    items: list[dict] = []
    for chat in chats:
        conflicts = int(state.pending_conflict_count(con, chat["id"]))
        row = con.execute(
            "SELECT COALESCE(SUM(CASE WHEN sender_role!='system' AND sender_username='' THEN 1 ELSE 0 END),0) "
            "AS unresolved_sender, COALESCE(SUM(unresolved_references),0) AS unresolved_reference "
            "FROM messages WHERE chat_id=?", (chat["id"],)).fetchone()
        sender = int(row["unresolved_sender"] or 0)
        reference = int(row["unresolved_reference"] or 0)
        total_conflicts += conflicts
        total_sender += sender
        total_reference += reference
        if conflicts or sender or reference:
            affected.append(str(chat["chat_id"]))
            items.append({"chat_id": str(chat["chat_id"]), "chat": chat["name"],
                          "pending_conflicts": conflicts, "unresolved_sender": sender,
                          "unresolved_reference": reference})
    count = total_conflicts + total_sender + total_reference
    breakdown = {"pending_conflicts": total_conflicts, "unresolved_sender": total_sender,
                 "unresolved_reference": total_reference}
    if count == 0:
        return _check("pending_review", "info", 0,
                      "没有待核对冲突、未确认发送方或未确认引用", "", breakdown=breakdown)
    return _check("pending_review", "warning", count,
                  f"有 {count} 项待核对：待处理冲突 {total_conflicts} 条、"
                  f"未确认发送方 {total_sender} 条、未确认引用 {total_reference} 条",
                  "运行 archive.py review 查看冲突并用 resolve 处理；未确认发送方/引用可在后续补全时更新",
                  chat_ids=affected, details=items if details else None, breakdown=breakdown)


def _check_images_missing_failed(con, chats, *, details) -> dict:
    total_missing = total_failed = 0
    affected: list[str] = []
    items: list[dict] = []
    for chat in chats:
        rows = con.execute(
            "SELECT ma.variant AS variant, COUNT(*) AS n FROM message_assets ma "
            "JOIN messages m ON m.id=ma.message_id "
            "WHERE m.chat_id=? AND ma.variant IN ('missing','failed') GROUP BY ma.variant",
            (chat["id"],)).fetchall()
        counts = {row["variant"]: int(row["n"]) for row in rows}
        missing = counts.get("missing", 0)
        failed = counts.get("failed", 0)
        total_missing += missing
        total_failed += failed
        if missing or failed:
            affected.append(str(chat["chat_id"]))
            items.append({"chat_id": str(chat["chat_id"]), "chat": chat["name"],
                          "missing": missing, "failed": failed})
    count = total_missing + total_failed
    breakdown = {"missing": total_missing, "failed": total_failed}
    if count == 0:
        return _check("images_missing_failed", "info", 0,
                      "没有缺失或导出失败的图片记录", "", breakdown=breakdown)
    return _check("images_missing_failed", "warning", count,
                  f"有 {count} 张图片缺失或导出失败（缺失 {total_missing}、失败 {total_failed}）",
                  "原图仍在微信中时可运行 archive.py retry-images --chat <会话> --include-images 重试",
                  chat_ids=affected, details=items if details else None, breakdown=breakdown)


def _check_image_objects(con, lib_dir, *, deep, details) -> dict:
    objects_root = Path(lib_dir) / "objects"
    rows = con.execute("SELECT sha256,bytes,ext,object_path FROM assets ORDER BY sha256").fetchall()
    problems: list[dict] = []
    breakdown: dict[str, int] = {}
    for row in rows:
        sha = str(row["sha256"] or "")
        ext = str(row["ext"] or "")
        path_text = str(row["object_path"] or "")
        codes: list[str] = []
        if not SHA256_RE.fullmatch(sha):
            codes.append("asset_sha256_invalid")
        if ext not in schema.OBJECT_EXTENSIONS:
            codes.append("asset_ext_invalid")
        if not codes:
            expected = f"objects/{sha[:2]}/{sha}.{ext}"
            if path_text != expected:
                codes.append("object_path_invalid")
            else:
                path = Path(lib_dir) / path_text
                try:
                    if not path.is_file():
                        codes.append("object_missing")
                    elif not safe_path(objects_root, path):
                        codes.append("object_path_unsafe")
                    elif int(path.stat().st_size) != int(row["bytes"]):
                        codes.append("object_size_mismatch")
                    elif deep and web._file_sha(path) != sha:
                        codes.append("object_digest_mismatch")
                except (OSError, ValueError, TypeError):
                    codes.append("object_unreadable")
        if codes:
            for code in codes:
                breakdown[code] = breakdown.get(code, 0) + 1
            display = path_text if _is_safe_relative_text(path_text) else "<invalid>"
            problems.append({"sha256": sha[:12], "path": display, "problems": codes})
    count = len(problems)
    if count == 0:
        suffix = "（已全量校验 SHA-256）" if deep else "（已校验路径、存在性与字节数；--deep 可全量校验摘要）"
        return _check("image_objects", "info", 0, "图片对象与 assets 记录一致" + suffix, "",
                      breakdown=breakdown, deep=bool(deep))
    return _check("image_objects", "error", count,
                  f"发现 {count} 个图片对象缺失、路径异常或摘要不一致",
                  "从备份或恢复点恢复；不要手工修改 objects/ 目录",
                  details=problems if details else None, breakdown=breakdown, deep=bool(deep))


def _check_orphan_objects(con, lib_dir, *, details) -> dict:
    objects_root = Path(lib_dir) / "objects"
    expected: set[str] = set()
    for row in con.execute("SELECT sha256,ext FROM assets"):
        sha = str(row["sha256"] or "")
        ext = str(row["ext"] or "")
        if SHA256_RE.fullmatch(sha) and ext in schema.OBJECT_EXTENSIONS:
            expected.add(f"{sha[:2]}/{sha}.{ext}")
    orphans: list[dict] = []
    if objects_root.is_dir():
        for path in sorted(objects_root.rglob("*")):
            if not path.is_file() or path.name.startswith(".tmp_"):
                continue
            relative = path.relative_to(objects_root).as_posix()
            # 媒体对象由 media_objects 单独校验，不计入图片对象的孤立告警。
            if relative.startswith("media/"):
                continue
            if relative in expected:
                continue
            try:
                size = int(path.stat().st_size)
            except OSError:
                size = 0
            orphans.append({"path": _relative_display(lib_dir, path), "bytes": size})
    count = len(orphans)
    if count == 0:
        return _check("orphan_objects", "info", 0,
                      "没有未被 assets 引用的图片对象文件", "")
    return _check("orphan_objects", "warning", count,
                  f"objects/ 中有 {count} 个未被 assets 引用的文件（不会自动删除）",
                  "确认无引用后可手工清理；repair 不会删除 objects/ 中的正式对象",
                  details=orphans if details else None)


def _check_page_health(con, lib_dir, chats, *, details) -> dict:
    affected: list[str] = []
    items: list[dict] = []
    breakdown: dict[str, int] = {}
    problem_count = 0
    for chat in chats:
        pub = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat["id"],)).fetchone()
        issues = _page_issues(con, lib_dir, chat, pub)
        if not issues:
            continue
        public = str(chat["chat_id"])
        affected.append(public)
        for issue in issues:
            breakdown[issue["code"]] = breakdown.get(issue["code"], 0) + 1
        problem_count += len(issues)
        items.append({
            "chat_id": public, "chat": chat["name"],
            "problems": sorted({issue["code"] for issue in issues}),
            "issues": [{"code": issue["code"], **({"path": issue["path"]} if issue.get("path") else {})}
                       for issue in issues],
        })
    count = len(affected)
    if count == 0:
        return _check("page_health", "info", 0, "所有会话的网页与图片清单均健康", "",
                      breakdown=breakdown, problem_count=0)
    warning_codes = {"page_pending", "page_stale", "page_version_mismatch"}
    error_count = sum(value for code, value in breakdown.items() if code not in warning_codes)
    warning_count = problem_count - error_count
    severity = "error" if error_count else "warning"
    return _check("page_health", severity, count,
                  f"{count} 个会话的网页不健康（错误 {error_count} 项、警告 {warning_count} 项）",
                  "运行 archive.py repair --pages --dry-run 查看，再运行 archive.py repair --pages --apply 重建；"
                  "被手工修改的网页需加 --replace-modified",
                  chat_ids=affected, details=items if details else None,
                  breakdown=breakdown, problem_count=problem_count)


def _check_search_index(con, lib_dir, *, details) -> dict:
    target = search.index_path(lib_dir)
    info = con.execute("SELECT library_id,revision FROM library WHERE id=1").fetchone()
    library_id = str(info["library_id"]) if info is not None else ""
    revision = int(info["revision"]) if info is not None else 0
    message_count = int(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    base = {"doc_count": 0, "message_count": message_count, "revision": None,
            "library_revision": revision, "built_at": "", "mode": "", "index_version": ""}

    def result(severity, count, message, hint, state_name, **extra):
        payload = {**base, **extra}
        detail = None
        if details:
            detail = [{"path": _relative_display(lib_dir, target), "state": state_name,
                       "doc_count": payload.get("doc_count", 0),
                       "message_count": message_count,
                       "revision": payload.get("revision"),
                       "library_revision": revision,
                       "built_at": payload.get("built_at", ""),
                       "problems": payload.get("problems", [])}]
        return _check("search_index", severity, count, message, hint,
                      details=detail, state=state_name, **payload)

    if not target.exists():
        return result("warning", 1, "尚未建立搜索索引",
                      "运行 archive.py repair --search-index --apply 重建索引",
                      "missing", problems=["missing"])
    if not target.is_file():
        return result("error", 1, "搜索索引路径不是有效文件",
                      "运行 archive.py repair --search-index --apply 重建索引",
                      "corrupt", problems=["not_a_file"])
    try:
        scon = search._connect(target, readonly=True)
    except sqlite3.DatabaseError:
        return result("error", 1, "搜索索引损坏，无法读取",
                      "运行 archive.py repair --search-index --apply 重建索引",
                      "corrupt", problems=["corrupt"])
    try:
        try:
            quick = scon.execute("PRAGMA quick_check").fetchall()
            if [str(row[0]) for row in quick] != ["ok"]:
                raise sqlite3.DatabaseError("quick_check")
            meta = search._meta(scon)
            doc_count = int(scon.execute("SELECT COUNT(*) FROM docs").fetchone()[0])
            docs = {int(row["message_id"]): (int(row["chat_id"]), str(row["content_hash"] or ""))
                    for row in scon.execute("SELECT message_id,chat_id,content_hash FROM docs")}
            fts_count = None
            fts_error = False
            if meta.get("fts_mode") == "fts5-trigram":
                try:
                    fts_count = int(scon.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0])
                except sqlite3.DatabaseError:
                    fts_error = True
        except sqlite3.DatabaseError:
            return result("error", 1, "搜索索引损坏，无法读取",
                          "运行 archive.py repair --search-index --apply 重建索引",
                          "corrupt", problems=["corrupt"])
    finally:
        try:
            scon.close()
        except Exception:
            pass

    messages = {int(row["id"]): (int(row["chat_id"]), str(row["content_hash"] or ""))
                for row in con.execute("SELECT id,chat_id,content_hash FROM messages")}
    missing = [mid for mid in messages if mid not in docs]
    extra = [mid for mid in docs if mid not in messages]
    mismatched = [mid for mid in messages if mid in docs and docs[mid] != messages[mid]]

    problems: list[str] = []
    issue_count = 0
    error_count = 0
    warning_count = 0

    def add(code: str, severity: str, n: int = 1):
        nonlocal issue_count, error_count, warning_count
        problems.append(code)
        issue_count += n
        if severity == "error":
            error_count += n
        else:
            warning_count += n

    if not meta:
        add("meta_missing", "error")
    else:
        if meta.get("library_id") != library_id:
            add("library_mismatch", "error")
        if meta.get("index_version") != str(search.INDEX_VERSION):
            add("index_version_mismatch", "warning")
        if meta.get("state") != "ready":
            add("state_not_ready", "warning")
        if meta.get("fts_mode") not in {"fts5-trigram", "like"}:
            add("fts_mode_invalid", "warning")
        if str(meta.get("revision", "")) != str(revision):
            add("revision_stale", "warning")
        if str(meta.get("message_count", "")) != str(message_count):
            add("meta_message_count_mismatch", "warning")
    if doc_count != message_count:
        add("doc_count_mismatch", "warning")
    if missing:
        add("docs_missing", "warning", len(missing))
    if extra:
        add("docs_extra", "warning", len(extra))
    if mismatched:
        add("docs_digest_mismatch", "error", len(mismatched))
    if fts_error:
        add("fts_missing", "error")
    elif fts_count is not None and fts_count != doc_count:
        # 派生索引的全文表条数不一致属于可重建的落后/不一致，按 warning 处理。
        add("fts_count_mismatch", "warning")

    state_name = "ready"
    if error_count:
        state_name = "mismatch"
    elif warning_count:
        state_name = "stale"
    meta_revision = int(meta["revision"]) if str(meta.get("revision", "")).isdigit() else None
    extra_fields = {"doc_count": doc_count, "revision": meta_revision,
                    "built_at": meta.get("built_at", ""), "mode": meta.get("fts_mode", ""),
                    "index_version": meta.get("index_version", ""), "problems": problems}
    if issue_count == 0:
        return result("info", 0, f"搜索索引与消息一致（{message_count} 条文档）", "",
                      state_name, **extra_fields)
    parts: list[str] = []
    if "docs_digest_mismatch" in problems:
        parts.append(f"{len(mismatched)} 条文档摘要不一致")
    if "docs_missing" in problems:
        parts.append(f"缺少 {len(missing)} 条文档")
    if "docs_extra" in problems:
        parts.append(f"多出 {len(extra)} 条文档")
    if "revision_stale" in problems:
        parts.append("revision 落后")
    if "doc_count_mismatch" in problems:
        parts.append("文档数不一致")
    if "library_mismatch" in problems:
        parts.append("索引属于其他资料库")
    if "meta_missing" in problems:
        parts.append("缺少索引元数据")
    if "index_version_mismatch" in problems:
        parts.append("索引版本不符")
    if "state_not_ready" in problems:
        parts.append("索引未就绪")
    if "fts_mode_invalid" in problems:
        parts.append("分词模式无效")
    if "meta_message_count_mismatch" in problems:
        parts.append("元数据消息数不一致")
    if "fts_missing" in problems:
        parts.append("全文索引表缺失")
    if "fts_count_mismatch" in problems:
        parts.append("全文索引条数不一致")
    message = "搜索索引存在异常：" + "、".join(parts)
    severity = "error" if error_count else "warning"
    return result(severity, issue_count, message,
                  "运行 archive.py repair --search-index --apply 重建索引",
                  state_name, **extra_fields)


def _check_runs_sources(con, chats, *, details) -> dict:
    chat_by_id = {int(chat["id"]): chat for chat in chats}
    run_rows = con.execute(
        "SELECT run_id,operation,chat_id,status,stage,error_code,started_at,finished_at FROM runs "
        "WHERE status IN ('running','interrupted','failed') ORDER BY id DESC").fetchall()
    source_rows = con.execute(
        "SELECT id,chat_id,kind,status,created_at,processed_at FROM sources "
        "WHERE status!='complete' ORDER BY id").fetchall()
    breakdown = {"runs_running": 0, "runs_interrupted": 0, "runs_failed": 0,
                 "sources_pending": 0, "sources_failed": 0}
    for row in run_rows:
        key = "runs_" + str(row["status"])
        if key in breakdown:
            breakdown[key] += 1
    for row in source_rows:
        key = "sources_" + str(row["status"])
        if key in breakdown:
            breakdown[key] += 1
    run_count = len(run_rows)
    source_count = len(source_rows)
    count = run_count + source_count
    recent: list[dict] = []
    for row in run_rows[:RECENT_RUN_LIMIT]:
        entry = {"run_id": row["run_id"], "operation": row["operation"], "status": row["status"],
                 "stage": row["stage"], "error_code": row["error_code"],
                 "started_at": row["started_at"], "finished_at": row["finished_at"]}
        chat = chat_by_id.get(row["chat_id"]) if row["chat_id"] is not None else None
        if chat is not None:
            entry["chat_id"] = str(chat["chat_id"])
        recent.append(entry)
    if count == 0:
        return _check("runs_sources", "info", 0, "没有中断/失败任务或未完成来源", "",
                      breakdown=breakdown, recent=recent)
    detail = None
    if details:
        detail = []
        for row in run_rows:
            entry = {"kind": "run", "run_id": row["run_id"], "operation": row["operation"],
                     "status": row["status"], "stage": row["stage"], "error_code": row["error_code"]}
            chat = chat_by_id.get(row["chat_id"]) if row["chat_id"] is not None else None
            if chat is not None:
                entry["chat_id"] = str(chat["chat_id"])
                entry["chat"] = chat["name"]
            detail.append(entry)
        for row in source_rows:
            entry = {"kind": "source", "source_id": row["id"], "source_kind": row["kind"],
                     "status": row["status"]}
            chat = chat_by_id.get(row["chat_id"])
            if chat is not None:
                entry["chat_id"] = str(chat["chat_id"])
                entry["chat"] = chat["name"]
            detail.append(entry)
    return _check("runs_sources", "warning", count,
                  f"有 {count} 项未正常结束：中断/失败任务 {run_count} 个、未完成来源 {source_count} 个",
                  "确认没有其他归档任务在运行；重新运行相应归档命令可继续，必要时查看 status 的 recent_runs",
                  details=detail, breakdown=breakdown, recent=recent)


def _check_orphan_files(con, lib_dir, chats, *, details, now: datetime) -> dict:
    items: list[dict] = []
    chat_ids: list[str] = []
    chat_by_public = {str(chat["chat_id"]): chat for chat in chats}
    pages_root = Path(lib_dir) / "pages"
    if pages_root.is_dir():
        for chat_dir in sorted(pages_root.iterdir()):
            if not chat_dir.is_dir():
                continue
            chat = chat_by_public.get(chat_dir.name)
            referenced: set[str] = set()
            manifest: set[str] = set()
            if chat is not None:
                referenced = {str(row["relative_path"]) for row in con.execute(
                    "SELECT relative_path FROM page_images WHERE chat_id=?", (chat["id"],))}
                pub = con.execute(
                    "SELECT image_manifest FROM publications WHERE chat_id=?", (chat["id"],)).fetchone()
                if pub is not None:
                    try:
                        data = json.loads(pub["image_manifest"] or "[]")
                    except (TypeError, ValueError):
                        data = []
                    if isinstance(data, list):
                        manifest = {item["relative_path"] for item in data
                                    if isinstance(item, dict) and isinstance(item.get("relative_path"), str)}
            images_dir = chat_dir / "images"
            if images_dir.is_dir():
                for path in sorted(images_dir.rglob("*")):
                    if not path.is_file():
                        continue
                    if _is_page_temp(path.name) or _is_staging_temp(path.name):
                        continue
                    relative = path.relative_to(chat_dir).as_posix()
                    if relative in referenced or relative in manifest:
                        continue
                    entry = {"kind": "orphan_page_image", "path": _relative_display(lib_dir, path),
                             "chat_id": chat_dir.name}
                    if chat is not None:
                        entry["chat"] = chat["name"]
                        chat_ids.append(str(chat["chat_id"]))
                    items.append(entry)
        for path in _page_temp_paths(pages_root):
            entry = {"kind": "page_temp", "path": _relative_display(lib_dir, path)}
            try:
                parts = path.relative_to(pages_root).parts
            except ValueError:
                parts = ()
            if parts:
                chat = chat_by_public.get(parts[0])
                if chat is not None:
                    entry["chat_id"] = str(chat["chat_id"])
                    entry["chat"] = chat["name"]
            items.append(entry)
    staging_root = Path(lib_dir) / "staging"
    if staging_root.is_dir():
        for child in _staging_preview_dirs(staging_root):
            items.append({"kind": "preview_temp_dir", "path": _relative_display(lib_dir, child)})
        for path in _staging_preview_records(staging_root):
            reason = _preview_problem(path, now)
            if reason:
                items.append({"kind": reason, "path": _relative_display(lib_dir, path)})
        for path in _staging_temp_paths(staging_root):
            items.append({"kind": "staging_temp", "path": _relative_display(lib_dir, path)})
    breakdown: dict[str, int] = {}
    for item in items:
        breakdown[item["kind"]] = breakdown.get(item["kind"], 0) + 1
    count = len(items)
    if count == 0:
        return _check("orphan_files", "info", 0,
                      "未发现孤立页图、过期预览或临时文件", "", breakdown=breakdown)
    preview_count = breakdown.get("preview_expired", 0) + breakdown.get("preview_corrupt", 0)
    temp_count = breakdown.get("page_temp", 0) + breakdown.get("staging_temp", 0)
    message = (f"发现 {count} 项可清理的孤立文件或临时文件（孤立页图 {breakdown.get('orphan_page_image', 0)}、"
               f"过期/损坏预览 {preview_count}、预览临时目录 {breakdown.get('preview_temp_dir', 0)}、"
               f"临时文件 {temp_count}）")
    return _check("orphan_files", "warning", count, message,
                  "运行 archive.py repair --pages --staging --apply 清理；不会删除正式对象或当前网页图片",
                  chat_ids=chat_ids, details=items if details else None, breakdown=breakdown)


def _check_space_recovery(con, lib_dir, *, details) -> dict:
    lib_dir = Path(lib_dir)
    db_path = lib_dir / schema.LIBRARY_DB
    db_bytes = (_file_size(db_path) + _file_size(Path(str(db_path) + "-wal"))
                + _file_size(Path(str(db_path) + "-shm")))
    objects_bytes = _dir_size(lib_dir / "objects")
    pages_bytes = _dir_size(lib_dir / "pages")
    recovery_bytes = _dir_size(lib_dir / "recovery")
    search_bytes = _file_size(search.index_path(lib_dir))
    staging_bytes = _dir_size(lib_dir / "staging")
    total = db_bytes + objects_bytes + pages_bytes + recovery_bytes + search_bytes + staging_bytes
    points = schema.list_recovery_points(lib_dir)
    count = len(points)
    message = (f"占用合计 {_format_bytes(total)}：数据库 {_format_bytes(db_bytes)}、"
               f"图片对象 {_format_bytes(objects_bytes)}、网页 {_format_bytes(pages_bytes)}、"
               f"恢复点 {_format_bytes(recovery_bytes)}、搜索索引 {_format_bytes(search_bytes)}；"
               f"恢复点 {count} 个")
    detail = None
    if details:
        detail = [{"recovery_id": point.get("recovery_id", ""), "reason": point.get("reason", ""),
                   "created_at": point.get("created_at", ""),
                   "message_count": point.get("message_count", 0),
                   "db_bytes": point.get("db_bytes", 0)} for point in points]
    return _check("space_recovery", "info", count, message,
                  "恢复点默认保留最近 3 个；空间不足时可清理不需要的备份或旧恢复点",
                  details=detail,
                  bytes={"db": db_bytes, "objects": objects_bytes, "pages": pages_bytes,
                         "recovery": recovery_bytes, "search": search_bytes,
                         "staging": staging_bytes, "total": total},
                  recovery_count=count)


def _media_tables_ready(con) -> bool:
    try:
        return (schema._table_exists(con, "media_objects")
                and schema._table_exists(con, "message_media"))
    except sqlite3.DatabaseError:
        return False


def _check_media_missing_failed(con, chats, *, details) -> dict:
    if not _media_tables_ready(con):
        return _check("media_missing_failed", "info", 0, "资料库尚无媒体表（格式 1/2）", "")
    ids = [int(chat["id"]) for chat in chats]
    if not ids:
        return _check("media_missing_failed", "info", 0, "没有需要检查的会话", "")
    marks = ",".join("?" for _ in ids)
    rows = con.execute(
        f"SELECT mm.id,mm.message_id,mm.kind,mm.archive_status,mm.reason,mm.original_name,"
        f"m.chat_id,c.chat_id AS chat_key FROM message_media mm "
        f"JOIN messages m ON m.id=mm.message_id JOIN chats c ON c.id=m.chat_id "
        f"WHERE m.chat_id IN ({marks}) AND mm.archive_status IN ('missing','failed','review') "
        f"ORDER BY mm.id", ids).fetchall()
    breakdown = {"missing": 0, "failed": 0, "review": 0}
    items = []
    for row in rows:
        breakdown[row["archive_status"]] = breakdown.get(row["archive_status"], 0) + 1
        items.append({"message_media_id": row["id"], "kind": row["kind"],
                      "status": row["archive_status"], "reason": row["reason"],
                      "chat_id": row["chat_key"]})
    count = len(rows)
    if count:
        return _check("media_missing_failed", "warning", count,
                      f"有 {count} 条媒体引用缺失、失败或待核对（缺失 {breakdown['missing']}，失败 {breakdown['failed']}，待核对 {breakdown['review']}）",
                      "补齐来源后用 retry-media 补录；不要删除原消息或已有原件",
                      details=items if details else None, breakdown=breakdown)
    return _check("media_missing_failed", "info", 0, "已请求的媒体引用均已保存", "")


def _check_media_objects(con, lib_dir, *, deep: bool, details) -> dict:
    if not _media_tables_ready(con):
        return _check("media_objects", "info", 0, "资料库尚无媒体对象表（格式 1/2）", "")
    problems: list[dict] = []
    total = 0
    for row in con.execute("SELECT sha256,bytes,object_path FROM media_objects"):
        total += 1
        sha = row["sha256"]
        expected = f"objects/media/{sha[:2]}/{sha}.bin"
        path = Path(lib_dir) / row["object_path"]
        try:
            if (row["object_path"] != expected
                    or not safe_path(Path(lib_dir) / "objects", path) or not path.is_file()):
                problems.append({"kind": "media_object_missing", "sha256": sha[:12]})
                continue
            if path.stat().st_size != row["bytes"]:
                problems.append({"kind": "media_object_size", "sha256": sha[:12]})
            elif deep and web._file_sha(path) != sha:
                problems.append({"kind": "media_object_digest", "sha256": sha[:12]})
        except OSError:
            problems.append({"kind": "media_object_unreadable", "sha256": sha[:12]})
    known = {row[0] for row in con.execute("SELECT sha256 FROM media_objects")}
    for row in con.execute(
            "SELECT id,preferred_sha256 FROM message_media "
            "WHERE archive_status='saved' AND preferred_sha256 IS NOT NULL"):
        if row["preferred_sha256"] not in known:
            problems.append({"kind": "message_media_missing_object", "id": row["id"]})
    derivative_failed = 0
    derivative_unsupported = 0
    for row in con.execute("SELECT id,sha256,status FROM media_derivatives"):
        if row["status"] == "ready" and row["sha256"] not in known:
            problems.append({"kind": "derivative_missing_object", "id": row["id"]})
        elif row["status"] == "failed":
            derivative_failed += 1
        elif row["status"] == "unsupported":
            derivative_unsupported += 1
    page_media_missing = 0
    for row in con.execute(
            "SELECT pm.chat_id,pm.relative_path,pm.sha256,pm.bytes,c.chat_id AS chat_key "
            "FROM page_media pm JOIN chats c ON c.id=pm.chat_id"):
        directory = web.page_dir(lib_dir, row["chat_key"])
        path = directory / row["relative_path"]
        try:
            if not safe_path(directory, path) or not path.is_file():
                page_media_missing += 1
                problems.append({"kind": "page_media_missing", "chat_id": row["chat_key"]})
            elif path.stat().st_size != row["bytes"] or (deep and web._file_sha(path) != row["sha256"]):
                page_media_missing += 1
                problems.append({"kind": "page_media_mismatch", "chat_id": row["chat_key"]})
        except OSError:
            page_media_missing += 1
            problems.append({"kind": "page_media_unreadable", "chat_id": row["chat_key"]})
    count = len(problems)
    severity = "error" if count else ("warning" if derivative_failed else "info")
    message = f"媒体对象 {total} 个，发现 {count} 项缺失或损坏"
    if derivative_failed:
        message += f"；播放副本生成失败 {derivative_failed} 个"
    if derivative_unsupported:
        message += f"；暂不支持内播 {derivative_unsupported} 个"
    return _check("media_objects", severity, count, message,
                  "媒体原件优先；播放副本可重建。缺 FFmpeg 时可保留原件并稍后重试",
                  details=problems if details else None,
                  breakdown={"objects": total, "problems": count,
                             "derivative_failed": derivative_failed,
                             "derivative_unsupported": derivative_unsupported,
                             "page_media_missing": page_media_missing})


def _check_media_orphans(con, lib_dir, *, details) -> dict:
    if not _media_tables_ready(con):
        return _check("media_orphans", "info", 0, "资料库尚无媒体对象表（格式 1/2）", "")
    referenced = set()
    for row in con.execute("SELECT preferred_sha256 FROM message_media WHERE preferred_sha256 IS NOT NULL"):
        referenced.add(row[0])
    for row in con.execute("SELECT sha256 FROM media_derivatives"):
        referenced.add(row[0])
    for row in con.execute("SELECT sha256 FROM page_media"):
        referenced.add(row[0])
    orphans = [row[0] for row in con.execute("SELECT sha256 FROM media_objects ORDER BY sha256")
               if row[0] not in referenced]
    page_orphans: list[str] = []
    pages_root = Path(lib_dir) / "pages"
    if pages_root.is_dir():
        for chat_dir in sorted(pages_root.iterdir()):
            media_dir = chat_dir / "media"
            if not media_dir.is_dir():
                continue
            chat = con.execute("SELECT id FROM chats WHERE chat_id=?", (chat_dir.name,)).fetchone()
            known_paths = set()
            if chat is not None:
                known_paths = {row[0] for row in con.execute(
                    "SELECT relative_path FROM page_media WHERE chat_id=?", (chat["id"],))}
            for path in sorted(media_dir.rglob("*")):
                if not path.is_file() or path.name.startswith(".tmp_"):
                    continue
                relative = path.relative_to(chat_dir).as_posix()
                if relative not in known_paths:
                    page_orphans.append(relative)
    count = len(orphans) + len(page_orphans)
    if count:
        items = ([{"kind": "orphan_media_object", "sha256": sha[:12]} for sha in orphans]
                 + [{"kind": "orphan_page_media", "path": path} for path in page_orphans])
        return _check("media_orphans", "warning", count,
                      f"发现 {len(orphans)} 个未被引用的媒体对象、{len(page_orphans)} 个孤立网页媒体副本",
                      "孤立对象可能仍被恢复点引用，不自动删除；可用 repair --media 清理可证明安全的网页副本",
                      details=items if details else None,
                      breakdown={"orphan_objects": len(orphans), "orphan_page_media": len(page_orphans)})
    return _check("media_orphans", "info", 0, "未发现孤立媒体对象或网页媒体副本", "")


# ---------------------------------------------------------------------------
# A. 聚合体检
# ---------------------------------------------------------------------------

def checkup(con, lib_dir, *, chat_ids: list[int] | None = None, deep: bool = False,
            details: bool = False) -> dict:
    """只读聚合体检；不修改任何文件，不自动重建搜索索引。"""
    lib_dir = Path(lib_dir)
    generated_at = now_iso()
    now = datetime.now(SHANGHAI)

    info = None
    try:
        info = schema.library_info(con)
    except Exception:
        info = None
    library_id = ""
    format_version = None
    if info is not None:
        try:
            library_id = str(info["library_id"])
        except (KeyError, TypeError):
            library_id = ""
        try:
            format_version = int(info["format_version"])
        except (KeyError, TypeError, ValueError):
            format_version = None

    all_chats: list[dict] = []
    chats_error: Exception | None = None
    try:
        all_chats = [dict(row) for row in con.execute("SELECT * FROM chats ORDER BY id")]
    except Exception as exc:  # 数据库损坏时仍尽量返回 error 结果
        chats_error = exc
    if chat_ids is None:
        selected = all_chats
    else:
        try:
            wanted = {int(value) for value in chat_ids}
        except (TypeError, ValueError):
            wanted = set()
        selected = [chat for chat in all_chats if int(chat["id"]) in wanted]

    checks: list[dict] = []
    per_chat_ids = {"message_integrity", "coverage", "pending_review",
                    "images_missing_failed", "page_health"}

    def run_check(check_id: str, fn):
        if chats_error is not None and check_id in per_chat_ids:
            checks.append(_check(check_id, "error", 1, "无法读取会话列表，逐会话检查未完成",
                                 "从备份或恢复点恢复；不要继续写入资料库"))
            return
        try:
            checks.append(fn())
        except Exception as exc:  # 单项失败不影响其余检查
            label = CHECK_LABELS.get(check_id, check_id)
            checks.append(_check(check_id, "error", 1, f"{label}检查执行失败（数据库可能损坏）",
                                 "从备份或恢复点恢复；或修复后重新运行 checkup",
                                 error_code=getattr(exc, "error_code", "check_failed")))

    run_check("sqlite_integrity", lambda: _check_sqlite_integrity(con, details=details))
    run_check("format_version", lambda: _check_format_version(info, details=details))
    run_check("message_integrity", lambda: _check_message_integrity(con, selected, details=details))
    run_check("coverage", lambda: _check_coverage(con, selected, details=details))
    run_check("pending_review", lambda: _check_pending_review(con, selected, details=details))
    run_check("images_missing_failed",
              lambda: _check_images_missing_failed(con, selected, details=details))
    run_check("image_objects", lambda: _check_image_objects(con, lib_dir, deep=deep, details=details))
    run_check("orphan_objects", lambda: _check_orphan_objects(con, lib_dir, details=details))
    run_check("page_health", lambda: _check_page_health(con, lib_dir, selected, details=details))
    run_check("search_index", lambda: _check_search_index(con, lib_dir, details=details))
    run_check("runs_sources", lambda: _check_runs_sources(con, all_chats, details=details))
    run_check("orphan_files",
              lambda: _check_orphan_files(con, lib_dir, all_chats, details=details, now=now))
    run_check("space_recovery", lambda: _check_space_recovery(con, lib_dir, details=details))
    run_check("media_missing_failed",
              lambda: _check_media_missing_failed(con, selected, details=details))
    run_check("media_objects", lambda: _check_media_objects(con, lib_dir, deep=deep, details=details))
    run_check("media_orphans", lambda: _check_media_orphans(con, lib_dir, details=details))

    errors = sum(1 for item in checks if item["severity"] == "error")
    warnings = sum(1 for item in checks if item["severity"] == "warning")
    infos = sum(1 for item in checks if item["severity"] == "info")
    status = "error" if errors else ("warning" if warnings else "ok")
    return {
        "status": status,
        "operation": CHECKUP_OPERATION,
        "library_id": library_id,
        "format_version": format_version,
        "summary": {"errors": errors, "warnings": warnings, "infos": infos, "checks": len(checks)},
        "checks": checks,
        "generated_at": generated_at,
        "deep": bool(deep),
    }


# ---------------------------------------------------------------------------
# B. 安全修复
# ---------------------------------------------------------------------------

def _empty_repair_counts() -> dict:
    return {
        "pages_checked": 0, "pages_unhealthy": 0, "pages_planned": 0,
        "pages_rebuilt": 0, "pages_failed": 0, "pages_skipped": 0,
        "page_images_planned": 0, "page_images_removed": 0, "page_clean_failed": 0,
        "page_temp_planned": 0, "page_temp_removed": 0,
        "search_planned": 0, "search_rebuilt": 0, "search_failed": 0,
        "staging_planned": 0, "staging_removed": 0, "staging_failed": 0,
        "media_derivatives_planned": 0, "media_derivatives_rebuilt": 0,
        "media_derivatives_failed": 0, "page_media_planned": 0,
        "page_media_removed": 0, "media_temp_planned": 0, "media_temp_removed": 0,
        "media_clean_failed": 0,
        "actions_total": 0,
    }


def _clean_page_orphans(con, lib_dir, chats, actions, counts, *, dry_run: bool) -> None:
    pages_root = Path(lib_dir) / "pages"
    if not pages_root.is_dir():
        return
    chat_by_public = {str(chat["chat_id"]): chat for chat in chats}
    for chat_dir in sorted(pages_root.iterdir()):
        if not chat_dir.is_dir():
            continue
        chat = chat_by_public.get(chat_dir.name)
        referenced: set[str] = set()
        manifest: set[str] = set()
        if chat is not None:
            referenced = {str(row["relative_path"]) for row in con.execute(
                "SELECT relative_path FROM page_images WHERE chat_id=?", (chat["id"],))}
            pub = con.execute(
                "SELECT image_manifest FROM publications WHERE chat_id=?", (chat["id"],)).fetchone()
            if pub is not None:
                try:
                    data = json.loads(pub["image_manifest"] or "[]")
                except (TypeError, ValueError):
                    data = []
                if isinstance(data, list):
                    manifest = {item["relative_path"] for item in data
                                if isinstance(item, dict) and isinstance(item.get("relative_path"), str)}
        images_dir = chat_dir / "images"
        if not images_dir.is_dir():
            continue
        for path in sorted(images_dir.rglob("*")):
            if not path.is_file():
                continue
            if _is_page_temp(path.name) or _is_staging_temp(path.name):
                continue
            relative = path.relative_to(chat_dir).as_posix()
            if relative in referenced or relative in manifest:
                continue
            action = {"kind": "page", "action": "clean", "chat_id": chat_dir.name,
                      "path": _relative_display(lib_dir, path), "reason": "orphan_page_image"}
            counts["page_images_planned"] += 1
            if dry_run:
                action["status"] = "planned"
                actions.append(action)
                continue
            try:
                if not safe_path(images_dir, path):
                    raise OSError("unsafe path")
                _unlink(path)
            except Exception:
                action.update(status="failed", reason="page_image_clean_failed")
                counts["page_clean_failed"] += 1
            else:
                action["status"] = "done"
                counts["page_images_removed"] += 1
            actions.append(action)
    for path in _page_temp_paths(pages_root):
        action = {"kind": "page", "action": "clean",
                  "path": _relative_display(lib_dir, path), "reason": "page_temp_file"}
        counts["page_temp_planned"] += 1
        if dry_run:
            action["status"] = "planned"
            actions.append(action)
            continue
        try:
            if not safe_path(pages_root, path):
                raise OSError("unsafe path")
            _unlink(path)
        except Exception:
            action.update(status="failed", reason="page_temp_clean_failed")
            counts["page_clean_failed"] += 1
        else:
            action["status"] = "done"
            counts["page_temp_removed"] += 1
        actions.append(action)


def _repair_pages(con, lib_dir, actions, counts, *, dry_run: bool, replace_modified: bool) -> None:
    chats = [dict(row) for row in con.execute("SELECT * FROM chats ORDER BY id")]
    counts["pages_checked"] = len(chats)
    for chat in chats:
        pub = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat["id"],)).fetchone()
        issues = _page_issues(con, lib_dir, chat, pub)
        if not issues:
            continue
        counts["pages_unhealthy"] += 1
        codes = sorted({issue["code"] for issue in issues})
        action = {"kind": "page", "action": "rebuild", "chat_id": str(chat["chat_id"]),
                  "path": _relative_display(lib_dir,
                                            web.page_dir(lib_dir, chat["chat_id"]) / schema.PAGE_NAME),
                  "problems": codes}
        modified = _page_is_modified(lib_dir, chat, pub)
        if modified and not replace_modified:
            action.update(status="skipped", reason="page_modified")
            counts["pages_skipped"] += 1
            actions.append(action)
            continue
        counts["pages_planned"] += 1
        if dry_run:
            action["status"] = "planned"
            actions.append(action)
            continue
        try:
            page = web.publish_page(con, lib_dir, chat["id"], force=True,
                                    replace_modified=replace_modified)
        except Exception as exc:
            try:
                con.rollback()
            except Exception:
                pass
            action.update(status="failed",
                          reason=getattr(exc, "error_code", None) or "page_failed")
            counts["pages_failed"] += 1
            actions.append(action)
            continue
        if page.get("page_status") == "published":
            action["status"] = "done"
            counts["pages_rebuilt"] += 1
        else:
            action["status"] = "failed"
            action["reason"] = page.get("error") or "page_pending"
            counts["pages_failed"] += 1
        actions.append(action)
    # 重建后（或 dry-run 预演时）清理孤立页图与网页临时文件；不触碰 objects/。
    _clean_page_orphans(con, lib_dir, chats, actions, counts, dry_run=dry_run)


def _repair_search(con, lib_dir, actions, counts, *, dry_run: bool) -> None:
    counts["search_planned"] = 1
    action = {"kind": "search", "action": "rebuild", "path": "search.sqlite3"}
    if dry_run:
        action["status"] = "planned"
        actions.append(action)
        return
    try:
        result = search.rebuild_index(con, lib_dir)
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        action.update(status="failed",
                      reason=getattr(exc, "error_code", None) or "search_rebuild_failed")
        counts["search_failed"] = 1
    else:
        action["status"] = "done"
        counts["search_rebuilt"] = 1
        if isinstance(result, dict) and result.get("mode"):
            action["mode"] = result["mode"]
    actions.append(action)


def _repair_staging(lib_dir, actions, counts, *, dry_run: bool) -> None:
    staging_root = Path(lib_dir) / "staging"
    if not staging_root.is_dir():
        return
    now = datetime.now(SHANGHAI)
    items: list[tuple[str, Path, str, bool]] = []
    for child in _staging_preview_dirs(staging_root):
        items.append(("preview_temp_dir", child, "preview_temp_dir", True))
    for path in _staging_preview_records(staging_root):
        reason = _preview_problem(path, now)
        if reason:
            items.append(("preview", path, reason, False))
    for path in _staging_temp_paths(staging_root):
        items.append(("staging_temp", path, "temp_file", False))
    for _kind, path, reason, is_dir in items:
        action = {"kind": "staging", "action": "clean",
                  "path": _relative_display(lib_dir, path), "reason": reason}
        counts["staging_planned"] += 1
        if dry_run:
            action["status"] = "planned"
            actions.append(action)
            continue
        try:
            if is_dir:
                _rmtree(path)
            else:
                _unlink(path)
        except Exception:
            action.update(status="failed", reason=reason + "_failed")
            counts["staging_failed"] += 1
        else:
            action["status"] = "done"
            counts["staging_removed"] += 1
        actions.append(action)


def _repair_media(con, lib_dir, actions, counts, *, dry_run: bool) -> None:
    """重建缺失的语音播放副本并清理孤立网页媒体副本；绝不删除媒体原件。"""
    if not _media_tables_ready(con):
        return
    try:
        import media_archive
    except ImportError:
        media_archive = None
    if media_archive is not None:
        rows = con.execute(
            "SELECT mm.id,mm.preferred_sha256,mo.container FROM message_media mm "
            "JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
            "WHERE mm.archive_status='saved' AND mm.kind='voice' "
            "AND mo.container IN ('amr','amr-wb') ORDER BY mm.id").fetchall()
        archive = media_archive.MediaArchive(lib_dir, con=con, commit=False)
        for row in rows:
            ready = con.execute(
                "SELECT 1 FROM media_derivatives WHERE source_sha256=? "
                "AND status='ready' AND spec LIKE 'audio/wav%' LIMIT 1",
                (row["preferred_sha256"],)).fetchone()
            if ready is not None:
                continue
            action = {"kind": "media", "action": "rebuild_derivative",
                      "message_media_id": int(row["id"]),
                      "path": f"objects/media/{row['preferred_sha256'][:2]}/{row['preferred_sha256']}.bin"}
            counts["media_derivatives_planned"] += 1
            if dry_run:
                action["status"] = "planned"
                actions.append(action)
                continue
            try:
                result = archive.generate_derivative(
                    row["preferred_sha256"], "voice", row["container"] or "amr")
            except Exception:
                action.update(status="failed", reason="derivative_rebuild_failed")
                counts["media_derivatives_failed"] += 1
            else:
                if result.get("status") == "ready":
                    action["status"] = "done"
                    counts["media_derivatives_rebuilt"] += 1
                else:
                    action.update(status="failed", reason=result.get("reason") or "derivative_unavailable")
                    counts["media_derivatives_failed"] += 1
            actions.append(action)
    pages_root = Path(lib_dir) / "pages"
    if pages_root.is_dir():
        for chat_dir in sorted(pages_root.iterdir()):
            media_dir = chat_dir / "media"
            if not media_dir.is_dir():
                continue
            chat = con.execute("SELECT id FROM chats WHERE chat_id=?", (chat_dir.name,)).fetchone()
            known = set()
            if chat is not None:
                known = {row[0] for row in con.execute(
                    "SELECT relative_path FROM page_media WHERE chat_id=?", (chat["id"],))}
            for path in sorted(media_dir.rglob("*")):
                if not path.is_file() or path.name.startswith(".tmp_"):
                    continue
                relative = path.relative_to(chat_dir).as_posix()
                if relative in known:
                    continue
                action = {"kind": "media", "action": "clean_page_media",
                          "chat_id": chat_dir.name, "path": _relative_display(lib_dir, path),
                          "reason": "orphan_page_media"}
                counts["page_media_planned"] += 1
                if dry_run:
                    action["status"] = "planned"
                    actions.append(action)
                    continue
                try:
                    if not safe_path(media_dir, path):
                        raise OSError("unsafe path")
                    _unlink(path)
                except Exception:
                    action.update(status="failed", reason="page_media_clean_failed")
                    counts["media_clean_failed"] += 1
                else:
                    action["status"] = "done"
                    counts["page_media_removed"] += 1
                actions.append(action)
    media_root = Path(lib_dir) / "objects" / "media"
    if media_root.is_dir():
        for path in sorted(media_root.rglob(".tmp_*")):
            if not path.is_file():
                continue
            action = {"kind": "media", "action": "clean_temp",
                      "path": _relative_display(lib_dir, path), "reason": "media_temp_file"}
            counts["media_temp_planned"] += 1
            if dry_run:
                action["status"] = "planned"
                actions.append(action)
                continue
            try:
                if not safe_path(media_root, path):
                    raise OSError("unsafe path")
                _unlink(path)
            except Exception:
                action.update(status="failed", reason="media_temp_clean_failed")
                counts["media_clean_failed"] += 1
            else:
                action["status"] = "done"
                counts["media_temp_removed"] += 1
            actions.append(action)


def repair(con, lib_dir, *, pages: bool = False, search_index: bool = False,
           staging: bool = False, media: bool = False, dry_run: bool = True,
           replace_modified: bool = False) -> dict:
    """执行安全修复（不含锁/恢复点/runs 审计；由 cmd_repair 负责）。"""
    lib_dir = Path(lib_dir)
    actions: list[dict] = []
    counts = _empty_repair_counts()
    if pages:
        _repair_pages(con, lib_dir, actions, counts, dry_run=dry_run,
                      replace_modified=replace_modified)
    if search_index:
        _repair_search(con, lib_dir, actions, counts, dry_run=dry_run)
    if staging:
        _repair_staging(lib_dir, actions, counts, dry_run=dry_run)
    if media:
        _repair_media(con, lib_dir, actions, counts, dry_run=dry_run)
    counts["actions_total"] = len(actions)
    if dry_run:
        status = "ok"
    else:
        status = "partial" if any(a["status"] in {"failed", "skipped"} for a in actions) else "complete"
    result = {"status": status, "operation": REPAIR_OPERATION, "dry_run": bool(dry_run),
              "actions": actions, "counts": counts}
    try:
        result["library_id"] = schema.library_info(con)["library_id"]
    except Exception:
        pass
    return result


# ---------------------------------------------------------------------------
# C/D. 命令行入口（由 archive.py 调用；本模块不 print）
# ---------------------------------------------------------------------------

def _locate_library_dir(root: Path, selector) -> tuple[Path, dict] | None:
    if selector:
        candidate = Path(selector).expanduser()
        if candidate.is_dir() and (candidate / schema.LIBRARY_DB).is_file():
            return candidate.resolve(), {}
        return None
    if root.is_dir():
        candidates = [child for child in root.iterdir()
                      if child.is_dir() and (child / schema.LIBRARY_DB).is_file()]
        if len(candidates) == 1:
            return candidates[0].resolve(), {}
    return None


def _unopenable_checkup(info=None) -> dict:
    library_id = str(info.get("library_id") or "") if info else ""
    checks = [
        _check("sqlite_integrity", "error", 1, "资料库数据库无法打开或已损坏",
               "从备份或恢复点恢复；不要继续写入资料库"),
        _check("format_version", "error", 1, "无法读取资料库格式版本", "从备份或恢复点恢复"),
    ]
    return {"status": "error", "operation": CHECKUP_OPERATION, "library_id": library_id,
            "format_version": None,
            "summary": {"errors": 2, "warnings": 0, "infos": 0, "checks": len(checks)},
            "checks": checks, "generated_at": now_iso()}


def _chat_ids_from_args(con, chat_arg) -> list[int] | None:
    if chat_arg is None:
        return None
    selectors = [chat_arg] if isinstance(chat_arg, str) else list(chat_arg)
    return [state.resolve_chat(con, selector)["id"] for selector in selectors]


def cmd_checkup(args) -> dict:
    """只读体检入口；不 print，返回 checkup 结果（含 library_id）。"""
    root = _root(args)
    selector = getattr(args, "library", None)
    info: dict = {}
    try:
        lib_dir, info = schema.resolve_library(root, selector)
    except (sqlite3.DatabaseError, ArchiveError) as exc:
        if isinstance(exc, ArchiveError) and exc.error_code not in {
                "library_not_found", "library_corrupt", "format_too_new", "format_unsupported"}:
            raise
        located = _locate_library_dir(root, selector)
        if located is None:
            raise
        lib_dir, info = located
    try:
        con = schema.open_library(lib_dir)
    except sqlite3.DatabaseError:
        return _unopenable_checkup(info)
    except ArchiveError as exc:
        if exc.error_code in {"format_too_new", "format_unsupported"}:
            try:
                con = schema.connect(lib_dir / schema.LIBRARY_DB)
            except sqlite3.DatabaseError:
                return _unopenable_checkup(info)
        elif exc.error_code == "library_corrupt":
            return _unopenable_checkup(info)
        else:
            raise
    try:
        chat_ids = _chat_ids_from_args(con, getattr(args, "chat", None))
        result = checkup(con, lib_dir, chat_ids=chat_ids,
                         deep=bool(getattr(args, "deep", False)),
                         details=bool(getattr(args, "details", False)))
        if info and info.get("library_id") and not result.get("library_id"):
            result["library_id"] = info["library_id"]
        return result
    finally:
        con.close()


def _recover_incomplete(con, now: str) -> None:
    """把上次崩溃遗留的 running 任务标记为 interrupted；不删除预览目录。"""
    con.execute("UPDATE runs SET status='interrupted',finished_at=?,stage='interrupted' "
                "WHERE status='running'", (now,))
    con.commit()


def _insert_run(con, operation: str, chat_id, start, end, now: str, recovery_id: str,
                counts: dict, *, status: str = "committed", page_status: str = "",
                message: str = "", stage: str = "", error_code: str = "") -> str:
    run_id = "run_" + uuid.uuid4().hex[:12]
    con.execute(
        "INSERT INTO runs (run_id,operation,chat_id,started_at,finished_at,status,stage,error_code,"
        "range_start,range_end,counts,recovery_id,page_status,message) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, operation, chat_id, now, now, status, stage, error_code, start, end,
         json.dumps(counts, ensure_ascii=False, separators=(",", ":")), recovery_id,
         page_status, message),
    )
    return run_id


def _run_summary(counts: dict, actions: list[dict]) -> dict:
    summary = dict(counts)
    summary["actions_total"] = len(actions)
    summary["actions_done"] = sum(1 for a in actions if a["status"] == "done")
    summary["actions_failed"] = sum(1 for a in actions if a["status"] == "failed")
    summary["actions_skipped"] = sum(1 for a in actions if a["status"] == "skipped")
    summary["actions_planned"] = sum(1 for a in actions if a["status"] == "planned")
    compact = []
    for action in actions[:RUN_ACTIONS_LIMIT]:
        compact.append({key: action[key] for key in
                        ("kind", "action", "chat_id", "path", "status", "reason")
                        if key in action})
    summary["actions"] = compact
    if len(actions) > RUN_ACTIONS_LIMIT:
        summary["actions_truncated"] = True
    return summary


def _run_message(status: str, counts: dict) -> str:
    parts: list[str] = []
    if counts.get("pages_rebuilt"):
        parts.append(f"重建网页 {counts['pages_rebuilt']} 个")
    if counts.get("pages_failed"):
        parts.append(f"网页失败 {counts['pages_failed']} 个")
    if counts.get("pages_skipped"):
        parts.append(f"跳过手工修改网页 {counts['pages_skipped']} 个")
    if counts.get("page_images_removed"):
        parts.append(f"清理孤立页图 {counts['page_images_removed']} 个")
    if counts.get("page_temp_removed"):
        parts.append(f"清理网页临时文件 {counts['page_temp_removed']} 个")
    if counts.get("search_rebuilt"):
        parts.append("重建搜索索引")
    if counts.get("search_failed"):
        parts.append("搜索索引重建失败")
    if counts.get("staging_removed"):
        parts.append(f"清理暂存项 {counts['staging_removed']} 项")
    if counts.get("staging_failed"):
        parts.append(f"暂存清理失败 {counts['staging_failed']} 项")
    if counts.get("media_derivatives_rebuilt"):
        parts.append(f"重建语音播放副本 {counts['media_derivatives_rebuilt']} 个")
    if counts.get("media_derivatives_failed"):
        parts.append(f"播放副本重建失败 {counts['media_derivatives_failed']} 个")
    if counts.get("page_media_removed"):
        parts.append(f"清理孤立网页媒体副本 {counts['page_media_removed']} 个")
    if counts.get("media_temp_removed"):
        parts.append(f"清理媒体临时文件 {counts['media_temp_removed']} 个")
    if not parts:
        return "没有需要修复的项目"
    prefix = "修复完成：" if status == "complete" else "部分修复："
    return prefix + "；".join(parts)


def _repair_apply(con, lib_dir, info: dict, *, pages: bool, search_index: bool,
                  staging: bool, media: bool, replace_modified: bool) -> dict:
    started = now_iso()
    _recover_incomplete(con, started)
    recovery_id = ""
    run_id = ""
    try:
        if schema.has_data(con):
            recovery_id = schema.create_recovery_point(con, lib_dir, "repair")
        run_id = _insert_run(con, REPAIR_OPERATION, None, None, None, started, recovery_id, {},
                             status="running")
        con.commit()
        result = repair(con, lib_dir, pages=pages, search_index=search_index, staging=staging,
                        media=media,
                        dry_run=False, replace_modified=replace_modified)
        actions = result["actions"]
        counts = result["counts"]
        status = result["status"]
        run_status = "committed" if status == "complete" else "partial"
        page_status = ""
        if pages:
            page_status = ("partial" if (counts.get("pages_failed") or counts.get("pages_skipped"))
                           else "published")
        con.execute(
            "UPDATE runs SET status=?,finished_at=?,counts=?,page_status=?,message=?,stage=?,error_code=? "
            "WHERE run_id=?",
            (run_status, now_iso(),
             json.dumps(_run_summary(counts, actions), ensure_ascii=False, separators=(",", ":")),
             page_status, _run_message(status, counts), "repair", "", run_id),
        )
        con.commit()
        pruned: list[str] = []
        if status == "complete":
            try:
                pruned = schema.prune_recovery_points(lib_dir, keep=3)
            except Exception:
                pruned = []
        output = {"status": status, "operation": REPAIR_OPERATION, "dry_run": False,
                  "library_id": info["library_id"], "actions": actions, "counts": counts,
                  "recovery_id": recovery_id, "run_id": run_id}
        if pruned:
            output["pruned_recovery_points"] = pruned
        return output
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        try:
            if run_id:
                con.execute(
                    "UPDATE runs SET status='failed',finished_at=?,stage=?,error_code=?,message=? "
                    "WHERE run_id=?",
                    (now_iso(), getattr(exc, "stage", "repair"),
                     getattr(exc, "error_code", "repair_failed"),
                     "修复失败，已保留原数据与恢复点", run_id))
                con.commit()
            else:
                _insert_run(con, REPAIR_OPERATION, None, None, None, started, recovery_id, {},
                            status="failed", stage=getattr(exc, "stage", "repair"),
                            error_code=getattr(exc, "error_code", "repair_failed"),
                            message="修复失败，已保留原数据与恢复点")
                con.commit()
        except Exception:
            try:
                con.rollback()
            except Exception:
                pass
        raise


def cmd_repair(args) -> dict:
    """修复入口：校验参数、加锁、建恢复点、执行修复、写 runs、清理旧恢复点。

    ``--dry-run`` 与 ``--apply`` 必须二选一；三个范围都未指定时默认全部
    （pages / search_index / staging）。
    """
    dry_run = bool(getattr(args, "dry_run", False))
    apply = bool(getattr(args, "apply", False))
    if dry_run == apply:
        raise ArchiveError("arg_validate", "invalid_arguments",
                           "必须且只能指定 --dry-run 或 --apply 之一",
                           "先运行 archive.py repair --dry-run 查看将处理项，再运行 archive.py repair --apply")
    pages = bool(getattr(args, "pages", False))
    search_index = bool(getattr(args, "search_index", False))
    staging = bool(getattr(args, "staging", False))
    media = bool(getattr(args, "media", False))
    if not (pages or search_index or staging or media):
        pages = search_index = staging = media = True
    replace_modified = bool(getattr(args, "replace_modified", False))
    root = _root(args)
    lib_dir, info = schema.resolve_library(root, getattr(args, "library", None))
    con = schema.open_library(lib_dir)
    try:
        _require_format_two(con)
        if dry_run:
            # dry-run 严格只读：不加锁（避免创建 library.lock）、不建恢复点、不写 runs。
            result = repair(con, lib_dir, pages=pages, search_index=search_index,
                            staging=staging, media=media, dry_run=True,
                            replace_modified=replace_modified)
            result["library_id"] = info["library_id"]
            return result
        with schema.LibraryLock(lib_dir):
            return _repair_apply(con, lib_dir, info, pages=pages, search_index=search_index,
                                 staging=staging, media=media, replace_modified=replace_modified)
    finally:
        con.close()
