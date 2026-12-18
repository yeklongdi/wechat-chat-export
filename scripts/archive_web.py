"""资料库的固定离线网页发布、健康检查与独立另存导出。"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import mmap
import os
from pathlib import Path
import shutil
import sqlite3
import uuid

import render_html
from archive_schema import (
    ArchiveError, PAGE_NAME, SHANGHAI, ensure_private_dir, iso_ts, now_iso, read_object,
)
from archive_state import (
    best_asset_map, chat_stats, gaps_to_iso, message_columns,
)
from export_paths import IMAGE_PATH, safe_path


class PageFailure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _file_sha(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def page_dir(lib_dir, chat_id: str) -> Path:
    return Path(lib_dir) / "pages" / chat_id


def _image_label(info: dict) -> str:
    if info["status"] == "missing":
        return "[图片(本地缺失)]"
    if info["status"] == "failed":
        return f"[图片(导出失败: {info['reason']})]"
    variant = "原图" if info.get("variant") == "original" else "缩略图"
    return f"[图片({variant}): {info['relative_path']}]"


def _completeness(stats: dict, images_enabled: bool) -> str:
    if not stats["message_count"]:
        return "empty"
    if (stats["pending_conflicts"] or stats["unresolved_sender_count"]
            or stats["unresolved_reference_count"]
            or stats.get("image_missing") or stats.get("image_failed")):
        return "partial"
    if images_enabled and stats["image_total"] > stats["image_available"]:
        return "partial"
    return "complete"


def _page_meta(con, chat, stats, generated_at: str) -> dict:
    bounds = con.execute("SELECT MIN(timestamp),MAX(timestamp) FROM messages WHERE chat_id=?", (chat["id"],)).fetchone()
    if bounds[0] is not None:
        start, end = int(bounds[0]), int(bounds[1]) + 1
    else:
        coverage = con.execute("SELECT MIN(start_ts),MAX(end_ts) FROM coverage WHERE chat_id=?", (chat["id"],)).fetchone()
        if coverage[0] is not None:
            start, end = int(coverage[0]), int(coverage[1])
        elif chat["archive_start"] is None and chat["continuous_until"] is None:
            start = end = None
        else:
            start = int(chat["archive_start"] or 0)
            end = int(chat["continuous_until"] or start)
    return {
        "chat": chat["name"], "chat_username": chat["username"], "chat_type": chat["chat_type"],
        "wechat_version": None, "timezone": "Asia/Shanghai",
        "range_start_inclusive": iso_ts(start) if start is not None else "",
        "range_end_exclusive": iso_ts(end) if end is not None else "",
        "message_count": stats["message_count"], "forwarded_message_count": stats["forwarded_count"],
        "unresolved_sender_count": stats["unresolved_sender_count"],
        "unresolved_reference_count": stats["unresolved_reference_count"],
        "source": "本地资料库归档", "completeness": _completeness(stats, bool(chat["images_enabled"])),
        "archive": {
            "generated_at": generated_at, "message_count": stats["message_count"],
            "forwarded_count": stats["forwarded_count"], "pending_conflicts": stats["pending_conflicts"],
            "known_gaps": gaps_to_iso(stats["known_gaps"]),
            "unresolved_reference_count": stats["unresolved_reference_count"],
            "image_total": stats["image_total"], "image_available": stats["image_available"],
        },
    }


def _copy_object(lib_dir, sha256: str, ext: str, target: Path) -> None:
    try:
        data = read_object(lib_dir, sha256, ext)
    except (OSError, ValueError) as exc:
        raise PageFailure("object_corrupt", "资料库中的图片对象缺失或摘要不一致") from exc
    ensure_private_dir(target.parent)
    temp = target.parent / (".img_" + uuid.uuid4().hex)
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def _ensure_page_image(con, lib_dir, chat_id: int, directory: Path, sha256: str, ext: str,
                       size: int, now: str) -> str:
    row = con.execute("SELECT * FROM page_images WHERE chat_id=? AND asset_sha256=?", (chat_id, sha256)).fetchone()
    if row is not None:
        relative = row["relative_path"]
        target = directory / relative
        if not IMAGE_PATH.fullmatch(relative):
            raise PageFailure("page_image_path", "网页图片路径不合法")
        if not target.exists() and not target.is_symlink():
            _copy_object(lib_dir, sha256, ext, target)
            return relative
        if not safe_path(directory, target):
            raise PageFailure("page_image_path", "网页图片路径不合法")
        if target.is_file() and _file_sha(target) == sha256:
            return relative
        # 同名文件内容不符：不覆盖旧文件，改用新的稳定序号。
    seq = con.execute("SELECT COALESCE(MAX(seq),0) FROM page_images WHERE chat_id=?", (chat_id,)).fetchone()[0] + 1
    while True:
        relative = f"images/{seq:04d}_{sha256[:12]}.{ext}"
        target = directory / relative
        if not target.exists() and not target.is_symlink():
            _copy_object(lib_dir, sha256, ext, target)
            break
        if not safe_path(directory, target):
            raise PageFailure("page_image_path", "网页图片路径不合法")
        if target.is_file() and _file_sha(target) == sha256:
            break
        seq += 1
    if row is not None:
        con.execute("UPDATE page_images SET seq=?,relative_path=? WHERE chat_id=? AND asset_sha256=?",
                    (seq, relative, chat_id, sha256))
    else:
        con.execute(
            "INSERT INTO page_images (chat_id,asset_sha256,seq,relative_path,created_at) VALUES (?,?,?,?,?)",
            (chat_id, sha256, seq, relative, now),
        )
    return relative


def prepare_page_images(con, lib_dir, chat_id: int, best_map: dict, now: str) -> tuple[dict, list]:
    directory = page_dir(lib_dir, con.execute("SELECT chat_id FROM chats WHERE id=?", (chat_id,)).fetchone()[0])
    ensure_private_dir(directory)
    page_paths: dict[str, str] = {}
    manifest: list[dict] = []
    for state in best_map.values():
        if state["status"] != "exported":
            continue
        sha256 = state["sha256"]
        if sha256 in page_paths:
            continue
        ensure_private_dir(directory / "images")
        relative = _ensure_page_image(con, lib_dir, chat_id, directory, sha256, state["ext"],
                                      state["bytes"], now)
        page_paths[sha256] = relative
        manifest.append({"relative_path": relative, "sha256": sha256, "bytes": state["bytes"]})
    return page_paths, manifest


def _iter_page_messages(con, chat_id: int, best_map: dict, page_paths: dict):
    for row in con.execute("SELECT id,payload,is_image FROM messages WHERE chat_id=? ORDER BY timestamp,id", (chat_id,)):
        payload = json.loads(row["payload"])
        if row["is_image"]:
            state = best_map.get(row["id"])
            if state is not None:
                if state["status"] == "exported":
                    info = {"status": "exported", "variant": state["variant"],
                            "relative_path": page_paths[state["sha256"]], "bytes": state["bytes"],
                            "sha256": state["sha256"], "deduplicated": False}
                elif state["status"] == "failed":
                    info = {"status": "failed", "reason": state.get("reason") or "decode_failed"}
                else:
                    info = {"status": "missing", "reason": state.get("reason") or "file_missing"}
                payload["image_export"] = info
                payload["media_exported"] = info["status"] == "exported"
                payload["content"] = _image_label(info)
        yield payload


def _verify_page_file(path: Path, expected: dict) -> bool:
    try:
        if path.stat().st_size != expected["html_bytes"]:
            return False
        with path.open("rb") as stream:
            head = stream.read(8192)
        if render_html.CSP.encode("utf-8") not in head:
            return False
        start_marker = render_html.DATA_TAG.encode("utf-8")
        end_marker = b"</script>"
        with path.open("rb") as stream:
            file_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        if file_hash != expected["html_sha256"]:
            return False
        with path.open("rb") as stream:
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                start = mapped.find(start_marker)
                if start < 0:
                    return False
                payload_start = start + len(start_marker)
                end = mapped.find(end_marker, payload_start)
                if end < 0:
                    return False
                payload_hash = hashlib.sha256(mapped[payload_start:end]).hexdigest()
        return payload_hash == expected["payload_sha256"]
    except (OSError, ValueError):
        return False


def _page_healthy(con, lib_dir, chat, pub) -> bool:
    if pub is None or pub["status"] != "published" or pub["published_version"] != chat["content_version"]:
        return False
    directory = page_dir(lib_dir, chat["chat_id"])
    target = directory / PAGE_NAME
    try:
        if not target.is_file() or target.stat().st_size != pub["page_bytes"]:
            return False
        if _file_sha(target) != pub["page_sha256"]:
            return False
        manifest = json.loads(pub["image_manifest"] or "[]")
        if not isinstance(manifest, list):
            return False
        for item in manifest:
            if not isinstance(item, dict):
                return False
            relative = item.get("relative_path")
            expected_sha = item.get("sha256")
            expected_bytes = item.get("bytes")
            if (not isinstance(relative, str) or not IMAGE_PATH.fullmatch(relative)
                    or not isinstance(expected_sha, str) or len(expected_sha) != 64
                    or not isinstance(expected_bytes, int) or isinstance(expected_bytes, bool)
                    or expected_bytes < 0):
                return False
            path = directory / relative
            if (not safe_path(directory, path) or not path.is_file()
                    or path.stat().st_size != expected_bytes or _file_sha(path) != expected_sha):
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _record_published(con, chat_id: int, version: int, expected: dict, manifest: list, now: str) -> None:
    con.execute(
        "INSERT INTO publications (chat_id,published_version,page_sha256,page_bytes,published_at,status,"
        "last_error,image_manifest,updated_at) VALUES (?,?,?,?,?,'published','',?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET published_version=excluded.published_version,"
        "page_sha256=excluded.page_sha256,page_bytes=excluded.page_bytes,published_at=excluded.published_at,"
        "status='published',last_error='',image_manifest=excluded.image_manifest,updated_at=excluded.updated_at",
        (chat_id, version, expected["html_sha256"], expected["html_bytes"], now,
         json.dumps(manifest, ensure_ascii=False, separators=(",", ":")), now),
    )


def _mark_pending(con, chat_id: int, error: str, now: str) -> None:
    con.execute(
        "INSERT INTO publications (chat_id,status,last_error,updated_at) VALUES (?, 'pending', ?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET status='pending',last_error=excluded.last_error,updated_at=excluded.updated_at",
        (chat_id, error, now),
    )


def publish_page(con, lib_dir, chat_id: int, *, force: bool = False, replace_modified: bool = False,
                 now: str | None = None) -> dict:
    """生成并安全替换该会话唯一的网页；失败时保留旧网页并标记待刷新。"""
    lib_dir = Path(lib_dir)
    now = now or now_iso()
    chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
    if chat is None:
        raise ArchiveError("page", "chat_not_found", "资料库中没有这个会话", "使用 status 查看已有会话")
    pub = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat_id,)).fetchone()
    directory = page_dir(lib_dir, chat["chat_id"])
    target = directory / PAGE_NAME
    if not force and _page_healthy(con, lib_dir, chat, pub):
        return {"page_status": "published", "reused": True, "page_file": str(target),
                "html_sha256": pub["page_sha256"], "html_bytes": pub["page_bytes"]}
    temp = None
    try:
        ensure_private_dir(directory)
        stats = chat_stats(con, chat_id)
        best_map = best_asset_map(con, chat_id)
        page_paths, manifest = prepare_page_images(con, lib_dir, chat_id, best_map, now)
        con.commit()
        meta = _page_meta(con, chat, stats, now)
        temp = directory / (".page_" + uuid.uuid4().hex + ".tmp")
        expected = render_html.render_html_to_file(
            meta, _iter_page_messages(con, chat_id, best_map, page_paths), temp, base_dir=directory)
        if expected["message_count"] != stats["message_count"] or not _verify_page_file(temp, expected):
            raise PageFailure("page_verify_failed", "网页回读校验失败")
        current_version = con.execute("SELECT content_version FROM chats WHERE id=?", (chat_id,)).fetchone()[0]
        if current_version != chat["content_version"]:
            raise PageFailure("version_changed", "资料内容在生成网页期间发生变化")
        existing_sha = _file_sha(target) if target.is_file() else ""
        if existing_sha == expected["html_sha256"]:
            temp.unlink(missing_ok=True)
            _record_published(con, chat_id, chat["content_version"], expected, manifest, now)
            con.commit()
            return {"page_status": "published", "reused": True, "page_file": str(target),
                    "html_sha256": expected["html_sha256"], "html_bytes": expected["html_bytes"]}
        if target.exists():
            if pub is not None and pub["page_sha256"] and existing_sha == pub["page_sha256"]:
                pass
            elif replace_modified:
                backup = directory / (
                    "聊天记录.手工修改-" + datetime.now(SHANGHAI).strftime("%Y%m%d_%H%M%S") + "-" + uuid.uuid4().hex[:4] + ".html")
                shutil.copy2(target, backup)
            else:
                raise PageFailure("page_modified", "网页文件被手工修改，已保留原文件")
        os.replace(temp, target)
        if _file_sha(target) != expected["html_sha256"]:
            raise PageFailure("page_verify_failed", "网页替换后摘要不一致")
        _record_published(con, chat_id, chat["content_version"], expected, manifest, now)
        con.commit()
        return {"page_status": "published", "reused": False, "page_file": str(target),
                "html_sha256": expected["html_sha256"], "html_bytes": expected["html_bytes"]}
    except PageFailure as exc:
        con.rollback()
        _mark_pending(con, chat_id, exc.code, now)
        con.commit()
        return {"page_status": "pending", "reused": False, "page_file": str(target),
                "error": exc.code, "message": exc.message,
                "old_page_preserved": target.is_file()}
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError):
        con.rollback()
        _mark_pending(con, chat_id, "page_failed", now)
        con.commit()
        return {"page_status": "pending", "reused": False, "page_file": str(target),
                "error": "page_failed", "message": "网页生成或替换失败，旧网页保持不变",
                "old_page_preserved": target.is_file()}
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def export_chat(con, lib_dir, chat_id: int, output_dir, *, include_images: bool = True,
                include_html: bool = True, now: str | None = None) -> dict:
    """把资料库中的一个会话另存为独立 TXT、JSON、验证报告、网页及图片。"""
    import export_wechat

    lib_dir = Path(lib_dir)
    now = now or now_iso()
    chat = con.execute("SELECT * FROM chats WHERE id=?", (chat_id,)).fetchone()
    if chat is None:
        raise ArchiveError("export", "chat_not_found", "资料库中没有这个会话", "使用 status 查看已有会话")
    stats = chat_stats(con, chat_id)
    best_map = best_asset_map(con, chat_id)
    messages: list[dict] = []
    copies: list[tuple[str, str, str]] = []
    saved: dict[str, str] = {}
    for row in con.execute("SELECT id,payload,is_image FROM messages WHERE chat_id=? ORDER BY timestamp,id", (chat_id,)):
        payload = json.loads(row["payload"])
        if row["is_image"]:
            state = best_map.get(row["id"])
            if include_images:
                if state and state["status"] == "exported":
                    sha256, ext = state["sha256"], state["ext"]
                    duplicate = sha256 in saved
                    if not duplicate:
                        relative = f"images/{len(saved)+1:04d}_{sha256[:12]}.{ext}"
                        saved[sha256] = relative
                        copies.append((relative, sha256, ext))
                    info = {"status": "exported", "relative_path": saved[sha256], "bytes": state["bytes"],
                            "sha256": sha256, "deduplicated": duplicate, "variant": state["variant"]}
                elif state and state["status"] == "failed":
                    info = {"status": "failed", "reason": state.get("reason") or "decode_failed"}
                else:
                    info = {"status": "missing", "reason": (state or {}).get("reason") or "not_archived"}
                payload["image_export"] = info
                payload["media_exported"] = info["status"] == "exported"
                payload["content"] = _image_label(info)
            else:
                payload.pop("image_export", None)
                payload.pop("media_exported", None)
                payload["content"] = "[图片]"
        messages.append(payload)

    bounds = con.execute("SELECT MIN(timestamp),MAX(timestamp) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()
    if bounds[0] is not None:
        start, end = int(bounds[0]), int(bounds[1]) + 1
    else:
        coverage = con.execute("SELECT MIN(start_ts),MAX(end_ts) FROM coverage WHERE chat_id=?", (chat_id,)).fetchone()
        if coverage[0] is not None:
            start, end = int(coverage[0]), int(coverage[1])
        elif chat["archive_start"] is None and chat["continuous_until"] is None:
            start = end = None
        else:
            start = int(chat["archive_start"] or 0)
            end = int(chat["continuous_until"] or start)
    meta = {
        "chat": chat["name"], "chat_username": chat["username"], "chat_type": chat["chat_type"],
        "wechat_version": None, "timezone": "Asia/Shanghai",
        "range_start_inclusive": iso_ts(start) if start is not None else "",
        "range_end_exclusive": iso_ts(end) if end is not None else "",
        "message_count": len(messages),
        "forwarded_message_count": sum(len(item.get("forwarded_messages") or []) for item in messages),
        "source": "本地资料库归档", "source_modified": False, "plaintext_database_saved": False,
        "keys_saved": False, "contacts_available": True,
        "unresolved_sender_count": stats["unresolved_sender_count"],
        "scope_note": "由本地资料库另存的独立副本；网页与图片可一并移动。",
        "shards": [],
        "archive": {
            "generated_at": now, "message_count": stats["message_count"],
            "forwarded_count": stats["forwarded_count"], "pending_conflicts": stats["pending_conflicts"],
            "known_gaps": gaps_to_iso(stats["known_gaps"]),
            "unresolved_reference_count": stats["unresolved_reference_count"],
            "image_total": stats["image_total"], "image_available": stats["image_available"],
        },
    }
    output_dir = Path(output_dir).expanduser().resolve()
    try:
        txt_path, json_path = export_wechat.write_exports(output_dir, meta, messages,
                                                          images_requested=include_images)
        if copies:
            export_wechat.private_output_folder(output_dir / "images")
            for relative, sha256, ext in copies:
                data = read_object(lib_dir, sha256, ext)
                with (output_dir / relative).open("xb") as stream:
                    stream.write(data)
        html_path = render_html.write_html_export(json_path) if include_html else None
        report = export_wechat.validate_exports(txt_path, json_path, html_path)
    except (OSError, ValueError, RuntimeError, sqlite3.DatabaseError) as exc:
        raise ArchiveError("export", "export_failed", "另存导出失败", "检查输出目录权限或可用空间") from exc
    result = {**report, "status": "complete", "chat": chat["name"], "chat_username": chat["username"],
              "messages": len(messages), "expanded_messages": report["forwarded_message_count"],
              "text_file": str(txt_path), "json_file": str(json_path),
              "validation_file": str(output_dir / "验证报告.json")}
    if html_path is not None:
        result["html_file"] = str(html_path)
    return result
