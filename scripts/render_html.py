"""把本地聊天记录 JSON 或导出目录转换为可离线阅读的 HTML。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from export_paths import IMAGE_PATH, resource_file, safe_path
from message_display import readable

TEMPLATE = resource_file("viewer.html")
CSP = """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' data:; media-src 'self' file:; style-src 'unsafe-inline'; script-src 'unsafe-inline';">"""
DATA_TAG = '<script id="chat-data" type="application/json">'
SCRIPT_ESCAPES = str.maketrans({c: f"\\u{ord(c):04x}" for c in "<>&\u2028\u2029"})
SHANGHAI = timezone(timedelta(hours=8))
MEDIA_PATH_RE = re.compile(r"^media/(voice|video|files)/[^/\\]+$")


def _text(value) -> str:
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def _object(value) -> dict:
    if not isinstance(value, dict):
        raise ValueError("记录字段应为对象")
    return value


def _messages(value) -> list:
    if not isinstance(value, list):
        raise ValueError("缺少消息列表")
    return value


def _web_url(value: str) -> str:
    if not re.match(r"https?://", value, re.I) or re.search(r'[\s\x00-\x1f\x7f<>"\\]', value):
        return ""
    try:
        url = urlsplit(value)
        # 访问 port 会检查格式与 0..65535 范围。
        _ = url.port
        if url.hostname and not url.netloc.endswith(":"):
            return value
    except ValueError:
        pass
    return ""


def _available(relative: str, base_dir: Path | None) -> bool:
    if not IMAGE_PATH.fullmatch(relative):
        return False
    if base_dir is None:
        return True
    path = base_dir / relative
    try:
        return safe_path(base_dir, path) and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _image(info: dict, base_dir: Path | None) -> dict:
    status = info.get("status")
    if status == "failed":
        reason = _text(info.get("reason"))
        return {"content": f"[图片(导出失败: {reason})]" if reason else "[图片(导出失败)]"}
    if status == "exported":
        relative = _text(info.get("relative_path"))
        if _available(relative, base_dir):
            label = {"original": "原图", "thumbnail": "缩略图"}.get(_text(info.get("variant")), "图片")
            return {"content": label, "relative_path": relative}
    if status == "exported":
        return {"content": "[图片(本地缺失)]", "archive_missing": True}
    return {"content": "[图片(本地缺失)]" if status == "missing" else "[图片]"}


def _media_available(relative: str, base_dir: Path | None) -> bool:
    if not isinstance(relative, str) or not MEDIA_PATH_RE.fullmatch(relative):
        return False
    if base_dir is None:
        return True
    path = base_dir / relative
    try:
        return safe_path(base_dir, path) and path.is_file()
    except OSError:
        return False


def _media_entry(info: dict, base_dir: Path | None) -> dict | None:
    if not isinstance(info, dict):
        return None
    kind = _text(info.get("kind"))
    if kind not in {"voice", "video", "file"}:
        return None
    status = _text(info.get("archive_status"))
    if status not in {"saved", "missing", "failed", "review", "not_requested"}:
        status = "failed"
    playback = _text(info.get("playback_status"))
    if playback not in {"not_applicable", "playable", "not_generated", "unsupported", "failed", "missing"}:
        playback = "missing"
    download = _text(info.get("download_path"))
    play = _text(info.get("playback_path"))
    if status != "saved" or not _media_available(download, base_dir):
        download = ""
    if playback != "playable" or not _media_available(play, base_dir):
        play = ""
    try:
        size = int(info.get("bytes") or 0)
    except (TypeError, ValueError):
        size = 0
    duration = info.get("duration_ms")
    if not isinstance(duration, int) or isinstance(duration, bool) or duration < 0:
        duration = None
    return {
        "id": _text(info.get("id")), "kind": kind,
        "original_name": _text(info.get("original_name")), "archive_status": status,
        "reason": _text(info.get("reason")), "bytes": max(0, size),
        "duration_ms": duration, "sha256": _text(info.get("sha256")),
        "container": _text(info.get("container")), "playback_status": playback,
        "download_path": download, "playback_path": play,
    }


def _entry(item: dict, base_dir: Path | None, *, forwarded=False) -> dict:
    """只投影阅读所需字段，避免带入传输信息、原始卡片摘要或未经校验的图片标注。"""
    _object(item)
    row = {key: _text(item.get(key)) for key in ("time", "type", "sender", "display_sender", "content")}
    row["display_sender"] = row["display_sender"] or row["sender"] or "未记录的发送方"
    code = _text(item.get("local_type"))
    if forwarded and row["type"] not in ("文本", "文字"):
        row["content"] = re.sub(r"^\[[^]\n]+\]\s*(?=<(?:msg|voipmsg|location|sysmsg|\?xml)\b)", "", row["content"])
    if not item.get("app_message") and ("reference" not in item or code in ("42", "48", "50")):
        row["content"] = readable(row["content"], code, row["type"])
    if not row["time"] and not item.get("time_unknown") and isinstance(item.get("timestamp"), int):
        row["time"] = datetime.fromtimestamp(item["timestamp"], SHANGHAI).isoformat()
    if "reference" in item:
        ref = _object(item["reference"])
        name = _text(ref.get("display_sender")) or _text(ref.get("sender"))
        if not name or ref.get("source_status") == "unknown":
            name = "引用来源未知"
        elif not ref.get("sender_role") and name in ("我", "系统"):
            name += "（身份未确认）"
        row["reference"] = {"display_sender": name, "svrid": _text(ref.get("svrid")),
                            "content": readable(_text(ref.get("content")), _text(ref.get("type"))) or "[原消息内容缺失]"}
    if forwarded:
        return row

    row["server_id"] = _text(item.get("server_id"))
    raw_media = item.get("media")
    if isinstance(raw_media, list):
        media = [_media_entry(entry, base_dir) for entry in raw_media]
        media = [entry for entry in media if entry is not None]
        if media:
            row["media"] = media
    card = _object(item.get("app_message", {}))
    role = _text(item.get("sender_role"))
    # 旧版记录只凭昵称不能区分本人和同名联系人，系统记录仍可按消息类型识别。
    system = role == "system" or (not role and _text(item.get("local_type")) in ("10000", "10002"))
    row["mine"] = role == "self"
    if not role and not system and row["display_sender"] in ("我", "系统"):
        row["display_sender"] += "（旧记录，身份未确认）"
    if system:
        row["kind"] = "system"
    elif code == "50" or row["type"] in ("通话", "语音通话", "视频通话", "通话记录"):
        row["kind"] = "call"
    elif "forwarded_messages" in item or card.get("kind") == "chat_history":
        records = _messages(item.get("forwarded_messages", []))
        row.update(kind="forward", content=_text(card.get("title")) or "聊天记录",
                   forwarded_messages=[_entry(entry, base_dir, forwarded=True) for entry in records])
    elif "image_export" in item or row["type"] == "图片" or _text(item.get("local_type")) == "3":
        row.update(kind="image", **_image(_object(item.get("image_export", {})), base_dir))
    elif "reference" in row or card.get("kind") == "quote":
        row["kind"] = "quote"
    elif card:
        title = _text(card.get("title")) or _text(card.get("file_name"))
        description = _text(card.get("description"))
        row.update(kind="card", type=_text(card.get("label")) or row["type"] or "分享卡片",
                   content=title, description=description if description != title else "",
                   source=_text(card.get("source")), url=_web_url(_text(card.get("url"))))
    else:
        row["kind"] = "text" if row["type"] in ("", "文本", "文字") else "other"
    return row


def _overview(meta: dict, rows: list[dict]) -> str:
    archive = meta.get("archive")
    if isinstance(archive, dict):
        count = archive.get("message_count", len(rows))
        parts = [f"{count} 条归档消息"]
        expanded = archive.get("forwarded_count", 0)
        if expanded:
            parts.append(f"合并转发内 {expanded} 条")
        total = archive.get("image_total", 0)
        if total:
            parts.append(f"可用图片 {archive.get('image_available', 0)}/{total}")
        media_total = archive.get("media_total", 0)
        if media_total:
            parts.append(f"媒体已存 {archive.get('media_saved', 0)}/{media_total}")
            problems = (archive.get("media_missing", 0) + archive.get("media_failed", 0)
                        + archive.get("media_review", 0))
            if problems:
                parts.append(f"媒体待处理 {problems}")
        pending = archive.get("pending_conflicts", 0)
        if pending:
            parts.append(f"待核对 {pending} 条")
        gaps = archive.get("known_gaps") or []
        if gaps:
            parts.append(f"已知缺口 {len(gaps)} 段")
        if not count:
            parts.append("空")
        return " · ".join(parts)
    parts = [f"{len(rows)} 条消息"]
    expanded = sum(len(row.get("forwarded_messages", [])) for row in rows)
    if expanded:
        parts.append(f"合并转发内 {expanded} 条")
    images = [row for row in rows if row["kind"] == "image"]
    if images:
        available = sum("relative_path" in row for row in images)
        parts.append(f"生成网页时可用图片 {available}/{len(images)}")
        missing = sum(bool(row.get("archive_missing")) for row in images)
        if missing:
            parts.append(f"缺少 {missing} 张已归档图片")
    media = _object(meta.get("media_summary", {}))
    if not rows:
        parts.append("空")
    elif (meta.get("completeness") == "partial" or meta.get("unresolved_sender_count")
          or meta.get("unresolved_reference_count") or media.get("images_missing") or media.get("images_failed")):
        parts.append("原导出部分完成")
    elif (meta.get("completeness") == "complete"
          or {"unresolved_sender_count", "unresolved_reference_count"} <= meta.keys()):
        parts.append("原导出完整")
    return " · ".join(parts)


def _archive_line(meta: dict) -> str:
    archive = meta.get("archive")
    if not isinstance(archive, dict):
        return ""
    parts = []
    generated = _text(archive.get("generated_at"))
    if generated:
        parts.append("内容生成时间 " + generated.replace("T", " ").removesuffix("+08:00"))
    parts.append(f"已归档消息 {archive.get('message_count', 0)} 条")
    parts.append(f"待核对 {archive.get('pending_conflicts', 0)} 条")
    gaps = archive.get("known_gaps") or []
    if gaps:
        ranges = [_gap_label(gap) for gap in gaps if isinstance(gap, dict)]
        parts.append(f"已知缺口 {len(gaps)} 段" + ("（" + "；".join(ranges) + "）" if ranges else ""))
    else:
        parts.append("已知缺口 0 段")
    unresolved = archive.get("unresolved_reference_count", 0)
    if unresolved:
        parts.append(f"未确认引用 {unresolved} 条")
    media_total = archive.get("media_total", 0)
    if media_total:
        parts.append(f"媒体已存 {archive.get('media_saved', 0)}/{media_total}")
    return " · ".join(parts)


def _gap_label(gap: dict) -> str:
    start, end = _text(gap.get("start")), _text(gap.get("end"))
    try:
        left, right = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if left.tzinfo is None:
            left = left.replace(tzinfo=SHANGHAI)
        if right.tzinfo is None:
            right = right.replace(tzinfo=SHANGHAI)
        left, right = left.astimezone(SHANGHAI), right.astimezone(SHANGHAI)
        if (left.day == 1 and left.hour == left.minute == left.second == 0
                and right.day == 1 and right.hour == right.minute == right.second == 0
                and left.year == right.year and right.month == left.month + 1):
            return f"{left.year} 年 {left.month} 月未核对"
    except (ValueError, TypeError):
        pass
    return (start.replace("T", " ").removesuffix("+08:00") + " 至 "
            + end.replace("T", " ").removesuffix("+08:00") + " 未核对")


def _header_fields(meta: dict, rows: list[dict] | None = None) -> dict:
    bounds = [_text(meta.get(key)) for key in ("range_start_inclusive", "range_end_exclusive")]
    if not all(bounds) and rows:
        bounds = [rows[0]["time"], rows[-1]["time"]]
    times = " 至 ".join(t.replace("T", " ").removesuffix("+08:00") for t in bounds if t)
    return {
        "title": html.escape(_text(meta.get("chat")) or "聊天记录", quote=True),
        "range": html.escape(times, quote=True),
        "overview": html.escape(_overview(meta, rows or []), quote=True),
        "archive": html.escape(_archive_line(meta), quote=True),
    }


def _project(item: dict, base_dir: Path | None, authors: dict) -> dict:
    row = _entry(item, base_dir)
    if row["kind"] != "system":
        account = _text(item.get("sender_username"))
        identity = (row["mine"], account, "" if account else row["display_sender"])
        row["author"] = authors.setdefault(identity, len(authors) + 1)
    return row


def render_html_document(data: dict, *, base_dir: Path | None = None) -> str:
    """生成独立网页。传入网页所在目录时还会检查图片文件是否实际可用。"""
    if base_dir is not None and base_dir.drive.startswith("\\\\"):
        raise ValueError("仅支持本地目录")
    _object(data)
    meta = _object(data.get("metadata"))
    rows = []
    # 网页用导出内的序号区分同名账号，不额外嵌入原始账号字段。
    authors = {}
    for item in _messages(data.get("messages")):
        rows.append(_project(item, base_dir, authors))
    payload = {"group": meta.get("chat_type") == "group", "messages": rows}
    fields = _header_fields(meta, rows)
    fields["payload"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).translate(SCRIPT_ESCAPES)
    template = TEMPLATE.read_text(encoding="utf-8")
    if CSP not in template or DATA_TAG + "{{payload}}</script>" not in template:
        raise ValueError("HTML 模板缺少安全策略或聊天数据区")
    # 一次替换，聊天内容即使含有模板标记也不会被二次解析。
    return re.sub(r"{{(\w+)}}", lambda match: fields[match[1]], template)


def render_html_to_file(meta: dict, messages, output_path: Path, *, base_dir: Path | None = None) -> dict:
    """把归档网页分批写入目标文件，避免一次构造完整的内嵌消息列表。"""
    if base_dir is not None and base_dir.drive.startswith("\\\\"):
        raise ValueError("仅支持本地目录")
    _object(meta)
    template = TEMPLATE.read_text(encoding="utf-8")
    if CSP not in template or DATA_TAG + "{{payload}}</script>" not in template:
        raise ValueError("HTML 模板缺少安全策略或聊天数据区")
    fields = _header_fields(meta, None)
    prefix, suffix = template.split("{{payload}}", 1)
    prefix = re.sub(r"{{(\w+)}}", lambda match: fields.get(match[1], ""), prefix)
    suffix = re.sub(r"{{(\w+)}}", lambda match: fields.get(match[1], ""), suffix)
    file_digest = hashlib.sha256()
    payload_digest = hashlib.sha256()
    total = 0
    count = 0
    authors: dict = {}
    with Path(output_path).open("wb") as stream:
        file_buffer = bytearray()
        payload_buffer = bytearray()

        def flush() -> None:
            nonlocal total
            if not file_buffer:
                return
            stream.write(file_buffer)
            file_digest.update(file_buffer)
            if payload_buffer:
                payload_digest.update(payload_buffer)
                payload_buffer.clear()
            total += len(file_buffer)
            file_buffer.clear()

        def write(data: bytes, *, payload: bool = False) -> None:
            file_buffer.extend(data)
            if payload:
                payload_buffer.extend(data)
            if len(file_buffer) >= 1024 * 1024:
                flush()

        write(prefix.encode("utf-8"))
        head = ('{"group":' + ("true" if meta.get("chat_type") == "group" else "false") + ',"messages":[').encode("utf-8")
        write(head, payload=True)
        for item in messages:
            row = _project(item, base_dir, authors)
            encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            if ("<" in encoded or ">" in encoded or "&" in encoded
                    or "\u2028" in encoded or "\u2029" in encoded):
                encoded = encoded.translate(SCRIPT_ESCAPES)
            encoded = encoded.encode("utf-8")
            if count:
                write(b",", payload=True)
            write(encoded, payload=True)
            count += 1
        write(b"]}", payload=True)
        write(suffix.encode("utf-8"))
        flush()
    return {"message_count": count, "html_bytes": total, "html_sha256": file_digest.hexdigest(),
            "payload_sha256": payload_digest.hexdigest()}


def _write(json_path: Path, output_path: Path | None, overwrite: bool) -> tuple[Path, int, bytes]:
    if any(path.drive.startswith("\\\\") for path in (json_path, output_path) if path):
        raise ValueError("仅支持本地文件")
    if json_path.is_dir():
        json_path = json_path / "聊天记录.json"
    target = output_path or json_path.with_name("聊天记录.html")
    if target.exists() and not overwrite:
        raise FileExistsError(target)
    if target.is_symlink() or target.resolve() == json_path.resolve():
        raise ValueError("不可覆盖输入文件或写入符号链接")
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    document = render_html_document(data, base_dir=target.parent).encode("utf-8")
    if overwrite:
        # 在目标目录完成写入后再替换，避免写到硬链接所指的其他文件。
        stream = NamedTemporaryFile(dir=target.parent, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(document)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    else:
        with target.open("xb") as stream:
            stream.write(document)
    return target, len(data["messages"]), document


def write_html_from_data(data: dict, output_path: Path, *, overwrite: bool = False) -> Path:
    """直接从内存中的导出数据生成离线查看器，无需先写 JSON。"""
    target = Path(output_path)
    if target.drive.startswith("\\\\"):
        raise ValueError("仅支持本地文件")
    if target.exists() and not overwrite:
        raise FileExistsError(target)
    if target.is_symlink():
        raise ValueError("不可写入符号链接")
    document = render_html_document(data, base_dir=target.parent).encode("utf-8")
    if overwrite:
        stream = NamedTemporaryFile(dir=target.parent, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(document)
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    else:
        with target.open("xb") as stream:
            stream.write(document)
    return target


def write_html_export(json_path: Path, output_path: Path | None = None, *, overwrite: bool = False) -> Path:
    """从 JSON 或导出目录生成查看器，默认拒绝覆盖已有文件。"""
    return _write(json_path, output_path, overwrite)[0]


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, json.dumps({"status": "failed", "error_code": "invalid_arguments"}) + "\n")


def main(argv=None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", type=Path, help="聊天记录.json 或导出目录")
    parser.add_argument("--output", type=Path, help="指定目标 HTML 文件")
    parser.add_argument("--overwrite", action="store_true", help="允许替换已存在的目标文件")
    args = parser.parse_args(argv)
    try:
        target, count, document = _write(args.input, args.output, args.overwrite)
    except (OSError, RuntimeError, ValueError, OverflowError) as exc:
        code = "file_exists" if isinstance(exc, FileExistsError) else "render_failed"
        print(json.dumps({"status": "failed", "error_code": code}), file=sys.stderr)
        return 1
    print(json.dumps({"status": "complete", "html_file": str(target), "message_count": count,
                      "html_bytes": len(document), "html_sha256": hashlib.sha256(document).hexdigest()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
