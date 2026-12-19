"""本机只读媒体阅读器原型：令牌、HEAD、单区间 Range、下载响应。"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import threading
from urllib.parse import parse_qs, quote, urlparse

from .media_store import safe_export_name


CONTENT_TYPES = {
    "wav": "audio/wav", "mp3": "audio/mpeg", "amr": "audio/amr", "amr-wb": "audio/amr",
    "mp4": "video/mp4", "avi": "video/x-msvideo", "ogg": "audio/ogg", "flac": "audio/flac",
    "pdf": "application/pdf", "txt": "text/plain; charset=utf-8",
}


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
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
    except ValueError as exc:
        raise ValueError("invalid_range") from exc
    if start < 0 or end < start or end >= size:
        raise ValueError("invalid_range")
    return start, end


class MediaReaderServer:
    def __init__(self, archive, *, token: str, viewer_html: str):
        self.archive = archive
        self.token = token
        self.viewer_html = viewer_html.encode("utf-8")
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "V5MediaProbe/0.1"

            def log_message(self, *_args):
                return

            def _authorized(self) -> bool:
                parsed = urlparse(self.path)
                token = (parse_qs(parsed.query).get("token") or [""])[0]
                if not token:
                    token = self.headers.get("X-Reader-Token", "")
                return token == owner.token

            def _send(self, status: int, body: bytes = b"", content_type: str = "text/plain; charset=utf-8",
                      extra: dict | None = None, head: bool = False) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if not head and body:
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            def _serve_file(self, path, *, content_type: str, disposition: str = "", head: bool = False) -> None:
                try:
                    size = path.stat().st_size
                except OSError:
                    self._send(404, b"not found", head=head)
                    return
                try:
                    selected = parse_range(self.headers.get("Range"), size)
                except ValueError:
                    self._send(416, b"", extra={"Content-Range": f"bytes */{size}",
                                                "Accept-Ranges": "bytes"}, head=head)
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
                if disposition:
                    self.send_header("Content-Disposition", disposition)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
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

            def _serve(self, head: bool = False) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send(200, b"ok", head=head)
                    return
                if not self._authorized():
                    self._send(403, b"forbidden", head=head)
                    return
                if parsed.path == "/viewer.html":
                    self._send(200, owner.viewer_html, "text/html; charset=utf-8", head=head)
                    return
                match = re.fullmatch(r"/media/([a-f0-9]{64})", parsed.path)
                if match:
                    row = owner.archive.con.execute(
                        "SELECT sha256,object_path,container,media_type FROM media_objects WHERE sha256=?",
                        (match.group(1),)).fetchone()
                    if row is None:
                        self._send(404, b"not found", head=head)
                        return
                    path = owner.archive.lib_dir / row["object_path"]
                    content_type = CONTENT_TYPES.get(row["container"], "application/octet-stream")
                    self._serve_file(path, content_type=content_type, head=head)
                    return
                match = re.fullmatch(r"/download/(\d+)", parsed.path)
                if match:
                    row = owner.archive.con.execute(
                        "SELECT mm.original_name,mm.preferred_sha256,mo.object_path "
                        "FROM message_media mm JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
                        "WHERE mm.id=? AND mm.archive_status='saved'", (int(match.group(1)),)).fetchone()
                    if row is None:
                        self._send(404, b"not found", head=head)
                        return
                    name = safe_export_name(row["original_name"], row["preferred_sha256"])
                    disposition = f"attachment; filename=\"download.bin\"; filename*=UTF-8''{quote(name, safe='')}"
                    self._serve_file(owner.archive.lib_dir / row["object_path"],
                                     content_type="application/octet-stream",
                                     disposition=disposition, head=head)
                    return
                self._send(404, b"not found", head=head)

            def do_GET(self):
                self._serve(False)

            def do_HEAD(self):
                self._serve(True)

            def do_POST(self):
                self._send(405, b"method not allowed", extra={"Allow": "GET, HEAD"})

            def do_PUT(self):
                self.do_POST()

            def do_DELETE(self):
                self.do_POST()

            def do_PATCH(self):
                self.do_POST()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self.httpd.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/viewer.html?token={quote(self.token, safe='')}"

    def start(self) -> "MediaReaderServer":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
