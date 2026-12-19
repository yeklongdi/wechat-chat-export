"""v5.0 媒体存储性能基准（合成数据，不读取真实微信）。

用法（项目虚拟环境）：
    python -B tests/benchmark_v5_media.py --workdir ..\\_v5_work\\v50\\bench --runs 3

覆盖：
- 1 GiB 与 4.1 GiB 单文件各 3 次：预览 + 入库 + 网页副本，记录中位数、最慢值、
  Python 峰值分配与进程峰值工作集；目标额外峰值内存 <128 MiB。
- 10 万条消息首次导入，再追加 100 条：旧媒体对象不重拷。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import gc
import hashlib
import json
import math
import os
import shutil
import statistics
import struct
import sys
import time
import tracemalloc
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive  # noqa: E402
import archive_schema as schema  # noqa: E402

SHANGHAI = timezone(timedelta(hours=8))
BASE = 1700000000


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def peak_working_set_mb() -> float:
    try:
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        function = ctypes.windll.psapi.GetProcessMemoryInfo
        function.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wt.DWORD]
        function.restype = wt.BOOL
        if not function(handle, ctypes.byref(counters), counters.cb):
            return 0.0
        return round(counters.PeakWorkingSetSize / (1024 * 1024), 2)
    except Exception:
        return 0.0


def _sha(path: Path, chunk: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            block = stream.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _file_message(index: int, title: str) -> dict:
    return {
        "id": index, "chat_username": "g1@chatroom", "server_id": str(9000 + index),
        "local_id": str(index), "source_database": "message_0.db",
        "timestamp": BASE + index, "time": schema.iso_ts(BASE + index),
        "sender": "合成发送人", "display_sender": "合成发送人",
        "sender_username": "wxid_synthetic", "sender_role": "contact",
        "local_type": "49", "type": "文件",
        "content": f"<msg><appmsg><title>{title}</title><type>6</type></appmsg></msg>",
        "app_message": {"kind": "file", "title": title, "file_name": title},
    }


def _write_export(folder: Path, messages: list[dict], media: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    meta = {
        "chat": "合成基准群", "chat_username": "g1@chatroom", "chat_type": "group",
        "range_start_inclusive": schema.iso_ts(BASE),
        "range_end_exclusive": schema.iso_ts(BASE + max(1, len(messages)) + 100),
        "message_count": len(messages), "forwarded_message_count": 0,
        "media_summary": {"images_requested": False},
    }
    raw = json.dumps({"metadata": meta, "messages": messages, "media": media},
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (folder / "聊天记录.json").write_bytes(raw)
    (folder / "验证报告.json").write_text(json.dumps({
        "status": "passed", "json_sha256": hashlib.sha256(raw).hexdigest(),
        "json_bytes": len(raw), "message_count": len(messages)}, ensure_ascii=False), encoding="utf-8")


def _make_large_export(folder: Path, size_bytes: int) -> Path:
    if folder.exists():
        shutil.rmtree(folder)
    media_dir = folder / "媒体"
    media_dir.mkdir(parents=True)
    path = media_dir / "大文件.bin"
    # 先写一个真实头，再截断到目标大小；NTFS 稀疏文件读取时按零填充。
    with path.open("wb") as stream:
        stream.write(b"SYNTHETIC-LARGE-FILE-v5.0\n")
        stream.truncate(size_bytes)
    try:
        import subprocess
        subprocess.run(["fsutil", "sparse", "setflag", str(path)], capture_output=True, timeout=30)
    except Exception:
        pass
    digest = _sha(path)
    message = _file_message(1, "大文件.bin")
    message["timestamp"] = BASE
    message["time"] = schema.iso_ts(BASE)
    candidate = {"kind": "file", "slot": 0, "original_name": "大文件.bin",
                 "relative_path": "媒体/大文件.bin", "sha256": digest, "bytes": size_bytes,
                 "message_ref": {"chat_username": "g1@chatroom", "server_id": "9001"}}
    _write_export(folder, [message], [candidate])
    return folder


def _run_large(folder: Path, root: Path, label: str) -> dict:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    gc.collect()
    tracemalloc.start()
    started = time.perf_counter()
    result = archive.main(["init", "--root", str(root), "--alias", label])
    preview_started = time.perf_counter()
    # 预览输出中取得 preview_id；直接调用 cmd 以避免解析 stdout。
    args = archive.build_parser().parse_args(
        ["import", "--root", str(root), "--input", str(folder), "--preview"])
    preview = archive.cmd_import(args)
    preview_s = time.perf_counter() - preview_started
    apply_started = time.perf_counter()
    args = archive.build_parser().parse_args(
        ["import", "--root", str(root), "--input", str(folder), "--apply",
         "--preview-id", preview["preview_id"]])
    applied = archive.cmd_import(args)
    archive._sync_search_after_write(args, applied)
    apply_s = time.perf_counter() - apply_started
    elapsed = time.perf_counter() - started
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    lib = next(root.iterdir())
    con = schema.open_library(lib)
    try:
        objects = con.execute("SELECT COUNT(*),COALESCE(SUM(bytes),0) FROM media_objects").fetchone()
        saved = con.execute("SELECT COUNT(*) FROM message_media WHERE archive_status='saved'").fetchone()[0]
    finally:
        con.close()
    page_media = sum(path.stat().st_size for path in (lib / "pages").rglob("*") if path.is_file())
    return {
        "label": label, "size_bytes": folder.joinpath("媒体", "大文件.bin").stat().st_size,
        "preview_s": round(preview_s, 3), "apply_s": round(apply_s, 3),
        "total_s": round(elapsed, 3), "python_peak_mib": round(peak / (1024 * 1024), 2),
        "process_peak_ws_mib": peak_working_set_mb(),
        "objects": int(objects[0]), "object_bytes": int(objects[1]), "saved": saved,
        "page_bytes": page_media,
        "status": applied.get("status"), "counts": applied.get("media", {}).get("counts", {}),
    }


def _make_many_export(folder: Path, count: int, extra: int = 0) -> Path:
    if folder.exists():
        shutil.rmtree(folder)
    media_dir = folder / "媒体"
    media_dir.mkdir(parents=True)
    wav = media_dir / "语音.wav"
    with wave.open(str(wav), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"".join(struct.pack("<h", int(5000 * math.sin(2 * math.pi * 440 * i / 16000)))
                                    for i in range(16000)))
    digest = _sha(wav)
    messages = []
    for index in range(1, count + 1):
        messages.append({
            "id": index, "chat_username": "g1@chatroom", "server_id": str(100000 + index),
            "local_id": str(index), "source_database": "message_0.db",
            "timestamp": BASE + index, "time": schema.iso_ts(BASE + index),
            "sender": "合成发送人", "display_sender": "合成发送人",
            "sender_username": "wxid_synthetic", "sender_role": "contact",
            "local_type": "1", "type": "文本", "content": f"合成基准消息 {index} 合同 关键词",
        })
    # 前 5 条挂同一个语音，验证对象复用。
    for index in range(1, 6):
        messages[index - 1].update({"local_type": "34", "type": "语音", "content": "[语音] 合成"})
    media = [{"kind": "voice", "slot": 0, "original_name": "语音.wav",
              "relative_path": "媒体/语音.wav", "sha256": digest, "bytes": wav.stat().st_size,
              "message_ref": {"chat_username": "g1@chatroom", "server_id": str(100000 + index)}}
             for index in range(1, 6)]
    for index in range(count + 1, count + extra + 1):
        messages.append({
            "id": index, "chat_username": "g1@chatroom", "server_id": str(100000 + index),
            "local_id": str(index), "source_database": "message_0.db",
            "timestamp": BASE + index, "time": schema.iso_ts(BASE + index),
            "sender": "合成发送人", "display_sender": "合成发送人",
            "sender_username": "wxid_synthetic", "sender_role": "contact",
            "local_type": "1", "type": "文本", "content": f"增量合成消息 {index}",
        })
    _write_export(folder, messages, media)
    return folder


def _run_many(folder: Path, root: Path, count: int, extra: int) -> dict:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    gc.collect()
    tracemalloc.start()
    started = time.perf_counter()
    archive.main(["init", "--root", str(root), "--alias", "十万条基准"])
    args = archive.build_parser().parse_args(
        ["import", "--root", str(root), "--input", str(folder), "--apply"])
    first = archive.cmd_import(args)
    archive._sync_search_after_write(args, first)
    first_s = time.perf_counter() - started
    # 追加 100 条：重建导出 JSON（保留已导入的 10 万条 + 新媒体声明）。
    _make_many_export(folder, count, extra)
    second_started = time.perf_counter()
    args = archive.build_parser().parse_args(
        ["import", "--root", str(root), "--input", str(folder), "--apply"])
    second = archive.cmd_import(args)
    archive._sync_search_after_write(args, second)
    second_s = time.perf_counter() - second_started
    elapsed = time.perf_counter() - started
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    lib = next(root.iterdir())
    con = schema.open_library(lib)
    try:
        messages = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        objects = con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0]
        object_bytes = con.execute("SELECT COALESCE(SUM(bytes),0) FROM media_objects").fetchone()[0]
        saved = con.execute("SELECT COUNT(*) FROM message_media WHERE archive_status='saved'").fetchone()[0]
    finally:
        con.close()
    return {
        "count": count, "extra": extra, "first_s": round(first_s, 3),
        "second_s": round(second_s, 3), "total_s": round(elapsed, 3),
        "python_peak_mib": round(peak / (1024 * 1024), 2),
        "process_peak_ws_mib": peak_working_set_mb(),
        "messages": messages, "objects": objects, "object_bytes": object_bytes, "saved": saved,
        "first_counts": first.get("counts"), "second_counts": second.get("counts"),
        "first_media": first.get("media", {}).get("counts"),
        "second_media": second.get("media", {}).get("counts"),
        "second_status": second.get("status"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", default=str(ROOT.parent / "_v5_work" / "v50" / "bench"))
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--sizes-mb", default="1024,4198")
    parser.add_argument("--many", type=int, default=100000)
    parser.add_argument("--extra", type=int, default=100)
    parser.add_argument("--skip-many", action="store_true")
    args = parser.parse_args()
    workdir = Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(workdir).free
    report: dict = {"generated_at": datetime.now(SHANGHAI).isoformat(),
                    "free_bytes_before": free, "runs": args.runs, "large": [], "many": None}
    print(f"free bytes: {free}", flush=True)
    for size_mb in [int(item) for item in args.sizes_mb.split(",") if item.strip()]:
        size_bytes = size_mb * 1024 * 1024
        # 预留 3 倍空间用于导出、对象和网页副本。
        if free < size_bytes * 3 + 512 * 1024 * 1024:
            print(f"skip {size_mb} MiB: insufficient disk", flush=True)
            continue
        export = workdir / f"export_{size_mb}mb"
        _make_large_export(export, size_bytes)
        for run in range(1, args.runs + 1):
            root = workdir / f"lib_{size_mb}mb_{run}"
            record = _run_large(export, root, f"{size_mb}MiB-run{run}")
            record["run"] = run
            report["large"].append(record)
            print(json.dumps(record, ensure_ascii=False), flush=True)
            shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(export, ignore_errors=True)
    if not args.skip_many:
        export = workdir / "export_many"
        _make_many_export(export, args.many)
        root = workdir / "lib_many"
        record = _run_many(export, root, args.many, args.extra)
        report["many"] = record
        print(json.dumps(record, ensure_ascii=False), flush=True)
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(export, ignore_errors=True)
    # 汇总中位数与最慢值。
    summary = {}
    for size_mb in sorted({round(item["size_bytes"] / (1024 * 1024)) for item in report["large"]}):
        rows = [item for item in report["large"] if round(item["size_bytes"] / (1024 * 1024)) == size_mb]
        summary[str(size_mb)] = {
            "runs": len(rows),
            "total_s_median": round(statistics.median(item["total_s"] for item in rows), 3),
            "total_s_max": max(item["total_s"] for item in rows),
            "python_peak_mib_max": max(item["python_peak_mib"] for item in rows),
            "process_peak_ws_mib_max": max(item["process_peak_ws_mib"] for item in rows),
        }
    report["summary"] = summary
    report["free_bytes_after"] = shutil.disk_usage(workdir).free
    output = workdir / "benchmark_v5_media.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"report: {output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
