"""v6 首次导出辅助：来源扫描、批次目录隔离、手动选段（部分记录）与总览重建。

本模块只处理本机已有可读文件或用户主动粘贴的文字，不读取微信数据库、不提取
密钥、不解密受保护数据库。手动选段始终标记为“部分记录”，不猜测时间、发言人、
媒体或消息标识，也不开放增量合并。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
import stat
import time

import archive_schema as schema
from archive_schema import ArchiveError, ensure_private_dir, iso_ts, now_iso
import export_wechat
import render_html
import render_overview

BATCH_PREFIX = "批次_"
MANUAL_PREFIX = "手动选段_"
OVERVIEW_NAME = render_overview.OVERVIEW_NAME
MAX_MANUAL_CHARS = 100_000
MAX_MANUAL_LINES = 2000
PREVIEW_TTL_SECONDS = 6 * 3600
_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


# ---------------------------------------------------------------------------
# 路径与命名
# ---------------------------------------------------------------------------

def is_link(path) -> bool:
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return bool(stat.S_ISLNK(info.st_mode)
                or (getattr(info, "st_file_attributes", 0) & _REPARSE_POINT))


def local_dir(path, label: str = "目录") -> Path:
    """只接受本地普通目录；拒绝 UNC、符号链接与联接点。"""
    raw = Path(path).expanduser()
    if str(raw).startswith("\\\\") or str(raw.drive).startswith("\\\\"):
        raise ArchiveError("first_export", "invalid_input", f"仅支持本地{label}", "请选择本机磁盘上的普通目录")
    if is_link(raw):
        raise ArchiveError("first_export", "invalid_input", f"{label}不能是链接或联接点", "请选择普通目录")
    if not raw.is_dir():
        raise ArchiveError("first_export", "input_not_found", f"找不到{label}", "确认路径存在且为目录")
    try:
        return raw.resolve(strict=True)
    except OSError as exc:
        raise ArchiveError("first_export", "invalid_input", f"{label}无法解析", "请检查路径权限") from exc


def local_target(path) -> Path:
    """输出根目录：允许尚不存在，但必须是本地路径且不是链接。"""
    raw = Path(path).expanduser()
    if str(raw).startswith("\\\\") or str(raw.drive).startswith("\\\\"):
        raise ArchiveError("first_export", "invalid_input", "仅支持本地输出目录", "请选择本机磁盘上的普通目录")
    try:
        resolved = raw.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ArchiveError("first_export", "invalid_input", "输出目录无效", "请检查路径") from exc
    if is_link(resolved):
        raise ArchiveError("first_export", "invalid_input", "输出目录不能是链接或联接点", "请选择普通目录")
    if resolved.exists() and not resolved.is_dir():
        raise ArchiveError("first_export", "invalid_input", "输出位置不是目录", "请选择目录")
    return resolved


def safe_folder_name(name, used: set[str] | None = None) -> str:
    """生成 Windows 安全的会话子目录名，并在 used 中保证不重名。"""
    raw = str(name or "").strip()
    cleaned = _INVALID_NAME.sub("_", raw).rstrip(" .")
    if not cleaned:
        cleaned = "会话"
    if cleaned.split(".", 1)[0].strip().upper() in _RESERVED_NAMES:
        cleaned = "_" + cleaned
    cleaned = cleaned[:60].rstrip(" .") or "会话"
    if used is None:
        return cleaned
    base = cleaned
    index = 2
    while cleaned.casefold() in used:
        suffix = f"_{index}"
        cleaned = base[:60 - len(suffix)].rstrip(" .") + suffix
        index += 1
    used.add(cleaned.casefold())
    return cleaned


def batch_dir_name(prefix: str = BATCH_PREFIX) -> str:
    return prefix + time.strftime("%Y%m%d-%H%M%S") + "_" + secrets.token_hex(3)


def unique_batch_dir(output_root: Path, prefix: str = BATCH_PREFIX) -> Path:
    for _ in range(20):
        candidate = output_root / batch_dir_name(prefix)
        if not candidate.exists():
            return candidate
    raise ArchiveError("first_export", "output_exists", "无法分配新的批次输出目录", "请稍后重试")


def free_space(output_root: Path) -> int:
    current = Path(output_root)
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    try:
        return int(shutil.disk_usage(current).free)
    except OSError:
        return 0


# ---------------------------------------------------------------------------
# 已有导出目录扫描
# ---------------------------------------------------------------------------

def _valid_server_id(value) -> bool:
    if value is None or isinstance(value, bool):
        return False
    raw = str(value).strip()
    return raw.isdigit() and int(raw) > 0


def _message_has_reliable_id(item: dict) -> bool:
    if _valid_server_id(item.get("server_id")):
        return True
    source = str(item.get("source_database") or "").strip()
    local = str(item.get("local_id") or "").strip()
    return bool(source and local)


def _completeness(pkg) -> str:
    report = pkg.report if isinstance(getattr(pkg, "report", None), dict) else None
    if report and report.get("completeness") in {"complete", "partial", "empty"}:
        return report["completeness"]
    meta = pkg.metadata if isinstance(pkg.metadata, dict) else {}
    if meta.get("completeness") in {"complete", "partial", "empty"}:
        return meta["completeness"]
    if not pkg.messages:
        return "empty"
    return "unknown"


def _media_counts(pkg) -> dict:
    try:
        import media_manifest
        matrix = media_manifest.match_media(pkg.messages, pkg.media_candidates, hash_files=False)
        summary = matrix.get("summary") or {}
    except Exception:
        summary = {}
    missing = int(summary.get("missing") or 0) + int(summary.get("missing_source") or 0)
    failed = int(summary.get("digest_mismatch") or 0)
    review = sum(int(summary.get(key) or 0) for key in (
        "conflict", "kind_mismatch", "missing_message", "message_ambiguous", "unverified_reference"))
    image_missing = sum(1 for warning in (pkg.warnings or [])
                        if isinstance(warning, dict) and warning.get("code") == "image_file_missing")
    return {"missing": missing, "failed": failed, "review": review,
            "image_missing": image_missing, "summary": summary}


def estimate_package_bytes(pkg) -> int:
    """估算写入资料库与独立导出所需的字节数（含少量网页/索引余量）。"""
    total = pkg.json_path.stat().st_size if pkg.json_path.is_file() else 0
    total += sum(int(meta.get("bytes") or 0) for meta in (pkg.image_files or {}).values())
    for candidate in pkg.media_candidates or []:
        source = candidate.get("source_path")
        if source:
            try:
                total += Path(source).stat().st_size
            except OSError:
                pass
    return int(total) + 64 * 1024


def _chat_summary(folder: Path, pkg) -> dict:
    media = _media_counts(pkg)
    no_id = sum(1 for item in pkg.messages if not _message_has_reliable_id(item))
    warnings = list(pkg.warnings or []) + list(pkg.media_warnings or [])
    return {
        "folder": folder.name,
        "path": str(folder),
        "chat": pkg.chat_name,
        "chat_username": pkg.chat_username,
        "chat_type": pkg.chat_type,
        "message_count": len(pkg.messages),
        "range_start": iso_ts(pkg.range_start),
        "range_end": iso_ts(pkg.range_end),
        "verification": pkg.verification,
        "has_report": bool(pkg.report),
        "completeness": _completeness(pkg),
        "images_requested": bool(pkg.images_requested),
        "image_files_found": len(pkg.image_files or {}),
        "image_missing": media["image_missing"],
        "media_declared": bool(pkg.media_declared),
        "media_candidates": len(pkg.media_candidates or []),
        "media_missing": media["missing"],
        "media_failed": media["failed"],
        "media_review": media["review"],
        "missing_media": media["missing"] + media["failed"] + media["image_missing"],
        "no_reliable_id_count": no_id,
        "incremental": bool(pkg.messages) and no_id == 0,
        "warnings": warnings,
        "estimated_bytes": estimate_package_bytes(pkg),
        "duplicate_name": False,
    }


def scan_source(source) -> dict:
    """扫描已有导出目录：单个会话目录或包含多个会话子目录的根目录。"""
    root = local_dir(source, "来源目录")
    if (root / "聊天记录.json").is_file():
        folders = [root]
    else:
        folders = []
        for child in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
            if is_link(child) or not child.is_dir():
                continue
            if not (child / "聊天记录.json").is_file():
                continue
            folders.append(child)
    import archive as arc  # 延迟导入，避免与 archive.py 循环依赖
    chats: list[dict] = []
    skipped: list[dict] = []
    for folder in folders:
        try:
            pkg = arc.load_import_input(folder)
        except Exception as exc:  # 单个损坏目录跳过并提示，不阻断其他会话
            skipped.append({"folder": folder.name,
                            "error_code": getattr(exc, "error_code", "invalid_input"),
                            "reason": str(getattr(exc, "reason", "") or exc)[:200]})
            continue
        chats.append(_chat_summary(folder, pkg))
    counts: dict[str, int] = {}
    for item in chats:
        key = item["chat"].casefold()
        counts[key] = counts.get(key, 0) + 1
    for item in chats:
        item["duplicate_name"] = counts[item["chat"].casefold()] > 1
    return {"source": str(root), "chats": chats, "skipped": skipped}


# ---------------------------------------------------------------------------
# 预览记录（仓库外/资料库根 staging 下的短时元数据，不含正文）
# ---------------------------------------------------------------------------

def _preview_dir(state_dir) -> Path:
    folder = Path(state_dir)
    ensure_private_dir(folder)
    return folder


def store_preview(state_dir, record: dict) -> str:
    folder = _preview_dir(state_dir)
    preview_id = record.get("preview_id") or ("prev_" + secrets.token_hex(8))
    record = {**record, "preview_id": preview_id, "created_at": time.time()}
    target = folder / (preview_id + ".json")
    temp = folder / (preview_id + ".tmp")
    temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    temp.replace(target)
    return preview_id


def load_preview(state_dir, preview_id: str) -> dict | None:
    if not isinstance(preview_id, str) or not re.fullmatch(r"(?:prev|mprev)_[0-9a-f]{16}", preview_id):
        return None
    path = Path(state_dir) / (preview_id + ".json")
    try:
        if is_link(path):
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    created = record.get("created_at")
    if not isinstance(created, (int, float)) or time.time() - created > PREVIEW_TTL_SECONDS:
        return None
    return record


def remove_preview(state_dir, preview_id: str) -> None:
    if isinstance(preview_id, str) and re.fullmatch(r"(?:prev|mprev)_[0-9a-f]{16}", preview_id):
        try:
            (Path(state_dir) / (preview_id + ".json")).unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 手动选段（始终为部分记录，不写入资料库、不支持增量）
# ---------------------------------------------------------------------------

def validate_chat_name(value) -> str:
    name = str(value or "").strip()
    if not name or name.startswith("-") or len(name) > 80 or not name.isprintable():
        raise ArchiveError("manual_export", "invalid_name", "会话名称需为 1–80 个可见字符，不能以 - 开头", "填写一个便于识别的名称")
    return name


def parse_manual_text(text: str) -> list[str]:
    if not isinstance(text, str):
        raise ArchiveError("manual_export", "invalid_input", "粘贴内容必须是文字", "请粘贴要导出的文字")
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > MAX_MANUAL_CHARS:
        raise ArchiveError("manual_export", "input_too_long",
                           f"粘贴文字超过 {MAX_MANUAL_CHARS} 个字符，请缩小范围",
                           "分多次导出，或先整理为更短的选段")
    lines = [line.strip() for line in normalized.split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        raise ArchiveError("manual_export", "empty_input", "没有可导出的文字", "请粘贴至少一行文字")
    if len(lines) > MAX_MANUAL_LINES:
        raise ArchiveError("manual_export", "input_too_long",
                           f"粘贴内容超过 {MAX_MANUAL_LINES} 行，请缩小范围",
                           "分多次导出，或先整理为更短的选段")
    return lines


def manual_chat_username(chat: str) -> str:
    digest = hashlib.sha256(chat.encode("utf-8")).hexdigest()[:12]
    return "manual_" + digest


def build_manual_data(chat: str, lines: list[str]) -> dict:
    """把用户主动粘贴的选段转成最小导出结构。

    不猜测时间、发言人、媒体或消息标识：所有消息的 time 为空、time_unknown 为真、
    sender 为空、server_id/local_id 均不设置。每条非空行作为一条文本消息。
    """
    username = manual_chat_username(chat)
    messages = []
    for index, line in enumerate(lines, 1):
        messages.append({
            "id": index,
            "chat_username": username,
            "timestamp": 0,
            "time": "",
            "time_unknown": True,
            "local_type": "1",
            "type": "文本",
            "sender": "",
            "display_sender": "",
            "sender_username": "",
            "sender_role": "",
            "content": line,
        })
    media = export_wechat.media_summary(messages, False)
    metadata = {
        "chat": chat,
        "chat_username": username,
        "chat_type": "private",
        "source": "manual",
        "manual_record": True,
        "completeness": "partial",
        "wechat_version": None,
        "timezone": "Asia/Shanghai",
        "range_start_inclusive": "",
        "range_end_exclusive": "",
        "message_count": len(messages),
        "forwarded_message_count": 0,
        "unresolved_sender_count": len(messages),
        "unresolved_reference_count": 0,
        "media_summary": media,
        "scope_note": "用户主动粘贴/导入的选段，仅为部分记录；时间、发言人、媒体和消息标识未记录，未作猜测；不支持增量合并。",
    }
    return {"metadata": metadata, "messages": messages}


def preview_manual(text: str, chat, output_root, state_dir) -> dict:
    name = validate_chat_name(chat)
    lines = parse_manual_text(text)
    data = build_manual_data(name, lines)
    root = local_target(output_root)
    planned = unique_batch_dir(root, MANUAL_PREFIX)
    encoded = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    estimated = len(encoded) * 2 + 64 * 1024
    free = free_space(root)
    preview_id = "mprev_" + secrets.token_hex(8)
    record = {
        "preview_id": preview_id, "kind": "manual",
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "chat": name, "message_count": len(lines),
        "output_root": str(root), "output_dir": str(planned),
    }
    store_preview(state_dir, record)
    return {
        "status": "preview", "operation": "manual-export", "preview_id": preview_id,
        "partial_record": True, "incremental": False,
        "chat": name, "chat_username": data["metadata"]["chat_username"],
        "message_count": len(lines),
        "output_dir": str(planned), "output_root": str(root),
        "free_bytes": free, "estimated_bytes": estimated,
        "space_ok": free > estimated + 16 * 1024 * 1024,
        "overview_chats": [{"folder": safe_folder_name(name), "chat": name, "message_count": len(lines)}],
        "missing": {
            "time_unknown": len(lines), "sender_unknown": len(lines),
            "media_not_included": True, "reliable_message_id": False,
        },
        "warnings": [
            "手动粘贴/导入的选段始终是部分记录；时间、发言人、媒体和消息标识未记录，未作猜测。",
            "没有可靠消息标识，不开放增量合并；重复导入请人工核对。",
            "导出文件为本地明文；复制或分享时请自行确认内容范围。",
        ],
        "notice": "确认后只写入新的独立批次目录，不写入资料库。",
    }


def apply_manual(text_file, chat, output_root, state_dir, preview_id) -> dict:
    record = load_preview(state_dir, preview_id)
    if record is None or record.get("kind") != "manual":
        raise ArchiveError("manual_export", "needs_preview", "预览已失效，请重新预览", "重新生成预览后再确认", exit_code=2)
    text_path = Path(text_file)
    if is_link(text_path) or not text_path.is_file():
        raise ArchiveError("manual_export", "invalid_input", "找不到待导出的文字", "请重新粘贴并预览")
    try:
        text = text_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ArchiveError("manual_export", "invalid_input", "待导出的文字无法读取", "请重新粘贴并预览") from exc
    name = validate_chat_name(chat)
    if (record.get("chat") != name
            or record.get("text_sha256") != hashlib.sha256(text.encode("utf-8")).hexdigest()
            or record.get("output_root") != str(local_target(output_root))):
        raise ArchiveError("manual_export", "needs_preview", "输入或输出位置已变化，请重新预览", "重新生成预览后再确认", exit_code=2)
    lines = parse_manual_text(text)
    if len(lines) != record.get("message_count"):
        raise ArchiveError("manual_export", "needs_preview", "输入内容已变化，请重新预览", "重新生成预览后再确认", exit_code=2)
    output_dir = Path(record["output_dir"])
    if output_dir.exists():
        raise ArchiveError("manual_export", "output_exists", "输出目录已存在，请重新预览", "重新预览会分配新的批次目录")
    data = build_manual_data(name, lines)
    ensure_private_dir(output_dir)
    folder = output_dir / safe_folder_name(name)
    try:
        txt_path, json_path = export_wechat.write_exports(
            folder, data["metadata"], data["messages"], images_requested=False)
        html_path = render_html.write_html_export(json_path)
        report = export_wechat.validate_exports(txt_path, json_path, html_path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ArchiveError("manual_export", "export_failed", "手动选段导出失败", "检查输出目录权限或可用空间") from exc
    overview = {"status": "skipped", "reason": "no_chats"}
    try:
        built = render_overview.build_overview(output_dir)
        overview = {"status": "complete", "file": built["overview_file"],
                    "chat_count": built["chat_count"], "message_count": built["message_count"],
                    "html_sha256": built["html_sha256"], "skipped": built.get("skipped", [])}
    except Exception as exc:
        overview = {"status": "failed", "error_code": "overview_failed",
                    "reason": str(getattr(exc, "reason", "") or exc)[:200],
                    "hint": "会话文件与验证报告已保留；可只重建总览，无需重读来源"}
    remove_preview(state_dir, preview_id)
    return {
        "status": "complete" if overview["status"] == "complete" else "partial",
        "operation": "manual-export", "partial_record": True, "incremental": False,
        "write_status": "committed",
        "chat": name, "chat_username": data["metadata"]["chat_username"],
        "message_count": len(lines),
        "output_dir": str(output_dir),
        "exports": [{
            "chat": name, "folder": folder.name, "status": "complete",
            "files": {"txt": str(txt_path), "json": str(json_path),
                      "html": str(html_path), "report": str(folder / "验证报告.json")},
            "message_count": len(lines),
        }],
        "validation": {"status": report.get("status"), "completeness": report.get("completeness"),
                       "file": str(folder / "验证报告.json")},
        "overview": overview,
        "overview_chats": [{"folder": folder.name, "chat": name, "message_count": len(lines)}],
        "warnings": [
            "部分记录：时间、发言人、媒体和消息标识未记录，未作猜测；不支持增量合并。",
            "导出文件为本地明文；复制或分享时请带上整个批次目录并自行确认内容范围。",
        ],
        "message": "手动选段已导出（部分记录，不支持增量）",
    }


def rebuild_overview(directory) -> dict:
    folder = local_dir(directory, "批次导出目录")
    try:
        built = render_overview.build_overview(folder)
    except render_overview.NoExportsError as exc:
        raise ArchiveError("overview", "no_exports", str(exc), "确认批次目录中包含会话导出") from exc
    except (render_overview.OverviewError, OSError, ValueError, RuntimeError) as exc:
        raise ArchiveError("overview", "overview_failed", "总览网页写入失败",
                           "关闭占用 全部聊天.html 的窗口后重试") from exc
    return {"status": "complete", "operation": "overview", **built}
