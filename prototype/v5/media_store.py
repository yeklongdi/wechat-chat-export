"""流式媒体对象存储、去重、空间预估与安全导出名。"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import time
import unicodedata
import uuid


CHUNK_SIZE = 1024 * 1024
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                  *(f"LPT{i}" for i in range(1, 10))}


class MediaStoreError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def sha256_file(path: Path, *, chunk_size: int = CHUNK_SIZE) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with Path(path).open("rb") as stream:
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def copy_stream(source: Path, dest: Path, *, chunk_size: int = CHUNK_SIZE,
                expected_sha256: str | None = None, expected_bytes: int | None = None,
                durable: bool = True) -> dict:
    """分块复制到同目录临时文件，校验长度与 SHA-256 后原子落盘。"""
    source, dest = Path(source), Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.parent / (".tmp_" + uuid.uuid4().hex)
    digest = hashlib.sha256()
    total = 0
    started = time.perf_counter()
    try:
        with source.open("rb") as src, temp.open("xb") as out:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                total += len(chunk)
            out.flush()
            if durable:
                os.fsync(out.fileno())
        actual = digest.hexdigest()
        if expected_sha256 and actual != expected_sha256:
            raise MediaStoreError("digest_mismatch", "源文件 SHA-256 与声明不一致")
        if expected_bytes is not None and total != expected_bytes:
            raise MediaStoreError("bytes_mismatch", "源文件字节数与声明不一致")
        if dest.exists():
            existing_sha, existing_bytes = sha256_file(dest, chunk_size=chunk_size)
            if existing_sha != actual or existing_bytes != total:
                raise MediaStoreError("object_corrupt", "目标位置已有同名但内容不同的对象")
            temp.unlink(missing_ok=True)
            return {"sha256": actual, "bytes": total, "path": dest, "deduplicated": True,
                    "elapsed_s": time.perf_counter() - started}
        os.replace(temp, dest)
        return {"sha256": actual, "bytes": total, "path": dest, "deduplicated": False,
                "elapsed_s": time.perf_counter() - started}
    except Exception:
        temp.unlink(missing_ok=True)
        raise


class MediaStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.objects_dir = self.root / "objects" / "media"
        self.objects_dir.mkdir(parents=True, exist_ok=True)

    def object_path(self, sha256: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", sha256 or ""):
            raise MediaStoreError("invalid_sha256", "媒体对象摘要不合法")
        return self.objects_dir / sha256[:2] / f"{sha256}.bin"

    def verify_object(self, sha256: str, expected_bytes: int | None = None) -> dict:
        path = self.object_path(sha256)
        if not path.is_file():
            raise MediaStoreError("object_missing", "媒体对象不存在")
        actual, size = sha256_file(path)
        if actual != sha256 or (expected_bytes is not None and size != expected_bytes):
            raise MediaStoreError("object_corrupt", "媒体对象摘要或大小不一致")
        return {"sha256": actual, "bytes": size, "path": path}

    def store_file(self, source: Path, *, expected_sha256: str | None = None,
                   expected_bytes: int | None = None) -> dict:
        source = Path(source)
        if not source.is_file():
            raise MediaStoreError("source_missing", "媒体源文件不存在")
        if expected_sha256:
            dest = self.object_path(expected_sha256)
            if dest.is_file():
                actual, size = sha256_file(source)
                if actual != expected_sha256 or (expected_bytes is not None and size != expected_bytes):
                    raise MediaStoreError("digest_mismatch", "源文件与声明摘要或大小不一致")
                existing = self.verify_object(expected_sha256, expected_bytes)
                return {**existing, "deduplicated": True, "elapsed_s": 0.0}
            result = copy_stream(source, dest, expected_sha256=expected_sha256,
                                 expected_bytes=expected_bytes)
            return result
        # 没有声明摘要时先流式写入临时文件，再按实际摘要落位。
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        temp = self.objects_dir / (".tmp_" + uuid.uuid4().hex)
        digest = hashlib.sha256()
        total = 0
        started = time.perf_counter()
        try:
            with source.open("rb") as src, temp.open("xb") as out:
                while True:
                    chunk = src.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            actual = digest.hexdigest()
            if expected_bytes is not None and total != expected_bytes:
                raise MediaStoreError("bytes_mismatch", "源文件字节数与声明不一致")
            dest = self.object_path(actual)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                self.verify_object(actual, total)
                temp.unlink(missing_ok=True)
                return {"sha256": actual, "bytes": total, "path": dest, "deduplicated": True,
                        "elapsed_s": time.perf_counter() - started}
            os.replace(temp, dest)
            return {"sha256": actual, "bytes": total, "path": dest, "deduplicated": False,
                    "elapsed_s": time.perf_counter() - started}
        except Exception:
            temp.unlink(missing_ok=True)
            raise


def estimate_storage(entries: list[dict], existing_shas: set[str] | None = None) -> dict:
    """按唯一摘要估算新增原件、网页副本、播放副本和暂存空间。"""
    existing = set(existing_shas or ())
    unique: dict[str, dict] = {}
    unknown = 0
    reference_bytes = 0
    for entry in entries:
        sha = entry.get("sha256")
        size = entry.get("bytes")
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
            unknown += 1
            continue
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            unknown += 1
            continue
        reference_bytes += size
        unique.setdefault(sha, entry)
    unique_bytes = sum(int(entry["bytes"]) for entry in unique.values())
    new_objects = sum(int(entry["bytes"]) for sha, entry in unique.items() if sha not in existing)
    page_copies = sum(int(entry["bytes"]) for entry in unique.values()
                      if entry.get("page_copy", True))
    derivatives = sum(int(entry.get("derivative_bytes") or 0) for entry in unique.values()
                      if entry.get("needs_derivative"))
    staging = new_objects
    return {
        "references": len(entries), "unique_objects": len(unique), "unknown_size_count": unknown,
        "reference_bytes": reference_bytes, "unique_object_bytes": unique_bytes,
        "dedup_saved_bytes": reference_bytes - unique_bytes,
        "new_object_bytes": new_objects, "page_copy_bytes": page_copies,
        "derivative_bytes": derivatives, "staging_bytes": staging,
        "estimated_total_new_bytes": new_objects + page_copies + derivatives + staging,
    }


def safe_export_name(original_name: str, sha256: str, used_names: set[str] | None = None,
                     *, max_length: int = 120) -> str:
    raw = unicodedata.normalize("NFC", str(original_name or ""))
    raw = raw.replace("\x00", "").replace("/", "_").replace("\\", "_")
    raw = INVALID_NAME.sub("_", raw).strip().rstrip(". ")
    if not raw or raw in {".", ".."}:
        raw = "attachment"
    stem, ext = os.path.splitext(raw)
    if not stem:
        stem = "attachment"
    if stem.upper() in RESERVED_NAMES:
        stem = "_" + stem
    ext = ext[:20]
    suffix = "_" + (sha256 or "0" * 8)[:8]
    max_stem = max(1, max_length - len(suffix) - len(ext))
    stem = stem[:max_stem].rstrip(". ") or "attachment"
    candidate = stem + suffix + ext
    if used_names is not None:
        used = {name.casefold() for name in used_names}
        base = candidate
        number = 2
        while candidate.casefold() in used:
            candidate = f"{stem}{suffix}_{number}{ext}"
            number += 1
        used_names.add(candidate)
    return candidate


def export_attachment(store: MediaStore, sha256: str, original_name: str, out_dir: Path,
                      used_names: set[str]) -> dict:
    source = store.object_path(sha256)
    info = store.verify_object(sha256)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = safe_export_name(original_name, sha256, used_names)
    target = out_dir / name
    result = copy_stream(source, target, expected_sha256=sha256, expected_bytes=info["bytes"])
    return {"name": name, "path": str(target), "sha256": sha256, "bytes": info["bytes"],
            "deduplicated": result["deduplicated"]}
