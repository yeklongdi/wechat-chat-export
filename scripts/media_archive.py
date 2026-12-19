"""格式 3 媒体归档服务：引用、版本、播放副本、重试、统计与校验。

供 ``archive.py`` 集成使用。所有数据库写入都放在 SAVEPOINT 中：外部传入
``con`` 且 ``commit=False`` 时由调用方统一提交/回滚，单次操作失败不会留下
半条引用；``commit=True`` 时每次操作后提交。物理对象先流式落盘并校验，
再写数据库；数据库失败时尽力清理本次新建的孤立对象。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import uuid

import archive_schema as schema
from export_paths import safe_path
from media_manifest import valid_server_id
from media_probe import (
    DERIVATIVE_VOICE_CONTAINERS, PLAYABLE_VOICE_CONTAINERS, ffmpeg_available,
    ffmpeg_version, is_browser_playable, probe_media, sniff_container,
)
from media_store import (
    MediaStore, MediaStoreError, estimate_storage, export_attachment, sha256_file,
)


DERIVATIVE_SPEC = "audio/wav:pcm_s16le:16000:mono"
DERIVATIVE_SAMPLE_RATE = 16000
DERIVATIVE_CHANNELS = 1
DERIVATIVE_TIMEOUT = 120.0
MEDIA_KINDS = ("voice", "video", "file")
ARCHIVE_STATUSES = ("not_requested", "saved", "missing", "failed", "review")
FAILURE_STATUSES = ("missing", "failed", "review", "not_requested")
_PAGE_MEDIA_RE = re.compile(r"^media/(voice|video|files)/[^/\\]+$")
_SHA256_RE = re.compile(r"[a-f0-9]{64}")
_ABS_WIN_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s;|,]+")
_ABS_POSIX_RE = re.compile(r"(?<![\w:])/(?:[^\s/]+/)+[^\s/]+")
_MEDIA_TABLES = ("media_objects", "message_media", "media_versions",
                 "media_derivatives", "media_preferences", "page_media")


class MediaArchiveError(RuntimeError):
    """可公开的媒体归档错误；``code`` 是稳定错误码。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.error_code = code


def _sha_or_none(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    return raw if _SHA256_RE.fullmatch(raw) else None


def _normalize_duration(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _clean_name(value) -> str:
    return "".join(ch for ch in str(value or "") if ch != "\x00").strip()


def _sanitize_text(value, source_path=None, limit: int = 300) -> str:
    """去掉个人绝对路径与控制字符，只保留可复核的短标识/原因。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if source_path is not None:
        path = Path(source_path)
        candidates = {str(path), path.as_posix()}
        try:
            candidates.add(str(path.resolve()))
        except OSError:
            pass
        for candidate in sorted((item for item in candidates if item and len(item) > 2),
                                key=len, reverse=True):
            text = text.replace(candidate, path.name)
    text = _ABS_WIN_RE.sub("[path]", text)
    text = _ABS_POSIX_RE.sub("[path]", text)
    text = "".join(ch if ch >= " " or ch == "\t" else " " for ch in text)
    text = " ".join(text.split())
    return text[:limit]


def _load_probe_json(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _probe_inner(probe: dict) -> dict:
    inner = probe.get("probe") if isinstance(probe, dict) else None
    return inner if isinstance(inner, dict) else (probe if isinstance(probe, dict) else {})


def _probe_payload(probe: dict) -> dict:
    """写入 probe_json 的稳定子集；不包含任何绝对路径。"""
    return {
        "container": probe.get("container", ""),
        "media_type": probe.get("media_type", ""),
        "bytes": probe.get("bytes", 0),
        "probe_status": probe.get("probe_status", ""),
        "probe": _probe_inner(probe),
        "duration_ms": probe.get("duration_ms"),
        "browser_hint": probe.get("browser_hint", ""),
        "ffprobe_available": bool(probe.get("ffprobe_available")),
    }


def _codec_of(probe: dict) -> str:
    inner = _probe_inner(probe)
    return str(inner.get("video_codec") or inner.get("audio_codec") or "")


def _fallback_probe() -> dict:
    return {
        "container": "bin", "media_type": "attachment", "bytes": 0,
        "probe_status": "probe_failed", "probe": {
            "status": "probe_failed", "error": "probe_failed", "format_name": "",
            "duration_s": None, "size": 0, "audio_codec": "", "video_codec": "",
            "width": None, "height": None, "sample_rate": None, "channels": None,
            "streams": [],
        },
        "duration_ms": None, "browser_hint": "download_only", "ffprobe_available": False,
    }


def _message_ref_label(row) -> str:
    if not isinstance(row, dict):
        try:
            row = dict(row)
        except (TypeError, ValueError):
            row = {}
    server = valid_server_id(row.get("message_server_id"))
    if server:
        return f"server:{server}"
    source = str(row.get("source_database") or "")
    local = str(row.get("local_id") or "")
    return f"local:{source}:{local}" if source and local else "unverified"


class MediaArchive:
    """格式 3 资料库的媒体归档服务。

    ``con`` 为空时自行打开资料库连接并在 ``close()`` 时关闭；外部传入连接时
    ``close()`` 不关闭它。外部共享事务请使用 ``commit=False``，由调用方统一
    提交或回滚。格式 1/2 库的只读查询（records/stats）返回空结果，写入方法
    抛出 ``MediaArchiveError('format_required')``。
    """

    def __init__(self, lib_dir, con=None, commit: bool = True):
        self.lib_dir = Path(lib_dir)
        self.commit = bool(commit)
        self._owns_con = con is None
        if con is None:
            self.con = schema.open_library(self.lib_dir)
        else:
            self.con = con
            if getattr(self.con, "row_factory", None) is None:
                self.con.row_factory = sqlite3.Row
        self.store = MediaStore(self.lib_dir)
        self.available = self._detect_media_tables()
        self._savepoint_counter = 0

    # ------------------------------------------------------------------
    # 连接与事务
    # ------------------------------------------------------------------
    def _detect_media_tables(self) -> bool:
        try:
            info = self.con.execute("SELECT format_version FROM library WHERE id=1").fetchone()
            version = int(info[0]) if info is not None else 0
        except (sqlite3.DatabaseError, TypeError, ValueError):
            return False
        if version < schema.FORMAT_VERSION:
            return False
        try:
            names = {row[0] for row in self.con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?,?,?,?)",
                _MEDIA_TABLES)}
        except sqlite3.DatabaseError:
            return False
        return len(names) == len(_MEDIA_TABLES)

    def close(self) -> None:
        """只关闭自己打开的连接；外部传入的连接保持打开。"""
        if self._owns_con and self.con is not None:
            try:
                self.con.close()
            finally:
                self.con = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def _require_available(self) -> None:
        if not self.available:
            raise MediaArchiveError("format_required", "媒体归档需要格式 3 资料库，请先运行 migrate")

    @contextmanager
    def _atomic(self):
        # SQLite 的 SAVEPOINT 在事务外会成为最外层事务，RELEASE 时立即提交。
        # 为保证 commit=False 时改动留在调用方事务中，先确保事务已开启。
        started_transaction = False
        if not self.con.in_transaction:
            self.con.execute("BEGIN")
            started_transaction = True
        self._savepoint_counter += 1
        name = f"media_archive_{self._savepoint_counter}"
        self.con.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            try:
                self.con.execute(f"ROLLBACK TO SAVEPOINT {name}")
                self.con.execute(f"RELEASE SAVEPOINT {name}")
            except sqlite3.Error:
                pass
            if started_transaction:
                try:
                    self.con.rollback()
                except sqlite3.Error:
                    pass
            raise
        else:
            self.con.execute(f"RELEASE SAVEPOINT {name}")
            if self.commit:
                self.con.commit()

    def _now(self, now=None) -> str:
        return str(now) if now else schema.now_iso()

    # ------------------------------------------------------------------
    # 基础校验与对象记录
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_kind(kind) -> str:
        if kind not in MEDIA_KINDS:
            raise MediaArchiveError("invalid_kind", "媒体种类只能是 voice/video/file")
        return kind

    @staticmethod
    def _validate_slot(slot) -> int:
        if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
            raise MediaArchiveError("invalid_slot", "slot 必须是非负整数")
        return slot

    @staticmethod
    def _int_arg(value, label: str) -> int:
        if isinstance(value, bool):
            raise MediaArchiveError("invalid_arguments", f"{label} 必须是整数")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise MediaArchiveError("invalid_arguments", f"{label} 必须是整数") from exc

    def _require_message(self, message_id):
        message_id = self._int_arg(message_id, "message_id")
        row = self.con.execute(
            "SELECT id,chat_id,server_id,timestamp,source_database,local_id "
            "FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise MediaArchiveError("message_not_found", "找不到要关联的原消息")
        return row

    def _safe_probe(self, path: Path) -> dict:
        try:
            return probe_media(path)
        except Exception:
            return _fallback_probe()

    def _relative_object_path(self, path: Path) -> str:
        try:
            return Path(path).resolve().relative_to(self.lib_dir.resolve()).as_posix()
        except (OSError, ValueError) as exc:
            raise MediaArchiveError("object_path_invalid", "媒体对象不在资料库目录内") from exc

    def _ensure_object_row(self, sha256: str, size: int, probe: dict, relative_path: str,
                           now: str) -> bool:
        """写入或复用 media_objects 行；返回是否新建。"""
        row = self.con.execute("SELECT * FROM media_objects WHERE sha256=?", (sha256,)).fetchone()
        payload = _probe_payload(probe)
        if row is not None:
            if int(row["bytes"]) != int(size) or row["object_path"] != relative_path:
                raise MediaArchiveError("object_row_mismatch", "媒体对象记录与对象文件不一致")
            if not (row["probe_json"] or "").strip() or row["probe_json"] == "{}":
                self.con.execute(
                    "UPDATE media_objects SET media_type=?,container=?,codec=?,probe_json=? WHERE sha256=?",
                    (probe.get("media_type", ""), probe.get("container", ""),
                     _codec_of(probe), json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                     sha256))
            return False
        self.con.execute(
            "INSERT INTO media_objects (sha256,bytes,media_type,container,codec,object_path,probe_json,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (sha256, int(size), probe.get("media_type", ""), probe.get("container", ""),
             _codec_of(probe), relative_path,
             json.dumps(payload, ensure_ascii=False, separators=(",", ":")), now))
        return True

    def _record_version(self, message_media_id: int, sha256: str, evidence: str, now: str) -> int:
        self.con.execute("UPDATE media_versions SET selected=0 WHERE message_media_id=? AND selected<>0",
                         (message_media_id,))
        existing = self.con.execute(
            "SELECT id FROM media_versions WHERE message_media_id=? AND sha256=? ORDER BY id LIMIT 1",
            (message_media_id, sha256)).fetchone()
        if existing is not None:
            self.con.execute(
                "UPDATE media_versions SET selected=1, "
                "source_evidence=CASE WHEN source_evidence='' THEN ? ELSE source_evidence END WHERE id=?",
                (evidence, existing["id"]))
            return int(existing["id"])
        cur = self.con.execute(
            "INSERT INTO media_versions (message_media_id,sha256,source_evidence,selected,created_at) "
            "VALUES (?,?,?,1,?)", (message_media_id, sha256, evidence, now))
        return int(cur.lastrowid)

    def _cleanup_orphan_object(self, sha256: str) -> None:
        """数据库写入失败后，仅清理没有任何记录引用的本次新建对象。"""
        try:
            if self.con.execute("SELECT 1 FROM media_objects WHERE sha256=? LIMIT 1",
                                (sha256,)).fetchone() is not None:
                return
            if self.con.execute("SELECT 1 FROM message_media WHERE preferred_sha256=? LIMIT 1",
                                (sha256,)).fetchone() is not None:
                return
            self.store.object_path(sha256).unlink(missing_ok=True)
        except Exception:
            pass

    def _object_file_exists(self, object_path: str) -> bool:
        if not object_path:
            return False
        path = self.lib_dir / object_path
        return safe_path(self.lib_dir / "objects", path)

    # ------------------------------------------------------------------
    # 引用写入
    # ------------------------------------------------------------------
    def store_reference(self, message_id, kind, slot, original_name, source_path, *,
                        expected_sha256=None, expected_bytes=None, duration_ms=None,
                        source_evidence="", now=None, cancel_event=None,
                        generate_derivative=True, should_cancel=None,
                        progress_cb=None) -> dict:
        """流式保存原件并写入媒体引用、对象与版本记录。

        已存在摘要先校验后复用；源文件/摘要/字节数不符或取消时抛出
        ``MediaStoreError``，不留下任何引用。``generate_derivative=True`` 时
        对 AMR/AMR-WB 语音尝试生成播放副本；副本失败不影响原件 saved。
        """
        self._require_available()
        self._validate_kind(kind)
        slot = self._validate_slot(slot)
        message = self._require_message(message_id)
        message_id = int(message["id"])
        if source_path is None or str(source_path).strip() == "":
            raise MediaArchiveError("source_missing", "缺少媒体源文件路径")
        source = Path(source_path)
        now = self._now(now)
        original_name = _clean_name(original_name)

        stored = self.store.store_file(
            source, expected_sha256=expected_sha256, expected_bytes=expected_bytes,
            cancel_event=cancel_event, should_cancel=should_cancel, progress_cb=progress_cb)
        sha = stored["sha256"]
        size = int(stored["bytes"])
        created_object = not bool(stored.get("deduplicated"))
        try:
            probe = self._safe_probe(Path(stored["path"]))
            relative_path = self._relative_object_path(Path(stored["path"]))
            container = probe.get("container", "")
            codec = _codec_of(probe)
            duration = _normalize_duration(duration_ms)
            if duration is None:
                duration = _normalize_duration(probe.get("duration_ms"))
            evidence = _sanitize_text(source_evidence, source) or f"sha256:{sha[:16]}"
            with self._atomic():
                self._ensure_object_row(sha, size, probe, relative_path, now)
                existing = self.con.execute(
                    "SELECT * FROM message_media WHERE message_id=? AND kind=? AND slot=?",
                    (message_id, kind, slot)).fetchone()
                if existing is None:
                    cur = self.con.execute(
                        "INSERT INTO message_media (message_id,kind,slot,original_name,archive_status,"
                        "reason,preferred_sha256,bytes,duration_ms,created_at,updated_at) "
                        "VALUES (?,?,?,?,'saved','',?,?,?,?,?)",
                        (message_id, kind, slot, original_name, sha, size, duration, now, now))
                    message_media_id = int(cur.lastrowid)
                else:
                    message_media_id = int(existing["id"])
                    self.con.execute(
                        "UPDATE message_media SET original_name=?,archive_status='saved',reason='',"
                        "preferred_sha256=?,bytes=?,duration_ms=?,updated_at=? WHERE id=?",
                        (original_name, sha, size, duration, now, message_media_id))
                self._record_version(message_media_id, sha, evidence, now)

            derivative_result = None
            if generate_derivative and kind == "voice" and container in DERIVATIVE_VOICE_CONTAINERS:
                try:
                    derivative_result = self.generate_derivative(sha, kind, container, now=now)
                except Exception:
                    derivative_result = None
            playback = self.playback_for(kind, sha, container)
            return {
                "message_media_id": message_media_id, "status": "saved", "sha256": sha,
                "bytes": size, "deduplicated": bool(stored.get("deduplicated")),
                "playback": playback, "container": container, "codec": codec,
                "duration_ms": duration, "original_name": original_name,
                "derivative": derivative_result,
            }
        except BaseException:
            if created_object:
                self._cleanup_orphan_object(sha)
            raise

    def record_failure(self, message_id, kind, slot, original_name, status, reason,
                       bytes: int = 0, duration_ms=None, *, now=None) -> dict:
        """记录非 saved 引用状态（missing/failed/review/not_requested）。

        非 saved 状态会清空 preferred_sha256 并把旧版本 selected 置 0；历史
        版本行保留。未请求（not_requested）单列，不算失败。
        """
        self._require_available()
        self._validate_kind(kind)
        slot = self._validate_slot(slot)
        if status not in FAILURE_STATUSES:
            raise MediaArchiveError("invalid_status", "状态只能是 missing/failed/review/not_requested")
        message = self._require_message(message_id)
        message_id = int(message["id"])
        now = self._now(now)
        clean_reason = _sanitize_text(reason, None, 200)
        size = bytes if isinstance(bytes, int) and not isinstance(bytes, bool) and bytes >= 0 else 0
        duration = _normalize_duration(duration_ms)
        with self._atomic():
            existing = self.con.execute(
                "SELECT * FROM message_media WHERE message_id=? AND kind=? AND slot=?",
                (message_id, kind, slot)).fetchone()
            name = _clean_name(original_name) or (existing["original_name"] if existing else "")
            if duration is None and existing is not None:
                duration = existing["duration_ms"]
            if existing is None:
                cur = self.con.execute(
                    "INSERT INTO message_media (message_id,kind,slot,original_name,archive_status,"
                    "reason,preferred_sha256,bytes,duration_ms,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,NULL,?,?,?,?)",
                    (message_id, kind, slot, name, status, clean_reason, size, duration, now, now))
                message_media_id = int(cur.lastrowid)
            else:
                message_media_id = int(existing["id"])
                self.con.execute(
                    "UPDATE message_media SET original_name=?,archive_status=?,reason=?,"
                    "preferred_sha256=NULL,bytes=?,duration_ms=?,updated_at=? WHERE id=?",
                    (name, status, clean_reason, size, duration, now, message_media_id))
                self.con.execute(
                    "UPDATE media_versions SET selected=0 WHERE message_media_id=? AND selected<>0",
                    (message_media_id,))
        return {"message_media_id": message_media_id, "status": status, "reason": clean_reason,
                "bytes": size, "duration_ms": duration,
                "playback": self.playback_for(kind, None, "")}

    # ------------------------------------------------------------------
    # 播放副本
    # ------------------------------------------------------------------
    def _record_derivative(self, source_sha256: str, spec: str, tool_version: str, *,
                           status: str, sha256: str | None = None, object_path: str = "",
                           reason: str = "", now: str) -> None:
        self.con.execute(
            "INSERT INTO media_derivatives (source_sha256,spec,tool_version,sha256,object_path,"
            "status,reason,created_at) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_sha256,spec,tool_version) DO UPDATE SET "
            "sha256=excluded.sha256,object_path=excluded.object_path,status=excluded.status,"
            "reason=excluded.reason,created_at=excluded.created_at",
            (source_sha256, spec, tool_version, sha256 or source_sha256, object_path,
             status, reason, now))

    def _derivative_result(self, status: str, *, sha256=None, bytes: int = 0, spec: str = "",
                           tool_version: str = "", reason: str = "", object_path: str = "",
                           deduplicated: bool = False, detail: str = "") -> dict:
        return {"status": status, "sha256": sha256, "bytes": int(bytes), "spec": spec,
                "tool_version": tool_version, "reason": reason, "object_path": object_path,
                "deduplicated": bool(deduplicated), "detail": detail}

    def _existing_ready_derivative(self, source_sha256: str, spec: str):
        rows = self.con.execute(
            "SELECT d.*, o.bytes AS object_bytes, o.container AS object_container "
            "FROM media_derivatives d JOIN media_objects o ON o.sha256=d.sha256 "
            "WHERE d.source_sha256=? AND d.spec=? AND d.status='ready' ORDER BY d.id DESC",
            (source_sha256, spec)).fetchall()
        for row in rows:
            try:
                self.store.verify_object(row["sha256"], int(row["object_bytes"]))
            except MediaStoreError:
                continue
            return row
        return None

    def generate_derivative(self, source_sha256, kind, container, now=None, *,
                            timeout=None, ffmpeg: str = "ffmpeg") -> dict:
        """为 AMR/AMR-WB 语音生成 WAV PCM s16le 16k mono 播放副本。

        仅语音 AMR/AMR-WB 适用；其他种类/容器返回 ``unsupported`` 且不写表。
        缺 FFmpeg 记 ``unsupported``，解码/落盘失败记 ``failed``；两者都只写
        ``media_derivatives``，不改变原件的 saved 状态，也不抛异常。
        """
        self._require_available()
        self._validate_kind(kind)
        sha = _sha_or_none(source_sha256)
        if sha is None:
            raise MediaArchiveError("invalid_sha256", "媒体对象摘要不合法")
        source_row = self.con.execute(
            "SELECT sha256,bytes,object_path,container FROM media_objects WHERE sha256=?",
            (sha,)).fetchone()
        if source_row is None:
            raise MediaArchiveError("object_missing", "媒体原件不存在，无法生成播放副本")
        # 以库内对象实际容器为准；旧记录容器为空时才用调用方传入值。
        container = str(source_row["container"] or container or "").lower()
        if kind != "voice" or container not in DERIVATIVE_VOICE_CONTAINERS:
            return self._derivative_result("unsupported", reason="derivative_not_applicable")
        now = self._now(now)
        spec = DERIVATIVE_SPEC
        existing = self._existing_ready_derivative(sha, spec)
        if existing is not None:
            return self._derivative_result(
                "ready", sha256=existing["sha256"], bytes=int(existing["object_bytes"]),
                spec=existing["spec"], tool_version=existing["tool_version"],
                object_path=existing["object_path"], deduplicated=True)
        try:
            self.store.verify_object(sha, int(source_row["bytes"]))
        except MediaStoreError as exc:
            raise MediaArchiveError(exc.code, "媒体原件缺失或损坏，无法生成播放副本") from exc
        source_file = self.lib_dir / source_row["object_path"]

        version = _sanitize_text(ffmpeg_version(ffmpeg), None, 200)
        if not ffmpeg_available(ffmpeg):
            reason = "ffmpeg_unavailable"
            with self._atomic():
                self._record_derivative(sha, spec, "", status="unsupported", reason=reason, now=now)
            return self._derivative_result("unsupported", spec=spec, reason=reason)
        tool_version = version or "unknown"
        staging_dir = self.lib_dir / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        temp = staging_dir / f"derivative_{uuid.uuid4().hex}.wav"
        executable = shutil.which(ffmpeg) or ffmpeg
        command = [
            executable, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source_file),
            "-vn", "-ac", str(DERIVATIVE_CHANNELS), "-ar", str(DERIVATIVE_SAMPLE_RATE),
            "-c:a", "pcm_s16le", "-f", "wav", str(temp),
        ]
        failure_reason = ""
        detail = ""
        try:
            limit = float(timeout) if timeout else DERIVATIVE_TIMEOUT
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=limit)
            except subprocess.TimeoutExpired:
                failure_reason = "ffmpeg_timeout"
            except OSError:
                failure_reason = "ffmpeg_exec_failed"
            else:
                if result.returncode != 0:
                    failure_reason = "ffmpeg_failed"
                    detail = _sanitize_text(result.stderr or "", source_file, 160)
            if not failure_reason:
                if not temp.is_file() or temp.stat().st_size <= 0:
                    failure_reason = "derivative_empty"
                elif sniff_container(temp) != "wav":
                    failure_reason = "derivative_not_wav"
            if not failure_reason:
                try:
                    stored = self.store.store_file(temp)
                except MediaStoreError as exc:
                    failure_reason = "derivative_store_failed"
                    detail = exc.code
                else:
                    derivative_probe = self._safe_probe(Path(stored["path"]))
                    inner = _probe_inner(derivative_probe)
                    if derivative_probe.get("container") != "wav":
                        failure_reason = "derivative_not_wav"
                    elif inner.get("status") == "ok" and (
                            (inner.get("audio_codec") and inner.get("audio_codec") != "pcm_s16le")
                            or (inner.get("sample_rate") not in (None, DERIVATIVE_SAMPLE_RATE))
                            or (inner.get("channels") not in (None, DERIVATIVE_CHANNELS))):
                        failure_reason = "derivative_spec_mismatch"
                    if not failure_reason:
                        relative_path = self._relative_object_path(Path(stored["path"]))
                        with self._atomic():
                            self._ensure_object_row(stored["sha256"], int(stored["bytes"]),
                                                    derivative_probe, relative_path, now)
                            self._record_derivative(
                                sha, spec, tool_version, status="ready",
                                sha256=stored["sha256"], object_path=relative_path,
                                reason="", now=now)
                        return self._derivative_result(
                            "ready", sha256=stored["sha256"], bytes=int(stored["bytes"]),
                            spec=spec, tool_version=tool_version, object_path=relative_path,
                            deduplicated=bool(stored.get("deduplicated")))
        finally:
            temp.unlink(missing_ok=True)
        with self._atomic():
            self._record_derivative(sha, spec, tool_version, status="failed",
                                    reason=failure_reason or "derivative_failed", now=now)
        return self._derivative_result("failed", spec=spec, tool_version=tool_version,
                                       reason=failure_reason or "derivative_failed", detail=detail)

    def _derivative_playback(self, sha256: str, container: str) -> dict:
        spec = DERIVATIVE_SPEC
        rows = self.con.execute(
            "SELECT d.*, o.bytes AS object_bytes, o.container AS object_container, "
            "o.object_path AS object_object_path FROM media_derivatives d "
            "LEFT JOIN media_objects o ON o.sha256=d.sha256 "
            "WHERE d.source_sha256=? AND d.spec=? ORDER BY d.id DESC", (sha256, spec)).fetchall()
        latest_status = ""
        latest_reason = ""
        for row in rows:
            status = row["status"]
            if status == "ready":
                object_path = row["object_object_path"] or row["object_path"] or ""
                if row["object_bytes"] is not None and self._object_file_exists(object_path):
                    return {"playback_status": "playable", "playback_sha256": row["sha256"],
                            "playback_container": row["object_container"] or "wav",
                            "derivative_spec": row["spec"], "reason": "",
                            "playback_bytes": int(row["object_bytes"])}
                if not latest_status:
                    latest_status = "failed"
                    latest_reason = "derivative_object_missing"
                continue
            if not latest_status:
                latest_status = status
                latest_reason = row["reason"] or ""
        if latest_status == "failed":
            return {"playback_status": "failed", "playback_sha256": None,
                    "playback_container": "", "derivative_spec": spec,
                    "reason": latest_reason or "derivative_failed", "playback_bytes": 0}
        if latest_status == "unsupported":
            return {"playback_status": "unsupported", "playback_sha256": None,
                    "playback_container": "", "derivative_spec": spec,
                    "reason": latest_reason or "derivative_unsupported", "playback_bytes": 0}
        return {"playback_status": "not_generated", "playback_sha256": None,
                "playback_container": "", "derivative_spec": spec,
                "reason": "derivative_not_generated", "playback_bytes": 0}

    def playback_for(self, kind, sha256, container) -> dict:
        """按原件/派生计算播放状态，与存档状态分离。

        返回 ``playback_status/playback_sha256/playback_container/derivative_spec/
        reason``（另含 ``playback_bytes``）。文件附件恒为 not_applicable；缺失
        原件为 missing；AMR/AMR-WB 无副本时按派生记录给 not_generated/failed/
        unsupported；视频仅 MP4 且编码组合兼容时 playable。
        """
        kind = str(kind or "").lower()
        container = str(container or "").lower()
        base = {"playback_status": "unsupported", "playback_sha256": None,
                "playback_container": "", "derivative_spec": "", "reason": "",
                "playback_bytes": 0}
        if kind == "file":
            return {**base, "playback_status": "not_applicable"}
        if kind not in {"voice", "video"}:
            return {**base, "playback_status": "unsupported", "reason": "invalid_kind"}
        sha = _sha_or_none(sha256)
        if sha is None:
            return {**base, "playback_status": "missing", "reason": "original_missing"}
        if not self.available:
            return {**base, "playback_status": "missing", "reason": "media_tables_unavailable"}
        obj = self.con.execute(
            "SELECT sha256,bytes,container,object_path,probe_json FROM media_objects WHERE sha256=?",
            (sha,)).fetchone()
        if obj is None or not self._object_file_exists(obj["object_path"]):
            return {**base, "playback_status": "missing", "reason": "original_missing"}
        # 以库内对象实际容器为准，避免调用方传入过期容器导致误判。
        container = str(obj["container"] or container or "").lower()
        if kind == "voice":
            if container in PLAYABLE_VOICE_CONTAINERS:
                return {**base, "playback_status": "playable", "playback_sha256": sha,
                        "playback_container": container, "playback_bytes": int(obj["bytes"])}
            if container in DERIVATIVE_VOICE_CONTAINERS:
                return self._derivative_playback(sha, container)
            return {**base, "playback_status": "unsupported", "reason": "container_unsupported"}
        if container != "mp4":
            return {**base, "playback_status": "unsupported", "reason": "container_unsupported"}
        probe = _load_probe_json(obj["probe_json"])
        if is_browser_playable("video", container, probe):
            return {**base, "playback_status": "playable", "playback_sha256": sha,
                    "playback_container": container, "playback_bytes": int(obj["bytes"])}
        inner = _probe_inner(probe)
        reason = "probe_unavailable" if not inner.get("video_codec") else "codec_unsupported"
        return {**base, "playback_status": "unsupported", "reason": reason}

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def records(self, chat_id=None) -> list[dict]:
        """返回逐引用记录（含原消息时间/发送方、会话、容器、codec、播放状态）。"""
        if not self.available:
            return []
        where = ""
        params: tuple = ()
        if chat_id is not None:
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                return []
            where = " WHERE m.chat_id=?"
            params = (cid,)
        rows = self.con.execute(
            "SELECT mm.*, m.server_id AS message_server_id, m.timestamp AS message_timestamp, "
            "m.sender AS sender, m.display_sender AS display_sender, "
            "m.sender_username AS sender_username, m.local_type AS local_type, "
            "m.type AS message_type, m.source_database AS source_database, "
            "m.local_id AS local_id, m.chat_id AS chat_db_id, c.chat_id AS chat_key, "
            "c.name AS chat_name, c.username AS chat_username, mo.container AS container, "
            "mo.media_type AS media_type, mo.codec AS codec, mo.object_path AS object_path, "
            "mo.probe_json AS probe_json FROM message_media mm "
            "JOIN messages m ON m.id=mm.message_id JOIN chats c ON c.id=m.chat_id "
            "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256"
            + where + " ORDER BY mm.id", params).fetchall()
        result: list[dict] = []
        for row in rows:
            item = dict(row)
            item["id"] = int(item["id"])
            item["message_id"] = int(item["message_id"])
            item["timestamp"] = int(item.get("message_timestamp") or 0)
            item["chat_id"] = int(item["chat_db_id"]) if item.get("chat_db_id") is not None else None
            item["chat"] = item.get("chat_name") or ""
            item["chat_name"] = item.get("chat_name") or ""
            item["chat_username"] = item.get("chat_username") or ""
            item["preferred_sha256"] = item.get("preferred_sha256") or ""
            item["container"] = item.get("container") or ""
            item["media_type"] = item.get("media_type") or ""
            item["codec"] = item.get("codec") or ""
            item["bytes"] = int(item.get("bytes") or 0)
            item["duration_ms"] = item.get("duration_ms")
            item["message_ref"] = _message_ref_label(item)
            item["probe"] = _load_probe_json(item.pop("probe_json", "{}"))
            playback = self.playback_for(item["kind"], item.get("preferred_sha256"),
                                         item["container"])
            item["playback"] = playback
            item.update({
                "playback_status": playback["playback_status"],
                "playback_sha256": playback["playback_sha256"],
                "playback_container": playback["playback_container"],
                "derivative_spec": playback["derivative_spec"],
                "playback_reason": playback["reason"],
                "playback_bytes": playback["playback_bytes"],
            })
            result.append(item)
        return result

    def stats(self, chat_id=None) -> dict:
        """分类型统计请求/存档/播放状态与消息数、引用数、去重物理字节。"""
        kinds = MEDIA_KINDS
        kind_keys = ("references", "requested", "saved", "missing", "failed", "review",
                     "not_requested", "playable", "unsupported", "not_generated",
                     "not_applicable", "playback_failed", "playback_missing",
                     "messages", "saved_messages", "unique_objects", "physical_bytes",
                     "derivative_objects", "derivative_bytes")
        result = {key: 0 for key in (
            "messages", "media_messages", "requested_messages", "saved_messages",
            "references", "requested", "not_requested", "saved", "missing", "failed",
            "review", "playable", "unsupported", "not_generated", "not_applicable",
            "playback_failed", "playback_missing", "unique_objects", "physical_bytes",
            "derivative_objects", "derivative_bytes", "total_physical_bytes")}
        result["by_kind"] = {kind: {key: 0 for key in kind_keys} for kind in kinds}
        result["scope"] = {"chat_id": None}
        if not self.available:
            return result
        cid = None
        if chat_id is not None:
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                return result
            result["scope"]["chat_id"] = cid
        if cid is None:
            result["messages"] = int(self.con.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        else:
            result["messages"] = int(self.con.execute(
                "SELECT COUNT(*) FROM messages WHERE chat_id=?", (cid,)).fetchone()[0])
        where = " WHERE m.chat_id=?" if cid is not None else ""
        params = (cid,) if cid is not None else ()
        rows = self.con.execute(
            "SELECT mm.id,mm.message_id,mm.kind,mm.archive_status,mm.preferred_sha256,"
            "mm.bytes,mo.container,mo.bytes AS object_bytes "
            "FROM message_media mm JOIN messages m ON m.id=mm.message_id "
            "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256"
            + where + " ORDER BY mm.id", params).fetchall()
        media_messages: set[int] = set()
        requested_messages: set[int] = set()
        saved_messages: set[int] = set()
        kind_messages = {kind: set() for kind in kinds}
        kind_saved_messages = {kind: set() for kind in kinds}
        original_shas: dict[str, int] = {}
        derivative_shas: dict[str, int] = {}
        kind_originals = {kind: {} for kind in kinds}
        kind_derivatives = {kind: {} for kind in kinds}
        playback_cache: dict[tuple, dict] = {}
        for row in rows:
            kind = row["kind"] if row["kind"] in kinds else ""
            if not kind:
                continue
            status = row["archive_status"] or ""
            bucket = result["by_kind"][kind]
            message_id = int(row["message_id"])
            bucket["references"] += 1
            result["references"] += 1
            media_messages.add(message_id)
            kind_messages[kind].add(message_id)
            if status == "not_requested":
                bucket["not_requested"] += 1
                result["not_requested"] += 1
                continue
            bucket["requested"] += 1
            result["requested"] += 1
            requested_messages.add(message_id)
            if status in {"saved", "missing", "failed", "review"}:
                bucket[status] += 1
                result[status] += 1
            if status != "saved":
                continue
            saved_messages.add(message_id)
            kind_saved_messages[kind].add(message_id)
            sha = row["preferred_sha256"] or ""
            if sha:
                size = int(row["object_bytes"] if row["object_bytes"] is not None
                           else row["bytes"] or 0)
                original_shas[sha] = size
                kind_originals[kind][sha] = size
            cache_key = (kind, sha, row["container"] or "")
            playback = playback_cache.get(cache_key)
            if playback is None:
                playback = self.playback_for(kind, sha, row["container"] or "")
                playback_cache[cache_key] = playback
            pstatus = playback["playback_status"]
            if pstatus == "playable":
                bucket["playable"] += 1
                result["playable"] += 1
            elif pstatus == "unsupported":
                bucket["unsupported"] += 1
                result["unsupported"] += 1
            elif pstatus == "not_generated":
                bucket["not_generated"] += 1
                result["not_generated"] += 1
            elif pstatus == "not_applicable":
                bucket["not_applicable"] += 1
                result["not_applicable"] += 1
            elif pstatus == "failed":
                bucket["playback_failed"] += 1
                result["playback_failed"] += 1
            elif pstatus == "missing":
                bucket["playback_missing"] += 1
                result["playback_missing"] += 1
            playback_sha = playback.get("playback_sha256") or ""
            if pstatus == "playable" and playback_sha and playback_sha != sha:
                dsize = int(playback.get("playback_bytes") or 0)
                derivative_shas[playback_sha] = dsize
                kind_derivatives[kind][playback_sha] = dsize
        result["media_messages"] = len(media_messages)
        result["requested_messages"] = len(requested_messages)
        result["saved_messages"] = len(saved_messages)
        result["unique_objects"] = len(original_shas)
        result["physical_bytes"] = sum(original_shas.values())
        result["derivative_objects"] = len(derivative_shas)
        result["derivative_bytes"] = sum(derivative_shas.values())
        result["total_physical_bytes"] = result["physical_bytes"] + result["derivative_bytes"]
        for kind in kinds:
            bucket = result["by_kind"][kind]
            bucket["messages"] = len(kind_messages[kind])
            bucket["saved_messages"] = len(kind_saved_messages[kind])
            bucket["unique_objects"] = len(kind_originals[kind])
            bucket["physical_bytes"] = sum(kind_originals[kind].values())
            bucket["derivative_objects"] = len(kind_derivatives[kind])
            bucket["derivative_bytes"] = sum(kind_derivatives[kind].values())
        return result

    # ------------------------------------------------------------------
    # 重试、偏好、页面辅助
    # ------------------------------------------------------------------
    def retry_record(self, record_id, source_path, *, expected_sha256=None, expected_bytes=None,
                     duration_ms=None, source_evidence="", now=None, cancel_event=None,
                     generate_derivative=True, should_cancel=None,
                     progress_cb=None) -> dict:
        """重试缺失/失败/待核对引用：只更新媒体表，不插入消息、不改原名。

        源文件缺失/摘要不符时把引用记为 failed 并重新抛出 ``MediaStoreError``；
        取消时不改状态直接抛出。成功时返回 store_reference 结果并附
        ``previous_status``。
        """
        self._require_available()
        record_id = self._int_arg(record_id, "record_id")
        row = self.con.execute("SELECT * FROM message_media WHERE id=?", (record_id,)).fetchone()
        if row is None:
            raise MediaArchiveError("record_not_found", "找不到要重试的媒体引用")
        if row["archive_status"] not in {"missing", "failed", "review"}:
            raise MediaArchiveError("not_retryable", "只有缺失、失败或待核对的媒体引用可以重试")
        previous_status = row["archive_status"]
        message_id = int(row["message_id"])
        kind = row["kind"]
        slot = int(row["slot"])
        original_name = row["original_name"] or ""
        self._require_message(message_id)
        if source_path is None or str(source_path).strip() == "":
            self.record_failure(message_id, kind, slot, original_name, "failed",
                                "source_missing", bytes=0, duration_ms=row["duration_ms"], now=now)
            raise MediaStoreError("source_missing", "媒体源文件不存在")
        try:
            result = self.store_reference(
                message_id, kind, slot, original_name, source_path,
                expected_sha256=expected_sha256, expected_bytes=expected_bytes,
                duration_ms=duration_ms if duration_ms is not None else row["duration_ms"],
                source_evidence=source_evidence, now=now, cancel_event=cancel_event,
                generate_derivative=generate_derivative, should_cancel=should_cancel,
                progress_cb=progress_cb)
        except MediaStoreError as exc:
            if exc.code != "cancelled":
                try:
                    self.record_failure(message_id, kind, slot, original_name, "failed",
                                        exc.code or "retry_failed", bytes=0,
                                        duration_ms=row["duration_ms"], now=now)
                except Exception:
                    pass
            raise
        result["previous_status"] = previous_status
        result["retried"] = True
        return result

    def find_message_id(self, chat_username, *, server_id=None, source_database=None,
                        local_id=None) -> int:
        """按会话 + 可靠 server_id 或 source_database+local_id 查找原消息 ID。"""
        self._require_available()
        chat = str(chat_username or "").strip()
        if not chat:
            raise MediaArchiveError("unverified_reference", "缺少会话标识，无法定位原消息")
        server = valid_server_id(server_id)
        if server:
            rows = self.con.execute(
                "SELECT m.id FROM messages m JOIN chats c ON c.id=m.chat_id "
                "WHERE c.username=? AND m.server_id=?", (chat, server)).fetchall()
        else:
            source = str(source_database or "").strip()
            local = str(local_id or "").strip()
            if not source or not local:
                raise MediaArchiveError("unverified_reference", "缺少可靠消息标识，无法定位原消息")
            rows = self.con.execute(
                "SELECT m.id FROM messages m JOIN chats c ON c.id=m.chat_id "
                "WHERE c.username=? AND m.source_database=? AND m.local_id=?",
                (chat, source, local)).fetchall()
        if not rows:
            raise MediaArchiveError("message_not_found", "找不到要关联的原消息")
        if len(rows) > 1:
            raise MediaArchiveError("message_ambiguous", "消息引用不唯一，无法自动关联")
        return int(rows[0]["id"])

    def get_preferences(self, chat_id) -> dict:
        """读取会话媒体偏好；未设置时三类均为 False。"""
        cid = self._int_arg(chat_id, "chat_id")
        result = {"chat_id": cid, "voice": False, "video": False, "file": False, "updated_at": ""}
        if not self.available:
            return result
        row = self.con.execute("SELECT * FROM media_preferences WHERE chat_id=?", (cid,)).fetchone()
        if row is not None:
            result.update({"voice": bool(row["voice"]), "video": bool(row["video"]),
                           "file": bool(row["file"]), "updated_at": row["updated_at"] or ""})
        return result

    def set_preferences(self, chat_id, *, voice=None, video=None, file=None, now=None) -> dict:
        """写入会话媒体偏好；未传入的类别保持原值。"""
        self._require_available()
        cid = self._int_arg(chat_id, "chat_id")
        if self.con.execute("SELECT 1 FROM chats WHERE id=?", (cid,)).fetchone() is None:
            raise MediaArchiveError("chat_not_found", "资料库中没有这个会话")
        current = self.get_preferences(cid)
        values = {
            "voice": current["voice"] if voice is None else bool(voice),
            "video": current["video"] if video is None else bool(video),
            "file": current["file"] if file is None else bool(file),
        }
        stamp = self._now(now)
        with self._atomic():
            self.con.execute(
                "INSERT INTO media_preferences (chat_id,voice,video,file,updated_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET "
                "voice=excluded.voice,video=excluded.video,file=excluded.file,"
                "updated_at=excluded.updated_at",
                (cid, int(values["voice"]), int(values["video"]), int(values["file"]), stamp))
        return {"chat_id": cid, **values, "updated_at": stamp}

    def page_media_rows(self, chat_id=None) -> list[dict]:
        """读取 page_media 记录（relative_path 相对于 pages/<chat_key>/）。"""
        if not self.available:
            return []
        if chat_id is None:
            rows = self.con.execute(
                "SELECT * FROM page_media ORDER BY chat_id,relative_path").fetchall()
        else:
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                return []
            rows = self.con.execute(
                "SELECT * FROM page_media WHERE chat_id=? ORDER BY relative_path", (cid,)).fetchall()
        return [dict(row) for row in rows]

    def replace_page_media(self, chat_id, items, now=None) -> int:
        """整体替换某会话的 page_media 清单（只记录受控相对路径，不复制文件）。"""
        self._require_available()
        cid = self._int_arg(chat_id, "chat_id")
        if self.con.execute("SELECT 1 FROM chats WHERE id=?", (cid,)).fetchone() is None:
            raise MediaArchiveError("chat_not_found", "资料库中没有这个会话")
        stamp = self._now(now)
        cleaned: list[tuple] = []
        for item in items or []:
            if not isinstance(item, dict):
                raise MediaArchiveError("invalid_arguments", "page_media 条目必须是对象")
            relative = item.get("relative_path")
            if not isinstance(relative, str) or not _PAGE_MEDIA_RE.fullmatch(relative):
                raise MediaArchiveError("invalid_relative_path", "page_media 相对路径不合法")
            sha = _sha_or_none(item.get("sha256"))
            if sha is None:
                raise MediaArchiveError("invalid_sha256", "page_media 摘要不合法")
            size = item.get("bytes")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise MediaArchiveError("invalid_arguments", "page_media 字节数必须是非负整数")
            kind = item.get("kind")
            self._validate_kind(kind)
            mm_id = self._int_arg(item.get("message_media_id"), "message_media_id")
            row = self.con.execute(
                "SELECT mm.id,mm.kind,m.chat_id FROM message_media mm "
                "JOIN messages m ON m.id=mm.message_id WHERE mm.id=?", (mm_id,)).fetchone()
            if row is None or int(row["chat_id"]) != cid:
                raise MediaArchiveError("message_media_not_found", "page_media 引用的媒体不属于该会话")
            if row["kind"] != kind:
                raise MediaArchiveError("kind_mismatch", "page_media 类型与媒体引用不一致")
            if self.con.execute("SELECT 1 FROM media_objects WHERE sha256=?", (sha,)).fetchone() is None:
                raise MediaArchiveError("object_missing", "page_media 引用的媒体对象不存在")
            cleaned.append((cid, mm_id, relative, sha, size, kind, stamp))
        with self._atomic():
            self.con.execute("DELETE FROM page_media WHERE chat_id=?", (cid,))
            if cleaned:
                self.con.executemany(
                    "INSERT INTO page_media (chat_id,message_media_id,relative_path,sha256,bytes,kind,created_at) "
                    "VALUES (?,?,?,?,?,?,?)", cleaned)
        return len(cleaned)

    # ------------------------------------------------------------------
    # 备份辅助
    # ------------------------------------------------------------------
    def object_rows(self) -> list[dict]:
        """返回 media_objects 全部行（含 probe_json 与解析后的 probe）。"""
        if not self.available:
            return []
        rows = self.con.execute(
            "SELECT sha256,bytes,media_type,container,codec,object_path,probe_json,created_at "
            "FROM media_objects ORDER BY sha256").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["probe"] = _load_probe_json(item.get("probe_json"))
            result.append(item)
        return result

    def backup_objects(self) -> list[dict]:
        """返回备份/恢复所需的媒体对象清单（含库内路径，仅内存使用，不写库）。"""
        if not self.available:
            return []
        derivative_shas = {row[0] for row in self.con.execute(
            "SELECT DISTINCT sha256 FROM media_derivatives WHERE status='ready'")}
        result = []
        for row in self.object_rows():
            path = self.lib_dir / row["object_path"]
            result.append({
                "sha256": row["sha256"], "bytes": row["bytes"],
                "object_path": row["object_path"], "source_path": path,
                "media_type": row["media_type"], "container": row["container"],
                "codec": row["codec"], "created_at": row["created_at"],
                "is_derivative": row["sha256"] in derivative_shas,
                "exists": path.is_file(),
            })
        return result

    def object_file(self, sha256) -> Path:
        """按摘要返回受控对象文件路径；缺失或越界时抛 MediaArchiveError。"""
        sha = _sha_or_none(sha256)
        if sha is None:
            raise MediaArchiveError("invalid_sha256", "媒体对象摘要不合法")
        row = self.con.execute("SELECT object_path FROM media_objects WHERE sha256=?",
                               (sha,)).fetchone()
        if row is None:
            raise MediaArchiveError("object_missing", "媒体对象不存在")
        path = self.lib_dir / row["object_path"]
        if not safe_path(self.lib_dir / "objects", path):
            raise MediaArchiveError("object_missing", "媒体对象缺失或路径不合法")
        return path

    def verify_object(self, sha256, expected_bytes=None) -> dict:
        """校验单个媒体对象的 SHA-256 与大小。"""
        return self.store.verify_object(sha256, expected_bytes)

    def existing_shas(self) -> set[str]:
        """库内全部媒体对象摘要（含派生对象），供 estimate_storage 扣减。"""
        if not self.available:
            return set()
        return {row[0] for row in self.con.execute("SELECT sha256 FROM media_objects")}

    def existing_derivative_shas(self) -> set[str]:
        """库内已就绪播放副本的对象摘要。"""
        if not self.available:
            return set()
        return {row[0] for row in self.con.execute(
            "SELECT DISTINCT sha256 FROM media_derivatives WHERE status='ready'")}

    def storage_estimate(self, chat_id=None) -> dict:
        """按当前已保存引用估算重建网页副本/缺失播放副本所需新增空间。"""
        if not self.available:
            return estimate_storage([], set())
        where = ""
        params: tuple = ()
        if chat_id is not None:
            try:
                cid = int(chat_id)
            except (TypeError, ValueError):
                return estimate_storage([], set())
            where = " WHERE m.chat_id=?"
            params = (cid,)
        rows = self.con.execute(
            "SELECT mm.kind,mm.preferred_sha256,mm.bytes,mo.container "
            "FROM message_media mm JOIN messages m ON m.id=mm.message_id "
            "LEFT JOIN media_objects mo ON mo.sha256=mm.preferred_sha256 "
            "WHERE mm.archive_status='saved' AND mm.preferred_sha256 IS NOT NULL"
            + (" AND m.chat_id=?" if where else "") + " ORDER BY mm.id",
            params).fetchall()
        entries = []
        for row in rows:
            kind = row["kind"]
            container = (row["container"] or "").lower()
            needs = kind == "voice" and container in DERIVATIVE_VOICE_CONTAINERS
            derivative_bytes = 0
            derivative_sha = ""
            if needs:
                found = self.con.execute(
                    "SELECT d.sha256,o.bytes FROM media_derivatives d "
                    "JOIN media_objects o ON o.sha256=d.sha256 "
                    "WHERE d.source_sha256=? AND d.spec=? AND d.status='ready' "
                    "ORDER BY d.id DESC LIMIT 1",
                    (row["preferred_sha256"], DERIVATIVE_SPEC)).fetchone()
                if found is not None:
                    derivative_bytes = int(found[1])
                    derivative_sha = found[0]
            entries.append({
                "sha256": row["preferred_sha256"], "bytes": int(row["bytes"] or 0),
                "kind": kind, "page_copy": True, "needs_derivative": needs,
                "derivative_bytes": derivative_bytes, "derivative_sha256": derivative_sha,
            })
        return estimate_storage(entries, self.existing_shas(),
                                existing_derivative_shas=self.existing_derivative_shas())

    # ------------------------------------------------------------------
    # 校验
    # ------------------------------------------------------------------
    def verify(self) -> dict:
        """校验对象 SHA/大小、引用对象、派生对象与 page_media 引用。

        返回 ``status``（passed/failed；格式 1/2 库为 not_applicable）、
        ``problems`` 字符串列表、``problem_details`` 结构化列表与 ``counts``。
        """
        problems: list[str] = []
        details: list[dict] = []
        counts = {"media_objects": 0, "message_media": 0, "media_versions": 0,
                  "media_derivatives": 0, "page_media": 0}
        if not self.available:
            return {"status": "not_applicable", "problems": [], "problem_details": [],
                    "counts": counts, "available": False,
                    "reason": "media_tables_unavailable"}

        def add(code: str, ref: str = "", message: str = "") -> None:
            problems.append(f"{code}:{ref}" if ref else code)
            details.append({"code": code, "ref": ref, "message": message})

        try:
            integrity = self.con.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            integrity = f"error:{exc}"
        if integrity != "ok":
            add("integrity_check_failed", "", str(integrity)[:120])
        try:
            foreign = [tuple(row) for row in self.con.execute("PRAGMA foreign_key_check")]
        except sqlite3.DatabaseError:
            foreign = []
        for item in foreign:
            add("foreign_key_violation", ":".join(str(part) for part in item[:4]))

        object_rows = self.con.execute(
            "SELECT sha256,bytes,object_path FROM media_objects ORDER BY sha256").fetchall()
        counts["media_objects"] = len(object_rows)
        object_bytes: dict[str, int] = {}
        object_paths: dict[str, str] = {}
        usable: set[str] = set()
        for row in object_rows:
            sha = row["sha256"]
            object_bytes[sha] = int(row["bytes"])
            object_paths[sha] = row["object_path"]
            path = self.lib_dir / row["object_path"]
            if not safe_path(self.lib_dir / "objects", path):
                add("media_object_missing", sha[:12], "媒体对象缺失或路径不合法")
                continue
            try:
                actual, size = sha256_file(path)
            except (OSError, MediaStoreError):
                add("media_object_unreadable", sha[:12], "媒体对象无法读取")
                continue
            if actual != sha or size != int(row["bytes"]):
                add("media_object_mismatch", sha[:12], "媒体对象摘要或大小不一致")
                continue
            usable.add(sha)

        refs = self.con.execute(
            "SELECT id,message_id,kind,archive_status,preferred_sha256 FROM message_media "
            "ORDER BY id").fetchall()
        counts["message_media"] = len(refs)
        for row in refs:
            status = row["archive_status"]
            sha = row["preferred_sha256"]
            if status == "saved":
                if not sha or sha not in object_bytes or sha not in usable:
                    add("message_media_missing_object", str(row["id"]),
                        "已保存引用缺少可用媒体对象")
            elif sha:
                add("message_media_unexpected_object", str(row["id"]),
                    "非 saved 引用仍指向媒体对象")

        versions = self.con.execute(
            "SELECT id,message_media_id,sha256 FROM media_versions ORDER BY id").fetchall()
        counts["media_versions"] = len(versions)
        for row in versions:
            if row["sha256"] not in object_bytes:
                add("media_version_missing_object", str(row["id"]), "版本记录引用的对象不存在")

        derivatives = self.con.execute(
            "SELECT id,source_sha256,sha256,object_path,status,spec FROM media_derivatives "
            "ORDER BY id").fetchall()
        counts["media_derivatives"] = len(derivatives)
        for row in derivatives:
            if row["source_sha256"] not in object_bytes:
                add("media_derivative_missing_source", str(row["id"]), "播放副本的源对象不存在")
            if row["status"] == "ready":
                if row["sha256"] not in object_bytes or row["sha256"] not in usable:
                    add("derivative_missing_object", str(row["id"]), "播放副本对象缺失或损坏")
                elif row["object_path"] and row["object_path"] != object_paths.get(row["sha256"]):
                    add("derivative_path_mismatch", str(row["id"]), "播放副本路径与对象记录不一致")

        page_rows = self.con.execute(
            "SELECT pm.chat_id,pm.message_media_id,pm.relative_path,pm.sha256,pm.bytes,pm.kind,"
            "c.chat_id AS chat_key,mm.message_id AS mm_message_id,mm.kind AS mm_kind,"
            "mm.archive_status AS mm_status,m.chat_id AS message_chat_id "
            "FROM page_media pm LEFT JOIN chats c ON c.id=pm.chat_id "
            "LEFT JOIN message_media mm ON mm.id=pm.message_media_id "
            "LEFT JOIN messages m ON m.id=mm.message_id "
            "ORDER BY pm.chat_id,pm.relative_path").fetchall()
        counts["page_media"] = len(page_rows)
        for row in page_rows:
            relative = row["relative_path"] or ""
            label = f"{row['chat_id']}:{relative}"
            if row["chat_key"] is None:
                add("page_media_missing_chat", label, "page_media 的会话不存在")
                continue
            if row["message_media_id"] is None or row["mm_message_id"] is None:
                add("page_media_missing_reference", label, "page_media 的媒体引用不存在")
                continue
            if row["message_chat_id"] != row["chat_id"]:
                add("page_media_chat_mismatch", label, "page_media 会话与原消息不一致")
            if row["mm_status"] != "saved":
                add("page_media_reference_not_saved", label, "page_media 引用的媒体不是 saved")
            if row["mm_kind"] and row["kind"] != row["mm_kind"]:
                add("page_media_kind_mismatch", label, "page_media 类型与媒体引用不一致")
            if row["sha256"] not in object_bytes:
                add("page_media_missing_object", label, "page_media 引用的媒体对象不存在")
                continue
            if int(row["bytes"]) != object_bytes[row["sha256"]]:
                add("page_media_bytes_mismatch", label, "page_media 字节数与对象记录不一致")
            if not _PAGE_MEDIA_RE.fullmatch(relative):
                add("page_media_invalid_path", label, "page_media 相对路径不合法")
                continue
            page_dir = self.lib_dir / "pages" / str(row["chat_key"])
            target = page_dir / relative
            if not safe_path(page_dir, target):
                add("page_media_file_missing", label, "网页媒体副本缺失或路径不合法")
                continue
            try:
                actual, size = sha256_file(target)
            except (OSError, MediaStoreError):
                add("page_media_file_unreadable", label, "网页媒体副本无法读取")
                continue
            if actual != row["sha256"] or size != int(row["bytes"]):
                add("page_media_file_mismatch", label, "网页媒体副本摘要或大小不一致")

        return {"status": "passed" if not problems else "failed", "problems": problems,
                "problem_details": details, "counts": counts, "available": True,
                "integrity": integrity, "foreign_key_problems": foreign}

    # ------------------------------------------------------------------
    # 导出辅助
    # ------------------------------------------------------------------
    def export_files(self, out_dir, chat_id=None) -> list[dict]:
        """把已保存的文件附件按安全可读名导出到目录（字节与摘要一致）。"""
        if not self.available:
            return []
        where = " AND m.chat_id=?" if chat_id is not None else ""
        params: list = []
        if chat_id is not None:
            params.append(int(chat_id))
        rows = self.con.execute(
            "SELECT mm.id,mm.original_name,mm.preferred_sha256 FROM message_media mm "
            "JOIN messages m ON m.id=mm.message_id WHERE mm.kind='file' "
            "AND mm.archive_status='saved' AND mm.preferred_sha256 IS NOT NULL"
            + where + " ORDER BY mm.id", tuple(params)).fetchall()
        used: set[str] = set()
        exported = []
        for row in rows:
            item = export_attachment(self.store, row["preferred_sha256"], row["original_name"],
                                     out_dir, used)
            item["message_media_id"] = int(row["id"])
            exported.append(item)
        return exported
