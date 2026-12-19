"""流式媒体对象存储、去重、空间预估与安全导出名。

正式模块不依赖 prototype。所有写入都先落到目标目录内的同卷临时文件，
分块计算 SHA-256、核对长度并 fsync，再原子替换到 ``objects/media/<前两位>/<sha>.bin``。
已有对象必须先校验再复用；损坏对象直接报错，不覆盖。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import time
import unicodedata
import uuid


CHUNK_SIZE = 1024 * 1024
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
SHA256_RE = re.compile(r"[a-f0-9]{64}")


class MediaStoreError(RuntimeError):
    """可公开的媒体存储错误；``code`` 是稳定的错误码。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.error_code = code


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        return bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return False


def _normalize_sha256(value) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    return raw if SHA256_RE.fullmatch(raw) else None


def _validate_sha256(value, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    normalized = _normalize_sha256(value)
    if normalized is None:
        raise MediaStoreError("invalid_sha256", "媒体对象摘要不合法")
    return normalized


def _validate_bytes(value) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise MediaStoreError("invalid_arguments", "媒体字节数必须是非负整数")
    return value


def _validate_chunk_size(chunk_size) -> int:
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size <= 0:
        raise MediaStoreError("invalid_arguments", "分块大小必须是正整数")
    return chunk_size


def _is_cancelled(cancel_event=None, should_cancel=None) -> bool:
    """兼容 threading.Event、布尔值、无参可调用对象与 should_cancel 回调。"""
    for source in (cancel_event, should_cancel):
        if source is None:
            continue
        if isinstance(source, bool):
            if source:
                return True
            continue
        if callable(source):
            try:
                if source():
                    return True
            except Exception:
                continue
            continue
        checker = getattr(source, "is_set", None)
        if callable(checker):
            try:
                if checker():
                    return True
            except Exception:
                continue
    return False


def _check_cancel(cancel_event=None, should_cancel=None) -> None:
    if _is_cancelled(cancel_event, should_cancel):
        raise MediaStoreError("cancelled", "媒体写入已取消")


def _report(progress_cb, copied: int, total: int | None) -> None:
    if progress_cb is None:
        return
    progress_cb(int(copied), total)


def _fsync_dir(path: Path) -> None:
    """尽力 fsync 目录项；Windows 不支持时静默跳过。"""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def sha256_file(path: Path, *, chunk_size: int = CHUNK_SIZE, cancel_event=None,
                should_cancel=None, progress_cb=None) -> tuple[str, int]:
    """流式计算文件 SHA-256 与字节数；支持取消与进度回调。"""
    chunk_size = _validate_chunk_size(chunk_size)
    path = Path(path)
    if _is_link(path):
        raise MediaStoreError("source_link", "拒绝读取链接源文件")
    if not path.is_file():
        raise MediaStoreError("source_missing", "媒体源文件不存在")
    try:
        total_hint = path.stat().st_size
    except OSError:
        total_hint = None
    digest = hashlib.sha256()
    total = 0
    _check_cancel(cancel_event, should_cancel)
    _report(progress_cb, 0, total_hint)
    try:
        with path.open("rb") as stream:
            while True:
                _check_cancel(cancel_event, should_cancel)
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
                _report(progress_cb, total, total_hint)
    except OSError as exc:
        raise MediaStoreError("source_unreadable", "媒体源文件读取失败") from exc
    _check_cancel(cancel_event, should_cancel)
    return digest.hexdigest(), total


def _copy_to_temp(source: Path, temp: Path, *, chunk_size: int, expected_sha256: str | None,
                  expected_bytes: int | None, durable: bool, cancel_event=None,
                  should_cancel=None, progress_cb=None) -> tuple[str, int]:
    """把源文件流式写入同目录临时文件并校验；失败/取消时清理临时文件。"""
    try:
        total_hint = source.stat().st_size
    except OSError:
        total_hint = expected_bytes
    digest = hashlib.sha256()
    total = 0
    _check_cancel(cancel_event, should_cancel)
    _report(progress_cb, 0, total_hint)
    try:
        with source.open("rb") as src, temp.open("xb") as out:
            while True:
                _check_cancel(cancel_event, should_cancel)
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                total += len(chunk)
                _report(progress_cb, total, total_hint)
                _check_cancel(cancel_event, should_cancel)
            out.flush()
            if durable:
                os.fsync(out.fileno())
        _check_cancel(cancel_event, should_cancel)
        actual = digest.hexdigest()
        if expected_sha256 and actual != expected_sha256:
            raise MediaStoreError("digest_mismatch", "源文件 SHA-256 与声明不一致")
        if expected_bytes is not None and total != expected_bytes:
            raise MediaStoreError("bytes_mismatch", "源文件字节数与声明不一致")
        return actual, total
    except MediaStoreError:
        temp.unlink(missing_ok=True)
        raise
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise MediaStoreError("write_failed", "媒体对象写入失败") from exc
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _verify_existing(path: Path, expected_sha256: str, expected_bytes: int,
                     *, cancel_event=None, should_cancel=None) -> None:
    if _is_link(path) or not path.is_file():
        raise MediaStoreError("object_corrupt", "目标位置已有同名但内容不同的对象")
    actual, size = sha256_file(path, cancel_event=cancel_event, should_cancel=should_cancel)
    if actual != expected_sha256 or size != expected_bytes:
        raise MediaStoreError("object_corrupt", "目标位置已有同名但内容不同的对象")


def copy_stream(source: Path, dest: Path, *, chunk_size: int = CHUNK_SIZE,
                expected_sha256: str | None = None, expected_bytes: int | None = None,
                durable: bool = True, cancel_event=None, should_cancel=None,
                progress_cb=None) -> dict:
    """分块复制到同目录临时文件，校验长度与 SHA-256 后原子落盘。

    支持 ``cancel_event``（如 threading.Event）或 ``should_cancel`` 回调；
    取消时清理临时文件并抛出 ``MediaStoreError('cancelled')``。
    ``progress_cb(copied_bytes, total_bytes)`` 在开始与每个分块后调用。
    """
    chunk_size = _validate_chunk_size(chunk_size)
    expected_sha256 = _validate_sha256(expected_sha256)
    expected_bytes = _validate_bytes(expected_bytes)
    source, dest = Path(source), Path(dest)
    if _is_link(source):
        raise MediaStoreError("source_link", "拒绝读取链接源文件")
    if not source.is_file():
        raise MediaStoreError("source_missing", "媒体源文件不存在")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.parent / (".tmp_" + uuid.uuid4().hex)
    started = time.perf_counter()
    try:
        actual, total = _copy_to_temp(
            source, temp, chunk_size=chunk_size, expected_sha256=expected_sha256,
            expected_bytes=expected_bytes, durable=durable, cancel_event=cancel_event,
            should_cancel=should_cancel, progress_cb=progress_cb,
        )
        if dest.exists():
            _verify_existing(dest, actual, total, cancel_event=cancel_event,
                             should_cancel=should_cancel)
            temp.unlink(missing_ok=True)
            return {"sha256": actual, "bytes": total, "path": dest, "deduplicated": True,
                    "elapsed_s": time.perf_counter() - started}
        _check_cancel(cancel_event, should_cancel)
        os.replace(temp, dest)
        if durable:
            _fsync_dir(dest.parent)
        return {"sha256": actual, "bytes": total, "path": dest, "deduplicated": False,
                "elapsed_s": time.perf_counter() - started}
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


class MediaStore:
    """资料库媒体对象区：``<root>/objects/media/<sha[:2]>/<sha>.bin``。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.objects_dir = self.root / "objects" / "media"

    def object_path(self, sha256: str) -> Path:
        sha = _validate_sha256(sha256, required=True)
        return self.objects_dir / sha[:2] / f"{sha}.bin"

    def object_relative_path(self, sha256: str) -> str:
        sha = _validate_sha256(sha256, required=True)
        return f"objects/media/{sha[:2]}/{sha}.bin"

    def verify_object(self, sha256: str, expected_bytes: int | None = None, *,
                      cancel_event=None, should_cancel=None) -> dict:
        """校验已有对象的大小与 SHA-256；缺失或损坏时抛 MediaStoreError。"""
        sha = _validate_sha256(sha256, required=True)
        expected_bytes = _validate_bytes(expected_bytes)
        path = self.object_path(sha)
        if _is_link(path):
            raise MediaStoreError("object_corrupt", "媒体对象是链接，拒绝复用")
        if not path.is_file():
            raise MediaStoreError("object_missing", "媒体对象不存在")
        actual, size = sha256_file(path, cancel_event=cancel_event, should_cancel=should_cancel)
        if actual != sha or (expected_bytes is not None and size != expected_bytes):
            raise MediaStoreError("object_corrupt", "媒体对象摘要或大小不一致")
        return {"sha256": actual, "bytes": size, "path": path}

    def store_file(self, source: Path, *, expected_sha256: str | None = None,
                   expected_bytes: int | None = None, cancel_event=None,
                   should_cancel=None, progress_cb=None, chunk_size: int = CHUNK_SIZE,
                   durable: bool = True) -> dict:
        """流式保存一个媒体文件，返回 ``sha256/bytes/path/object_path/deduplicated``。

        已存在摘要时先校验已有对象，再校验源文件，全部通过才复用；损坏对象报错。
        """
        chunk_size = _validate_chunk_size(chunk_size)
        expected_sha256 = _validate_sha256(expected_sha256)
        expected_bytes = _validate_bytes(expected_bytes)
        source = Path(source)
        if _is_link(source):
            raise MediaStoreError("source_link", "拒绝读取链接源文件")
        if not source.is_file():
            raise MediaStoreError("source_missing", "媒体源文件不存在")
        started = time.perf_counter()
        if expected_sha256:
            dest = self.object_path(expected_sha256)
            if dest.exists():
                # 先只按摘要校验已有对象；声明字节数是否一致由源文件检查给出
                # bytes_mismatch，而不是把完好对象误报为 object_corrupt。
                existing = self.verify_object(expected_sha256, None,
                                              cancel_event=cancel_event, should_cancel=should_cancel)
                actual, size = sha256_file(source, chunk_size=chunk_size,
                                           cancel_event=cancel_event, should_cancel=should_cancel,
                                           progress_cb=progress_cb)
                if actual != expected_sha256:
                    raise MediaStoreError("digest_mismatch", "源文件 SHA-256 与声明不一致")
                if expected_bytes is not None and size != expected_bytes:
                    raise MediaStoreError("bytes_mismatch", "源文件字节数与声明不一致")
                return {**existing, "object_path": self.object_relative_path(actual),
                        "deduplicated": True, "elapsed_s": time.perf_counter() - started}
            result = copy_stream(
                source, dest, chunk_size=chunk_size, expected_sha256=expected_sha256,
                expected_bytes=expected_bytes, durable=durable, cancel_event=cancel_event,
                should_cancel=should_cancel, progress_cb=progress_cb,
            )
            result["object_path"] = self.object_relative_path(result["sha256"])
            return result
        # 没有声明摘要：先流式写入对象区临时文件，再按实际摘要落位。
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        temp = self.objects_dir / (".tmp_" + uuid.uuid4().hex)
        try:
            actual, total = _copy_to_temp(
                source, temp, chunk_size=chunk_size, expected_sha256=None,
                expected_bytes=expected_bytes, durable=durable, cancel_event=cancel_event,
                should_cancel=should_cancel, progress_cb=progress_cb,
            )
            dest = self.object_path(actual)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                existing = self.verify_object(actual, total, cancel_event=cancel_event,
                                              should_cancel=should_cancel)
                temp.unlink(missing_ok=True)
                return {**existing, "object_path": self.object_relative_path(actual),
                        "deduplicated": True, "elapsed_s": time.perf_counter() - started}
            _check_cancel(cancel_event, should_cancel)
            os.replace(temp, dest)
            if durable:
                _fsync_dir(dest.parent)
            return {"sha256": actual, "bytes": total, "path": dest,
                    "object_path": self.object_relative_path(actual),
                    "deduplicated": False, "elapsed_s": time.perf_counter() - started}
        except BaseException:
            temp.unlink(missing_ok=True)
            raise


def _nonneg_int(value) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def estimate_storage(entries: list[dict], existing_shas: set[str] | None = None, *,
                     existing_derivative_shas: set[str] | None = None) -> dict:
    """按唯一摘要估算新增原件、网页副本、播放副本与暂存空间。

    - ``existing_shas``：库内已有媒体对象摘要（含可选派生对象摘要），命中则不计新增。
    - ``existing_derivative_shas``：库内已有播放副本摘要；也可在条目中提供
      ``derivative_sha256`` 或 ``derivative_ready=True`` 表示已有副本。
    - 条目字段：``sha256``、``bytes``、``page_copy``（默认 True）、
      ``needs_derivative``、``derivative_bytes``、``derivative_sha256``。
    - ``staging_bytes`` 为新增原件同卷临时文件峰值；``estimated_total_new_bytes``
      为新增原件 + 网页副本 + 新播放副本 + 暂存之和。
    """
    existing = {str(item).strip().lower() for item in (existing_shas or ())
                if isinstance(item, str)}
    existing_derivatives = {str(item).strip().lower() for item in (existing_derivative_shas or ())
                            if isinstance(item, str)}
    unique: dict[str, dict] = {}
    unknown = 0
    reference_bytes = 0
    entries = list(entries or [])
    for entry in entries:
        if not isinstance(entry, dict):
            unknown += 1
            continue
        sha = _normalize_sha256(entry.get("sha256"))
        size = entry.get("bytes")
        if sha is None or not isinstance(size, int) or isinstance(size, bool) or size < 0:
            unknown += 1
            continue
        reference_bytes += size
        item = unique.get(sha)
        if item is None:
            unique[sha] = {
                "sha256": sha, "bytes": size,
                "page_copy": bool(entry.get("page_copy", True)),
                "needs_derivative": bool(entry.get("needs_derivative")),
                "derivative_bytes": _nonneg_int(entry.get("derivative_bytes")),
                "derivative_sha256": _normalize_sha256(entry.get("derivative_sha256")),
                "derivative_ready": bool(entry.get("derivative_ready")
                                         or entry.get("existing_derivative")),
            }
        else:
            item["page_copy"] = item["page_copy"] or bool(entry.get("page_copy", True))
            item["needs_derivative"] = item["needs_derivative"] or bool(entry.get("needs_derivative"))
            item["derivative_bytes"] = max(item["derivative_bytes"],
                                            _nonneg_int(entry.get("derivative_bytes")))
            item["derivative_sha256"] = item["derivative_sha256"] or _normalize_sha256(
                entry.get("derivative_sha256"))
            item["derivative_ready"] = item["derivative_ready"] or bool(
                entry.get("derivative_ready") or entry.get("existing_derivative"))
    unique_bytes = sum(item["bytes"] for item in unique.values())
    new_objects = sum(item["bytes"] for sha, item in unique.items() if sha not in existing)
    page_copies = sum(item["bytes"] for item in unique.values() if item["page_copy"])
    derivative_bytes = 0
    derivative_count = 0
    new_derivative_count = 0
    unknown_derivative_count = 0
    existing_derivative_bytes = 0
    for item in unique.values():
        if not item["needs_derivative"]:
            continue
        derivative_count += 1
        ready = item["derivative_ready"]
        derivative_sha = item["derivative_sha256"]
        if derivative_sha and (derivative_sha in existing or derivative_sha in existing_derivatives):
            ready = True
        if ready:
            existing_derivative_bytes += item["derivative_bytes"]
            continue
        if item["derivative_bytes"] <= 0:
            unknown_derivative_count += 1
            continue
        derivative_bytes += item["derivative_bytes"]
        new_derivative_count += 1
    staging = new_objects
    return {
        "references": len(entries),
        "unique_objects": len(unique),
        "unknown_size_count": unknown,
        "unknown_count": unknown,
        "unknown_derivative_count": unknown_derivative_count,
        "derivative_unknown_count": unknown_derivative_count,
        "reference_bytes": reference_bytes,
        "unique_object_bytes": unique_bytes,
        "dedup_saved_bytes": reference_bytes - unique_bytes,
        "existing_object_bytes": unique_bytes - new_objects,
        "new_object_bytes": new_objects,
        "page_copy_bytes": page_copies,
        "derivative_count": derivative_count,
        "new_derivative_count": new_derivative_count,
        "derivative_bytes": derivative_bytes,
        "existing_derivative_bytes": existing_derivative_bytes,
        "staging_bytes": staging,
        "estimated_total_new_bytes": new_objects + page_copies + derivative_bytes + staging,
    }


def _is_reserved_stem(stem: str) -> bool:
    base = stem.rstrip(" .").split(".", 1)[0].strip().upper()
    return base in RESERVED_NAMES


def safe_export_name(original_name: str, sha256: str, used_names: set[str] | None = None,
                     *, max_length: int = 120) -> str:
    """生成安全可读的导出名：NFC、去非法字符、保留名加 ``_``、总长受限、摘要后缀。

    ``used_names`` 传入集合时按大小写不敏感去重并追加 ``_2``、``_3``…；函数会
    把最终名称写回集合。中文、空格与扩展名尽量保留。
    """
    try:
        max_length = int(max_length)
    except (TypeError, ValueError):
        max_length = 120
    max_length = max(8, max_length)
    raw = unicodedata.normalize("NFC", str(original_name or ""))
    raw = raw.replace("\x00", "")
    raw = INVALID_NAME.sub("_", raw)
    raw = raw.strip().rstrip(". ")
    if not raw or raw in {".", ".."}:
        raw = "attachment"
    stem, ext = os.path.splitext(raw)
    stem = stem.rstrip(". ") or "attachment"
    if _is_reserved_stem(stem):
        stem = "_" + stem
    digest = re.sub(r"[^0-9a-f]", "", str(sha256 or "").lower())[:8].ljust(8, "0")
    suffix = "_" + digest
    if max_length <= len(suffix):
        return suffix[:max_length]
    ext = ext[:min(20, max_length - len(suffix) - 1)]
    max_stem = max(1, max_length - len(suffix) - len(ext))
    stem = stem[:max_stem].rstrip(". ") or "attachment"[:max_stem]
    candidate = stem + suffix + ext
    if used_names is not None:
        used = {str(name).casefold() for name in used_names}
        if candidate.casefold() in used:
            number = 2
            while True:
                tail = f"_{number}"
                available = max_length - len(suffix) - len(tail) - len(ext)
                ext_part = ext
                use_suffix = True
                if available < 1:
                    ext_part = ""
                    available = max_length - len(suffix) - len(tail)
                if available < 1:
                    use_suffix = False
                    available = max_length - len(tail)
                if available < 1:
                    candidate = (tail + uuid.uuid4().hex)[:max_length]
                else:
                    base_stem = stem[:available].rstrip(". ") or "attachment"[:available]
                    candidate = (base_stem + (suffix if use_suffix else "") + tail + ext_part)
                if candidate.casefold() not in used:
                    break
                number += 1
        used_names.add(candidate)
    return candidate


def export_attachment(store: MediaStore, sha256: str, original_name: str, out_dir: Path,
                      used_names: set[str], *, cancel_event=None, should_cancel=None,
                      progress_cb=None) -> dict:
    """把库内媒体对象按安全可读名复制到导出目录；字节与摘要必须一致。"""
    info = store.verify_object(sha256, cancel_event=cancel_event, should_cancel=should_cancel)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = safe_export_name(original_name, sha256, used_names)
    target = out_dir / name
    result = copy_stream(store.object_path(sha256), target, expected_sha256=sha256,
                         expected_bytes=info["bytes"], cancel_event=cancel_event,
                         should_cancel=should_cancel, progress_cb=progress_cb)
    return {"name": name, "path": str(target), "sha256": sha256, "bytes": info["bytes"],
            "deduplicated": result["deduplicated"]}
