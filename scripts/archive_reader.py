"""v4.1–v4.3 本地只读阅读服务：仅回环地址、随机令牌、严格 CSP、零外部资源。"""
from __future__ import annotations

from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
import traceback
from urllib.parse import parse_qs, quote, unquote, urlsplit
import urllib.error
import urllib.request
import webbrowser

import archive_schema as schema
import archive_search as search
import archive_state as state
import archive_stats as stats
import archive_taxonomy as taxonomy
import archive_web as web
from archive_schema import ArchiveError, ensure_private_dir, iso_ts, now_iso, parse_iso
from check_env import VERSION
from export_paths import IMAGE_PATH, resource_file, safe_path

READER_HTML = resource_file("reader.html")
STATE_FILE = "reader.state"
MAX_QUERY_STRING = 4096
MAX_BODY = 8192
CHAT_ID_RE = re.compile(r"chat_[0-9a-f]{8}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
READER_CSP = ("default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
              "media-src 'self'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
              "form-action 'none'; frame-ancestors 'none'")
CHAT_CSP = ("default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
            "media-src 'self'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
CONTENT_TYPES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
MEDIA_PATH_RE = re.compile(r"^media/(voice|video|files)/[^/\\]+$")
MEDIA_CONTENT_TYPES = {
    "wav": "audio/wav", "mp3": "audio/mpeg", "ogg": "audio/ogg", "flac": "audio/flac",
    "amr": "audio/amr", "amr-wb": "audio/amr", "mp4": "video/mp4", "webm": "video/webm",
    "avi": "video/x-msvideo", "mov": "video/quicktime",
}


def _media_content_type(kind: str, container: str, ext: str = "") -> str:
    if kind == "file":
        return "application/octet-stream"
    key = (container or ext or "").lower()
    return MEDIA_CONTENT_TYPES.get(key, "application/octet-stream")


def _query_one(query: dict, name: str, default: str = "") -> str:
    values = query.get(name)
    return values[0] if values else default


def _parse_int(value: str, name: str, default: int, low: int, high: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ArchiveError("reader", "invalid_arguments", f"{name} 不是整数", "检查查询参数") from exc
    if number < low or number > high:
        raise ArchiveError("reader", "invalid_arguments", f"{name} 超出范围", f"取 {low}–{high}")
    return number


def _parse_range(start_value: str, end_value: str) -> tuple[int | None, int | None]:
    """阅读器日期输入按北京时间；仅日期结束值按次日零点（含当天）。"""
    start = end = None
    try:
        if start_value:
            start = int(parse_iso(start_value).timestamp())
        if end_value:
            raw = end_value.strip()
            parsed = parse_iso(raw)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                parsed = parsed + timedelta(days=1)
            end = int(parsed.timestamp())
    except (ValueError, TypeError, OverflowError) as exc:
        raise ArchiveError("reader", "invalid_arguments", "时间范围格式无效", "使用 ISO 日期或时间") from exc
    if start is not None and end is not None and start >= end:
        raise ArchiveError("reader", "invalid_arguments", "时间范围无效", "开始时间必须早于结束时间")
    return start, end


def _parse_byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """解析单个 HTTP bytes Range；多区间、越界或非法值返回 ValueError。"""
    if not header:
        return None
    raw = header.strip()
    if not raw.startswith("bytes=") or "," in raw or size <= 0:
        raise ValueError("invalid_range")
    spec = raw[6:].strip()
    if "-" not in spec:
        raise ValueError("invalid_range")
    start_text, end_text = spec.split("-", 1)
    try:
        if not start_text:
            suffix = int(end_text)
            if suffix <= 0:
                raise ValueError("invalid_range")
            start, end = max(0, size - suffix), size - 1
        elif not end_text:
            start, end = int(start_text), size - 1
        else:
            start, end = int(start_text), int(end_text)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_range") from exc
    if start < 0 or end < start or end >= size:
        raise ValueError("invalid_range")
    return start, end


def _image_counts(con: sqlite3.Connection, chat_id: int) -> dict:
    total = con.execute("SELECT COUNT(*) FROM messages WHERE chat_id=? AND is_image=1", (chat_id,)).fetchone()[0]
    available = con.execute(
        "SELECT COUNT(DISTINCT ma.message_id) FROM message_assets ma JOIN messages m ON m.id=ma.message_id "
        "WHERE m.chat_id=? AND m.is_image=1 AND ma.asset_sha256 IS NOT NULL", (chat_id,)).fetchone()[0]
    missing = con.execute(
        "SELECT COUNT(*) FROM messages m WHERE m.chat_id=? AND m.is_image=1 "
        "AND NOT EXISTS (SELECT 1 FROM message_assets ma WHERE ma.message_id=m.id AND ma.asset_sha256 IS NOT NULL) "
        "AND EXISTS (SELECT 1 FROM message_assets ma WHERE ma.message_id=m.id AND ma.variant='missing')",
        (chat_id,)).fetchone()[0]
    failed = con.execute(
        "SELECT COUNT(*) FROM messages m WHERE m.chat_id=? AND m.is_image=1 "
        "AND NOT EXISTS (SELECT 1 FROM message_assets ma WHERE ma.message_id=m.id AND ma.asset_sha256 IS NOT NULL) "
        "AND EXISTS (SELECT 1 FROM message_assets ma WHERE ma.message_id=m.id AND ma.variant='failed')",
        (chat_id,)).fetchone()[0]
    return {"image_total": total, "image_available": available,
            "image_missing": missing, "image_failed": failed}


def _taxonomy_map(con: sqlite3.Connection, info: dict) -> dict:
    if int(info.get("format_version", 0)) < 2:
        return {}
    return taxonomy.chat_taxonomy_map(con)


def _categories(con: sqlite3.Connection, info: dict) -> list[dict]:
    if int(info.get("format_version", 0)) < 2:
        return []
    return taxonomy.list_categories(con)


def _tags(con: sqlite3.Connection, info: dict) -> list[dict]:
    if int(info.get("format_version", 0)) < 2:
        return []
    return taxonomy.list_tags(con)


def _chat_card(con: sqlite3.Connection, chat, tax: dict) -> dict:
    stats_row = state.chat_stats(con, chat["id"])
    # 首页只取一次 best_asset_map，避免为缺图/失败图再扫四遍消息表。
    best = state.best_asset_map(con, chat["id"])
    images = {
        "image_total": stats_row["image_total"],
        "image_available": stats_row["image_available"],
        "image_missing": sum(1 for item in best.values() if item.get("status") == "missing"),
        "image_failed": sum(1 for item in best.values() if item.get("status") == "failed"),
    }
    last = con.execute("SELECT MAX(timestamp) FROM messages WHERE chat_id=?", (chat["id"],)).fetchone()[0]
    publication = con.execute("SELECT * FROM publications WHERE chat_id=?", (chat["id"],)).fetchone()
    return {
        "chat_id": chat["chat_id"], "name": chat["name"], "chat_type": chat["chat_type"],
        "message_count": stats_row["message_count"], "forwarded_count": stats_row["forwarded_count"],
        "last_message_at": iso_ts(last) if last is not None else "",
        "last_checked_at": chat["last_checked_at"], "updated_at": chat["updated_at"],
        "page_status": chat["page_status"], "page_published_at": publication["published_at"] if publication else "",
        "pending_conflicts": stats_row["pending_conflicts"],
        "known_gaps": state.gaps_to_iso(stats_row["known_gaps"]),
        "unresolved_sender_count": stats_row["unresolved_sender_count"],
        "unresolved_reference_count": stats_row["unresolved_reference_count"],
        "media_total": stats_row.get("media_total", 0), "media_saved": stats_row.get("media_saved", 0),
        "media_missing": stats_row.get("media_missing", 0), "media_failed": stats_row.get("media_failed", 0),
        "media_review": stats_row.get("media_review", 0),
        **images,
        "category": tax.get("category"), "tags": tax.get("tags", []),
    }


class ReaderHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, lib_dir: Path, token: str):
        self.lib_dir = Path(lib_dir)
        self.token = token
        super().__init__(address, handler)


class ReaderHandler(BaseHTTPRequestHandler):
    server_version = "WeChatArchiveReader/" + VERSION
    sys_version = ""

    def log_message(self, *_args):
        # 不把令牌、查询词或聊天内容写进访问日志。
        return

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _send(self, status: int, body: bytes, content_type: str, *, csp: str = "",
              cache: str = "no-store", head: bool = False, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", cache)
        if csp:
            self.send_header("Content-Security-Policy", csp)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _serve_file(self, path: Path, *, content_type: str, head: bool = False,
                    cache: str = "private, max-age=3600", disposition: str = "",
                    etag: str = "") -> None:
        """流式返回受控对象，支持 HEAD、单区间 Range、206 与 416。"""
        try:
            size = path.stat().st_size
        except OSError:
            self._error(404, "media_not_found", "媒体对象不存在", head=head)
            return
        if_range = self.headers.get("If-Range", "")
        selected = None
        try:
            if if_range and etag and if_range.strip() not in {etag, f'"{etag}"'}:
                selected = None
            else:
                selected = _parse_byte_range(self.headers.get("Range"), size)
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", "0")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            return
        if selected is None:
            start, end, status = 0, size - 1, 200
        else:
            start, end, status = selected[0], selected[1], 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if etag:
            self.send_header("ETag", f'"{etag}"')
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if head or length <= 0:
            return
        try:
            with path.open("rb") as stream:
                stream.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = stream.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: dict, *, head: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8",
                   csp="default-src 'none'; frame-ancestors 'none'", head=head)

    def _error(self, status: int, error_code: str, reason: str, hint: str = "", *, head: bool = False) -> None:
        self._json(status, {"status": "failed", "error_code": error_code, "reason": reason, "hint": hint}, head=head)

    def _open(self) -> sqlite3.Connection:
        return schema.open_library_readonly(self.server.lib_dir)

    def _handle(self, *, head: bool = False) -> None:
        if self.command not in {"GET", "HEAD"}:
            self._error(405, "method_not_allowed", "只读阅读器只支持 GET", "不要向阅读器提交写入请求", head=head)
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._error(400, "invalid_request", "请求体长度不合法", head=head)
            return
        if length > MAX_BODY:
            self._error(413, "request_too_large", "请求体过大", head=head)
            return
        if self.headers.get("Transfer-Encoding"):
            self._error(400, "invalid_request", "不支持分块请求体", head=head)
            return
        if len(self.path) > MAX_QUERY_STRING:
            self._error(414, "query_too_long", "查询参数过长", "缩短搜索词或筛选条件", head=head)
            return
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        if "\x00" in path or "\\" in path or any(part == ".." for part in path.split("/")):
            self._error(400, "invalid_path", "路径不合法", head=head)
            return
        host = self.headers.get("Host", "")
        if host not in self._allowed_hosts():
            self._error(403, "invalid_host", "只允许本机回环地址访问", "请从启动命令输出的 127.0.0.1 地址打开", head=head)
            return
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{item}" for item in self._allowed_hosts()}:
            self._error(403, "invalid_origin", "拒绝跨来源请求", head=head)
            return
        query = parse_qs(parsed.query, keep_blank_values=True)
        token = _query_one(query, "token") or self.headers.get("X-Reader-Token", "")
        if not token or not hmac.compare_digest(token, self.server.token):
            self._error(403, "invalid_token", "访问令牌无效或缺失", "请使用 serve 启动时输出的完整地址", head=head)
            return
        try:
            self._route(path, query, head=head)
        except ArchiveError as exc:
            status = 404 if exc.error_code in {"chat_not_found", "library_not_found"} else 400
            self._error(status, exc.error_code, exc.reason, exc.hint, head=head)
        except sqlite3.DatabaseError:
            self._error(500, "library_unreadable", "资料库暂时无法读取", "请检查资料库完整性或运行 checkup", head=head)
        except (OSError, ValueError):
            self._error(500, "reader_failed", "阅读器处理请求失败", "请重试或查看本地日志", head=head)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._error(500, "reader_failed", "阅读器处理请求失败", "请重试或查看本地日志", head=head)

    def do_GET(self):
        self._handle(head=False)

    def do_HEAD(self):
        self._handle(head=True)

    def do_POST(self):
        # 先读掉有界请求体再拒绝，避免 Windows 关闭带未读数据的连接时触发 RST。
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if 0 < length <= MAX_BODY:
            self.rfile.read(length)
        self._error(405, "method_not_allowed", "只读阅读器不支持写入", "写入请使用 archive.py CLI")

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _route(self, path: str, query: dict, *, head: bool = False) -> None:
        if path == "/health":
            self._health(head=head)
        elif path == "/api/meta":
            self._meta(head=head)
        elif path == "/api/chats":
            self._chats(query, head=head)
        elif path == "/api/search":
            self._search(query, head=head)
        elif path == "/api/stats":
            self._stats(query, head=head)
        elif path == "/api/images":
            self._images(query, head=head)
        elif path.startswith("/api/image/"):
            self._image(path[len("/api/image/"):], head=head)
        elif path == "/api/media":
            self._media(query, head=head)
        elif path.startswith("/media/"):
            self._media_file(path[len("/media/"):], head=head)
        elif path.startswith("/download/"):
            self._download(path[len("/download/"):], head=head)
        elif path in {"/", "/images", "/media", "/stats", "/search"}:
            self._reader_page(head=head)
        elif path.startswith("/chat/"):
            self._chat_route(path, query, head=head)
        else:
            self._error(404, "not_found", "页面不存在", head=head)

    def _reader_page(self, *, head: bool = False) -> None:
        if not READER_HTML.is_file():
            self._error(500, "reader_missing", "阅读器页面文件缺失", "请补齐 Skill 文件", head=head)
            return
        self._send(200, READER_HTML.read_bytes(), "text/html; charset=utf-8", csp=READER_CSP, head=head)

    def _health(self, *, head: bool = False) -> None:
        con = self._open()
        try:
            info = schema.library_info(con)
            index = search.index_status(con, self.server.lib_dir)
            self._json(200, {"status": "ok", "operation": "health", "version": VERSION,
                             "library_id": info["library_id"], "format_version": info["format_version"],
                             "readonly": True, "search_index": index, "time": now_iso()}, head=head)
        finally:
            con.close()

    def _meta(self, *, head: bool = False) -> None:
        con = self._open()
        try:
            info = schema.library_info(con)
            overview = stats.overview(con, self.server.lib_dir)
            categories = _categories(con, info)
            tags = _tags(con, info)
            index = search.index_status(con, self.server.lib_dir)
            self._json(200, {
                "status": "ok", "operation": "meta", "version": VERSION,
                "library_id": info["library_id"], "alias": info.get("alias", ""),
                "library_dir": str(self.server.lib_dir), "format_version": info["format_version"],
                "revision": info["revision"], "account_status": info["account_status"],
                "migration_required": int(info["format_version"]) < schema.FORMAT_VERSION,
                "overview": overview, "categories": categories, "tags": tags,
                "search_index": index, "readonly": True,
            }, head=head)
        finally:
            con.close()

    def _chats(self, query: dict, *, head: bool = False) -> None:
        category = _query_one(query, "category") or None
        tag = _query_one(query, "tag") or None
        sort = _query_one(query, "sort", "recent")
        if sort not in {"recent", "name", "messages"}:
            raise ArchiveError("reader", "invalid_arguments", "排序方式不合法", "使用 recent/name/messages")
        con = self._open()
        try:
            info = schema.library_info(con)
            if (category or tag) and int(info["format_version"]) < 2:
                raise ArchiveError("migration", "migration_required", "分类/标签需要先迁移资料库",
                                   "运行 archive.py migrate")
            allowed = taxonomy.chat_ids_for_filters(con, category, tag) if (category or tag) else None
            tax = _taxonomy_map(con, info)
            chats = state.list_chats(con)
            if allowed is not None:
                allowed_set = set(allowed)
                chats = [chat for chat in chats if chat["id"] in allowed_set]
            cards = [_chat_card(con, chat, tax.get(chat["id"], {"category": None, "tags": []})) for chat in chats]
            if sort == "name":
                cards.sort(key=lambda item: (item["name"].casefold(), item["chat_id"]))
            elif sort == "messages":
                cards.sort(key=lambda item: (-item["message_count"], item["name"].casefold()))
            else:
                cards.sort(key=lambda item: (item["last_message_at"] or "", item["name"].casefold()), reverse=True)
            self._json(200, {"status": "ok", "operation": "chats", "library_id": info["library_id"],
                             "chats": cards, "total": len(cards), "categories": _categories(con, info),
                             "tags": _tags(con, info), "filters": {"category": category or "all",
                                                                  "tag": tag or "", "sort": sort}},
                       head=head)
        finally:
            con.close()

    def _search(self, query: dict, *, head: bool = False) -> None:
        q = _query_one(query, "q").strip()
        con = self._open()
        try:
            info = schema.library_info(con)
            if not q:
                index = search.index_status(con, self.server.lib_dir)
                self._json(200, {"status": "ok", "operation": "search", "library_id": info["library_id"],
                                 "query": "", "total": 0, "limit": 20, "offset": 0,
                                 "mode": index.get("mode", ""), "results": [], "chat_counts": [],
                                 "index": index}, head=head)
                return
            allowed = None
            chat_selector = _query_one(query, "chat")
            if chat_selector:
                chat = state.resolve_chat(con, chat_selector)
                allowed = [chat["id"]]
            category = _query_one(query, "category") or None
            tag = _query_one(query, "tag") or None
            if category or tag:
                if int(info["format_version"]) < 2:
                    raise ArchiveError("migration", "migration_required", "分类/标签需要先迁移资料库",
                                       "运行 archive.py migrate")
                filtered = taxonomy.chat_ids_for_filters(con, category, tag)
                if filtered is not None:
                    allowed = filtered if allowed is None else [cid for cid in allowed if cid in set(filtered)]
            start, end = _parse_range(_query_one(query, "start"), _query_one(query, "end"))
            limit = _parse_int(_query_one(query, "limit"), "limit", 20, 1, 100)
            offset = _parse_int(_query_one(query, "offset"), "offset", 0, 0, 1_000_000)
            sort = _query_one(query, "sort", "relevance")
            result = search.search(
                con, self.server.lib_dir, query=q, chat_ids=allowed,
                sender=_query_one(query, "sender") or None,
                type_=_query_one(query, "type") or None,
                media_kind=_query_one(query, "media_kind") or None,
                media_status=_query_one(query, "media_status") or None,
                source=_query_one(query, "source") or "all",
                start=start, end=end, limit=limit, offset=offset, sort=sort,
            )
            tax = _taxonomy_map(con, info)
            for item in result["results"]:
                chat_row = con.execute("SELECT id FROM chats WHERE chat_id=?", (item["chat_id"],)).fetchone()
                item["category"] = tax.get(chat_row["id"], {}).get("category") if chat_row else None
                item["tags"] = tax.get(chat_row["id"], {}).get("tags", []) if chat_row else []
            result["library_id"] = info["library_id"]
            self._json(200, result, head=head)
        finally:
            con.close()

    def _stats(self, query: dict, *, head: bool = False) -> None:
        con = self._open()
        try:
            info = schema.library_info(con)
            overview = stats.overview(con, self.server.lib_dir)
            payload = {"status": "ok", "operation": "stats", "library_id": info["library_id"],
                       "overview": overview}
            selector = _query_one(query, "chat")
            if selector:
                chat = state.resolve_chat(con, selector)
                payload["chat"] = stats.chat_stats(con, chat["id"])
            self._json(200, payload, head=head)
        finally:
            con.close()

    def _images(self, query: dict, *, head: bool = False) -> None:
        selector = _query_one(query, "chat")
        variant = _query_one(query, "variant", "all")
        if variant not in {"all", "original", "thumbnail"}:
            raise ArchiveError("reader", "invalid_arguments", "图片版本筛选不合法", "使用 all/original/thumbnail")
        start, end = _parse_range(_query_one(query, "start"), _query_one(query, "end"))
        page = _parse_int(_query_one(query, "page"), "page", 1, 1, 100_000)
        limit = _parse_int(_query_one(query, "limit"), "limit", 60, 1, 200)
        con = self._open()
        try:
            info = schema.library_info(con)
            chats = [state.resolve_chat(con, selector)] if selector else state.list_chats(con)
            objects_root = self.server.lib_dir / "objects"
            items = []
            for chat in chats:
                best = state.best_asset_map(con, chat["id"])
                if not best:
                    continue
                rows = con.execute(
                    "SELECT id,chat_id,server_id,timestamp,payload FROM messages "
                    "WHERE chat_id=? AND is_image=1 ORDER BY timestamp,id", (chat["id"],)).fetchall()
                for row in rows:
                    asset = best.get(row["id"])
                    if not asset or asset["status"] != "exported":
                        continue
                    if variant != "all" and asset["variant"] != variant:
                        continue
                    if start is not None and row["timestamp"] < start:
                        continue
                    if end is not None and row["timestamp"] >= end:
                        continue
                    try:
                        path = schema.object_path(self.server.lib_dir, asset["sha256"], asset["ext"])
                        if (not safe_path(objects_root, path) or not path.is_file()
                                or path.stat().st_size != asset["bytes"]):
                            continue
                        payload = json.loads(row["payload"])
                    except (OSError, ValueError, TypeError):
                        continue
                    sender = (payload.get("display_sender") or payload.get("sender") or "未记录的发送方") if isinstance(payload, dict) else "未记录的发送方"
                    items.append({
                        "message_id": row["id"], "chat_id": chat["chat_id"], "chat": chat["name"],
                        "timestamp": row["timestamp"], "time": iso_ts(row["timestamp"]),
                        "sender": sender, "variant": asset["variant"], "sha256": asset["sha256"],
                        "ext": asset["ext"], "bytes": asset["bytes"],
                        "focus": search.focus_for_message(con, chat["id"], row["id"], row["server_id"], row["timestamp"]),
                    })
            items.sort(key=lambda item: (item["timestamp"], item["message_id"]), reverse=True)
            total = len(items)
            pages = max(1, (total + limit - 1) // limit)
            start_index = (page - 1) * limit
            page_items = items[start_index:start_index + limit]
            self._json(200, {"status": "ok", "operation": "images", "library_id": info["library_id"],
                             "items": page_items, "total": total, "page": page, "limit": limit,
                             "pages": pages, "has_more": page < pages, "variant": variant},
                       head=head)
        finally:
            con.close()

    def _image(self, sha: str, *, head: bool = False) -> None:
        if not SHA256_RE.fullmatch(sha):
            self._error(404, "image_not_found", "图片不存在", head=head)
            return
        con = self._open()
        try:
            asset = con.execute("SELECT sha256,ext,bytes FROM assets WHERE sha256=?", (sha,)).fetchone()
            referenced = con.execute("SELECT 1 FROM message_assets WHERE asset_sha256=? LIMIT 1", (sha,)).fetchone()
            if asset is None or referenced is None:
                self._error(404, "image_not_found", "图片不存在", head=head)
                return
            try:
                data = schema.read_object(self.server.lib_dir, asset["sha256"], asset["ext"])
            except (OSError, ValueError):
                self._error(404, "image_unavailable", "图片对象缺失或摘要不一致", "运行 checkup 查看详情", head=head)
                return
            self._send(200, data, CONTENT_TYPES.get(asset["ext"], "application/octet-stream"),
                       cache="private, max-age=3600", head=head)
        finally:
            con.close()

    def _media(self, query: dict, *, head: bool = False) -> None:
        selector = _query_one(query, "chat")
        kind = _query_one(query, "kind")
        status = _query_one(query, "status")
        keyword = _query_one(query, "q").strip().casefold()
        start, end = _parse_range(_query_one(query, "start"), _query_one(query, "end"))
        page = _parse_int(_query_one(query, "page"), "page", 1, 1, 100_000)
        limit = _parse_int(_query_one(query, "limit"), "limit", 60, 1, 200)
        if kind and kind not in {"voice", "video", "file"}:
            raise ArchiveError("reader", "invalid_arguments", "媒体类型不合法", "使用 voice/video/file")
        if status and status not in {"saved", "missing", "failed", "review", "not_requested",
                                     "playable", "unsupported", "not_generated"}:
            raise ArchiveError("reader", "invalid_arguments", "媒体状态不合法", "使用 saved/missing/failed/review/playable/unsupported")
        con = self._open()
        try:
            info = schema.library_info(con)
            chats = [state.resolve_chat(con, selector)] if selector else state.list_chats(con)
            try:
                import media_archive
            except ImportError:
                records = []
            else:
                archive = media_archive.MediaArchive(self.server.lib_dir, con=con, commit=False)
                records = []
                for chat in chats:
                    records.extend(archive.records(chat["id"]))
            items = []
            for record in records:
                if kind and record.get("kind") != kind:
                    continue
                archive_status = record.get("archive_status") or ""
                playback_status = record.get("playback_status") or ""
                if status and status not in {archive_status, playback_status}:
                    continue
                timestamp = int(record.get("timestamp") or 0)
                if start is not None and timestamp < start:
                    continue
                if end is not None and timestamp >= end:
                    continue
                name = record.get("original_name") or ""
                if keyword and keyword not in name.casefold():
                    continue
                message = con.execute(
                    "SELECT m.id,m.server_id,m.timestamp,m.payload,c.id AS chat_db_id,c.chat_id,c.name AS chat_name "
                    "FROM messages m JOIN chats c ON c.id=m.chat_id WHERE m.id=?",
                    (record["message_id"],)).fetchone()
                if message is None:
                    continue
                try:
                    payload = json.loads(message["payload"])
                except (TypeError, ValueError):
                    payload = {}
                sender = payload.get("display_sender") or payload.get("sender") or "未记录的发送方"
                token_q = quote(self.server.token, safe="")
                playback_sha = record.get("playback_sha256") or ""
                preferred_sha = record.get("preferred_sha256") or ""
                playback_url = ""
                if record.get("playback_status") == "playable" and playback_sha:
                    playback_url = f"/media/{playback_sha}?token={token_q}"
                download_url = f"/download/{record['id']}?token={token_q}" if archive_status == "saved" else ""
                items.append({
                    "message_media_id": int(record["id"]), "message_id": int(record["message_id"]),
                    "chat_id": message["chat_id"], "chat": message["chat_name"],
                    "timestamp": timestamp, "time": iso_ts(timestamp), "sender": sender,
                    "kind": record.get("kind") or "", "original_name": name,
                    "archive_status": archive_status, "reason": record.get("reason") or "",
                    "bytes": int(record.get("bytes") or 0),
                    "duration_ms": record.get("duration_ms"),
                    "sha256": preferred_sha, "container": record.get("container") or "",
                    "playback_status": playback_status, "playback_sha256": playback_sha,
                    "playback_container": record.get("playback_container") or "",
                    "playback_url": playback_url, "download_url": download_url,
                    "focus": search.focus_for_message(con, message["chat_db_id"], message["id"],
                                                      message["server_id"], timestamp),
                })
            items.sort(key=lambda item: (item["timestamp"], item["message_media_id"]), reverse=True)
            total = len(items)
            pages = max(1, (total + limit - 1) // limit)
            start_index = (page - 1) * limit
            page_items = items[start_index:start_index + limit]
            self._json(200, {"status": "ok", "operation": "media", "library_id": info["library_id"],
                             "items": page_items, "total": total, "page": page, "limit": limit,
                             "pages": pages, "has_more": page < pages},
                       head=head)
        finally:
            con.close()

    def _media_file(self, sha: str, *, head: bool = False) -> None:
        if not SHA256_RE.fullmatch(sha):
            self._error(404, "media_not_found", "媒体不存在", head=head)
            return
        con = self._open()
        try:
            row = con.execute(
                "SELECT sha256,object_path,container,media_type FROM media_objects WHERE sha256=?",
                (sha,)).fetchone()
            referenced = con.execute(
                "SELECT 1 FROM message_media WHERE preferred_sha256=? "
                "UNION ALL SELECT 1 FROM media_derivatives WHERE sha256=? "
                "UNION ALL SELECT 1 FROM page_media WHERE sha256=? LIMIT 1",
                (sha, sha, sha)).fetchone()
            if row is None or referenced is None:
                self._error(404, "media_not_found", "媒体不存在", head=head)
                return
            path = self.server.lib_dir / row["object_path"]
            if (not safe_path(self.server.lib_dir / "objects", path) or not path.is_file()):
                self._error(404, "media_unavailable", "媒体对象缺失", "运行 checkup 查看详情", head=head)
                return
            content_type = _media_content_type(
                "file" if row["media_type"] == "attachment" else row["media_type"],
                row["container"] or "")
            self._serve_file(path, content_type=content_type, head=head, etag=sha)
        finally:
            con.close()

    def _download(self, raw_id: str, *, head: bool = False) -> None:
        if not raw_id.isdigit():
            self._error(404, "media_not_found", "附件不存在", head=head)
            return
        con = self._open()
        try:
            row = con.execute(
                "SELECT mm.id,mm.original_name,mm.preferred_sha256,mo.object_path "
                "FROM message_media mm JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
                "WHERE mm.id=? AND mm.archive_status='saved'", (int(raw_id),)).fetchone()
            if row is None:
                self._error(404, "media_not_found", "附件不存在", head=head)
                return
            path = self.server.lib_dir / row["object_path"]
            if not safe_path(self.server.lib_dir / "objects", path) or not path.is_file():
                self._error(404, "media_unavailable", "附件对象缺失", "运行 checkup 查看详情", head=head)
                return
            from media_store import safe_export_name
            name = safe_export_name(row["original_name"], row["preferred_sha256"])
            disposition = f"attachment; filename=\"download.bin\"; filename*=UTF-8''{quote(name, safe='')}"
            self._serve_file(path, content_type="application/octet-stream", head=head,
                             disposition=disposition, etag=row["preferred_sha256"])
        finally:
            con.close()

    def _chat_route(self, path: str, query: dict, *, head: bool = False) -> None:
        rest = path[len("/chat/"):]
        parts = rest.split("/")
        chat_key = parts[0]
        if not CHAT_ID_RE.fullmatch(chat_key):
            self._error(404, "chat_not_found", "会话不存在", head=head)
            return
        if len(parts) == 1:
            # 固定网页使用相对 images/ 路径，必须带尾斜杠。
            location = f"/chat/{chat_key}/"
            if query:
                location += "?" + "&".join(
                    f"{quote(key)}={quote(value)}" for key, values in query.items() for value in values)
            self.send_response(308)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if len(parts) == 2 and parts[1] == "":
            self._serve_chat_page(chat_key, head=head)
            return
        if len(parts) == 3 and parts[1] == "images":
            self._serve_chat_image(chat_key, "images/" + parts[2], head=head)
            return
        if len(parts) == 4 and parts[1] == "images":
            self._serve_chat_image(chat_key, "images/" + parts[2] + "/" + parts[3], head=head)
            return
        if len(parts) >= 3 and parts[1] == "media":
            self._serve_chat_media(chat_key, "media/" + "/".join(parts[2:]), head=head)
            return
        self._error(404, "not_found", "页面不存在", head=head)

    def _serve_chat_page(self, chat_key: str, *, head: bool = False) -> None:
        con = self._open()
        try:
            chat = con.execute("SELECT chat_id FROM chats WHERE chat_id=?", (chat_key,)).fetchone()
            if chat is None:
                self._error(404, "chat_not_found", "会话不存在", head=head)
                return
            directory = web.page_dir(self.server.lib_dir, chat_key)
            target = directory / schema.PAGE_NAME
            if not safe_path(directory, target) or not target.is_file():
                self._error(404, "page_not_found", "固定网页尚未生成", "运行 rebuild-page 或 repair --pages", head=head)
                return
            self._send(200, target.read_bytes(), "text/html; charset=utf-8", csp=CHAT_CSP, head=head)
        finally:
            con.close()

    def _serve_chat_image(self, chat_key: str, relative: str, *, head: bool = False) -> None:
        if not IMAGE_PATH.fullmatch(relative):
            self._error(404, "image_not_found", "图片不存在", head=head)
            return
        con = self._open()
        try:
            row = con.execute(
                "SELECT pi.relative_path FROM page_images pi JOIN chats c ON c.id=pi.chat_id "
                "WHERE c.chat_id=? AND pi.relative_path=?", (chat_key, relative)).fetchone()
            if row is None:
                self._error(404, "image_not_found", "图片不存在", head=head)
                return
            directory = web.page_dir(self.server.lib_dir, chat_key)
            target = directory / relative
            if not safe_path(directory, target) or not target.is_file():
                self._error(404, "image_not_found", "图片不存在", head=head)
                return
            ext = target.suffix.lower().lstrip(".")
            self._send(200, target.read_bytes(), CONTENT_TYPES.get(ext, "application/octet-stream"),
                       cache="private, max-age=3600", head=head)
        finally:
            con.close()

    def _serve_chat_media(self, chat_key: str, relative: str, *, head: bool = False) -> None:
        if not MEDIA_PATH_RE.fullmatch(relative):
            self._error(404, "media_not_found", "媒体不存在", head=head)
            return
        con = self._open()
        try:
            row = con.execute(
                "SELECT pm.kind,pm.bytes,pm.sha256,mm.original_name,mo.container "
                "FROM page_media pm JOIN chats c ON c.id=pm.chat_id "
                "JOIN message_media mm ON mm.id=pm.message_media_id "
                "JOIN media_objects mo ON mo.sha256=pm.sha256 "
                "WHERE c.chat_id=? AND pm.relative_path=?", (chat_key, relative)).fetchone()
            if row is None:
                self._error(404, "media_not_found", "媒体不存在", head=head)
                return
            directory = web.page_dir(self.server.lib_dir, chat_key)
            target = directory / relative
            if not safe_path(directory, target) or not target.is_file():
                self._error(404, "media_not_found", "媒体不存在", head=head)
                return
            content_type = _media_content_type(row["kind"], row["container"] or "",
                                               target.suffix.lower().lstrip("."))
            disposition = ""
            if row["kind"] == "file":
                from media_store import safe_export_name
                name = safe_export_name(row["original_name"], row["sha256"])
                disposition = f"attachment; filename=\"download.bin\"; filename*=UTF-8''{quote(name, safe='')}"
            self._serve_file(target, content_type=content_type, head=head,
                             disposition=disposition, etag=row["sha256"])
        finally:
            con.close()


def create_server(lib_dir, *, port: int = 0, token: str | None = None) -> ReaderHTTPServer:
    token = token or secrets.token_urlsafe(24)
    server = ReaderHTTPServer(("127.0.0.1", int(port)), ReaderHandler, lib_dir=Path(lib_dir), token=token)
    server.url = f"http://127.0.0.1:{server.server_address[1]}/?token={quote(token)}"
    return server


def _state_path(lib_dir) -> Path:
    return Path(lib_dir) / STATE_FILE


def _existing_server(lib_dir: Path) -> dict | None:
    path = _state_path(lib_dir)
    try:
        state_data = json.loads(path.read_text(encoding="utf-8"))
        url = state_data.get("url", "")
        if not isinstance(url, str) or not url.startswith("http://127.0.0.1:"):
            return None
        health = url.split("/?", 1)[0] + "/health?token=" + quote(state_data.get("token", ""))
        with urllib.request.urlopen(health, timeout=1.2) as response:
            if response.status == 200:
                return state_data
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return None


def _remove_state(lib_dir: Path, token: str) -> None:
    path = _state_path(lib_dir)
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
        if current.get("token") == token:
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def cmd_serve(args) -> dict:
    root = Path(args.root).expanduser() if getattr(args, "root", None) else schema.DEFAULT_LIBRARIES
    lib_dir, info = schema.resolve_library(root, getattr(args, "library", None))
    port = int(getattr(args, "port", 0))
    if port < 0 or port > 65535:
        raise ArchiveError("arg_validate", "invalid_arguments", "端口号不合法", "使用 0–65535；0 表示自动分配")
    existing = _existing_server(lib_dir)
    if existing:
        return {"status": "already_running", "operation": "serve", "library_id": info["library_id"],
                "url": existing.get("url", ""), "port": existing.get("port", 0),
                "message": "已有阅读器在运行，已复用地址"}
    index_result: dict
    try:
        con = schema.open_library_readonly(lib_dir)
        try:
            index_result = search.ensure_index(con, lib_dir)
        finally:
            con.close()
    except Exception as exc:
        index_result = {"status": "error", "error_code": getattr(exc, "error_code", "search_index_failed")}
    try:
        server = create_server(lib_dir, port=port)
    except OSError as exc:
        raise ArchiveError("serve", "port_in_use", "无法监听本机端口", "换一个 --port，或省略使用 0 自动分配") from exc
    state_data = {"pid": os.getpid(), "port": server.server_address[1], "token": server.token,
                  "url": server.url, "started_at": now_iso(), "library_id": info["library_id"]}
    ensure_private_dir(lib_dir)
    _state_path(lib_dir).write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")
    startup = {"status": "running", "operation": "serve", "library_id": info["library_id"],
               "url": server.url, "port": server.server_address[1], "host": "127.0.0.1",
               "readonly": True, "index": index_result,
               "message": "阅读器已启动；按 Ctrl+C 退出"}
    print(json.dumps(startup, ensure_ascii=False), flush=True)
    if not getattr(args, "no_open", False):
        try:
            webbrowser.open(server.url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        finally:
            _remove_state(lib_dir, server.token)
    return {"status": "stopped", "operation": "serve", "library_id": info["library_id"],
            "message": "阅读器已退出"}
