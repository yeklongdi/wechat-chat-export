"""把导出根目录中的全部会话导出合并为一个可离线查看的总览网页。"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import html as html_lib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import quote

from export_paths import resource_file, safe_path
import render_html as viewer

OVERVIEW_NAME = "全部聊天.html"
TEMPLATE = resource_file("overview.html")
DATA_TAG = '<script id="overview-data" type="application/json">'
CSP = viewer.CSP
SCRIPT_ESCAPES = viewer.SCRIPT_ESCAPES
SHANGHAI = viewer.SHANGHAI


class OverviewError(ValueError):
    """总览网页无法生成时给用户的简洁错误。"""


class NoExportsError(OverviewError):
    """导出根目录中没有可读的会话导出。"""


def _reparse_point(path: Path) -> bool:
    """拒绝符号链接和 Windows 联接点，避免把导出目录外的文件写入网页。"""
    try:
        info = path.lstat()
    except OSError:
        return True
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _prefix_assets(row: dict, prefix: str) -> dict:
    """把相对于会话目录的资源路径改为相对于导出根目录。"""
    if "relative_path" in row:
        row["relative_path"] = prefix + "/" + row["relative_path"]
    for media in row.get("media", []):
        for key in ("download_path", "playback_path"):
            if media.get(key):
                media[key] = prefix + "/" + media[key]
    return row


def _range_label(meta: dict, rows: list[dict]) -> str:
    bounds = [viewer._text(meta.get("range_start_inclusive")),
              viewer._text(meta.get("range_end_exclusive"))]
    if not all(bounds) and rows:
        bounds = [rows[0].get("time", ""), rows[-1].get("time", "")]
    return " 至 ".join(t.replace("T", " ").removesuffix("+08:00") for t in bounds if t)


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _validation_state(report, count: int) -> str:
    if not isinstance(report, dict):
        return "missing"
    if report.get("status") != "passed":
        return "failed"
    if report.get("message_count") != count:
        return "mismatch"
    return "passed"


def _completeness(meta: dict, report, rows: list[dict]) -> str:
    if not rows:
        return "empty"
    if isinstance(report, dict) and report.get("status") == "passed":
        value = report.get("completeness")
        if value in {"complete", "partial"} and report.get("message_count") == len(rows):
            return value
    value = meta.get("completeness")
    if value in {"complete", "partial"}:
        return value
    media = meta.get("media_summary") if isinstance(meta.get("media_summary"), dict) else {}
    if (_count(meta.get("unresolved_sender_count")) or _count(meta.get("unresolved_reference_count"))
            or _count(media.get("images_missing")) or _count(media.get("images_failed"))):
        return "partial"
    return "unknown"


def _read_report(root: Path, path: Path):
    if not path.is_file() or _reparse_point(path) or not safe_path(root, path):
        return None
    try:
        report = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _load_chat(root: Path, folder: Path) -> dict:
    json_path = folder / "聊天记录.json"
    if not json_path.is_file() or _reparse_point(json_path) or not safe_path(root, json_path):
        raise ValueError("聊天记录.json 不可读")
    raw = json.loads(json_path.read_bytes().decode("utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("聊天记录格式错误")
    meta = viewer._object(raw.get("metadata"))
    items = viewer._messages(raw.get("messages"))
    prefix = quote(folder.name, safe="")
    authors: dict = {}
    rows = [_prefix_assets(viewer._project(item, folder, authors), prefix) for item in items]
    report = _read_report(root, folder / "验证报告.json")
    validation = _validation_state(report, len(rows))
    completeness = _completeness(meta, report, rows)
    image_rows = [row for row in rows if row.get("kind") == "image"]
    available = sum(1 for row in image_rows if "relative_path" in row)
    missing = sum(1 for row in image_rows if row.get("archive_missing"))
    media = meta.get("media_summary") if isinstance(meta.get("media_summary"), dict) else {}
    archive = meta.get("archive") if isinstance(meta.get("archive"), dict) else {}
    archive_media = meta.get("media_archive") if isinstance(meta.get("media_archive"), dict) else {}
    stats = {
        "messages": len(rows),
        "images_total": len(image_rows),
        "images_available": available,
        "images_missing": missing,
        "other_media": _count(media.get("other_media_not_exported")),
        "media_missing": _count(archive_media.get("media_missing")) + _count(archive_media.get("media_failed")),
        "unresolved_senders": _count(meta.get("unresolved_sender_count")),
        "unresolved_references": _count(meta.get("unresolved_reference_count")),
        "pending_conflicts": _count(archive.get("pending_conflicts")),
    }
    return {
        "key": folder.name,
        "title": viewer._text(meta.get("chat")) or folder.name,
        "group": meta.get("chat_type") == "group",
        "summary": viewer._overview(meta, rows),
        "range": _range_label(meta, rows),
        "validation": validation,
        "completeness": completeness,
        "stats": stats,
        "messages": rows,
    }


def _require_str_field(obj: dict, key: str, *, default: str | None = None) -> None:
    if key not in obj or obj[key] is None:
        if default is not None:
            obj[key] = default
        return
    if not isinstance(obj[key], str):
        raise ValueError(f"消息字段 {key} 必须为字符串")


def _sanitize_html_row(row: dict, folder: Path, prefix: str) -> dict:
    """复核从单会话 HTML 提取的消息字段类型与资源路径，拒绝畸形记录并加上目录前缀。"""
    viewer._object(row)
    cleaned = dict(row)
    _require_str_field(cleaned, "time", default="")
    for key in ("kind", "type", "sender", "display_sender", "content", "server_id",
                "description", "source", "url"):
        _require_str_field(cleaned, key)
    if "mine" in cleaned and not isinstance(cleaned["mine"], bool):
        raise ValueError("消息字段 mine 必须为布尔值")
    if "reference" in cleaned and cleaned["reference"] is not None:
        ref = viewer._object(cleaned["reference"])
        for key in ("display_sender", "sender", "content", "svrid"):
            _require_str_field(ref, key)
    if "forwarded_messages" in cleaned and cleaned["forwarded_messages"] is not None:
        forwarded = viewer._messages(cleaned["forwarded_messages"])
        for entry in forwarded:
            viewer._object(entry)
            _require_str_field(entry, "time")
            for key in ("type", "sender", "display_sender", "content"):
                _require_str_field(entry, key)
    rel = cleaned.get("relative_path")
    if rel is not None:
        if isinstance(rel, str) and viewer._available(rel, folder):
            cleaned["relative_path"] = prefix + "/" + rel
        else:
            cleaned.pop("relative_path", None)
            if cleaned.get("kind") == "image":
                cleaned["content"] = "[图片(本地缺失)]"
                cleaned["archive_missing"] = True
    if "media" in cleaned and cleaned["media"] is not None:
        raw_media = cleaned["media"]
        if not isinstance(raw_media, list):
            raise ValueError("消息字段 media 必须为列表")
        safe_media = []
        for entry in raw_media:
            if not isinstance(entry, dict):
                raise ValueError("媒体条目格式错误")
            item = dict(entry)
            for key in ("download_path", "playback_path"):
                val = item.get(key)
                if val:
                    if isinstance(val, str) and viewer._media_available(val, folder):
                        item[key] = prefix + "/" + val
                    else:
                        item[key] = ""
            safe_media.append(item)
        cleaned["media"] = safe_media
    return cleaned


def _load_chat_from_html(root: Path, folder: Path) -> dict:
    html_path = folder / "聊天记录.html"
    if not html_path.is_file() or _reparse_point(html_path) or not safe_path(root, html_path):
        raise ValueError("聊天记录.html 不可读")
    doc = html_path.read_bytes().decode("utf-8")
    if viewer.DATA_TAG not in doc:
        raise ValueError("聊天记录.html 缺少聊天数据区")
    raw_payload = doc.split(viewer.DATA_TAG, 1)[1].split("</script>", 1)[0]
    parsed = json.loads(raw_payload)
    if not isinstance(parsed, dict):
        raise ValueError("聊天记录.html 数据格式错误")
    items = viewer._messages(parsed.get("messages"))
    prefix = quote(folder.name, safe="")
    rows = [_sanitize_html_row(item, folder, prefix) for item in items]
    title_match = re.search(r"<title>(.*?)</title>", doc, re.S)
    title = html_lib.unescape(title_match.group(1)).strip() if title_match else ""
    report = _read_report(root, folder / "验证报告.json")
    meta = {
        "chat": title or folder.name,
        "chat_type": "group" if parsed.get("group") is True else "private",
    }
    if isinstance(report, dict):
        for key in ("range_start_inclusive", "range_end_exclusive", "completeness",
                    "unresolved_sender_count", "unresolved_reference_count", "media_summary"):
            if key in report:
                meta[key] = report[key]
    validation = _validation_state(report, len(rows))
    completeness = _completeness(meta, report, rows)
    image_rows = [row for row in rows if row.get("kind") == "image"]
    available = sum(1 for row in image_rows if "relative_path" in row)
    missing = sum(1 for row in image_rows if row.get("archive_missing"))
    media = meta.get("media_summary") if isinstance(meta.get("media_summary"), dict) else {}
    stats = {
        "messages": len(rows),
        "images_total": len(image_rows),
        "images_available": available,
        "images_missing": missing,
        "other_media": _count(media.get("other_media_not_exported")),
        "media_missing": 0,
        "unresolved_senders": _count(meta.get("unresolved_sender_count")),
        "unresolved_references": _count(meta.get("unresolved_reference_count")),
        "pending_conflicts": 0,
    }
    return {
        "key": folder.name,
        "title": title or folder.name,
        "group": parsed.get("group") is True,
        "summary": viewer._overview(meta, rows),
        "range": _range_label(meta, rows),
        "validation": validation,
        "completeness": completeness,
        "stats": stats,
        "messages": rows,
    }


def _discover(root: Path) -> tuple[list[dict], list[str]]:
    chats: list[dict] = []
    skipped: list[str] = []
    for folder in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
        if folder.is_symlink() or not folder.is_dir():
            continue
        if _reparse_point(folder) or not safe_path(root, folder):
            skipped.append(folder.name)
            continue
        has_json = (folder / "聊天记录.json").is_file()
        has_html = (folder / "聊天记录.html").is_file()
        if not has_json and not has_html:
            continue
        try:
            chats.append(_load_chat(root, folder) if has_json else _load_chat_from_html(root, folder))
        except (OSError, UnicodeDecodeError, ValueError, RuntimeError, KeyError, TypeError):
            skipped.append(folder.name)
    active = [chat for chat in chats if chat["messages"]]
    empty = [chat for chat in chats if not chat["messages"]]
    # 有消息的会话按最近一条消息时间倒序；空会话按名称排在后面。
    active.sort(key=lambda chat: (max((row.get("time", "") for row in chat["messages"]), default=""),
                                  chat["title"], chat["key"]), reverse=True)
    empty.sort(key=lambda chat: (chat["title"].casefold(), chat["key"]))
    return active + empty, skipped


def _totals(chats: list[dict]) -> dict:
    stats = [chat["stats"] for chat in chats]
    return {
        "chats": len(chats),
        "active": sum(1 for chat in chats if chat["messages"]),
        "empty": sum(1 for chat in chats if not chat["messages"]),
        "messages": sum(item["messages"] for item in stats),
        "images_total": sum(item["images_total"] for item in stats),
        "images_available": sum(item["images_available"] for item in stats),
        "images_missing": sum(item["images_missing"] for item in stats),
        "other_media": sum(item["other_media"] for item in stats),
        "media_missing": sum(item["media_missing"] for item in stats),
        "validation_passed": sum(1 for chat in chats if chat["validation"] == "passed"),
        "validation_missing": sum(1 for chat in chats if chat["validation"] == "missing"),
        "validation_failed": sum(1 for chat in chats
                                 if chat["validation"] in {"failed", "mismatch"}),
        "partial": sum(1 for chat in chats if chat["completeness"] == "partial"),
        "unresolved_senders": sum(item["unresolved_senders"] for item in stats),
        "unresolved_references": sum(item["unresolved_references"] for item in stats),
        "pending_conflicts": sum(item["pending_conflicts"] for item in stats),
    }


def _target_path(root: Path, output: Path | None) -> Path:
    target = Path(output).expanduser() if output is not None else root / OVERVIEW_NAME
    if not target.is_absolute():
        target = Path.cwd() / target
    try:
        target = target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise OverviewError("总览网页输出路径无效") from exc
    if target.parent != root:
        raise OverviewError("总览网页须保存在导出根目录内")
    if target.exists() and (not target.is_file() or _reparse_point(target)):
        raise OverviewError("目标不是普通文件，拒绝覆盖")
    return target


def build_overview(root: Path, output: Path | None = None) -> dict:
    """扫描导出根目录并写入（或更新）一个合并全部会话的离线 HTML。"""
    root = Path(root).expanduser()
    if str(root).startswith("\\\\") or str(root.drive).startswith("\\\\"):
        raise OverviewError("仅支持本地导出目录")
    if not root.is_dir():
        raise OverviewError("导出根目录不存在")
    root = root.resolve()
    target = _target_path(root, output)
    chats, skipped = _discover(root)
    if not chats:
        raise NoExportsError("没有找到包含 聊天记录.json 或 聊天记录.html 的导出目录")
    payload = {
        "generated_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "totals": _totals(chats),
        "chats": chats,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).translate(SCRIPT_ESCAPES)
    template = TEMPLATE.read_text(encoding="utf-8")
    if CSP not in template or DATA_TAG + "{{payload}}</script>" not in template:
        raise OverviewError("总览网页模板缺少安全策略或数据区")
    if template.count("{{payload}}") != 1:
        raise OverviewError("总览网页模板数据区数量异常")
    prefix, suffix = template.split("{{payload}}", 1)
    document = (prefix + encoded + suffix).encode("utf-8")
    handle, temp_name = tempfile.mkstemp(dir=root, prefix=".overview-", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(document)
        os.replace(temp_path, target)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
    return {
        "status": "complete",
        "overview_file": str(target),
        "chat_count": payload["totals"]["chats"],
        "nonempty_chats": payload["totals"]["active"],
        "empty_chats": payload["totals"]["empty"],
        "message_count": payload["totals"]["messages"],
        "html_bytes": len(document),
        "html_sha256": hashlib.sha256(document).hexdigest(),
        "skipped": skipped,
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, json.dumps({"status": "failed", "error_code": "invalid_arguments"}) + "\n")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("root", type=Path, help="包含各会话导出子目录的根目录，例如 WeChat Exports")
    parser.add_argument("--output", type=Path, help="可选输出路径；必须位于导出根目录内")
    args = parser.parse_args(argv)
    try:
        result = build_overview(args.root, args.output)
    except NoExportsError as exc:
        print(json.dumps({"status": "failed", "error_code": "no_exports", "reason": str(exc)},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"status": "failed", "error_code": "overview_failed"}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
