"""v5.0 技术预研原型的轻量自动化测试；仅合成数据与临时目录。"""
from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import archive_schema as schema
from prototype.v5.media_manifest import match_media
from prototype.v5.media_probe import probe_media
from prototype.v5.media_store import (
    MediaStore, MediaStoreError, estimate_storage, safe_export_name,
)
from prototype.v5.schema3_probe import format_version, migrate_v2_to_v3, table_exists, verify_v3


def _write(path: Path, data: bytes) -> dict:
    path.write_bytes(data)
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def test_v5_association_matrix_never_uses_name_size_or_time_as_identity(tmp_path):
    a = _write(tmp_path / "a.wav", b"voice-a")
    b = _write(tmp_path / "b.wav", b"voice-b")
    report = _write(tmp_path / "report.txt", b"same-name-and-size")
    conflict_a = _write(tmp_path / "conflict-a.txt", b"conflict-a")
    conflict_b = _write(tmp_path / "conflict-b.txt", b"conflict-b")
    messages = [
        {"id": 1, "chat_username": "g1", "server_id": "1", "local_type": "34", "timestamp": 100},
        {"id": 2, "chat_username": "g1", "server_id": "2", "local_type": "34", "timestamp": 100},
        {"id": 3, "chat_username": "g1", "server_id": "3", "local_type": "49",
         "app_message": {"kind": "file"}},
        {"id": 4, "chat_username": "g1", "server_id": "4", "local_type": "49",
         "app_message": {"kind": "link"}},
        {"id": 5, "chat_username": "g1", "server_id": "5", "local_type": "50"},
        {"id": 6, "chat_username": "g2", "server_id": "1", "local_type": "34", "timestamp": 100},
        {"id": 7, "chat_username": "g1", "source_database": "db2", "local_id": "7", "local_type": "34"},
        {"id": 8, "chat_username": "g1", "server_id": "8", "local_type": "49",
         "app_message": {"kind": "file"}},
        {"id": 9, "chat_username": "g1", "server_id": "9", "local_type": "34"},
    ]

    def cand(kind, *, server=None, chat="g1", local=None, info=None, expected_sha=None, path=None):
        ref = {"chat_username": chat}
        if server is not None:
            ref["server_id"] = server
        if local is not None:
            ref["source_database"], ref["local_id"] = local
        info = info or a
        return {"kind": kind, "slot": 0, "message_ref": ref, "original_name": "同名文件.txt",
                "source_path": path or info["path"], "sha256": expected_sha or info["sha256"],
                "bytes": info["bytes"]}

    candidates = [
        cand("voice", server="1", info=a),
        cand("voice", server="2", info=b),
        cand("file", server="3", info=report),
        cand("voice", server="5", info=a),
        cand("voice", server="1", chat="g2", info=a),
        cand("voice", local=("db2", "7"), info=b),
        cand("file", server="8", info=conflict_a),
        cand("file", server="8", info=conflict_b),
        {"kind": "file", "slot": 0, "message_ref": {}, "original_name": "无可靠引用",
         "source_path": report["path"], "sha256": report["sha256"], "bytes": report["bytes"]},
    ]
    result = match_media(messages, candidates)
    summary = result["summary"]
    assert summary["matched"] == 5
    assert summary["conflict"] == 1
    assert summary["kind_mismatch"] == 1
    assert summary["unverified_reference"] == 1
    assert summary["missing"] == 1
    matched = [row for row in result["rows"] if row["status"] == "matched"]
    assert {row["message_id"] for row in matched} == {1, 2, 3, 6, 7}
    # 同名同大小、同秒、跨会话均按可靠引用区分；link 与通话不产生媒体。
    assert not any(row.get("message_id") in {4, 5} and row["status"] == "matched"
                   for row in result["rows"])


def test_v5_safe_export_name_chinese_duplicates_reserved_and_long(tmp_path):
    sha_a = "a" * 64
    sha_b = "b" * 64
    first = safe_export_name("报告 2026.pdf", sha_a)
    second = safe_export_name("报告 2026.pdf", sha_b)
    assert first != second and first.endswith(".pdf") and "报告 2026" in first
    assert safe_export_name("CON.txt", sha_a).startswith("_CON_")
    long_name = safe_export_name("超长文件名_" + "测" * 200 + ".txt", sha_a)
    assert len(long_name) <= 120 and long_name.endswith(".txt")
    traversal = safe_export_name("../../evil.txt", sha_a)
    assert "/" not in traversal and "\\" not in traversal and traversal.endswith(".txt")
    used = set()
    one = safe_export_name("同名.txt", sha_a, used)
    two = safe_export_name("同名.txt", sha_a, used)
    assert one != two and two.endswith("_2.txt")
    assert safe_export_name("合成附件.txt", sha_a).startswith("合成附件_")


def test_v5_stream_copy_dedup_and_storage_estimate(tmp_path):
    source = tmp_path / "source.bin"
    data = (b"v5-stream-" * 200_000)  # 约 2 MB，分块读取
    source.write_bytes(data)
    expected = hashlib.sha256(data).hexdigest()
    store = MediaStore(tmp_path / "store")
    first = store.store_file(source, expected_sha256=expected, expected_bytes=len(data))
    assert first["deduplicated"] is False and first["sha256"] == expected
    second = store.store_file(source, expected_sha256=expected, expected_bytes=len(data))
    assert second["deduplicated"] is True
    assert len(list((store.objects_dir).glob("*/*.bin"))) == 1
    with pytest.raises(MediaStoreError):
        store.store_file(source, expected_sha256="0" * 64)
    estimate = estimate_storage([
        {"sha256": expected, "bytes": len(data), "kind": "file"},
        {"sha256": expected, "bytes": len(data), "kind": "file"},
    ])
    assert estimate["unique_objects"] == 1
    assert estimate["dedup_saved_bytes"] == len(data)
    assert estimate["new_object_bytes"] == len(data)
    assert estimate["estimated_total_new_bytes"] == len(data) * 3  # 原件 + 网页副本 + 暂存


def test_v5_probe_synthetic_wav_when_ffmpeg_available(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg 不在 PATH；仅跳过合成格式探测")
    target = tmp_path / "voice.wav"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=0.2", "-ar", "16000", "-ac", "1",
                    "-c:a", "pcm_s16le", str(target)], check=True, timeout=30)
    info = probe_media(target)
    assert info["container"] == "wav" and info["media_type"] == "audio"
    assert info["probe_status"] == "ok" and info["duration_ms"] >= 150
    assert info["browser_hint"] == "likely_playable"


def test_v5_migration_failure_rolls_back_and_formal_reader_accepts_v3(tmp_path):
    result = schema.init_library(tmp_path / "libs", alias="迁移原型")
    lib_dir = Path(result["library_dir"])
    # 正式资料库已升级到格式 3；本用例只验证阶段 B 原型迁移器，先还原为格式 2 起点。
    con = schema.connect(lib_dir / schema.LIBRARY_DB)
    try:
        for table in ("page_media", "media_preferences", "media_derivatives",
                      "media_versions", "message_media", "media_objects"):
            con.execute(f"DROP TABLE IF EXISTS {table}")
        con.execute("UPDATE library SET format_version=2 WHERE id=1")
        con.execute("PRAGMA user_version=2")
        con.commit()
    finally:
        con.close()
    assert format_version(lib_dir) == 2
    with pytest.raises(RuntimeError):
        migrate_v2_to_v3(lib_dir, simulate_failure=True)
    assert format_version(lib_dir) == 2
    assert table_exists(lib_dir, "media_objects") is False
    migrate_v2_to_v3(lib_dir)
    assert format_version(lib_dir) == 3
    assert table_exists(lib_dir, "media_objects") is True
    assert verify_v3(lib_dir)["status"] == "passed"
    # 阶段 C 起正式读取器支持格式 3；旧版 v4.x 的拒写由正式迁移用例覆盖。
    con = schema.open_library(lib_dir)
    try:
        assert schema.library_info(con)["format_version"] == 3
    finally:
        con.close()
