"""合成媒体与原消息的关联矩阵。

只按会话 + 可靠消息标识关联；名称、大小、哈希和同秒时间都不能单独作为
消息身份。文件只接受 appmsg 的 file 子类，不把所有 local_type=49 当附件。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import xml.etree.ElementTree as ET


APP_KINDS = {
    4: "video_link", 5: "link", 6: "file", 19: "chat_history", 33: "mini_program",
    36: "mini_program", 51: "finder", 53: "finder_live", 57: "quote",
}


def _text(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def normalize_local_type(value) -> str:
    raw = _text(value).strip()
    if raw.isdigit():
        try:
            return str(int(raw) & 0xFFFF)
        except (ValueError, OverflowError):
            return raw
    return raw


def valid_server_id(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    raw = _text(value).strip()
    if not raw.isdigit() or int(raw) <= 0:
        return None
    return raw


def app_message_kind(message: dict) -> str:
    app = message.get("app_message")
    if isinstance(app, dict) and isinstance(app.get("kind"), str):
        return app["kind"]
    content = message.get("content")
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


def message_media_kind(message: dict) -> str | None:
    local_type = normalize_local_type(message.get("local_type"))
    if local_type == "34":
        return "voice"
    if local_type == "43":
        return "video"
    if local_type == "49" and app_message_kind(message) == "file":
        return "file"
    return None


def message_key(message: dict) -> tuple | None:
    chat = _text(message.get("chat_username"))
    server = valid_server_id(message.get("server_id"))
    if chat and server:
        return ("server", chat, server)
    source = _text(message.get("source_database"))
    local = _text(message.get("local_id"))
    if chat and source and local:
        return ("local", chat, source, local)
    return None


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


def _resolve_message(message: dict, by_server: dict, by_local: dict, ambiguous: set):
    chat = _text(message.get("chat_username"))
    server = valid_server_id(message.get("server_id"))
    if server:
        key = (chat, server)
        if key in ambiguous:
            return None, "message_ambiguous"
        return by_server.get(key), ("missing_message" if key not in by_server else "")
    source = _text(message.get("source_database"))
    local = _text(message.get("local_id"))
    if chat and source and local:
        key = (chat, source, local)
        if key in ambiguous:
            return None, "message_ambiguous"
        return by_local.get(key), ("missing_message" if key not in by_local else "")
    return None, "unverified_reference"


def _message_label(message: dict) -> str:
    server = valid_server_id(message.get("server_id"))
    if server:
        return f"server:{server}"
    source = _text(message.get("source_database"))
    local = _text(message.get("local_id"))
    return f"local:{source}:{local}" if source and local else "unverified"


def match_media(messages: list[dict], candidates: list[dict], *, hash_files: bool = True) -> dict:
    """返回逐条关联矩阵；任何不确定项都不自动挂接。"""
    by_server: dict[tuple, dict] = {}
    by_local: dict[tuple, dict] = {}
    ambiguous: set[tuple] = set()
    for message in messages:
        chat = _text(message.get("chat_username"))
        server = valid_server_id(message.get("server_id"))
        if chat and server:
            key = (chat, server)
            if key in by_server:
                ambiguous.add(key)
            by_server[key] = message
        source, local = _text(message.get("source_database")), _text(message.get("local_id"))
        if chat and source and local:
            key = (chat, source, local)
            if key in by_local:
                ambiguous.add(key)
            by_local[key] = message

    rows: list[dict] = []
    evaluated: list[dict] = []
    attempted: set[tuple] = set()
    for index, candidate in enumerate(candidates):
        kind = _text(candidate.get("kind"))
        slot = candidate.get("slot", 0)
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            slot = 0
        original_name = _text(candidate.get("original_name"))
        ref = candidate.get("message_ref") if isinstance(candidate.get("message_ref"), dict) else {}
        message, error = _resolve_message(ref, by_server, by_local, ambiguous)
        row = {"candidate_index": index, "kind": kind, "slot": slot,
               "original_name": original_name, "status": "", "reason": ""}
        if message is None:
            row.update(status="unverified_reference" if error == "unverified_reference" else error,
                       reason=error)
            rows.append(row)
            continue
        row.update(message_id=message.get("id"), message_ref=_message_label(message),
                   chat_username=message.get("chat_username"))
        expected_kind = message_media_kind(message)
        if expected_kind is None or expected_kind != kind:
            row.update(status="kind_mismatch", reason=f"message_kind={expected_kind or 'none'}",
                       expected_kind=expected_kind or "")
            rows.append(row)
            continue
        attempted.add((message.get("id"), kind, slot))
        source_path = candidate.get("source_path")
        if not source_path:
            row.update(status="missing_source", reason="source_path_missing")
            rows.append(row)
            evaluated.append(row)
            continue
        source = Path(source_path)
        if not source.is_file():
            row.update(status="missing_source", reason="source_file_missing")
            rows.append(row)
            evaluated.append(row)
            continue
        actual_sha, actual_bytes = _file_digest(source) if hash_files else (
            _text(candidate.get("sha256")), candidate.get("bytes", 0))
        expected_sha = _text(candidate.get("sha256"))
        expected_bytes = candidate.get("bytes")
        if expected_sha and expected_sha != actual_sha:
            row.update(status="digest_mismatch", reason="sha256_mismatch",
                       expected_sha256=expected_sha, actual_sha256=actual_sha)
            rows.append(row)
            evaluated.append(row)
            continue
        if isinstance(expected_bytes, int) and not isinstance(expected_bytes, bool) and expected_bytes != actual_bytes:
            row.update(status="digest_mismatch", reason="bytes_mismatch",
                       expected_bytes=expected_bytes, actual_bytes=actual_bytes)
            rows.append(row)
            evaluated.append(row)
            continue
        row.update(status="candidate", sha256=actual_sha, bytes=int(actual_bytes),
                   source_path=str(source))
        rows.append(row)
        evaluated.append(row)

    grouped: dict[tuple, list[dict]] = {}
    for row in evaluated:
        if row["status"] == "candidate":
            grouped.setdefault((row["message_id"], row["kind"], row["slot"]), []).append(row)

    # 将候选组折叠为 matched/conflict；失败候选保留原状态。
    final_rows: list[dict] = [row for row in rows if row["status"] != "candidate"]
    for key, group in grouped.items():
        shas = {row["sha256"] for row in group}
        if len(shas) > 1:
            final_rows.append({"message_id": key[0], "kind": key[1], "slot": key[2],
                               "status": "conflict", "reason": "multiple_candidates_different_content",
                               "candidate_count": len(group),
                               "candidate_sha256": sorted(shas),
                               "original_names": [row["original_name"] for row in group]})
        else:
            first = group[0]
            final_rows.append({**first, "status": "matched", "reason": "",
                               "candidate_count": len(group),
                               "deduplicated_candidates": len(group) - 1})

    # 消息声明了媒体但没有任何候选（包括失败候选）时记为 missing。
    for message in messages:
        kind = message_media_kind(message)
        if kind is None:
            continue
        key = (message.get("id"), kind, 0)
        if key not in attempted and not any(
                row.get("message_id") == message.get("id") and row.get("kind") == kind
                and row.get("slot") == 0 and row.get("status") == "matched" for row in final_rows):
            final_rows.append({"message_id": message.get("id"), "message_ref": _message_label(message),
                               "chat_username": message.get("chat_username"), "kind": kind, "slot": 0,
                               "status": "missing", "reason": "no_candidate"})

    # 给失败候选补上消息引用，便于矩阵阅读。
    message_by_id = {message.get("id"): message for message in messages}
    for row in final_rows:
        message = message_by_id.get(row.get("message_id"))
        if message is not None and "message_ref" not in row:
            row["message_ref"] = _message_label(message)
            row["chat_username"] = message.get("chat_username")

    statuses = ("matched", "missing", "conflict", "kind_mismatch", "missing_source",
                "digest_mismatch", "missing_message", "message_ambiguous", "unverified_reference")
    summary = {status: sum(1 for row in final_rows if row["status"] == status) for status in statuses}
    summary["expected_media_messages"] = sum(1 for message in messages if message_media_kind(message))
    summary["matched_messages"] = len({row["message_id"] for row in final_rows
                                       if row["status"] == "matched" and row.get("message_id") is not None})
    objects: dict[str, dict] = {}
    for row in final_rows:
        if row["status"] == "matched" and row.get("sha256"):
            objects.setdefault(row["sha256"], {"sha256": row["sha256"], "bytes": row["bytes"],
                                               "kind": row["kind"], "source_path": row["source_path"]})
    summary["unique_objects"] = len(objects)
    final_rows.sort(key=lambda row: (row.get("message_id") is None, row.get("message_id") or 0,
                                     row.get("kind", ""), row.get("slot", 0), row.get("candidate_index", 0)))
    return {"rows": final_rows, "summary": summary, "objects": objects}
