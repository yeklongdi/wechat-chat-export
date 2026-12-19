"""大文件分块复制、流式校验、去重与峰值内存实测（合成文件）。"""
from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
import tracemalloc

from .media_store import MediaStore, sha256_file


CHUNK = 1024 * 1024
PATTERN = (b"0123456789abcdef" * (CHUNK // 16))


def _peak_working_set_mb() -> float | None:
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counter = PMC()
        counter.cb = ctypes.sizeof(PMC)
        function = ctypes.windll.psapi.GetProcessMemoryInfo
        function.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        function.restype = wintypes.BOOL
        ok = function(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(counter), counter.cb)
        if not ok:
            return None
        return round(counter.PeakWorkingSetSize / (1024 * 1024), 3)
    except Exception:
        return None


def _make_source(path: Path, size: int) -> str:
    digest = hashlib.sha256()
    full, remainder = divmod(size, CHUNK)
    with path.open("wb") as stream:
        for _ in range(full):
            stream.write(PATTERN)
            digest.update(PATTERN)
        if remainder:
            chunk = PATTERN[:remainder]
            stream.write(chunk)
            digest.update(chunk)
    return digest.hexdigest()


def run_case(work_dir: Path, size: int) -> dict:
    case = work_dir / f"case_{size}"
    if case.exists():
        shutil.rmtree(case)
    case.mkdir(parents=True)
    source = case / "source.bin"
    store_root = case / "store"
    free_before = shutil.disk_usage(case).free
    tracemalloc.start()
    started = time.perf_counter()
    expected = _make_source(source, size)
    generate_s = time.perf_counter() - started
    free_after_source = shutil.disk_usage(case).free
    store = MediaStore(store_root)
    tracemalloc.reset_peak()
    started = time.perf_counter()
    stored = store.store_file(source, expected_sha256=expected, expected_bytes=size)
    copy_s = time.perf_counter() - started
    copy_peak = tracemalloc.get_traced_memory()[1]
    free_after_store = shutil.disk_usage(case).free
    destination = store.object_path(expected)
    started = time.perf_counter()
    actual, actual_size = sha256_file(destination)
    verify_s = time.perf_counter() - started
    assert actual == expected and actual_size == size
    tracemalloc.reset_peak()
    started = time.perf_counter()
    dedup = store.store_file(source, expected_sha256=expected, expected_bytes=size)
    dedup_s = time.perf_counter() - started
    dedup_peak = tracemalloc.get_traced_memory()[1]
    object_count = sum(1 for _ in (store.objects_dir).glob("*/*.bin"))
    result = {
        "size_bytes": size, "size_gib": round(size / (1024 ** 3), 3),
        "expected_sha256": expected, "stored_sha256": stored["sha256"],
        "generate_s": round(generate_s, 3), "copy_s": round(copy_s, 3),
        "copy_mib_per_s": round((size / (1024 ** 2)) / copy_s, 2) if copy_s else None,
        "verify_s": round(verify_s, 3), "dedup_s": round(dedup_s, 3),
        "dedup_deduplicated": dedup["deduplicated"], "object_count": object_count,
        "copy_tracemalloc_peak_mib": round(copy_peak / (1024 ** 2), 3),
        "dedup_tracemalloc_peak_mib": round(dedup_peak / (1024 ** 2), 3),
        "peak_working_set_mib": _peak_working_set_mb(),
        "disk_free_delta_after_store_bytes": free_after_source - free_after_store,
        "disk_free_delta_after_source_bytes": free_before - free_after_source,
    }
    tracemalloc.stop()
    shutil.rmtree(case)
    result["cleanup_ok"] = not case.exists()
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--sizes", default="1073741824,4402341478",
                        help="逗号分隔的字节数；默认 1 GiB 与 4.1 GiB")
    args = parser.parse_args()
    work_dir = Path(args.work_dir).expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    sizes = [int(item) for item in args.sizes.split(",") if item.strip()]
    results = []
    for size in sizes:
        gc.collect()
        results.append(run_case(work_dir, size))
        print(json.dumps(results[-1], ensure_ascii=False), flush=True)
    report = {"status": "passed", "synthetic_only": True, "results": results}
    (work_dir / "large_file_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
