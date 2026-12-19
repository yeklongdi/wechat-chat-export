"""v4.3 可复现合成基准：默认不随 pytest 运行。

示例：
  python tests/benchmark_library.py --messages 100000 --chats 10 --images 0 \
      --output references/reports/benchmark-v4.3-100k.json
  python tests/benchmark_library.py --messages 1000000 --chats 10 --images 0 \
      --skip-extra --output references/reports/benchmark-v4.3-1m.json

只生成合成数据；不读取真实微信、不访问网络。报告中的数字仅代表本机单次结果。
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
import urllib.request
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import archive  # noqa: E402
import archive_reader  # noqa: E402
import archive_schema as schema  # noqa: E402


def _png_bytes(seed: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (len(data).to_bytes(4, "big") + tag + data
                + (zlib.crc32(tag + data) & 0xFFFFFFFF).to_bytes(4, "big"))

    pixels = (b"\0" + b"\x88\x9a\x90" * 4) * 4
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", (4).to_bytes(4, "big") + (4).to_bytes(4, "big") + bytes([8, 2, 0, 0, 0]))
            + chunk(b"IDAT", zlib.compress(pixels + seed)) + chunk(b"IEND", b""))


class _HashingWriter:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.bytes = 0

    def write(self, data: bytes) -> None:
        self.stream.write(data)
        self.digest.update(data)
        self.bytes += len(data)


def _message(index: int, chat_index: int, timestamp: int, image: dict | None = None) -> dict:
    role = "self" if index % 7 == 0 else "contact"
    sender = "我" if role == "self" else f"成员{chat_index + 1}"
    content = f"第{index}条合成消息，包含合同和项目进度内容"
    item = {
        "timestamp": timestamp, "time": schema.iso_ts(timestamp), "sender": sender,
        "display_sender": sender, "sender_username": f"wxid_{chat_index}",
        "sender_role": role, "type": "文本", "local_type": "1", "local_id": index,
        "server_id": str(100_000_000 + index), "source_database": f"message_{chat_index}.db",
        "content": content,
    }
    if image is not None:
        item.update(type="图片", local_type="3", content=f"[图片(原图): {image['relative_path']}]",
                    image_export={"status": "exported", "variant": "original",
                                  "relative_path": image["relative_path"], "bytes": image["bytes"],
                                  "sha256": image["sha256"], "deduplicated": False},
                    media_exported=True)
    return item


def _write_export(folder: Path, chat_index: int, count: int, *, start_index: int, base_ts: int,
                  images: int = 0, start_ts: int | None = None, end_ts: int | None = None) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    image_positions: dict[int, dict] = {}
    if images:
        step = max(1, count // images)
        for k in range(images):
            pos = min(count - 1, k * step)
            data = _png_bytes(f"bench-{chat_index}-{k}".encode("ascii"))
            digest = hashlib.sha256(data).hexdigest()
            relative = f"images/{k + 1:04d}_{digest[:12]}.png"
            target = folder / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            image_positions[pos] = {"relative_path": relative, "sha256": digest, "bytes": len(data)}
    first_ts = base_ts + start_index * 30
    last_ts = base_ts + (start_index + count - 1) * 30 if count else first_ts
    meta = {
        "chat": f"合成群{chat_index + 1}", "chat_username": f"bench_g{chat_index}@chatroom",
        "chat_type": "group",
        "range_start_inclusive": schema.iso_ts(start_ts if start_ts is not None else first_ts),
        "range_end_exclusive": schema.iso_ts(end_ts if end_ts is not None else last_ts + 1),
        "message_count": count, "forwarded_message_count": 0,
        "media_summary": {"images_requested": bool(images)},
    }
    json_path = folder / "聊天记录.json"
    with json_path.open("wb") as stream:
        writer = _HashingWriter(stream)
        writer.write(b'{"metadata":')
        writer.write(json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        writer.write(b',"messages":[')
        for offset in range(count):
            if offset:
                writer.write(b",")
            index = start_index + offset
            item = _message(index, chat_index, base_ts + index * 30, image_positions.get(offset))
            writer.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        writer.write(b"]}")
        digest, size = writer.digest.hexdigest(), writer.bytes
    report = {"status": "passed", "json_sha256": digest, "json_bytes": size, "message_count": count}
    (folder / "验证报告.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return {"folder": str(folder), "count": count, "images": images, "json_bytes": size}


def _run(*args) -> tuple[int, dict, float]:
    out, err = io.StringIO(), io.StringIO()
    started = time.perf_counter()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = archive.main([str(item) for item in args])
    elapsed = time.perf_counter() - started
    text = out.getvalue().strip() or err.getvalue().strip()
    try:
        payload = json.loads(text)
    except ValueError:
        payload = {"status": "unparsed", "raw": text[:500]}
    return code, payload, elapsed


def _peak_rss_mb() -> float:
    if sys.platform != "win32":
        return 0.0
    try:
        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                                               ctypes.c_ulong]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb)
        return round(counters.PeakWorkingSetSize / (1024 * 1024), 1)
    except Exception:
        return 0.0


def _dir_bytes(root: Path) -> int:
    total = 0
    if not root.is_dir():
        return 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            pass
    return total


def _reader_home_ms(lib_dir: Path) -> float:
    server = archive_reader.create_server(lib_dir, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        started = time.perf_counter()
        with urllib.request.urlopen(server.url.split("/?")[0] + "/api/chats?token=" + server.token, timeout=30) as response:
            response.read()
        return round((time.perf_counter() - started) * 1000, 1)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _reader_images_ms(lib_dir: Path) -> dict:
    server = archive_reader.create_server(lib_dir, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        base = server.url.split("/?")[0]
        started = time.perf_counter()
        with urllib.request.urlopen(base + "/api/images?limit=60&token=" + server.token, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
        browse_ms = round((time.perf_counter() - started) * 1000, 1)
        fetch_ms = None
        if payload.get("items"):
            sha = payload["items"][0]["sha256"]
            started = time.perf_counter()
            with urllib.request.urlopen(base + "/api/image/" + sha + "?token=" + server.token, timeout=60) as response:
                response.read()
            fetch_ms = round((time.perf_counter() - started) * 1000, 1)
        return {"browse_ms": browse_ms, "first_image_fetch_ms": fetch_ms, "total": payload.get("total", 0)}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--messages", type=int, default=10_000)
    parser.add_argument("--chats", type=int, default=10)
    parser.add_argument("--images", type=int, default=0)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--workdir", type=Path, default=None)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--skip-extra", action="store_true", help="跳过新增 100 条与网页重建（1M 场景）")
    parser.add_argument("--skip-page", action="store_true")
    parser.add_argument("--query", default="合同和项目")
    parser.add_argument("--selective-query", default="第99999条")
    args = parser.parse_args(argv)
    if args.messages < 1 or args.chats < 1 or args.images < 0:
        parser.error("messages/chats 必须为正，images 不能为负")
    if args.images > args.messages:
        parser.error("images 不能大于 messages")
    work = args.workdir.expanduser().resolve() if args.workdir else Path(tempfile.mkdtemp(prefix="wechat-bench-"))
    work.mkdir(parents=True, exist_ok=True)
    libs = work / "libs"
    exports = work / "exports"
    report: dict = {
        "schema": "wechat-chat-export-benchmark/1",
        "generated_at": schema.now_iso(),
        "environment": {"python": sys.version.split()[0], "platform": platform.platform(),
                        "sqlite": sqlite3.sqlite_version, "cpu_count": os.cpu_count(),
                        "fts_mode": "fts5-trigram" if archive_search_mode() else "like"},
        "scenario": {"messages": args.messages, "chats": args.chats, "images": args.images,
                     "synthetic": True, "notes": "合成数据、本机单次结果；不代表真实微信或所有电脑"},
        "metrics": {}, "status": "running",
    }
    started_all = time.perf_counter()
    try:
        base_ts = 1_700_000_000
        per_chat = args.messages // args.chats
        remainder = args.messages % args.chats
        inputs = []
        for chat_index in range(args.chats):
            count = per_chat + (1 if chat_index < remainder else 0)
            start_index = sum(per_chat + (1 if i < remainder else 0) for i in range(chat_index))
            chat_images = args.images // args.chats + (1 if chat_index < args.images % args.chats else 0)
            info = _write_export(exports / f"chat_{chat_index}", chat_index, count,
                                 start_index=start_index, base_ts=base_ts, images=chat_images)
            inputs.append(info["folder"])
        report["metrics"]["generation_s"] = round(time.perf_counter() - started_all, 2)
        code, init, elapsed = _run("init", "--root", libs, "--alias", "合成基准库")
        assert code == 0, init
        lib_dir = Path(init["library_dir"])
        report["metrics"]["init_s"] = round(elapsed, 3)
        import_args = ["import", "--root", libs]
        for folder in inputs:
            import_args += ["--input", folder]
        code, preview, elapsed = _run(*import_args, "--preview")
        assert code == 0, preview
        report["metrics"]["preview_s"] = round(elapsed, 2)
        code, applied, elapsed = _run(*import_args, "--apply", "--preview-id", preview["preview_id"])
        assert code == 0, applied
        report["metrics"]["first_apply_s"] = round(elapsed, 2)
        report["metrics"]["first_apply_search_index_ms"] = applied.get("search_index", {}).get("elapsed_ms")
        code, again, elapsed = _run(*import_args, "--apply")
        assert code == 0, again
        report["metrics"]["reimport_same_s"] = round(elapsed, 2)
        if not args.skip_extra:
            new_folder = exports / "new_100"
            # 追加到 chat 0 末尾，并让时间戳紧接原最后一条，避免人为制造覆盖缺口。
            first_chat_count = per_chat + (1 if remainder else 0)
            new_start_index = args.messages + 1
            # 原导出 range_end_exclusive = 最后一条时间 + 1；新批次从该边界开始。
            new_base_ts = base_ts + first_chat_count * 30 - 29 - new_start_index * 30
            _write_export(new_folder, 0, 100, start_index=new_start_index, base_ts=new_base_ts)
            code, added, elapsed = _run("import", "--root", libs, "--input", new_folder, "--apply")
            assert code == 0, added
            report["metrics"]["new_100_apply_s"] = round(elapsed, 2)
        if not args.skip_page and not args.skip_extra:
            code, rebuilt, elapsed = _run("rebuild-page", "--root", libs)
            assert code == 0, rebuilt
            report["metrics"]["rebuild_all_pages_s"] = round(elapsed, 2)
        code, reindexed, elapsed = _run("reindex", "--root", libs, "--force")
        assert code == 0, reindexed
        report["metrics"]["reindex_force_s"] = round(elapsed, 2)
        report["metrics"]["index_mode"] = reindexed.get("mode")
        # 选择性 3 字以上查询 P95（10 次）
        samples = []
        for _ in range(10):
            code, found, elapsed = _run("search", "--root", libs, "--query", args.selective_query)
            assert code == 0, found
            samples.append(elapsed * 1000)
        report["metrics"]["search_selective_p95_ms"] = round(statistics.quantiles(samples, n=20)[18], 1)
        report["metrics"]["search_selective_median_ms"] = round(statistics.median(samples), 1)
        code, broad, elapsed = _run("search", "--root", libs, "--query", args.query, "--limit", 20)
        assert code == 0, broad
        report["metrics"]["search_broad_ms"] = round(elapsed * 1000, 1)
        report["metrics"]["search_broad_total"] = broad.get("total")
        code, paged, elapsed = _run("search", "--root", libs, "--query", args.query,
                                    "--limit", 20, "--offset", 1000, "--sort", "time")
        assert code == 0, paged
        report["metrics"]["search_pagination_ms"] = round(elapsed * 1000, 1)
        code, checked, elapsed = _run("checkup", "--root", libs, "--json")
        assert code == 0, checked
        report["metrics"]["checkup_s"] = round(elapsed, 2)
        report["metrics"]["checkup_status"] = checked.get("status")
        report["metrics"]["checkup_summary"] = checked.get("summary")
        code, stats_result, elapsed = _run("stats", "--root", libs, "--chat", "合成群1")
        assert code == 0, stats_result
        report["metrics"]["stats_chat_s"] = round(elapsed, 2)
        report["metrics"]["reader_home_ms"] = _reader_home_ms(lib_dir)
        if args.images:
            backup_dir = work / "backup"
            code, backup, elapsed = _run("backup", "--root", libs, "--output", backup_dir)
            assert code == 0, backup
            report["metrics"]["backup_s"] = round(elapsed, 2)
            report["metrics"]["backup_asset_count"] = backup.get("asset_count")
            restored_root = work / "restored"
            code, restored, elapsed = _run("restore", "--backup", backup_dir, "--root", restored_root)
            assert code == 0, restored
            report["metrics"]["restore_s"] = round(elapsed, 2)
            restored_lib = Path(restored["library_dir"])
            code, verified, elapsed = _run("verify", "--root", restored_root)
            assert code == 0 and verified.get("status") == "passed", verified
            report["metrics"]["restored_verify_s"] = round(elapsed, 2)
            code, restored_search, elapsed = _run("search", "--root", restored_root, "--query", args.selective_query)
            assert code == 0, restored_search
            report["metrics"]["restored_search_rebuild_ms"] = round(elapsed * 1000, 1)
            # 搜索索引是派生缓存，备份不含它；先重建再深度体检，避免把预期的
            # “索引缺失”warning 误当成恢复库异常。
            code, deep, elapsed = _run("checkup", "--root", restored_root, "--deep", "--json")
            assert code == 0, deep
            report["metrics"]["restored_deep_checkup_s"] = round(elapsed, 2)
            report["metrics"]["restored_deep_checkup_status"] = deep.get("status")
            report["metrics"]["image_browser"] = _reader_images_ms(restored_lib)
        report["metrics"]["disk"] = {
            "library_bytes": _dir_bytes(lib_dir),
            "db_bytes": (lib_dir / schema.LIBRARY_DB).stat().st_size,
            "search_bytes": (lib_dir / "search.sqlite3").stat().st_size if (lib_dir / "search.sqlite3").is_file() else 0,
            "pages_bytes": _dir_bytes(lib_dir / "pages"),
            "objects_bytes": _dir_bytes(lib_dir / "objects"),
            "recovery_bytes": _dir_bytes(lib_dir / "recovery"),
        }
        report["metrics"]["peak_rss_mb"] = _peak_rss_mb()
        report["metrics"]["total_wall_s"] = round(time.perf_counter() - started_all, 2)
        report["status"] = "complete"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if not args.keep and not args.workdir:
            shutil.rmtree(work, ignore_errors=True)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def archive_search_mode() -> bool:
    try:
        import archive_search
        fts5, trigram = archive_search.detect_fts()
        return fts5 and trigram
    except Exception:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
