"""v5.1 桌面与 CLI 共用的操作层。

本模块把 ``archive.py`` 的命令行解析器、命令处理函数、错误字典和写后搜索
同步封装成可被桌面端、测试与脚本单独调用的稳定接口：

* :func:`run_command` —— 参数解析 → ``args.handler(args)`` → 错误字典 →
  ``_sync_search_after_write``；不打印、不退出进程、不打开浏览器。
* :class:`TaskQueue` —— 单后台线程 FIFO 任务队列（同库单写）、进度、取消、
  重试与历史。取消语义与 ``archive.py`` 的协作式取消钩子一致：提交前取消
  不写入；提交后取消只停止网页/索引等派生步骤，并明确标记已提交项。
* :func:`list_media` —— 只读媒体列表（供桌面「媒体」页使用）。
* :func:`create_synthetic_demo` —— 生成完全合成的演示导出（文本、图片、
  语音、文件），不读取真实微信或个人资料。
* :func:`build_diagnostics` —— 不含正文、会话名、文件名、个人路径或令牌的
  诊断报告。

本模块不修改 ``archive.py`` 等核心模块；只调用其公开入口与已声明的回调钩子。
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import copy
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import platform
import re
import struct
import sys
import threading
import time
import traceback
import wave
import zlib
from datetime import datetime, timedelta, timezone

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import archive  # noqa: E402
import archive_schema as schema  # noqa: E402
import check_env  # noqa: E402


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------

#: 错误类别 → (中文标签, 是否建议重试)
ERROR_CATEGORIES: dict[str, tuple[str, bool]] = {
    "cancelled": ("已取消", True),
    "busy": ("资料库被占用", True),
    "input": ("输入有误", False),
    "library": ("资料库问题", False),
    "permission": ("权限不足", True),
    "space": ("磁盘空间不足", True),
    "conflict": ("目标冲突", False),
    "integrity": ("数据完整性", False),
    "stale_preview": ("预览已过期", True),
    "not_found": ("未找到", False),
    "internal": ("程序内部错误", True),
    "unknown": ("未知错误", True),
}

_CATEGORY_CODES: dict[str, set[str]] = {
    "cancelled": {"cancelled"},
    "busy": {"library_busy", "port_in_use"},
    "library": {
        "library_not_found", "library_corrupt", "library_select", "needs_library_selection",
        "format_too_new", "format_unsupported", "migration_required", "chat_not_bound",
        "library_unbound", "account_mismatch", "chat_identity_conflict", "chat_type_conflict",
        "clock_rollback", "needs_selection", "needs_account_selection", "migration_verify_failed",
    },
    "input": {
        "input_not_found", "invalid_arguments", "invalid_action", "invalid_input", "invalid_json", "invalid_message",
        "invalid_metadata", "invalid_structure", "invalid_time_range", "invalid_name",
        "missing_chat_username", "message_count_mismatch", "forwarded_count_mismatch",
        "range_mismatch", "report_invalid", "report_mismatch", "report_not_passed",
        "invalid_image_format", "invalid_image_metadata", "invalid_image_path",
        "confirmation_required", "duplicate_name", "invalid_media_manifest",
    },
    "permission": {
        "permission_denied", "access_denied", "read_only", "os_error", "permission_error",
    },
    "space": {"disk_space", "insufficient_space", "no_space"},
    "conflict": {
        "output_exists", "destination_exists", "conflict_not_found", "conflict_not_pending",
        "conflict_stale", "category_not_found", "tag_not_found", "conflict_not_resolved",
    },
    "integrity": {
        "object_corrupt", "media_object_corrupt", "backup_verify_failed", "restore_verify_failed",
        "image_digest_mismatch", "backup_invalid", "backup_not_found", "recovery_not_found",
        "export_failed", "page_rebuild_failed", "stats_failed",
    },
    "stale_preview": {"needs_preview"},
    "not_found": {
        "input_not_found", "chat_not_found", "chat_not_found_live", "message_missing",
        "conflict_not_found", "category_not_found", "tag_not_found",
    },
    "internal": {"archive_failed", "internal_error", "unexpected_error"},
}

# 子串兜底：核心模块后续新增错误码时仍能落到合理类别。
_CATEGORY_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cancelled", ("cancel",)),
    ("busy", ("busy", "lock", "in_use")),
    ("space", ("space", "disk_full", "no_space")),
    ("permission", ("permission", "access_denied", "read_only")),
    ("stale_preview", ("needs_preview", "stale_preview")),
    ("integrity", ("corrupt", "verify_failed", "digest", "integrity")),
    ("conflict", ("exists", "conflict")),
    ("input", ("invalid", "mismatch", "missing_chat", "report_", "not_passed")),
    ("library", ("library", "format_", "migration", "chat_not_bound", "chat_type")),
    ("not_found", ("not_found", "missing")),
)


def classify_error(error_code: str = "", *, status: str = "", cancelled: bool = False) -> dict:
    """把错误码归入稳定类别，返回 ``{category,label,retryable}``。

    桌面端用同一套分类展示中文提示；测试用它断言取消/输入/占用等分类。
    """
    code = str(error_code or "").strip()
    if cancelled or code == "cancelled" or status == "cancelled":
        category = "cancelled"
    elif status == "needs_preview":
        category = "stale_preview"
    else:
        category = ""
        for name, codes in _CATEGORY_CODES.items():
            if code in codes:
                category = name
                break
        if not category:
            lowered = code.lower()
            for name, hints in _CATEGORY_HINTS:
                if any(hint in lowered for hint in hints):
                    category = name
                    break
        if not category:
            category = "unknown" if code else ""
    label, retryable = ERROR_CATEGORIES.get(category, ("", False))
    return {"category": category, "label": label, "retryable": bool(retryable)}


def _safe_detail(exc: BaseException, limit: int = 240) -> str:
    """异常细节脱敏：去掉盘符绝对路径，只保留类型与短消息。"""
    text = f"{type(exc).__name__}: {exc}"
    text = re.sub(r"[A-Za-z]:[\\/][^\s\"'<>|]+", "<路径>", text)
    text = re.sub(r"\\\\[^\s\"'<>|]+", "<路径>", text)
    text = " ".join(text.split())
    return text[:limit]


# ---------------------------------------------------------------------------
# 统一执行入口
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return schema.now_iso()


def _is_committed(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("write_status") == "committed":
        return True
    for item in result.get("chats") or []:
        if isinstance(item, dict) and item.get("write_status") == "committed":
            return True
    return False


def _has_cancelled_item(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("status") == "cancelled":
        return True
    for item in result.get("chats") or []:
        if isinstance(item, dict) and item.get("status") == "cancelled":
            return True
    return False


def _error_envelope(argv: list[str], payload: dict, exit_code: int, *, started: float,
                    operation: str = "", cancel_event=None) -> dict:
    code = str(payload.get("error_code") or "")
    status = str(payload.get("status") or "failed")
    cancelled = code == "cancelled" or status == "cancelled"
    info = classify_error(code, status=status, cancelled=cancelled)
    payload = dict(payload)
    payload.setdefault("status", "failed")
    if cancelled:
        payload["status"] = "cancelled"
    phase = "before_commit" if cancelled else ""
    envelope = {
        "ok": False,
        "status": payload["status"],
        "exit_code": int(exit_code),
        "operation": operation,
        "command": argv[0] if argv else "",
        "result": payload,
        "error": payload,
        "error_code": code,
        "error_category": info["category"],
        "error_label": info["label"],
        "retryable": info["retryable"],
        "cancelled": cancelled,
        "cancel_phase": phase,
        "committed": False,
        "search_sync": "not_applicable",
        "argv": list(argv),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "started_at": _now_iso(),
        "finished_at": _now_iso(),
    }
    envelope["message"] = summarize_envelope(envelope)
    return envelope


def run_command(argv, *, cancel_event: threading.Event | None = None, progress=None,
                sync_search: bool = True) -> dict:
    """执行一条 archive 命令并返回稳定信封（不打印、不退出进程）。

    信封字段：``ok/status/exit_code/operation/result/error/error_code/
    error_category/error_label/retryable/cancelled/cancel_phase/committed/
    search_sync/argv/elapsed_ms``。

    取消语义：
    * 提交前取消 → ``cancelled=True, cancel_phase="before_commit"``，无写入；
    * 提交后取消 → ``cancelled=True, cancel_phase="after_commit", committed=True``，
      已写入的数据保留，跳过搜索索引同步，网页标记待刷新；
    * 取消请求晚于任务完成 → ``cancel_phase="too_late"``，任务按成功处理。
    """
    started = time.monotonic()
    argv = [str(item) for item in argv]
    parser = archive.build_parser()
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                args = parser.parse_args(argv)
            except SystemExit as exc:
                code = int(exc.code or 0)
                if code == 0:
                    message = (out_buf.getvalue() or "").strip()
                    return {
                        "ok": True, "status": "ok", "exit_code": 0, "operation": "help",
                        "command": argv[0] if argv else "", "result": {"status": "ok", "message": message},
                        "error": None, "error_code": "", "error_category": "", "error_label": "",
                        "retryable": False, "cancelled": False, "cancel_phase": "", "committed": False,
                        "search_sync": "not_applicable", "argv": argv,
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                        "started_at": _now_iso(), "finished_at": _now_iso(),
                    }
                usage = (err_buf.getvalue() or out_buf.getvalue() or "").strip()
                hint = "请检查输入参数"
                if usage:
                    hint = "；".join(line.strip() for line in usage.splitlines()[-2:] if line.strip())[:200]
                payload = {"status": "failed", "stage": "arg_validate",
                           "error_code": "invalid_arguments", "reason": "命令行参数不合法", "hint": hint}
                return _error_envelope(argv, payload, 2, started=started)
    except Exception as exc:  # 解析器本身异常（极少见）
        payload = {"status": "failed", "stage": "arg_validate", "error_code": "invalid_arguments",
                   "reason": "无法解析命令参数", "hint": "请检查输入参数", "detail": _safe_detail(exc)}
        return _error_envelope(argv, payload, 2, started=started)

    operation = str(getattr(args, "command", "") or "")
    cancel_check = (lambda: bool(cancel_event.is_set())) if cancel_event is not None else None
    archive.set_cancel_check(cancel_check)
    archive.set_progress_callback(progress)
    result: dict | None = None
    error_payload: dict | None = None
    exit_code = 0
    try:
        try:
            result = args.handler(args)
        except Exception as exc:
            error_payload, exit_code = archive._error_payload(exc)
            if not isinstance(exc, archive.ArchiveError) and not (
                    hasattr(exc, "stage") and hasattr(exc, "error_code")):
                error_payload = dict(error_payload)
                error_payload["detail"] = _safe_detail(exc)
        else:
            if not isinstance(result, dict):
                result = {"status": "ok", "operation": operation, "value": result}
            requested = bool(cancel_event is not None and cancel_event.is_set())
            search_sync = "not_applicable"
            if sync_search:
                if requested:
                    # 提交后取消：数据已落盘，只停止可重建的搜索索引派生。
                    result["search_index"] = {"status": "skipped", "reason": "cancelled",
                                              "changed": False}
                    search_sync = "skipped_cancelled"
                else:
                    archive._sync_search_after_write(args, result)
                    search_sync = "done"
            result["cancel_phase"] = ""
            if requested:
                committed = _is_committed(result)
                if _has_cancelled_item(result) and not committed:
                    result["cancel_phase"] = "before_commit"
                elif committed:
                    result["cancel_phase"] = "after_commit"
                else:
                    result["cancel_phase"] = "too_late"
            envelope = _success_envelope(argv, operation, result, search_sync, started, cancel_event)
            return envelope
    finally:
        try:
            archive.clear_callbacks()
        except Exception:
            pass

    # 错误路径
    assert error_payload is not None
    payload = dict(error_payload)
    payload.setdefault("status", "failed")
    envelope = _error_envelope(argv, payload, exit_code, started=started, operation=operation,
                               cancel_event=cancel_event)
    if envelope["cancelled"]:
        payload["status"] = "cancelled"
    return envelope


def _success_envelope(argv: list[str], operation: str, result: dict, search_sync: str,
                      started: float, cancel_event) -> dict:
    status = str(result.get("status") or "ok")
    requested = bool(cancel_event is not None and cancel_event.is_set())
    committed = _is_committed(result)
    cancelled = False
    phase = str(result.get("cancel_phase") or "")
    if status == "cancelled" or _has_cancelled_item(result):
        cancelled = True
        phase = "before_commit" if not committed else "after_commit"
    elif requested and committed:
        cancelled = True
        phase = "after_commit"
    elif requested:
        phase = "too_late"
    result["cancel_phase"] = phase
    if status == "needs_preview":
        exit_code = 2
    elif status in {"failed", "error"}:
        exit_code = 1
    else:
        exit_code = 0
    ok = exit_code == 0 and status not in {"failed", "error", "needs_preview"}
    info = classify_error("", status=status, cancelled=cancelled)
    error = None
    if status == "needs_preview":
        error = {"status": "needs_preview", "stage": "preview", "error_code": "needs_preview",
                 "reason": str(result.get("message") or "输入或资料库已变化，请重新确认预览"),
                 "hint": "重新预览后再确认应用"}
    envelope = {
        "ok": bool(ok),
        "status": status,
        "exit_code": int(exit_code),
        "operation": operation or str(result.get("operation") or ""),
        "command": argv[0] if argv else "",
        "result": result,
        "error": error,
        "error_code": "needs_preview" if status == "needs_preview" else "",
        "error_category": info["category"],
        "error_label": info["label"],
        "retryable": info["retryable"],
        "cancelled": bool(cancelled),
        "cancel_phase": phase,
        "committed": bool(committed),
        "search_sync": search_sync,
        "argv": list(argv),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "started_at": _now_iso(),
        "finished_at": _now_iso(),
    }
    envelope["message"] = summarize_envelope(envelope)
    return envelope


# ---------------------------------------------------------------------------
# 结果摘要（中文）
# ---------------------------------------------------------------------------

def _fmt_bytes(value) -> str:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    if number < 1024:
        return f"{int(number)} B"
    units = ["KB", "MB", "GB", "TB"]
    index = -1
    while number >= 1024 and index < len(units) - 1:
        number /= 1024
        index += 1
    return f"{number:.1f} {units[index]}"


def describe_result(result: dict) -> str:
    """把命令结果压成一句中文摘要（不含正文与个人路径）。"""
    if not isinstance(result, dict):
        return "完成"
    status = str(result.get("status") or "")
    operation = str(result.get("operation") or "")
    if operation == "init" and status == "created":
        return f"资料库已创建（{result.get('library_id', '')}）"
    if operation == "import":
        counts = result.get("counts") or {}
        if status == "preview":
            new = int(counts.get("new") or 0)
            dup = int(counts.get("duplicate") or 0)
            chats = result.get("chats") or []
            media_missing = 0
            for chat in chats:
                summary = ((chat.get("media") or {}).get("summary") or {}).get("by_kind") or {}
                for entry in summary.values():
                    media_missing += int(entry.get("missing") or 0) + int(entry.get("failed") or 0)
            text = f"预览完成：新增 {new} 条，重复 {dup} 条"
            if media_missing:
                text += f"，媒体缺失/失败 {media_missing} 项"
            return text
        if status == "needs_preview":
            return "输入或资料库已变化，请重新预览"
        if status in {"complete", "partial"}:
            new = int(counts.get("new") or 0)
            enriched = int(counts.get("enriched") or 0)
            conflict = int(counts.get("conflict") or 0)
            media = (result.get("media") or {}).get("counts") or {}
            text = f"导入完成：新增 {new} 条，补充 {enriched} 条，冲突 {conflict} 条"
            if media.get("saved"):
                text += f"，媒体归档 {media.get('saved')} 项"
            if media.get("missing"):
                text += f"，媒体缺失 {media.get('missing')} 项"
            if status == "partial":
                text += "（部分完成，网页待刷新）"
            return text
        if status == "cancelled":
            return "导入已取消：提交前取消，未写入"
    if operation == "retry-media":
        counts = result.get("counts") or {}
        if status == "preview":
            return (f"补录预览：可恢复 {counts.get('recoverable', 0)} 项，"
                    f"仍缺失 {counts.get('still_missing', 0)} 项")
        if status == "needs_preview":
            return "输入或资料库已变化，请重新预览"
        if status in {"complete", "partial"}:
            return (f"补录完成：恢复 {counts.get('recovered', 0)} 项，"
                    f"仍缺失 {counts.get('still_missing', 0)} 项")
    if operation == "search":
        return f"搜索完成：找到 {int(result.get('total') or 0)} 条结果"
    if operation == "backup" and status == "complete":
        return (f"备份完成并通过校验：{result.get('message_count', 0)} 条消息，"
                f"{result.get('asset_count', 0)} 张图片，{result.get('media_object_count', 0)} 个媒体对象")
    if operation == "restore" and status == "restored":
        return (f"已恢复到新目录并重建网页：{result.get('message_count', 0)} 条消息，"
                f"{result.get('chat_count', 0)} 个会话")
    if operation == "checkup":
        summary = result.get("summary") or {}
        return (f"体检完成：错误 {summary.get('errors', 0)}，警告 {summary.get('warnings', 0)}，"
                f"提示 {summary.get('infos', 0)}")
    if operation == "repair":
        counts = result.get("counts") or {}
        if result.get("dry_run"):
            return f"修复预演：计划处理 {counts.get('actions_total', 0)} 项"
        return (f"修复完成：重建网页 {counts.get('pages_rebuilt', 0)} 个，"
                f"索引 {counts.get('search_rebuilt', 0)} 次，清理暂存 {counts.get('staging_removed', 0)} 项")
    if operation == "rebuild-page":
        chats = result.get("chats") or []
        return f"网页重建完成：{len(chats)} 个会话"
    if operation == "export":
        return "导出完成"
    if operation == "first-export":
        if status == "preview":
            counts = result.get("counts") or {}
            text = (f"首次导出预览：新增 {int(counts.get('new') or 0)} 条，"
                    f"重复 {int(counts.get('duplicate') or 0)} 条，"
                    f"冲突 {int(counts.get('conflict') or 0)} 条")
            reused = sum(int(chat.get("sources_reused") or 0) for chat in result.get("chats") or [])
            if reused:
                text += f"，已导入来源 {reused} 份"
            missing = 0
            for chat in result.get("chats") or []:
                summary = ((chat.get("media") or {}).get("summary") or {}).get("by_kind") or {}
                for entry in summary.values():
                    missing += int(entry.get("missing") or 0) + int(entry.get("failed") or 0)
            if missing:
                text += f"，缺失/失败媒体 {missing} 项"
            return text
        if status == "needs_preview":
            return "来源、范围或资料库已变化，请重新预览"
        if status == "cancelled":
            return "首次导出已取消：提交前取消，未写入资料库"
        exports = result.get("exports") or []
        exported = sum(1 for item in exports if item.get("status") == "complete")
        overview = result.get("overview") or {}
        if status == "complete":
            return f"首次导出完成：{exported} 个会话已写入资料库并生成独立文件，批次总览已生成"
        if status == "partial":
            return (f"首次导出部分完成：{exported} 个会话文件已生成，"
                    f"总览状态：{overview.get('status', '未知')}；已写入内容保留")
        return "首次导出失败"
    if operation == "manual-export":
        if status == "preview":
            return f"手动选段预览：{int(result.get('message_count') or 0)} 条（部分记录，不支持增量）"
        if status == "needs_preview":
            return "输入或输出位置已变化，请重新预览"
        if status == "complete":
            return f"手动选段已导出：{int(result.get('message_count') or 0)} 条（部分记录，不支持增量）"
        if status == "partial":
            return "手动选段已导出，但总览失败；会话文件与验证报告已保留（部分记录）"
        return "手动选段导出失败"
    if operation == "overview":
        return (f"总览已重建：{int(result.get('chat_count') or 0)} 个会话，"
                f"{int(result.get('message_count') or 0)} 条消息")
    if operation == "stats":
        return "统计已刷新"
    if operation == "list":
        if "chats" in result:
            return f"已读取 {len(result.get('chats') or [])} 个会话"
        return f"发现 {len(result.get('libraries') or [])} 个资料库"
    if operation == "status":
        return "状态已刷新"
    if operation in {"category", "tag"}:
        action = result.get("action") or ""
        return f"{'分类' if operation == 'category' else '标签'}操作完成（{action}）"
    if operation == "verify":
        if status == "passed":
            return "校验通过"
        if status == "failed":
            return (f"校验未通过：问题 {len(result.get('problems') or [])} 个，"
                    f"警告 {len(result.get('warnings') or [])} 个")
        return "校验完成"
    if operation == "reindex":
        return "搜索索引已重建"
    return "完成"


def summarize_envelope(envelope: dict) -> str:
    """把信封压成一句中文状态文字（用于任务栏与提示）。"""
    if not isinstance(envelope, dict):
        return "完成"
    if envelope.get("cancelled"):
        if envelope.get("cancel_phase") == "after_commit":
            return "已提交，但已取消后续派生（网页/索引）；数据已保留，可重试派生"
        return "已取消（提交前，未写入任何数据）"
    if envelope.get("error_category") == "stale_preview" or envelope.get("status") == "needs_preview":
        return "输入或资料库已变化，请重新预览"
    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        label = envelope.get("error_label") or "操作失败"
        reason = str(error.get("reason") or "").strip()
        return f"{label}：{reason}" if reason else label
    text = describe_result(envelope.get("result") or {})
    if envelope.get("cancel_phase") == "too_late":
        text = "任务在取消生效前已完成：" + text
    return text


# ---------------------------------------------------------------------------
# 后台任务队列（单 worker → 同库单写；FIFO；进度/取消/重试）
# ---------------------------------------------------------------------------

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "cancelled_after_commit", "interrupted"})
ACTIVE_STATUSES = frozenset({"queued", "running"})

STAGE_LABELS = {
    "preview": "生成预览",
    "preview_done": "预览完成",
    "import": "写入资料库",
    "import_committed": "数据已提交",
    "import_preview": "校验输入",
    "import_done": "导入完成",
    "page": "更新固定网页",
    "media": "归档媒体",
    "retry_media": "补录媒体",
    "rebuild_page": "重建网页",
    "first_export": "首次导出",
    "first_export_import": "写入资料库",
    "first_export_export": "生成独立导出",
    "first_export_overview": "生成批次总览",
    "first_export_done": "首次导出完成",
    "manual_export": "导出手动选段",
    "manual_export_done": "手动选段导出完成",
    "overview_rebuild": "重建总览",
    "overview_rebuild_done": "总览重建完成",
}


class TaskQueue:
    """单后台线程 FIFO 任务队列。

    * 所有写任务串行执行（同库单写）；读任务也走同一队列，避免与写任务竞争。
    * ``submit`` 返回任务 ID；``wait`` / ``wait_idle`` 供测试与关闭流程等待。
    * ``cancel``：排队中直接取消（不执行）；运行中置取消事件，由 archive 的
      协作式取消钩子在安全点生效。
    * ``retry``：对失败/取消任务重新入队；提交后取消的任务默认重试派生修复
      （``repair --pages --search-index --apply``）。
    * ``on_change`` 回调在后台线程触发，桌面端只把它当作「有变化」信号，
      真正更新控件由主线程轮询完成。
    """

    def __init__(self, *, on_change=None, max_history: int = 200):
        self._cond = threading.Condition()
        self._tasks: dict[str, dict] = {}
        self._order: list[str] = []
        self._pending: collections.deque[str] = collections.deque()
        self._worker: threading.Thread | None = None
        self._stopping = False
        self._closed = False
        self._on_change = on_change
        self._counter = itertools.count(1)
        self._max_history = max(1, int(max_history))

    # -- 提交 ---------------------------------------------------------------
    def submit(self, title: str, argv, *, kind: str = "write", library: str = "",
               root: str = "", meta: dict | None = None) -> str:
        argv = [str(item) for item in argv]
        with self._cond:
            if self._closed:
                raise RuntimeError("任务队列已关闭")
            task_id = f"task_{next(self._counter):04d}"
            task = {
                "id": task_id, "title": str(title or "任务"), "argv": argv, "kind": kind,
                "library": str(library or ""), "root": str(root or ""),
                "meta": dict(meta or {}),
                "status": "queued", "progress": 0.0, "stage": "排队中",
                "summary": "", "message": "",
                "created_at": _now_iso(), "started_at": "", "finished_at": "",
                "attempts": 1, "retry_of": "",
                "cancel_requested": False, "cancel_phase": "", "committed": False,
                "exit_code": None, "error": None, "error_code": "",
                "error_category": "", "error_label": "", "operation": "",
                "result": None, "_cancel_event": threading.Event(),
            }
            self._tasks[task_id] = task
            self._order.append(task_id)
            self._pending.append(task_id)
            self._ensure_worker_locked()
            self._cond.notify_all()
            snapshot = self._public(task)
        self._emit(snapshot)
        return task_id

    def _ensure_worker_locked(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, name="archive-ops-worker", daemon=True)
            self._worker.start()

    # -- worker -------------------------------------------------------------
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._stopping:
                    self._cond.wait()
                if not self._pending and self._stopping:
                    break
                task_id = self._pending.popleft()
                task = self._tasks.get(task_id)
                if task is None or task["status"] != "queued":
                    continue
                task["status"] = "running"
                task["started_at"] = _now_iso()
                task["progress"] = 0.02
                task["stage"] = "开始执行"
                cancel_event = task["_cancel_event"]
                argv = list(task["argv"])
                snapshot = self._public(task)
            self._emit(snapshot)

            def progress(value, detail=None, _task_id=task_id):
                self._progress(_task_id, value, detail)

            try:
                envelope = run_command(argv, cancel_event=cancel_event, progress=progress)
            except Exception as exc:  # run_command 自身不应抛错；兜底保证 worker 不退出
                payload = {"status": "failed", "stage": "desktop", "error_code": "internal_error",
                           "reason": "后台任务执行失败", "hint": "查看诊断报告或重试",
                           "detail": _safe_detail(exc)}
                envelope = _error_envelope(argv, payload, 1, started=time.monotonic())
                envelope["message"] = summarize_envelope(envelope)
            self._finish(task_id, envelope)

    def _progress(self, task_id: str, value, detail=None) -> None:
        with self._cond:
            task = self._tasks.get(task_id)
            if task is None or task["status"] != "running":
                return
            try:
                number = float(value)
            except (TypeError, ValueError):
                return
            task["progress"] = max(float(task.get("progress") or 0.0), min(1.0, max(0.0, number)))
            if isinstance(detail, dict):
                stage = str(detail.get("stage") or "")
                if stage:
                    task["stage"] = STAGE_LABELS.get(stage, stage)
            snapshot = self._public(task)
        self._emit(snapshot)

    def _finish(self, task_id: str, envelope: dict) -> None:
        with self._cond:
            task = self._tasks.get(task_id)
            if task is None:
                return
            task["result"] = envelope
            task["exit_code"] = int(envelope.get("exit_code") or 0)
            task["operation"] = str(envelope.get("operation") or "")
            task["error"] = envelope.get("error")
            task["error_code"] = str(envelope.get("error_code") or "")
            task["error_category"] = str(envelope.get("error_category") or "")
            task["error_label"] = str(envelope.get("error_label") or "")
            task["cancel_phase"] = str(envelope.get("cancel_phase") or "")
            task["committed"] = bool(envelope.get("committed"))
            task["cancel_requested"] = bool(task.get("cancel_requested") or envelope.get("cancelled"))
            task["summary"] = str(envelope.get("message") or summarize_envelope(envelope))
            task["message"] = task["summary"]
            task["finished_at"] = _now_iso()
            if envelope.get("cancelled") and envelope.get("committed"):
                task["status"] = "cancelled_after_commit"
                task["stage"] = "已提交，后续派生已取消"
                task["progress"] = 1.0
            elif envelope.get("cancelled"):
                task["status"] = "cancelled"
                task["stage"] = "已取消"
            elif envelope.get("ok"):
                task["status"] = "succeeded"
                task["stage"] = "完成"
                task["progress"] = 1.0
            else:
                task["status"] = "failed"
                task["stage"] = "失败"
            self._trim_history_locked()
            self._cond.notify_all()
            snapshot = self._public(task)
        self._emit(snapshot)

    # -- 取消 / 重试 --------------------------------------------------------
    def cancel(self, task_id: str) -> bool:
        snapshot = None
        with self._cond:
            task = self._tasks.get(task_id)
            if task is None:
                return False
            if task["status"] == "queued":
                task["cancel_requested"] = True
                task["status"] = "cancelled"
                task["cancel_phase"] = "before_commit"
                task["stage"] = "已取消（排队中，未执行）"
                task["summary"] = "已取消：任务尚未执行，未写入任何数据"
                task["finished_at"] = _now_iso()
                self._cond.notify_all()
                snapshot = self._public(task)
            elif task["status"] == "running":
                task["cancel_requested"] = True
                task["stage"] = "正在取消…"
                task["_cancel_event"].set()
                snapshot = self._public(task)
            else:
                return False
        self._emit(snapshot)
        return True

    def cancel_all(self) -> int:
        with self._cond:
            ids = [tid for tid, task in self._tasks.items() if task["status"] in ACTIVE_STATUSES]
        return sum(1 for tid in ids if self.cancel(tid))

    def retry(self, task_id: str, argv=None) -> str | None:
        """把失败/取消任务重新入队；返回新任务 ID。"""
        with self._cond:
            old = self._tasks.get(task_id)
            if old is None or old["status"] not in {"failed", "cancelled", "cancelled_after_commit",
                                                     "interrupted"}:
                return None
            if argv is None:
                if old["status"] == "cancelled_after_commit":
                    new_argv = self._derivative_argv(old)
                else:
                    new_argv = list(old["argv"])
            else:
                new_argv = [str(item) for item in argv]
            title = "重试：" + old["title"]
            kind, library, root = old["kind"], old["library"], old["root"]
            attempts, retry_of = int(old["attempts"]) + 1, task_id
            meta = dict(old.get("meta") or {})
        new_id = self.submit(title, new_argv, kind=kind, library=library, root=root, meta=meta)
        with self._cond:
            task = self._tasks.get(new_id)
            if task is not None:
                task["attempts"] = attempts
                task["retry_of"] = retry_of
        return new_id

    @staticmethod
    def _derivative_argv(old: dict) -> list[str]:
        argv = ["repair"]
        if old.get("root"):
            argv += ["--root", str(old["root"])]
        if old.get("library"):
            argv += ["--library", str(old["library"])]
        argv += ["--pages", "--search-index", "--apply"]
        return argv

    # -- 查询 / 等待 --------------------------------------------------------
    def _public(self, task: dict) -> dict:
        keys = ("id", "title", "kind", "library", "root", "status", "progress", "stage",
                "summary", "message", "created_at", "started_at", "finished_at", "attempts",
                "retry_of", "cancel_requested", "cancel_phase", "committed", "exit_code",
                "error_code", "error_category", "error_label", "operation", "meta")
        return {key: copy.deepcopy(task.get(key)) for key in keys}

    def _emit(self, snapshot: dict | None) -> None:
        callback = self._on_change
        if callback is None or snapshot is None:
            return
        try:
            callback(snapshot)
        except Exception:
            pass

    def get(self, task_id: str) -> dict | None:
        with self._cond:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            public = self._public(task)
            public["argv"] = list(task["argv"])
            public["result"] = copy.deepcopy(task.get("result"))
            public["error"] = copy.deepcopy(task.get("error"))
            return public

    def snapshot(self) -> list[dict]:
        with self._cond:
            return [self._public(self._tasks[tid]) for tid in self._order if tid in self._tasks]

    def active(self) -> list[dict]:
        return [task for task in self.snapshot() if task["status"] in ACTIVE_STATUSES]

    def is_busy(self) -> bool:
        with self._cond:
            return any(task["status"] in ACTIVE_STATUSES for task in self._tasks.values())

    def wait(self, task_id: str, timeout: float | None = None) -> dict | None:
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        with self._cond:
            while True:
                task = self._tasks.get(task_id)
                if task is None:
                    return None
                if task["status"] in TERMINAL_STATUSES:
                    break
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._cond.wait(remaining)
        return self.get(task_id)

    def wait_idle(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + float(timeout)
        with self._cond:
            while True:
                busy = any(task["status"] in ACTIVE_STATUSES for task in self._tasks.values())
                if not busy:
                    return True
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)

    def clear_finished(self) -> int:
        with self._cond:
            removed = [tid for tid in self._order
                       if self._tasks.get(tid, {}).get("status") in TERMINAL_STATUSES]
            for tid in removed:
                self._tasks.pop(tid, None)
            self._order = [tid for tid in self._order if tid in self._tasks]
            return len(removed)

    def _trim_history_locked(self) -> None:
        finished = [tid for tid in self._order
                    if self._tasks.get(tid, {}).get("status") in TERMINAL_STATUSES]
        overflow = len(finished) - self._max_history
        for tid in finished[:max(0, overflow)]:
            self._tasks.pop(tid, None)
            self._order.remove(tid)

    # -- 关闭 ---------------------------------------------------------------
    def shutdown(self, *, wait: bool = True, timeout: float = 15.0,
                 cancel_running: bool = True) -> bool:
        """停止接收新任务；默认取消未完成任务并等待 worker 退出。"""
        snapshots: list[dict] = []
        with self._cond:
            self._closed = True
            self._stopping = True
            if cancel_running:
                for task in self._tasks.values():
                    if task["status"] == "queued":
                        task["cancel_requested"] = True
                        task["status"] = "cancelled"
                        task["cancel_phase"] = "before_commit"
                        task["stage"] = "已取消（退出时未执行）"
                        task["summary"] = "已取消：程序退出，任务未执行"
                        task["finished_at"] = _now_iso()
                        snapshots.append(self._public(task))
                    elif task["status"] == "running":
                        task["cancel_requested"] = True
                        task["stage"] = "正在取消…"
                        task["_cancel_event"].set()
                        snapshots.append(self._public(task))
            self._cond.notify_all()
            worker = self._worker
        for snapshot in snapshots:
            self._emit(snapshot)
        if wait and worker is not None and worker is not threading.current_thread():
            worker.join(timeout=float(timeout))
        return not (worker is not None and worker.is_alive())

    @property
    def closed(self) -> bool:
        return self._closed


# ---------------------------------------------------------------------------
# 只读辅助：资料库发现、媒体列表
# ---------------------------------------------------------------------------

def discover_libraries(root) -> list[dict]:
    """列出根目录下的资料库（只读；不抛错）。"""
    try:
        return schema.discover_libraries(Path(root).expanduser())
    except Exception:
        return []


def list_media(root, library=None, *, chat: str | None = None, kind: str | None = None,
               status: str | None = None, query: str = "", limit: int = 500) -> dict:
    """只读媒体列表（桌面「媒体」页）。返回 ``{ok, items, total, error...}``。"""
    started = time.monotonic()
    try:
        lib_dir, info = schema.resolve_library(Path(root).expanduser(), library)
        con = schema.open_library_readonly(lib_dir)
        try:
            import archive_search as search
            import archive_state as state
            import media_archive
            chats = [state.resolve_chat(con, chat)] if chat else state.list_chats(con)
            archive = media_archive.MediaArchive(lib_dir, con=con, commit=False)
            records: list[dict] = []
            for item in chats:
                records.extend(archive.records(item["id"]))
            keyword = (query or "").strip().casefold()
            items: list[dict] = []
            for record in records:
                archive_status = record.get("archive_status") or ""
                playback_status = record.get("playback_status") or ""
                if kind and record.get("kind") != kind:
                    continue
                if status and status not in {archive_status, playback_status}:
                    continue
                name = record.get("original_name") or ""
                if keyword and keyword not in name.casefold():
                    continue
                timestamp = int(record.get("timestamp") or 0)
                items.append({
                    "id": int(record["id"]), "message_id": int(record["message_id"]),
                    "chat_id": record.get("chat_key") or "", "chat": record.get("chat_name") or "",
                    "time": schema.iso_ts(timestamp), "timestamp": timestamp,
                    "sender": record.get("display_sender") or record.get("sender") or "未记录",
                    "kind": record.get("kind") or "", "original_name": name,
                    "archive_status": archive_status, "reason": record.get("reason") or "",
                    "bytes": int(record.get("bytes") or 0),
                    "duration_ms": record.get("duration_ms"),
                    "container": record.get("container") or "",
                    "playback_status": playback_status,
                    "playback_reason": record.get("playback_reason") or "",
                    "focus": search.focus_for_message(
                        con, record.get("chat_db_id"), int(record["message_id"]),
                        record.get("message_server_id"), timestamp),
                })
            items.sort(key=lambda item: (item["timestamp"], item["id"]), reverse=True)
            total = len(items)
            return {"ok": True, "status": "ok", "operation": "media", "library_id": info["library_id"],
                    "items": items[:max(1, int(limit))], "total": total,
                    "truncated": total > int(limit), "error": None,
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}
        finally:
            con.close()
    except Exception as exc:
        payload, code = archive._error_payload(exc)
        info = classify_error(str(payload.get("error_code") or ""), status=str(payload.get("status") or ""))
        return {"ok": False, "status": "failed", "operation": "media", "library_id": "",
                "items": [], "total": 0, "truncated": False, "error": payload,
                "error_code": payload.get("error_code", ""), "error_category": info["category"],
                "error_label": info["label"],
                "elapsed_ms": int((time.monotonic() - started) * 1000)}


# ---------------------------------------------------------------------------
# 合成演示数据（不含任何真实微信内容）
# ---------------------------------------------------------------------------

def _demo_png(width: int = 120, height: int = 80) -> bytes:
    """生成一张小的渐变 PNG（纯合成）。"""
    rows = []
    for y in range(height):
        row = bytearray([0])
        for x in range(width):
            row += bytes((40 + x * 2 % 180, 120 + y % 100, 150 + (x + y) % 80))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _demo_wav(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """生成一段 440Hz 合成提示音 WAV（纯合成）。"""
    import math
    frames = int(seconds * rate)
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(rate)
            writer.writeframes(b"".join(
                struct.pack("<h", int(6000 * math.sin(2 * math.pi * 440 * i / rate)))
                for i in range(frames)))
        return buffer.getvalue()


def _demo_pdf() -> bytes:
    """生成一个最小可识别的合成 PDF 附件（非真实文档）。"""
    body = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%% synthetic demo attachment\n"
    return body + b"0" * max(0, 2048 - len(body)) + b"\n%%EOF\n"


def create_synthetic_demo(folder, *, with_media: bool = True, chat_name: str = "合成演示群",
                          username: str = "demo_group@chatroom") -> dict:
    """在 ``folder`` 生成一份完全合成的导出（JSON + 验证报告 + 图片 + 可选媒体）。

    ``with_media=False`` 时 JSON 仍声明语音/文件媒体，但不写出媒体文件，用于
    演示「媒体缺失 → 补录」流程；随后用 ``with_media=True`` 在另一个目录生成
    同一份 JSON 与媒体文件，即可通过 ``retry-media`` 补录。

    返回 ``{folder, json_file, report_file, message_count, media_files, with_media}``。
    """
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    media_dir = folder / "媒体"
    images_dir = folder / "images"
    if with_media:
        media_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    base = int(datetime(2026, 12, 18, 9, 0, tzinfo=timezone(timedelta(hours=8))).timestamp())
    png = _demo_png()
    png_sha = hashlib.sha256(png).hexdigest()
    png_relative = f"images/0001_{png_sha[:12]}.png"
    (folder / png_relative).write_bytes(png)

    wav = _demo_wav()
    wav_sha = hashlib.sha256(wav).hexdigest()
    wav_relative = "媒体/语音_01.wav"
    pdf = _demo_pdf()
    pdf_sha = hashlib.sha256(pdf).hexdigest()
    pdf_relative = "媒体/会议纪要 2026.pdf"
    if with_media:
        (folder / wav_relative).write_bytes(wav)
        (folder / pdf_relative).write_bytes(pdf)

    def stamp(index: int) -> str:
        return datetime.fromtimestamp(base + index * 60, timezone(timedelta(hours=8))).isoformat()

    messages = [
        {"id": 1, "chat_username": username, "server_id": "9101", "local_id": "1",
         "source_database": "message_0.db", "timestamp": base, "time": stamp(0),
         "local_type": "1", "type": "文本", "sender": "小林", "display_sender": "小林",
         "sender_username": "wxid_demo_lin", "sender_role": "contact",
         "content": "大家好，这是合成演示数据，不包含任何真实微信内容。"},
        {"id": 2, "chat_username": username, "server_id": "9102", "local_id": "2",
         "source_database": "message_0.db", "timestamp": base + 60, "time": stamp(1),
         "local_type": "1", "type": "文本", "sender": "阿青", "display_sender": "阿青",
         "sender_username": "wxid_demo_qing", "sender_role": "contact",
         "content": "本周五前确认合同条款，负责人：小林。"},
        {"id": 3, "chat_username": username, "server_id": "9103", "local_id": "3",
         "source_database": "message_0.db", "timestamp": base + 120, "time": stamp(2),
         "local_type": "3", "type": "图片", "sender": "小林", "display_sender": "小林",
         "sender_username": "wxid_demo_lin", "sender_role": "contact",
         "content": f"[图片(原图): {png_relative}]", "media_exported": True,
         "image_export": {"status": "exported", "variant": "original",
                          "relative_path": png_relative, "bytes": len(png),
                          "sha256": png_sha, "deduplicated": False}},
        {"id": 4, "chat_username": username, "server_id": "9104", "local_id": "4",
         "source_database": "message_0.db", "timestamp": base + 180, "time": stamp(3),
         "local_type": "34", "type": "语音", "sender": "阿青", "display_sender": "阿青",
         "sender_username": "wxid_demo_qing", "sender_role": "contact",
         "content": "[语音] 合成语音 1 秒（演示）"},
        {"id": 5, "chat_username": username, "server_id": "9105", "local_id": "5",
         "source_database": "message_0.db", "timestamp": base + 240, "time": stamp(4),
         "local_type": "49", "type": "文件", "sender": "小林", "display_sender": "小林",
         "sender_username": "wxid_demo_lin", "sender_role": "contact",
         "content": "<msg><appmsg><title>会议纪要 2026.pdf</title><type>6</type>"
                    "<fileext>pdf</fileext></appmsg></msg>",
         "app_message": {"kind": "file", "title": "会议纪要 2026.pdf"}},
        {"id": 6, "chat_username": username, "server_id": "9106", "local_id": "6",
         "source_database": "message_0.db", "timestamp": base + 300, "time": stamp(5),
         "local_type": "1", "type": "文本", "sender": "阿青", "display_sender": "阿青",
         "sender_username": "wxid_demo_qing", "sender_role": "contact",
         "content": "明天下午三点同步进度，记得带上会议纪要。"},
    ]
    media = [
        {"kind": "voice", "slot": 0,
         "message_ref": {"chat_username": username, "server_id": "9104"},
         "original_name": "语音_01.wav", "relative_path": wav_relative,
         "bytes": len(wav), "sha256": wav_sha, "duration_ms": 1000},
        {"kind": "file", "slot": 0,
         "message_ref": {"chat_username": username, "server_id": "9105"},
         "original_name": "会议纪要 2026.pdf", "relative_path": pdf_relative,
         "bytes": len(pdf), "sha256": pdf_sha},
    ]
    metadata = {
        "chat": chat_name, "chat_username": username, "chat_type": "group",
        "range_start_inclusive": stamp(0), "range_end_exclusive": stamp(6),
        "message_count": len(messages), "forwarded_message_count": 0,
        "media_summary": {"images_requested": True},
    }
    data = {"metadata": metadata, "messages": messages, "media": media}
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    json_path = folder / "聊天记录.json"
    json_path.write_bytes(raw)
    report = {"status": "passed", "json_sha256": hashlib.sha256(raw).hexdigest(),
              "json_bytes": len(raw), "message_count": len(messages)}
    report_path = folder / "验证报告.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return {"folder": str(folder), "json_file": str(json_path), "report_file": str(report_path),
            "message_count": len(messages), "media_files": 2 if with_media else 0,
            "with_media": bool(with_media), "chat_name": chat_name}


# ---------------------------------------------------------------------------
# 诊断报告（默认脱敏：无正文、会话名、文件名、个人路径、令牌）
# ---------------------------------------------------------------------------

def build_diagnostics(root, library=None, *, deep: bool = False) -> dict:
    """生成脱敏诊断报告文本。返回 ``{ok, text, generated_at, library_id}``。"""
    generated = _now_iso()
    lines: list[str] = ["微信聊天导出工具 · 诊断报告", f"生成时间：{generated}", ""]
    try:
        env = check_env.check()
        lines += [
            "【运行环境】",
            f"程序版本：{env.get('skill_version', '')}；资料库格式：{schema.FORMAT_VERSION}",
            f"Python：{env.get('python', '')}；平台：{env.get('platform', '')}",
            f"FTS5：{env.get('fts5')}；trigram：{env.get('fts5_trigram')}；搜索模式：{env.get('search_mode', '')}",
            f"离线归档就绪：{env.get('archive_offline_ready')}；缺失文件：{len(env.get('missing_files') or [])}；"
            f"缺失模块：{len(env.get('missing_modules') or [])}",
        ]
        hints = env.get("hints") or []
        if hints:
            lines.append("环境提示：" + "；".join(str(item) for item in hints))
    except Exception as exc:
        lines.append(f"运行环境检查失败：{_safe_detail(exc)}")
    lines.append("")

    root_path = Path(root).expanduser() if root else schema.DEFAULT_LIBRARIES
    libraries = discover_libraries(root_path)
    lines += ["【资料库】", f"根目录：<资料库根目录>；发现资料库：{len(libraries)} 个"]
    lib_dir = None
    info = None
    try:
        if library:
            lib_dir, info = schema.resolve_library(root_path, library)
        elif len(libraries) == 1:
            lib_dir, info = schema.resolve_library(root_path, None)
    except Exception as exc:
        payload, _ = archive._error_payload(exc)
        lines.append(f"资料库选择：{payload.get('error_code', 'unknown')}（{payload.get('reason', '')}）")
    if lib_dir is not None and info is not None:
        lines += [
            f"资料库 ID：{info.get('library_id', '')}；格式版本：{info.get('format_version', '')}；"
            f"账号状态：{info.get('account_status', '')}",
            "资料库目录：<资料库目录>",
        ]
        stats_env = run_command(["stats", "--root", str(root_path), "--library", str(lib_dir)])
        if stats_env.get("ok"):
            overview = (stats_env.get("result") or {}).get("overview") or {}
            lines += [
                "【概览】",
                f"会话：{overview.get('chat_count', 0)}（群聊 {overview.get('group_count', 0)}，"
                f"私聊 {overview.get('private_count', 0)}）；消息：{overview.get('message_count', 0)}",
                f"图片：总 {overview.get('image_total', 0)}，可用 {overview.get('image_available', 0)}，"
                f"缺失 {overview.get('image_missing', 0)}，失败 {overview.get('image_failed', 0)}",
                f"媒体：总 {overview.get('media_total', 0)}，已存 {overview.get('media_saved', 0)}，"
                f"缺失 {overview.get('media_missing', 0)}，失败 {overview.get('media_failed', 0)}，"
                f"待核对 {overview.get('media_review', 0)}",
                f"待核对冲突：{overview.get('pending_conflicts', 0)}；已知缺口：{overview.get('known_gap_count', 0)}",
                f"存储：{json.dumps(overview.get('storage') or {}, ensure_ascii=False)}",
            ]
            lines.append("")
        else:
            lines.append(f"统计失败：{stats_env.get('error_code', '')}（{stats_env.get('error_label', '')}）")
            lines.append("")
        check_env_result = run_command(["checkup", "--root", str(root_path), "--library", str(lib_dir)]
                                       + (["--deep"] if deep else []))
        check_result = check_env_result.get("result") or {}
        summary = check_result.get("summary") or {}
        lines += ["【体检】",
                  f"状态：{check_result.get('status', 'unknown')}；错误 {summary.get('errors', 0)}，"
                  f"警告 {summary.get('warnings', 0)}，提示 {summary.get('infos', 0)}，"
                  f"检查项 {summary.get('checks', 0)}"]
        for item in check_result.get("checks") or []:
            lines.append(f"- {item.get('name', '')}: {item.get('severity', '')} "
                         f"({item.get('count', 0)}) {item.get('message', '')}")
        lines.append("")
        status_env = run_command(["status", "--root", str(root_path), "--library", str(lib_dir)])
        if status_env.get("ok"):
            status_result = status_env.get("result") or {}
            index = status_result.get("search_index") or {}
            lines.append("【搜索索引】")
            lines.append(f"状态：{index.get('status', 'unknown')}；模式：{index.get('mode', '')}；"
                         f"文档：{index.get('doc_count', index.get('message_count', ''))}")
            runs = status_result.get("recent_runs") or []
            if runs:
                lines.append("【最近任务（仅状态与错误码）】")
                for run in runs[:8]:
                    lines.append(f"- {run.get('operation', '')}: {run.get('status', '')} "
                                 f"{run.get('error_code', '') or ''}".rstrip())
            lines.append("")
    lines += [
        "【隐私说明】",
        "本报告不含聊天正文、会话名称、文件名、个人路径或访问令牌；仅用于本地排错。",
        "资料库、图片、媒体、网页、索引、恢复点与备份均为本地明文，目录权限不等于加密。",
    ]
    text = "\n".join(lines) + "\n"
    return {"ok": True, "text": text, "generated_at": generated,
            "library_id": (info or {}).get("library_id", ""), "redacted": True}


def write_diagnostics(path, root, library=None, *, deep: bool = False) -> dict:
    """把脱敏诊断报告写到 ``path``（UTF-8）。"""
    report = build_diagnostics(root, library, deep=deep)
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(report["text"], encoding="utf-8")
    report["path"] = str(target)
    return report


__all__ = [
    "ERROR_CATEGORIES", "TERMINAL_STATUSES", "ACTIVE_STATUSES", "TaskQueue",
    "classify_error", "run_command", "describe_result", "summarize_envelope",
    "discover_libraries", "list_media", "create_synthetic_demo",
    "build_diagnostics", "write_diagnostics",
]
