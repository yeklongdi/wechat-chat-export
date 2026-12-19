"""规范化媒体清单与消息关联矩阵。

只按“会话 + 可靠 server_id”或“会话 + source_database + local_id”关联；
名称、大小、哈希和同秒时间都不能单独作为消息身份。文件只接受
``local_type=49`` 且 appmsg 子类为 ``file``（``<type>6</type>``）的消息。
任何不确定项都保留原因，不自动挂接。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import stat
import xml.etree.ElementTree as ET


APP_KINDS = {
    4: "video_link", 5: "link", 6: "file", 19: "chat_history", 33: "mini_program",
    36: "mini_program", 51: "finder", 53: "finder_live", 57: "quote",
}
MEDIA_KINDS = frozenset({"voice", "video", "file"})
SHA256_RE = re.compile(r"[a-f0-9]{64}")
RESERVED_SEGMENTS = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _text(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def normalize_local_type(value) -> str:
    """把 local_type 归一为低 16 位字符串；非数字原样返回。"""
    raw = _text(value).strip()
    if raw.isdigit():
        try:
            return str(int(raw) & 0xFFFF)
        except (ValueError, OverflowError):
            return raw
    return raw


def valid_server_id(value) -> str | None:
    """有效正数服务端 ID 以字符串返回；其余一律视为没有可靠 ID。"""
    if value is None or isinstance(value, bool):
        return None
    raw = _text(value).strip()
    if not raw or not raw.isdigit():
        return None
    try:
        if int(raw) <= 0:
            return None
    except (ValueError, OverflowError):
        return None
    return raw


def _app_kind_from_content(content) -> str:
    if not isinstance(content, str) or "<" not in content:
        return ""
    start = content.find("<")
    try:
        root = ET.fromstring(content[start:])
    except ET.ParseError:
        return ""
    for element in root.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "type" and element.text and element.text.strip().isdigit():
            return APP_KINDS.get(int(element.text.strip()), "unknown")
    return ""


def app_message_kind(message: dict) -> str:
    """读取 appmsg 子类；app_message.kind 与 XML 冲突时按 unknown 处理，不误认文件。"""
    app = message.get("app_message")
    app_kind = app["kind"] if isinstance(app, dict) and isinstance(app.get("kind"), str) else ""
    xml_kind = _app_kind_from_content(message.get("content"))
    if app_kind and xml_kind and app_kind != xml_kind:
        return "unknown"
    return app_kind or xml_kind


def message_media_kind(message: dict) -> str | None:
    """消息可承载的媒体种类：语音 34、视频 43、文件 49+appmsg file。"""
    local_type = normalize_local_type(message.get("local_type"))
    if local_type == "34":
        return "voice"
    if local_type == "43":
        return "video"
    if local_type == "49" and app_message_kind(message) == "file":
        return "file"
    return None


def message_key(message: dict) -> tuple | None:
    """消息的可靠关联键；优先 server_id，无有效 server_id 时才用 source/local。"""
    chat = _text(message.get("chat_username")).strip()
    server = valid_server_id(message.get("server_id"))
    if chat and server:
        return ("server", chat, server)
    source = _text(message.get("source_database")).strip()
    local = _text(message.get("local_id")).strip()
    if chat and source and local:
        return ("local", chat, source, local)
    return None


def _message_id(message: dict) -> int | None:
    value = message.get("id")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _message_label(message: dict) -> str:
    server = valid_server_id(message.get("server_id"))
    if server:
        return f"server:{server}"
    source = _text(message.get("source_database")).strip()
    local = _text(message.get("local_id")).strip()
    return f"local:{source}:{local}" if source and local else "unverified"


def _ref_label(ref: dict) -> str:
    if not isinstance(ref, dict):
        return "unverified"
    server = valid_server_id(ref.get("server_id"))
    if server:
        return f"server:{server}"
    source = _text(ref.get("source_database")).strip()
    local = _text(ref.get("local_id")).strip()
    return f"local:{source}:{local}" if source and local else "unverified"


def _message_media_name(message: dict) -> str:
    """消息没有候选时，从 appmsg 标题/文件名或消息类型给出可读的占位名。"""
    app = message.get("app_message")
    if isinstance(app, dict):
        for key in ("file_name", "title", "name"):
            value = app.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    content = message.get("content")
    if isinstance(content, str) and "<" in content:
        try:
            root = ET.fromstring(content[content.find("<"):])
        except ET.ParseError:
            root = None
        if root is not None:
            for element in root.iter():
                tag = element.tag.rsplit("}", 1)[-1]
                if (tag in {"title", "filename", "file_name"} and element.text
                        and element.text.strip()):
                    return element.text.strip()
    return _text(message.get("type")).strip()


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        return bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return False


def _normalize_duration(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _resolve_message(ref: dict, by_server: dict, by_local: dict, ambiguous: set,
                     ambiguous_ids: set) -> tuple[dict | None, str]:
    if not isinstance(ref, dict):
        return None, "unverified_reference"
    chat = _text(ref.get("chat_username")).strip()
    server = valid_server_id(ref.get("server_id"))
    if server:
        if not chat:
            return None, "unverified_reference"
        key = (chat, server)
        if key in ambiguous:
            return None, "message_ambiguous"
        message = by_server.get(key)
        if message is None:
            return None, "missing_message"
        if _message_id(message) in ambiguous_ids:
            return None, "message_ambiguous"
        return message, ""
    source = _text(ref.get("source_database")).strip()
    local = _text(ref.get("local_id")).strip()
    if chat and source and local:
        key = (chat, source, local)
        if key in ambiguous:
            return None, "message_ambiguous"
        message = by_local.get(key)
        if message is None:
            return None, "missing_message"
        if _message_id(message) in ambiguous_ids:
            return None, "message_ambiguous"
        return message, ""
    return None, "unverified_reference"


def match_media(messages: list[dict], candidates: list[dict], hash_files: bool = True) -> dict:
    """返回逐条关联矩阵；任何不确定项都不自动挂接。

    ``hash_files=True`` 时流式校验源文件 SHA-256 与字节数；``False`` 时只做
    轻量大小检查并信任声明摘要（供只读预览快速估算，不用于正式入库）。
    """
    messages = [message for message in (messages or []) if isinstance(message, dict)]
    candidates = list(candidates or [])
    by_server: dict[tuple, dict] = {}
    by_local: dict[tuple, dict] = {}
    ambiguous: set[tuple] = set()
    id_counts: dict[int, int] = {}
    for message in messages:
        message_id = _message_id(message)
        if message_id is not None:
            id_counts[message_id] = id_counts.get(message_id, 0) + 1
        chat = _text(message.get("chat_username")).strip()
        server = valid_server_id(message.get("server_id"))
        source = _text(message.get("source_database")).strip()
        local = _text(message.get("local_id")).strip()
        if message_id is None:
            continue
        if chat and server:
            key = (chat, server)
            if key in by_server:
                ambiguous.add(key)
            by_server[key] = message
        if chat and source and local:
            key = (chat, source, local)
            if key in by_local:
                ambiguous.add(key)
            by_local[key] = message
    ambiguous_ids = {message_id for message_id, count in id_counts.items() if count > 1}

    rows: list[dict] = []
    evaluated: list[dict] = []
    attempted: set[tuple] = set()
    attempted_kinds: set[tuple] = set()
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            rows.append({"candidate_index": index, "kind": "", "slot": 0, "original_name": "",
                         "status": "unverified_reference", "reason": "invalid_candidate",
                         "candidate_count": 1, "message_ref": "unverified"})
            continue
        kind = _text(candidate.get("kind")).strip()
        slot = candidate.get("slot", 0)
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            slot = 0
        original_name = _text(candidate.get("original_name"))
        ref = candidate.get("message_ref") if isinstance(candidate.get("message_ref"), dict) else {}
        row = {"candidate_index": index, "kind": kind, "slot": slot,
               "original_name": original_name, "status": "", "reason": "",
               "candidate_count": 1, "message_ref": _ref_label(ref),
               "chat_username": _text(ref.get("chat_username")).strip()}
        message, error = _resolve_message(ref, by_server, by_local, ambiguous, ambiguous_ids)
        if message is None:
            row.update(status=error, reason=error)
            rows.append(row)
            continue
        message_id = _message_id(message)
        row.update(message_id=message_id, message_ref=_message_label(message),
                   chat_username=_text(message.get("chat_username")))
        expected_kind = message_media_kind(message)
        if expected_kind is None or expected_kind != kind:
            row.update(status="kind_mismatch", reason=f"message_kind={expected_kind or 'none'}",
                       expected_kind=expected_kind or "")
            rows.append(row)
            continue
        attempted.add((message_id, kind, slot))
        attempted_kinds.add((message_id, kind))
        source_path = candidate.get("source_path")
        if not source_path:
            row.update(status="missing_source", reason="source_path_missing")
            rows.append(row)
            evaluated.append(row)
            continue
        source = Path(source_path)
        if _is_link(source):
            row.update(status="missing_source", reason="source_link")
            rows.append(row)
            evaluated.append(row)
            continue
        if not source.is_file():
            row.update(status="missing_source", reason="source_file_missing")
            rows.append(row)
            evaluated.append(row)
            continue
        expected_sha = _text(candidate.get("sha256")).strip().lower()
        expected_bytes = candidate.get("bytes")
        if not SHA256_RE.fullmatch(expected_sha):
            row.update(status="digest_mismatch", reason="sha256_invalid")
            rows.append(row)
            evaluated.append(row)
            continue
        if expected_bytes is not None and (
                not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool)
                or expected_bytes < 0):
            row.update(status="digest_mismatch", reason="bytes_invalid")
            rows.append(row)
            evaluated.append(row)
            continue
        if hash_files:
            try:
                actual_sha, actual_bytes = _file_digest(source)
            except OSError:
                row.update(status="missing_source", reason="source_unreadable")
                rows.append(row)
                evaluated.append(row)
                continue
        else:
            actual_sha = expected_sha
            try:
                actual_bytes = source.stat().st_size
            except OSError:
                row.update(status="missing_source", reason="source_unreadable")
                rows.append(row)
                evaluated.append(row)
                continue
        if expected_sha != actual_sha:
            row.update(status="digest_mismatch", reason="sha256_mismatch",
                       expected_sha256=expected_sha, actual_sha256=actual_sha)
            rows.append(row)
            evaluated.append(row)
            continue
        if expected_bytes is not None and expected_bytes != actual_bytes:
            row.update(status="digest_mismatch", reason="bytes_mismatch",
                       expected_bytes=expected_bytes, actual_bytes=actual_bytes)
            rows.append(row)
            evaluated.append(row)
            continue
        row.update(status="candidate", sha256=actual_sha, bytes=int(actual_bytes),
                   source_path=str(source), relative_path=_text(candidate.get("relative_path")),
                   duration_ms=_normalize_duration(candidate.get("duration_ms")),
                   source_evidence=_text(candidate.get("source_evidence")))
        rows.append(row)
        evaluated.append(row)

    grouped: dict[tuple, list[dict]] = {}
    for row in evaluated:
        if row["status"] == "candidate":
            grouped.setdefault((row["message_id"], row["kind"], row["slot"]), []).append(row)

    final_rows: list[dict] = [row for row in rows if row["status"] != "candidate"]
    for (message_id, kind, slot), group in grouped.items():
        shas = {row["sha256"] for row in group}
        if len(shas) > 1:
            first = group[0]
            final_rows.append({
                "message_id": message_id, "message_ref": first.get("message_ref", ""),
                "chat_username": first.get("chat_username", ""), "kind": kind, "slot": slot,
                "original_name": first["original_name"],
                "status": "conflict", "reason": "multiple_candidates_different_content",
                "candidate_count": len(group), "candidate_sha256": sorted(shas),
                "original_names": [row["original_name"] for row in group],
                "candidates": [
                    {"sha256": row["sha256"], "bytes": row["bytes"],
                     "original_name": row["original_name"],
                     "relative_path": row.get("relative_path", "")}
                    for row in group
                ],
            })
        else:
            first = group[0]
            final_rows.append({**first, "status": "matched", "reason": "",
                               "candidate_count": len(group),
                               "deduplicated_candidates": len(group) - 1})

    # 消息声明了媒体但没有任何候选（含失败候选）时记为 missing。
    for message in messages:
        kind = message_media_kind(message)
        if kind is None:
            continue
        message_id = _message_id(message)
        if message_id is None or (message_id, kind) in attempted_kinds:
            continue
        final_rows.append({"message_id": message_id, "message_ref": _message_label(message),
                           "chat_username": _text(message.get("chat_username")),
                           "original_name": _message_media_name(message),
                           "kind": kind, "slot": 0, "status": "missing",
                           "reason": "no_candidate", "candidate_count": 0})

    message_by_id: dict[int, dict] = {}
    for message in messages:
        message_id = _message_id(message)
        if message_id is not None and message_id not in message_by_id:
            message_by_id[message_id] = message
    for row in final_rows:
        message = message_by_id.get(row.get("message_id"))
        if message is not None:
            if not row.get("message_ref"):
                row["message_ref"] = _message_label(message)
            if not row.get("chat_username"):
                row["chat_username"] = _text(message.get("chat_username"))

    statuses = ("matched", "missing", "conflict", "kind_mismatch", "missing_source",
                "digest_mismatch", "missing_message", "message_ambiguous", "unverified_reference")
    summary = {status: sum(1 for row in final_rows if row["status"] == status) for status in statuses}
    summary["expected_media_messages"] = sum(1 for message in messages if message_media_kind(message))
    summary["matched_messages"] = len({row["message_id"] for row in final_rows
                                       if row["status"] == "matched" and row.get("message_id") is not None})
    summary["candidates"] = len(candidates)

    objects: dict[str, dict] = {}
    for row in final_rows:
        if row["status"] != "matched" or not row.get("sha256"):
            continue
        sha = row["sha256"]
        item = objects.get(sha)
        if item is None:
            objects[sha] = {
                "sha256": sha, "bytes": row["bytes"], "kind": row["kind"],
                "source_path": row["source_path"], "original_name": row["original_name"],
                "relative_path": row.get("relative_path", ""),
                "message_ids": [row["message_id"]], "references": 1,
                "kinds": [row["kind"]],
            }
        else:
            item["references"] += 1
            if row["message_id"] not in item["message_ids"]:
                item["message_ids"].append(row["message_id"])
            if row["kind"] not in item["kinds"]:
                item["kinds"].append(row["kind"])
    for item in objects.values():
        item["message_ids"].sort()
        item["kinds"].sort()
    summary["unique_objects"] = len(objects)

    final_rows.sort(key=lambda row: (
        row.get("message_id") is None,
        row.get("message_id") if row.get("message_id") is not None else 0,
        row.get("kind", ""), row.get("slot", 0), row.get("candidate_index", -1)))
    return {"rows": final_rows, "summary": summary, "objects": objects}


# ---------------------------------------------------------------------------
# 导出 JSON 媒体清单读取与严格校验
# ---------------------------------------------------------------------------

def _is_reserved_segment(segment: str) -> bool:
    base = segment.rstrip(" .").split(".", 1)[0].strip().upper()
    return base in RESERVED_SEGMENTS


def _normalize_relative_path(value) -> tuple[str | None, str]:
    """校验受控相对路径；返回 (规范化的正斜杠路径, 错误码)。"""
    if not isinstance(value, str):
        return None, "relative_path_not_string"
    raw = value.strip()
    if not raw:
        return None, "relative_path_empty"
    if "\x00" in raw:
        return None, "relative_path_control"
    text = raw.replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None, "relative_path_absolute"
    if ":" in text:
        return None, "relative_path_colon"
    parts = text.split("/")
    if any(part == "" for part in parts):
        return None, "relative_path_empty_segment"
    for part in parts:
        if part in {".", ".."}:
            return None, "relative_path_traversal"
        if part.endswith((" ", ".")):
            return None, "relative_path_trailing"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            return None, "relative_path_control"
        if _is_reserved_segment(part):
            return None, "relative_path_device"
    if len(text) > 1024:
        return None, "relative_path_too_long"
    return "/".join(parts), ""


def _is_reparse(info) -> bool:
    return bool(stat.S_ISLNK(info.st_mode)
                or (getattr(info, "st_file_attributes", 0) & _REPARSE_POINT))


def _resolve_candidate_path(root: Path, relative: str) -> tuple[Path | None, str]:
    """逐级拒绝链接/联接点并确认路径在输入目录内。

    最终文件不存在时仍返回词法安全的路径，由 ``match_media`` 记为
    ``missing_source``；已存在但不是普通文件则拒绝。
    """
    current = root
    parts = relative.split("/")
    final_info = None
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return root / relative, ""
        except OSError:
            return None, "path_unreadable"
        if _is_reparse(info):
            return None, "path_link"
        if index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                return None, "path_not_directory"
        else:
            final_info = info
    if final_info is None or not stat.S_ISREG(final_info.st_mode):
        return None, "path_not_file"
    try:
        resolved = current.resolve(strict=True)
    except OSError:
        return None, "path_unreadable"
    try:
        if not resolved.is_relative_to(root):
            return None, "path_outside_input"
    except ValueError:
        return None, "path_outside_input"
    return resolved, ""


def _derive_ref(message: dict, metadata: dict) -> dict:
    chat = _text(message.get("chat_username")).strip() or _text(metadata.get("chat_username")).strip()
    ref: dict = {"chat_username": chat} if chat else {}
    server = valid_server_id(message.get("server_id"))
    if server:
        ref["server_id"] = server
    else:
        source = _text(message.get("source_database")).strip()
        local = _text(message.get("local_id")).strip()
        if source and local:
            ref["source_database"] = source
            ref["local_id"] = local
    return ref


def load_media_candidates(input_dir, data) -> dict:
    """从导出 JSON 读取并严格校验媒体声明，返回 ``candidates`` 与 ``warnings``。

    支持三处来源：顶层 ``media[]``、``metadata.media[]``、消息内 ``media[]``。
    消息内声明未带 ``message_ref`` 时，从所在消息的会话与可靠 ID 推导。
    ``relative_path`` 只允许输入目录内的受控相对路径：拒绝绝对路径、``..``、
    链接/联接点、Windows 设备名、越界与非法字符；``source_path`` 由它解析。
    不合格条目跳过并记入 ``warnings``（含 code/message/origin/index）。
    """
    if not isinstance(data, dict):
        raise ValueError("导出数据必须是 JSON 对象")
    input_path = Path(input_dir)
    if not input_path.is_dir():
        raise ValueError("输入目录不存在或不是目录")
    try:
        root = input_path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("输入目录无法解析") from exc
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    messages = data.get("messages") if isinstance(data.get("messages"), list) else []
    warnings: list[dict] = []
    candidates: list[dict] = []

    def add_warning(code: str, message: str, origin: str, index: int, **extra) -> None:
        warnings.append({"code": code, "message": message, "origin": origin,
                         "index": index, **extra})

    def handle(item, origin: str, index: int, derived_ref: dict | None = None) -> None:
        if not isinstance(item, dict):
            add_warning("invalid_entry", "媒体声明必须是对象", origin, index)
            return
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in MEDIA_KINDS:
            add_warning("invalid_kind", "媒体 kind 只能是 voice/video/file", origin, index)
            return
        slot = item.get("slot")
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            add_warning("invalid_slot", "slot 必须是非负整数", origin, index)
            return
        original_name = item.get("original_name")
        if (not isinstance(original_name, str) or not original_name.strip()
                or "\x00" in original_name or len(original_name) > 512):
            add_warning("invalid_original_name", "original_name 必须是非空且不超过 512 字符的字符串",
                        origin, index)
            return
        size = item.get("bytes")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            add_warning("invalid_bytes", "bytes 必须是非负整数", origin, index)
            return
        sha = item.get("sha256")
        if not isinstance(sha, str) or not SHA256_RE.fullmatch(sha.strip().lower()):
            add_warning("invalid_sha256", "sha256 必须是 64 位十六进制字符串", origin, index)
            return
        sha = sha.strip().lower()
        raw_relative = item.get("relative_path")
        relative, path_error = _normalize_relative_path(raw_relative)
        if relative is None:
            add_warning("invalid_relative_path", f"relative_path 不合法：{path_error}",
                        origin, index,
                        relative_path=raw_relative if isinstance(raw_relative, str) else "")
            return
        source, resolve_error = _resolve_candidate_path(root, relative)
        if source is None:
            add_warning("invalid_relative_path", f"relative_path 不合法：{resolve_error}",
                        origin, index, relative_path=relative)
            return
        if not source.is_file():
            add_warning("source_missing", "relative_path 指向的文件不存在", origin, index,
                        relative_path=relative)
        raw_ref = item.get("message_ref")
        if raw_ref is not None and not isinstance(raw_ref, dict):
            add_warning("invalid_message_ref", "message_ref 必须是对象", origin, index)
        ref = dict(raw_ref) if isinstance(raw_ref, dict) else {}
        if derived_ref:
            if ref.get("server_id") or (ref.get("source_database") and ref.get("local_id")):
                merged = dict(ref)
                if not merged.get("chat_username") and derived_ref.get("chat_username"):
                    merged["chat_username"] = derived_ref["chat_username"]
            else:
                merged = dict(derived_ref)
                for key, value in ref.items():
                    if value not in (None, ""):
                        merged[key] = value
            ref = merged
        if not ref.get("chat_username") and isinstance(metadata.get("chat_username"), str):
            ref["chat_username"] = metadata["chat_username"]
        duration = item.get("duration_ms")
        if duration is not None and (
                not isinstance(duration, int) or isinstance(duration, bool) or duration < 0):
            add_warning("invalid_duration_ms", "duration_ms 必须是非负整数", origin, index)
            duration = None
        evidence = item.get("source_evidence")
        if not isinstance(evidence, str):
            evidence = ""
        candidate = {
            "kind": kind, "slot": slot, "original_name": original_name,
            "bytes": size, "sha256": sha, "relative_path": relative,
            "source_path": str(source), "message_ref": ref,
            "origin": origin, "origin_index": index,
        }
        if duration is not None:
            candidate["duration_ms"] = duration
        if evidence:
            candidate["source_evidence"] = evidence
        candidates.append(candidate)

    top = data.get("media")
    if top is not None:
        if isinstance(top, list):
            for index, item in enumerate(top):
                handle(item, "media", index)
        else:
            add_warning("invalid_media_list", "顶层 media 必须是数组", "media", 0)
    meta_media = metadata.get("media")
    if meta_media is not None:
        if isinstance(meta_media, list):
            for index, item in enumerate(meta_media):
                handle(item, "metadata.media", index)
        else:
            add_warning("invalid_media_list", "metadata.media 必须是数组", "metadata.media", 0)
    for message_index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        embedded = message.get("media")
        if embedded is None:
            continue
        origin = f"messages[{message_index}].media"
        if not isinstance(embedded, list):
            add_warning("invalid_media_list", "消息内 media 必须是数组", origin, 0)
            continue
        derived = _derive_ref(message, metadata)
        for index, item in enumerate(embedded):
            handle(item, origin, index, derived_ref=derived)
    return {"candidates": candidates, "warnings": warnings}
