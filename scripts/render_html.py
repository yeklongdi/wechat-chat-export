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

from export_paths import IMAGE_PATH, safe_path
from message_display import readable

TEMPLATE = Path(__file__).with_name("viewer.html")
CSP = """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; script-src 'unsafe-inline';">"""
DATA_TAG = '<script id="chat-data" type="application/json">'
SCRIPT_ESCAPES = str.maketrans({c: f"\\u{ord(c):04x}" for c in "<>&\u2028\u2029"})
SHANGHAI = timezone(timedelta(hours=8))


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
    if not row["time"] and isinstance(item.get("timestamp"), int):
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
        row = _entry(item, base_dir)
        if row["kind"] != "system":
            account = _text(item.get("sender_username"))
            identity = (row["mine"], account, "" if account else row["display_sender"])
            row["author"] = authors.setdefault(identity, len(authors) + 1)
        rows.append(row)
    payload = {"group": meta.get("chat_type") == "group", "messages": rows}
    bounds = [_text(meta.get(key)) for key in ("range_start_inclusive", "range_end_exclusive")]
    if not all(bounds) and rows:
        bounds = [rows[0]["time"], rows[-1]["time"]]
    times = " 至 ".join(t.replace("T", " ").removesuffix("+08:00") for t in bounds if t)
    fields = {
        "title": html.escape(_text(meta.get("chat")) or "聊天记录", quote=True),
        "range": html.escape(times, quote=True),
        "overview": html.escape(_overview(meta, rows), quote=True),
        "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":")).translate(SCRIPT_ESCAPES),
    }
    template = TEMPLATE.read_text(encoding="utf-8")
    if CSP not in template or DATA_TAG + "{{payload}}</script>" not in template:
        raise ValueError("HTML 模板缺少安全策略或聊天数据区")
    # 一次替换，聊天内容即使含有模板标记也不会被二次解析。
    return re.sub(r"{{(\w+)}}", lambda match: fields[match[1]], template)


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
