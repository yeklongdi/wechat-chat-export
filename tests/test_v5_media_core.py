"""v5.0 正式媒体核心测试：全部合成数据与临时目录，不读取真实微信数据。

覆盖：关联矩阵、清单严格校验与路径安全、魔数/FFprobe 探测、浏览器可播判定、
流式去重/取消/损坏对象、空间预估、安全导出名、AMR 播放副本（可选 FFmpeg）、
播放状态分离、失败/重试、统计、verify 与 page_media、外部连接与格式 2 降级。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import threading

import pytest

import archive_schema as schema
import media_archive
import media_manifest
import media_probe
import media_store
from media_archive import MediaArchive, MediaArchiveError
from media_manifest import load_media_candidates, match_media
from media_probe import is_browser_playable, probe_media, sniff_container
from media_store import (
    CHUNK_SIZE, MediaStore, MediaStoreError, copy_stream, estimate_storage,
    safe_export_name, sha256_file,
)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


# ---------------------------------------------------------------------------
# 合成数据与临时库辅助
# ---------------------------------------------------------------------------

def _write(path: Path, data: bytes) -> dict:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def _wav_bytes(samples: int = 1600, rate: int = 16000) -> bytes:
    data = b"\x00\x00" * samples
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


def _mp4_bytes() -> bytes:
    return b"\x00\x00\x00\x18ftypisom" + b"\x00" * 96


def _avi_bytes() -> bytes:
    return b"RIFF" + b"\x00\x00\x00\x00" + b"AVI " + b"\x00" * 96


def _mov_bytes() -> bytes:
    return b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 96


def _pdf_bytes() -> bytes:
    return b"%PDF-1.4\n" + b"A" * 64


def _run_ffmpeg(args: list[str], timeout: float = 60.0):
    return subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def _make_amr(path: Path) -> None:
    if not FFMPEG:
        pytest.skip("FFmpeg 不在 PATH；跳过 AMR 播放副本测试")
    result = _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
                          "-ar", "8000", "-ac", "1", "-c:a", "libopencore_amrnb",
                          "-b:a", "12.2k", str(path)])
    if result.returncode != 0:
        pytest.skip("本机 FFmpeg 缺少 libopencore_amrnb 编码器，跳过 AMR 播放副本测试："
                    + (result.stderr or "")[:120])


def _make_video(path: Path, container: str = "mp4") -> None:
    if not FFMPEG:
        pytest.skip("FFmpeg 不在 PATH；跳过合成视频探测测试")
    if container == "mp4":
        args = ["-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=0.3",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=0.3",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                "-shortest", str(path)]
    else:
        args = ["-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=0.3",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=0.3",
                "-c:v", "mpeg4", "-c:a", "mp3", "-shortest", str(path)]
    result = _run_ffmpeg(args)
    if result.returncode != 0:
        pytest.skip(f"本机 FFmpeg 无法生成合成 {container}：{(result.stderr or '')[:120]}")


def _media_library(tmp_path: Path, subdir: str = "libs"):
    result = schema.init_library(tmp_path / subdir, alias="媒体核心测试")
    lib_dir = Path(result["library_dir"])
    con = schema.connect(lib_dir / schema.LIBRARY_DB)
    now = schema.now_iso()
    cur = con.execute(
        "INSERT INTO chats (chat_id,username,name,chat_type,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?)",
        ("chat_00000001", "g1@chatroom", "合成测试群", "group", now, now))
    chat_id = int(cur.lastrowid)
    con.commit()
    return lib_dir, con, chat_id


def _add_message(con, chat_id: int, *, server_id=None, local_type: str = "34",
                 content: str = "", app_message=None, source_database: str = "message_0.db",
                 local_id=None, timestamp: int = 1700000000, sender: str = "合成发送人") -> int:
    now = schema.now_iso()
    server = str(server_id) if server_id is not None else None
    local = str(local_id) if local_id is not None else (str(server_id) if server_id is not None else "0")
    payload = {"app_message": app_message} if app_message is not None else {}
    cur = con.execute(
        "INSERT INTO messages (chat_id,server_id,timestamp,sender,sender_role,display_sender,type,"
        "local_type,content,source_database,local_id,payload,content_hash,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (chat_id, server, timestamp, sender, "contact", sender, "媒体", local_type, content,
         source_database, local, json.dumps(payload, ensure_ascii=False),
         hashlib.sha256(f"{server}:{local}:{timestamp}".encode("utf-8")).hexdigest(), now, now))
    con.commit()
    return int(cur.lastrowid)


def _make_dir_link(link: Path, target: Path) -> bool:
    """创建目录链接用于拒绝测试；Windows 无符号链接权限时退回目录联接。"""
    try:
        os.symlink(target, link, target_is_directory=True)
        return link.exists()
    except OSError:
        pass
    if os.name == "nt":
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                capture_output=True, text=True)
        return result.returncode == 0 and link.exists()
    return False


# ---------------------------------------------------------------------------
# 1. 关联矩阵
# ---------------------------------------------------------------------------

def test_match_media_association_matrix(tmp_path):
    a = _write(tmp_path / "a.wav", b"voice-a")
    b = _write(tmp_path / "b.wav", b"voice-b")
    report_a = _write(tmp_path / "report-a.txt", b"%PDF-1.4\n" + b"A" * 64)
    report_b = _write(tmp_path / "report-b.txt", b"%PDF-1.4\n" + b"B" * 64)
    conflict_a = _write(tmp_path / "conflict-a.txt", b"conflict-a")
    conflict_b = _write(tmp_path / "conflict-b.txt", b"conflict-b")
    messages = [
        {"id": 1, "chat_username": "g1", "server_id": "1", "local_type": "34", "timestamp": 100},
        {"id": 2, "chat_username": "g1", "server_id": "2", "local_type": "34", "timestamp": 100},
        {"id": 3, "chat_username": "g1", "server_id": "3", "local_type": "49",
         "content": "<msg><appmsg><type>6</type><title>同名附件.txt</title></appmsg></msg>"},
        {"id": 4, "chat_username": "g1", "server_id": "4", "local_type": "49",
         "content": "<msg><appmsg><type>5</type><title>链接</title></appmsg></msg>",
         "app_message": {"kind": "link"}},
        {"id": 5, "chat_username": "g1", "server_id": "5", "local_type": "50"},
        {"id": 6, "chat_username": "g2", "server_id": "1", "local_type": "34", "timestamp": 100},
        {"id": 7, "chat_username": "g1", "source_database": "db2", "local_id": "7",
         "local_type": "34"},
        {"id": 8, "chat_username": "g1", "server_id": "8", "local_type": "49",
         "app_message": {"kind": "file"}},
        {"id": 9, "chat_username": "g1", "server_id": "9", "local_type": "34"},
        {"id": 10, "chat_username": "g1", "server_id": "10", "local_type": "34"},
        {"id": 11, "chat_username": "g1", "server_id": "11", "local_type": "34"},
        {"id": 12, "chat_username": "g1", "server_id": "12", "local_type": "34"},
        {"id": 13, "chat_username": "g1", "server_id": "13", "local_type": "1"},
        {"id": 14, "chat_username": "g1", "server_id": "14", "local_type": "1"},
        {"id": 15, "chat_username": "g1", "server_id": "15", "local_type": "49",
         "app_message": {"kind": "file"}},
    ]

    def cand(kind, *, server=None, chat="g1", local=None, info=None, name="同名附件.txt",
             expected_sha=None, path=None, slot=0):
        ref = {"chat_username": chat}
        if server is not None:
            ref["server_id"] = server
        if local is not None:
            ref["source_database"], ref["local_id"] = local
        info = info or a
        return {"kind": kind, "slot": slot, "message_ref": ref, "original_name": name,
                "source_path": str(path or info["path"]),
                "sha256": expected_sha if expected_sha is not None else info["sha256"],
                "bytes": info["bytes"]}

    candidates = [
        cand("voice", server="1", info=a, name="语音A.wav"),           # 0 -> msg 1
        cand("voice", server="2", info=b, name="语音B.wav"),           # 1 -> msg 2（同秒）
        cand("file", server="3", info=report_a),                       # 2 -> msg 3
        cand("file", server="4", info=report_a),                       # 3 链接不是文件
        cand("voice", server="5", info=a),                             # 4 通话不是语音
        cand("voice", server="1", chat="g2", info=a),                  # 5 -> msg 6（跨会话）
        cand("voice", local=("db2", "7"), info=b),                     # 6 -> msg 7（本地 ID）
        cand("file", server="8", info=conflict_a),                     # 7 冲突
        cand("file", server="8", info=conflict_b),                     # 8 冲突
        cand("voice", server="10", path=tmp_path / "not-there.wav"),   # 9 源缺失
        cand("voice", server="11", info=a, expected_sha="0" * 64),     # 10 摘要不符
        cand("file", server="12", info=report_a),                      # 11 类型不符
        cand("voice", server="999", info=a),                           # 12 消息不存在
        {"kind": "file", "slot": 0, "message_ref": {}, "original_name": "无可靠引用.txt",
         "source_path": str(report_a["path"]), "sha256": report_a["sha256"],
         "bytes": report_a["bytes"]},                                  # 13 无可靠引用
        cand("file", server="15", info=report_b, name="同名附件.txt"),  # 14 -> msg 15
        cand("voice", server="1", info=a, name="重复声明.wav"),         # 15 同摘要去重
    ]
    result = match_media(messages, candidates)
    summary = result["summary"]
    assert summary["matched"] == 6
    assert summary["missing"] == 2
    assert summary["conflict"] == 1
    assert summary["kind_mismatch"] == 3
    assert summary["missing_source"] == 1
    assert summary["digest_mismatch"] == 1
    assert summary["missing_message"] == 1
    assert summary["message_ambiguous"] == 0
    assert summary["unverified_reference"] == 1
    assert summary["expected_media_messages"] == 11
    assert summary["matched_messages"] == 6
    assert summary["unique_objects"] == 4
    assert summary["candidates"] == 16

    matched = [row for row in result["rows"] if row["status"] == "matched"]
    assert {row["message_id"] for row in matched} == {1, 2, 3, 6, 7, 15}
    row1 = next(row for row in matched if row["message_id"] == 1)
    assert row1["candidate_count"] == 2 and row1["deduplicated_candidates"] == 1
    row3 = next(row for row in matched if row["message_id"] == 3)
    row15 = next(row for row in matched if row["message_id"] == 15)
    # 同名、同大小但内容不同：按可靠引用分别挂到各自消息，不互相串挂。
    assert row3["original_name"] == row15["original_name"] == "同名附件.txt"
    assert row3["bytes"] == row15["bytes"]
    assert row3["sha256"] == report_a["sha256"]
    assert row15["sha256"] == report_b["sha256"]
    assert row3["sha256"] != row15["sha256"]
    # 同秒、跨会话、本地 ID 均按可靠引用区分。
    assert next(row for row in matched if row["message_id"] == 2)["sha256"] == b["sha256"]
    assert next(row for row in matched if row["message_id"] == 6)["sha256"] == a["sha256"]
    assert next(row for row in matched if row["message_id"] == 7)["sha256"] == b["sha256"]
    # 冲突不自动选。
    conflict = next(row for row in result["rows"] if row["status"] == "conflict")
    assert conflict["message_id"] == 8
    assert sorted(conflict["candidate_sha256"]) == sorted([conflict_a["sha256"], conflict_b["sha256"]])
    assert conflict["candidate_count"] == 2
    # 类型不符不挂接。
    mismatched = [row for row in result["rows"] if row["status"] == "kind_mismatch"]
    assert {row["message_id"] for row in mismatched} == {4, 5, 12}
    # 无可靠引用不挂接。
    unverified = [row for row in result["rows"] if row["status"] == "unverified_reference"]
    assert len(unverified) == 1 and unverified[0].get("message_id") is None
    # 失败候选不重复记 missing：msg 10/11 只有失败候选，不再补 missing。
    missing_ids = {row["message_id"] for row in result["rows"] if row["status"] == "missing"}
    assert missing_ids == {9, 12}
    digest = next(row for row in result["rows"] if row["status"] == "digest_mismatch")
    assert digest["message_id"] == 11 and digest["reason"] == "sha256_mismatch"
    # 唯一对象按 SHA 聚合，引用计数与消息 ID 正确。
    assert set(result["objects"]) == {a["sha256"], b["sha256"],
                                      report_a["sha256"], report_b["sha256"]}
    assert result["objects"][a["sha256"]]["references"] == 2
    assert sorted(result["objects"][a["sha256"]]["message_ids"]) == [1, 6]
    # 不把绝对路径当消息身份，也不因同名/同秒误挂。
    assert all(row.get("message_id") != 4 for row in matched)
    assert all(row.get("message_id") != 5 for row in matched)


def test_match_media_ambiguous_reference_and_precedence(tmp_path):
    a = _write(tmp_path / "a.wav", b"ambiguous-voice")
    messages = [
        {"id": 1, "chat_username": "g1", "source_database": "db1", "local_id": "5",
         "local_type": "34"},
        {"id": 2, "chat_username": "g1", "source_database": "db1", "local_id": "5",
         "local_type": "34"},
        {"id": 3, "chat_username": "g1", "server_id": "7", "local_type": "34"},
        {"id": 4, "chat_username": "g1", "server_id": "7", "local_type": "34"},
        {"id": 5, "chat_username": "g1", "server_id": "0", "source_database": "db2",
         "local_id": "9", "local_type": "34"},
        {"id": 6, "chat_username": "g1", "server_id": "8", "source_database": "db2",
         "local_id": "10", "local_type": "34"},
    ]

    def cand(server=None, chat="g1", local=None):
        ref = {"chat_username": chat}
        if server is not None:
            ref["server_id"] = server
        if local is not None:
            ref["source_database"], ref["local_id"] = local
        return {"kind": "voice", "slot": 0, "message_ref": ref, "original_name": "语音.wav",
                "source_path": str(a["path"]), "sha256": a["sha256"], "bytes": a["bytes"]}

    candidates = [
        cand(local=("db1", "5")),               # 本地键重复 -> message_ambiguous
        cand(server="7"),                       # 服务端键重复 -> message_ambiguous
        cand(server="0", local=("db2", "9")),   # 无效 server_id -> 回退本地 ID -> msg 5
        cand(server="8", local=("db2", "10")),  # 有效 server_id 优先 -> msg 6
        cand(server="8", chat=""),              # 缺会话 -> unverified_reference
        cand(server="8", local=("db2", "999")), # server_id 优先，忽略错误本地 ID -> msg 6
    ]
    result = match_media(messages, candidates)
    summary = result["summary"]
    assert summary["message_ambiguous"] == 2
    assert summary["unverified_reference"] == 1
    assert summary["matched"] == 2
    assert summary["matched_messages"] == 2
    assert summary["missing"] == 4  # msg 1-4 没有可用候选
    matched_ids = {row["message_id"] for row in result["rows"] if row["status"] == "matched"}
    assert matched_ids == {5, 6}
    row6 = next(row for row in result["rows"]
                if row["status"] == "matched" and row["message_id"] == 6)
    assert row6["candidate_count"] == 2


def test_match_media_duplicate_message_id_is_ambiguous(tmp_path):
    a = _write(tmp_path / "a.wav", b"dup-id")
    messages = [
        {"id": 99, "chat_username": "g1", "server_id": "20", "local_type": "34"},
        {"id": 99, "chat_username": "g1", "server_id": "21", "local_type": "34"},
    ]
    candidate = {"kind": "voice", "slot": 0,
                 "message_ref": {"chat_username": "g1", "server_id": "20"},
                 "original_name": "语音.wav", "source_path": str(a["path"]),
                 "sha256": a["sha256"], "bytes": a["bytes"]}
    result = match_media(messages, [candidate])
    assert result["summary"]["message_ambiguous"] == 1
    assert result["summary"]["matched"] == 0


# ---------------------------------------------------------------------------
# 2. 媒体清单读取与路径安全
# ---------------------------------------------------------------------------

def test_load_media_candidates_reads_three_sources_and_matches(tmp_path):
    input_dir = tmp_path / "export"
    voice = _write(input_dir / "media" / "voice" / "v.wav", _wav_bytes())
    report = _write(input_dir / "media" / "files" / "报告 2026.pdf", _pdf_bytes())
    data = {
        "metadata": {
            "chat_username": "g1@chatroom",
            "media": [{"kind": "video", "slot": 0, "original_name": "视频.mp4",
                       "bytes": 10, "sha256": "b" * 64,
                       "relative_path": "media/video/missing.mp4",
                       "message_ref": {"chat_username": "g1@chatroom", "server_id": "9002"}}],
        },
        "media": [
            {"kind": "voice", "slot": 0, "original_name": "语音.wav",
             "bytes": voice["bytes"], "sha256": voice["sha256"],
             "relative_path": "media/voice/v.wav",
             "message_ref": {"chat_username": "g1@chatroom", "server_id": "9001"},
             "duration_ms": 1200, "source_evidence": "synthetic"},
            {"kind": "file", "slot": 0, "original_name": "报告 2026.pdf",
             "bytes": report["bytes"], "sha256": report["sha256"],
             "relative_path": "media\\files\\报告 2026.pdf",
             "message_ref": {"chat_username": "g1@chatroom", "server_id": "9003"}},
        ],
        "messages": [
            {"id": 1, "chat_username": "g1@chatroom", "server_id": "9001", "local_type": "34"},
            {"id": 2, "chat_username": "g1@chatroom", "server_id": "9002", "local_type": "43"},
            {"id": 3, "chat_username": "g1@chatroom", "server_id": "9003", "local_type": "49",
             "app_message": {"kind": "file"}},
            {"id": 4, "chat_username": "g1@chatroom", "server_id": "9004", "local_type": "34",
             "media": [{"kind": "voice", "slot": 0, "original_name": "内嵌.wav",
                        "bytes": voice["bytes"], "sha256": voice["sha256"],
                        "relative_path": "media/voice/v.wav"}]},
            {"id": 5, "chat_username": "g1@chatroom", "server_id": "9005", "local_type": "49",
             "app_message": {"kind": "file"},
             "media": [{"kind": "file", "slot": 0, "original_name": "内嵌.pdf",
                        "bytes": report["bytes"], "sha256": report["sha256"],
                        "relative_path": "media/files/报告 2026.pdf"}]},
        ],
    }
    loaded = load_media_candidates(input_dir, data)
    candidates = loaded["candidates"]
    warnings = loaded["warnings"]
    assert len(candidates) == 5
    assert [c["origin"] for c in candidates] == [
        "media", "media", "metadata.media", "messages[3].media", "messages[4].media"]
    first = candidates[0]
    assert first["source_path"] == str((input_dir / "media" / "voice" / "v.wav").resolve())
    assert first["relative_path"] == "media/voice/v.wav"
    assert first["message_ref"] == {"chat_username": "g1@chatroom", "server_id": "9001"}
    assert first["duration_ms"] == 1200 and first["source_evidence"] == "synthetic"
    # 反斜杠相对路径被规范化为正斜杠；中文与空格保留。
    assert candidates[1]["relative_path"] == "media/files/报告 2026.pdf"
    assert candidates[1]["source_path"] == str((input_dir / "media" / "files" / "报告 2026.pdf").resolve())
    # 缺失文件保留 candidate，由 match_media 记 missing_source，并给出 warning。
    assert candidates[2]["relative_path"] == "media/video/missing.mp4"
    assert any(w["code"] == "source_missing" and w["origin"] == "metadata.media"
               for w in warnings)
    # 消息内 media[] 未带 message_ref 时从所在消息推导；显式引用优先。
    assert candidates[3]["message_ref"] == {"chat_username": "g1@chatroom", "server_id": "9004"}
    assert candidates[4]["message_ref"] == {"chat_username": "g1@chatroom", "server_id": "9005"}
    # 与 match_media 联调：4 条匹配，1 条源缺失。
    matrix = match_media(data["messages"], candidates)
    assert matrix["summary"]["matched"] == 4
    assert matrix["summary"]["missing_source"] == 1
    assert matrix["summary"]["expected_media_messages"] == 5
    assert matrix["summary"]["unique_objects"] == 2


def test_load_media_candidates_rejects_bad_fields_and_unsafe_paths(tmp_path):
    input_dir = tmp_path / "export"
    good = _write(input_dir / "media" / "voice" / "ok.wav", _wav_bytes())
    (input_dir / "media" / "dir").mkdir(parents=True)
    _write(tmp_path / "outside.wav", b"outside")
    base = {"kind": "voice", "slot": 0, "original_name": "语音.wav",
            "bytes": good["bytes"], "sha256": good["sha256"],
            "relative_path": "media/voice/ok.wav",
            "message_ref": {"chat_username": "g1", "server_id": "1"}}
    entries = [
        {**base, "kind": "image"},                          # invalid_kind
        {**base, "slot": -1},                               # invalid_slot
        {key: value for key, value in base.items() if key != "slot"},  # invalid_slot（缺失）
        {**base, "slot": True},                             # invalid_slot
        {**base, "original_name": ""},                      # invalid_original_name
        {**base, "bytes": -1},                              # invalid_bytes
        {**base, "sha256": "xyz"},                          # invalid_sha256
        {**base, "relative_path": "/etc/passwd"},           # 绝对路径
        {**base, "relative_path": "C:/Windows/win.ini"},    # 盘符绝对路径
        {**base, "relative_path": "\\\\server\\share\\x.wav"},  # UNC
        {**base, "relative_path": "../outside.wav"},        # 穿越
        {**base, "relative_path": "media/../outside.wav"},  # 穿越
        {**base, "relative_path": "media/./voice/ok.wav"},  # 点段
        {**base, "relative_path": "media/voice/CON.txt"},   # 设备名
        {**base, "relative_path": "media/voice/ok.wav:ads"},  # 冒号/ADS
        {**base, "relative_path": "media/voice/ok.wav."},   # 尾部点
        {**base, "relative_path": "media//voice/ok.wav"},   # 空段
        {**base, "relative_path": "media/dir"},             # 不是普通文件
        {**base, "relative_path": ""},                      # 空路径
        "not-a-dict",
    ]
    loaded = load_media_candidates(input_dir, {"media": entries})
    assert loaded["candidates"] == []
    codes = [warning["code"] for warning in loaded["warnings"]]
    assert codes.count("invalid_kind") == 1
    assert codes.count("invalid_slot") == 3
    assert codes.count("invalid_original_name") == 1
    assert codes.count("invalid_bytes") == 1
    assert codes.count("invalid_sha256") == 1
    assert codes.count("invalid_entry") == 1
    assert codes.count("invalid_relative_path") == 12
    # 所有拒绝项都带可定位的 origin/index，且不泄露绝对来源路径。
    assert all("code" in warning and "message" in warning for warning in loaded["warnings"])
    assert all("origin" in warning and "index" in warning for warning in loaded["warnings"])
    assert not any(str(tmp_path) in json.dumps(warning, ensure_ascii=False)
                   for warning in loaded["warnings"])


def test_load_media_candidates_rejects_links(tmp_path):
    input_dir = tmp_path / "export"
    (input_dir / "media").mkdir(parents=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside = _write(outside_dir / "outside.wav", _wav_bytes())
    link = input_dir / "media" / "linked"
    if not _make_dir_link(link, outside_dir):
        pytest.skip("当前环境无法创建符号链接/目录联接，跳过链接拒绝测试")
    entry = {"kind": "voice", "slot": 0, "original_name": "语音.wav",
             "bytes": outside["bytes"], "sha256": outside["sha256"],
             "relative_path": "media/linked/outside.wav",
             "message_ref": {"chat_username": "g1", "server_id": "1"}}
    loaded = load_media_candidates(input_dir, {"media": [entry]})
    assert loaded["candidates"] == []
    assert any(warning["code"] == "invalid_relative_path" and "path_link" in warning["message"]
               for warning in loaded["warnings"])


def test_load_media_candidates_invalid_arguments_and_bad_message_ref(tmp_path):
    with pytest.raises(ValueError):
        load_media_candidates(tmp_path, [])
    with pytest.raises(ValueError):
        load_media_candidates(tmp_path / "not-a-dir", {})
    input_dir = tmp_path / "export"
    voice = _write(input_dir / "media" / "voice" / "v.wav", _wav_bytes())
    entry = {"kind": "voice", "slot": 0, "original_name": "语音.wav",
             "bytes": voice["bytes"], "sha256": voice["sha256"],
             "relative_path": "media/voice/v.wav", "message_ref": "not-a-dict"}
    loaded = load_media_candidates(input_dir, {"media": [entry], "metadata": {"media": "bad"}})
    assert len(loaded["candidates"]) == 1
    assert loaded["candidates"][0]["message_ref"] == {}
    codes = [warning["code"] for warning in loaded["warnings"]]
    assert "invalid_message_ref" in codes
    assert "invalid_media_list" in codes


# ---------------------------------------------------------------------------
# 3. 探测与浏览器可播判定
# ---------------------------------------------------------------------------

def test_probe_magic_browser_playability_and_missing_ffprobe(tmp_path):
    samples = {
        "wav": _wav_bytes(), "avi": _avi_bytes(), "mp4": _mp4_bytes(), "mov": _mov_bytes(),
        "mp3": b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 32,
        "ogg": b"OggS" + b"\x00" * 32,
        "amr": b"#!AMR\n" + b"\x00" * 32,
        "amr-wb": b"#!AMR-WB\n" + b"\x00" * 32,
        "flac": b"fLaC" + b"\x00" * 32,
        "pdf": _pdf_bytes(),
        "png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
        "jpg": b"\xff\xd8\xff\xe0" + b"\x00" * 32,
        "gif": b"GIF89a" + b"\x00" * 32,
        "webp": b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 32,
    }
    for expected, data in samples.items():
        path = tmp_path / f"sample.{expected}"
        path.write_bytes(data)
        assert sniff_container(path) == expected
    assert sniff_container(tmp_path / "missing.bin") == "unreadable"

    # 语音：WAV/MP3/OGG/FLAC 可内播；AMR/AMR-WB 需播放副本。
    for container in ("wav", "mp3", "ogg", "flac"):
        assert is_browser_playable("voice", container, {}) is True
    for container in ("amr", "amr-wb", "bin", "mp4"):
        assert is_browser_playable("voice", container, {}) is False
    # 视频：仅 MP4 + 兼容编码组合可内播。
    assert is_browser_playable("video", "mp4", {"video_codec": "h264", "audio_codec": "aac"}) is True
    assert is_browser_playable("video", "mp4", {"video_codec": "h264", "audio_codec": "mp3"}) is True
    assert is_browser_playable("video", "mp4", {"video_codec": "vp9", "audio_codec": "opus"}) is True
    assert is_browser_playable("video", "mp4", {"video_codec": "av1", "audio_codec": ""}) is True
    assert is_browser_playable("video", "mp4", {"video_codec": "h264", "audio_codec": "ac3"}) is False
    assert is_browser_playable("video", "mp4", {"video_codec": "mpeg4", "audio_codec": "aac"}) is False
    assert is_browser_playable("video", "mp4", {}) is False
    assert is_browser_playable("video", "avi", {"video_codec": "h264", "audio_codec": "aac"}) is False
    assert is_browser_playable("video", "mov", {"video_codec": "h264", "audio_codec": "aac"}) is False
    assert is_browser_playable("video", "webm", {"video_codec": "vp9", "audio_codec": "opus"}) is False
    # 文件附件不适用内播判定。
    assert is_browser_playable("file", "mp4", {"video_codec": "h264", "audio_codec": "aac"}) is False
    assert is_browser_playable("file", "wav", {}) is False

    assert media_probe.browser_hint("wav", {}) == "likely_playable"
    assert media_probe.browser_hint("amr", {}) == "likely_unsupported"
    assert media_probe.browser_hint("mp4", {"video_codec": "h264", "audio_codec": "aac"}) == "likely_playable"
    assert media_probe.browser_hint("mp4", {"video_codec": "mpeg4", "audio_codec": "aac"}) == "unknown"
    assert media_probe.browser_hint("avi", {}) == "likely_unsupported"
    assert media_probe.browser_hint("pdf", {}) == "download_only"

    # 缺 FFprobe/FFmpeg 不抛异常，字段稳定。
    wav_path = tmp_path / "voice.wav"
    wav_path.write_bytes(_wav_bytes())
    missing = str(tmp_path / "no-such-ffprobe.exe")
    result = probe_media(wav_path, ffprobe=missing)
    assert result["container"] == "wav" and result["media_type"] == "audio"
    assert result["probe_status"] == "probe_unavailable"
    assert result["duration_ms"] is None
    assert result["ffprobe_available"] is False
    assert set(result["probe"]) == set(media_probe.PROBE_KEYS)
    assert media_probe.ffprobe_media(wav_path, ffprobe=missing)["status"] == "probe_unavailable"
    assert media_probe.ffprobe_available(missing) is False
    assert media_probe.ffmpeg_available(str(tmp_path / "no-such-ffmpeg.exe")) is False
    assert media_probe.ffmpeg_version(str(tmp_path / "no-such-ffmpeg.exe")) == ""
    # 文件缺失时同样不抛异常。
    missing_media = probe_media(tmp_path / "does-not-exist.wav", ffprobe=missing)
    assert missing_media["container"] == "unreadable" and missing_media["bytes"] == 0


def test_probe_real_ffmpeg_formats_when_available(tmp_path):
    if not media_probe.ffprobe_available():
        pytest.skip("FFprobe 不在 PATH；跳过真实合成媒体探测")
    wav = tmp_path / "voice.wav"
    _make_video(tmp_path / "unused.mp4", "mp4")  # 确认 FFmpeg 可用（失败则 skip）
    result = _run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=0.3",
                          "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)])
    assert result.returncode == 0, result.stderr
    info = probe_media(wav)
    assert info["container"] == "wav" and info["media_type"] == "audio"
    assert info["probe_status"] == "ok"
    assert info["duration_ms"] >= 200
    assert info["probe"]["audio_codec"] == "pcm_s16le"
    assert info["probe"]["sample_rate"] == 16000 and info["probe"]["channels"] == 1
    assert info["browser_hint"] == "likely_playable"

    mp4 = tmp_path / "video.mp4"
    _make_video(mp4, "mp4")
    vinfo = probe_media(mp4)
    assert vinfo["container"] == "mp4" and vinfo["media_type"] == "video"
    assert vinfo["probe_status"] == "ok"
    assert vinfo["probe"]["video_codec"] == "h264"
    assert vinfo["probe"]["audio_codec"] == "aac"
    assert is_browser_playable("video", "mp4", vinfo["probe"]) is True
    assert vinfo["browser_hint"] == "likely_playable"

    avi = tmp_path / "video.avi"
    _make_video(avi, "avi")
    ainfo = probe_media(avi)
    assert ainfo["container"] == "avi"
    assert is_browser_playable("video", "avi", ainfo["probe"]) is False
    assert ainfo["browser_hint"] == "likely_unsupported"


# ---------------------------------------------------------------------------
# 4. 存储、去重、取消、空间预估与安全文件名
# ---------------------------------------------------------------------------

def test_media_store_streaming_progress_dedup_and_corruption(tmp_path):
    data = b"v5-media-stream-" * 180_000  # 约 2.7 MB，跨多个 1 MiB 分块
    source = tmp_path / "source.bin"
    source.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    store = MediaStore(tmp_path / "lib")
    assert CHUNK_SIZE == 1024 * 1024
    progress: list[tuple[int, int | None]] = []
    first = store.store_file(source, expected_sha256=sha, expected_bytes=len(data),
                             progress_cb=lambda copied, total: progress.append((copied, total)))
    assert first["sha256"] == sha and first["bytes"] == len(data)
    assert first["deduplicated"] is False
    assert first["path"] == store.object_path(sha)
    assert first["object_path"] == f"objects/media/{sha[:2]}/{sha}.bin"
    assert progress[0] == (0, len(data)) and progress[-1] == (len(data), len(data))
    assert len(progress) >= 3
    assert all(progress[index][0] <= progress[index + 1][0] for index in range(len(progress) - 1))
    assert store.verify_object(sha, len(data))["bytes"] == len(data)
    assert sha256_file(source) == (sha, len(data))

    # 去重：同摘要复用，不再写第二份对象。
    second = store.store_file(source, expected_sha256=sha, expected_bytes=len(data))
    assert second["deduplicated"] is True
    assert len(list(store.objects_dir.glob("*/*.bin"))) == 1
    third = store.store_file(source)  # 无声明摘要也按实际摘要落位并去重
    assert third["deduplicated"] is True and third["sha256"] == sha

    # 摘要/大小不符：失败且不留下对象或临时文件。
    with pytest.raises(MediaStoreError) as exc:
        store.store_file(source, expected_sha256="0" * 64)
    assert exc.value.code == "digest_mismatch"
    with pytest.raises(MediaStoreError) as exc:
        store.store_file(source, expected_sha256=sha, expected_bytes=len(data) + 1)
    assert exc.value.code == "bytes_mismatch"
    with pytest.raises(MediaStoreError) as exc:
        store.store_file(source, expected_bytes=len(data) + 1)
    assert exc.value.code == "bytes_mismatch"
    assert not list(store.objects_dir.rglob(".tmp_*"))

    # 已有对象损坏：必须报错且不覆盖。
    object_path = store.object_path(sha)
    object_path.write_bytes(b"corrupted")
    with pytest.raises(MediaStoreError) as exc:
        store.store_file(source, expected_sha256=sha, expected_bytes=len(data))
    assert exc.value.code == "object_corrupt"
    assert object_path.read_bytes() == b"corrupted"
    with pytest.raises(MediaStoreError) as exc:
        store.verify_object(sha, len(data))
    assert exc.value.code == "object_corrupt"
    object_path.unlink()
    assert store.store_file(source, expected_sha256=sha,
                            expected_bytes=len(data))["deduplicated"] is False

    # 对象已存在但源文件与声明不符：不得误报成功。
    changed = tmp_path / "changed.bin"
    changed.write_bytes(b"different-content")
    with pytest.raises(MediaStoreError) as exc:
        store.store_file(changed, expected_sha256=sha, expected_bytes=len(data))
    assert exc.value.code == "digest_mismatch"
    assert store.verify_object(sha, len(data))["bytes"] == len(data)

    # copy_stream 正常复制与去重。
    target = tmp_path / "copy" / "out.bin"
    copied = copy_stream(source, target, expected_sha256=sha, expected_bytes=len(data))
    assert copied["sha256"] == sha and copied["deduplicated"] is False
    again = copy_stream(source, target, expected_sha256=sha, expected_bytes=len(data))
    assert again["deduplicated"] is True
    assert not list(target.parent.glob(".tmp_*"))


def test_media_store_cancel_cleans_temp(tmp_path):
    data = b"cancel-me-" * 200_000  # 约 2 MB
    source = tmp_path / "cancel.bin"
    source.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    store = MediaStore(tmp_path / "lib")
    event = threading.Event()

    def progress(copied, _total):
        if copied > 0:
            event.set()

    with pytest.raises(MediaStoreError) as exc:
        store.store_file(source, expected_sha256=sha, expected_bytes=len(data),
                         cancel_event=event, progress_cb=progress)
    assert exc.value.code == "cancelled"
    assert not store.object_path(sha).exists()
    assert not list((tmp_path / "lib").rglob(".tmp_*"))

    calls = {"count": 0}

    def should_cancel():
        calls["count"] += 1
        return calls["count"] > 2

    with pytest.raises(MediaStoreError) as exc:
        store.store_file(source, should_cancel=should_cancel)
    assert exc.value.code == "cancelled"
    assert not list((tmp_path / "lib").rglob(".tmp_*"))

    # copy_stream 取消也清理临时文件，不留下目标文件。
    dest = tmp_path / "out" / "copy.bin"
    with pytest.raises(MediaStoreError) as exc:
        copy_stream(source, dest, cancel_event=event)
    assert exc.value.code == "cancelled"
    assert not dest.exists()
    assert not list(dest.parent.glob(".tmp_*"))

    # 取消后重试可正常完成。
    done = store.store_file(source, expected_sha256=sha, expected_bytes=len(data))
    assert done["sha256"] == sha and done["deduplicated"] is False


def test_estimate_storage_dedup_derivative_and_unknown():
    sha_existing = "1" * 64
    sha_new = "2" * 64
    sha_new2 = "3" * 64
    sha_new3 = "4" * 64
    sha_deriv = "5" * 64
    entries = [
        {"sha256": sha_existing, "bytes": 1000, "page_copy": True},
        {"sha256": sha_new, "bytes": 2000, "page_copy": True, "needs_derivative": True,
         "derivative_bytes": 400, "derivative_sha256": sha_deriv},
        {"sha256": sha_new, "bytes": 2000, "page_copy": True, "needs_derivative": True,
         "derivative_bytes": 400, "derivative_sha256": sha_deriv},
        {"sha256": sha_new2, "bytes": 3000, "page_copy": False, "needs_derivative": True,
         "derivative_bytes": 500},
        {"sha256": "not-a-sha", "bytes": 100},
        {"sha256": sha_new3, "bytes": 500, "page_copy": True, "needs_derivative": True,
         "derivative_bytes": 0},
    ]
    estimate = estimate_storage(entries, existing_shas={sha_existing, sha_deriv})
    assert estimate["references"] == 6
    assert estimate["unique_objects"] == 4
    assert estimate["unknown_size_count"] == 1
    assert estimate["unknown_count"] == 1
    assert estimate["unknown_derivative_count"] == 1
    assert estimate["reference_bytes"] == 8500
    assert estimate["unique_object_bytes"] == 6500
    assert estimate["dedup_saved_bytes"] == 2000
    assert estimate["existing_object_bytes"] == 1000
    assert estimate["new_object_bytes"] == 5500
    assert estimate["page_copy_bytes"] == 3500
    assert estimate["derivative_count"] == 3
    assert estimate["new_derivative_count"] == 1
    assert estimate["derivative_bytes"] == 500
    assert estimate["existing_derivative_bytes"] == 400
    assert estimate["staging_bytes"] == 5500
    assert estimate["estimated_total_new_bytes"] == 15000

    # derivative_ready=True 也视为已有副本并扣减。
    ready = estimate_storage(
        [{"sha256": sha_new2, "bytes": 3000, "needs_derivative": True,
          "derivative_bytes": 300, "derivative_ready": True}])
    assert ready["derivative_bytes"] == 0
    assert ready["existing_derivative_bytes"] == 300
    assert ready["new_object_bytes"] == 3000
    assert ready["staging_bytes"] == 3000
    assert ready["estimated_total_new_bytes"] == 9000


def test_safe_export_name_rules():
    sha_a = "a" * 64
    sha_b = "b" * 64
    first = safe_export_name("报告 2026.pdf", sha_a)
    second = safe_export_name("报告 2026.pdf", sha_b)
    assert first != second
    assert first.startswith("报告 2026_") and first.endswith(".pdf")
    assert sha_a[:8] in first and sha_b[:8] in second
    # 保留名（含扩展名、大小写、尾随空格）加下划线。
    assert safe_export_name("CON.txt", sha_a).startswith("_CON_")
    assert safe_export_name("nul", sha_a).startswith("_nul_")
    assert safe_export_name("COM1.log", sha_a).startswith("_COM1_")
    assert safe_export_name("CON .txt", sha_a).startswith("_CON")
    # 超长名称总长受限，保留扩展名。
    long_name = safe_export_name("超长文件名_" + "测" * 200 + ".txt", sha_a)
    assert len(long_name) <= 120 and long_name.endswith(".txt")
    # 路径穿越与非法字符被替换，不产生目录分隔符。
    traversal = safe_export_name("../../evil.txt", sha_a)
    assert "/" not in traversal and "\\" not in traversal and traversal.endswith(".txt")
    illegal = safe_export_name('a<b>c:d"e/f\\g|h?i*j.txt', sha_a)
    assert not any(ch in illegal for ch in '<>:"/\\|?*')
    assert illegal.endswith(".txt")
    # 空名/点号名回退。
    assert safe_export_name("", sha_a).startswith("attachment_")
    assert safe_export_name("...", sha_a).startswith("attachment_")
    # 冲突：同摘要同名追加 _2、_3，大小写不敏感，且仍受长度限制。
    used: set[str] = set()
    one = safe_export_name("同名.txt", sha_a, used)
    two = safe_export_name("同名.txt", sha_a, used)
    three = safe_export_name("同名.txt", sha_a, used)
    assert one != two != three and two.endswith("_2.txt") and three.endswith("_3.txt")
    assert one in used and two in used and three in used
    upper = safe_export_name("REPORT.TXT", sha_a, {"report_aaaaaaaa.txt"})
    assert upper.casefold() != "report_aaaaaaaa.txt"
    long_used: set[str] = set()
    for _ in range(5):
        name = safe_export_name("超长文件名_" + "测" * 200 + ".txt", sha_a, long_used)
        assert len(name) <= 120
    # 自定义长度上限与 NFC 规范化。
    short = safe_export_name("一个很长很长的中文文件名.txt", sha_a, max_length=40)
    assert len(short) <= 40
    composed = safe_export_name("e\u0301.txt", sha_a)
    assert composed.startswith("\u00e9_")


# ---------------------------------------------------------------------------
# 5. 格式 3 媒体归档
# ---------------------------------------------------------------------------

def test_archive_store_reference_playback_records_stats_verify(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "voice.wav", _wav_bytes())
    mp3 = _write(tmp_path / "voice.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 64)
    ogg = _write(tmp_path / "voice.ogg", b"OggS" + b"\x00" * 64)
    flac = _write(tmp_path / "voice.flac", b"fLaC" + b"\x00" * 64)
    amr = _write(tmp_path / "voice.amr", b"#!AMR\n" + b"\x00" * 64)
    mp4 = _write(tmp_path / "video.mp4", _mp4_bytes())
    avi = _write(tmp_path / "video.avi", _avi_bytes())
    pdf = _write(tmp_path / "doc.pdf", _pdf_bytes())
    specs = [
        ("voice", "34", "语音.wav", wav, "playable"),
        ("voice", "34", "语音.mp3", mp3, "playable"),
        ("voice", "34", "语音.ogg", ogg, "playable"),
        ("voice", "34", "语音.flac", flac, "playable"),
        ("voice", "34", "语音.amr", amr, "not_generated"),
        ("video", "43", "视频.mp4", mp4, "unsupported"),
        ("video", "43", "视频.avi", avi, "unsupported"),
        ("file", "49", "文档.pdf", pdf, "not_applicable"),
    ]
    for index, (kind, local_type, name, info, expected_playback) in enumerate(specs):
        app = {"kind": "file"} if kind == "file" else None
        content = "<msg><appmsg><type>6</type></appmsg></msg>" if kind == "file" else ""
        message_id = _add_message(con, chat_id, server_id=str(9700 + index),
                                  local_type=local_type, content=content, app_message=app)
        stored = archive.store_reference(
            message_id, kind, 0, name, info["path"], expected_sha256=info["sha256"],
            expected_bytes=info["bytes"], source_evidence="synthetic_fixture",
            generate_derivative=False)
        assert stored["status"] == "saved"
        assert stored["sha256"] == info["sha256"] and stored["bytes"] == info["bytes"]
        assert stored["deduplicated"] is False
        assert stored["playback"]["playback_status"] == expected_playback, (kind, name)

    # 模拟 FFprobe 探测到 MP4 H.264/AAC：播放状态由编码决定。
    con.execute("UPDATE media_objects SET probe_json=? WHERE sha256=?",
                (json.dumps({"probe": {"status": "ok", "video_codec": "h264",
                                       "audio_codec": "aac"}}), mp4["sha256"]))
    con.commit()
    assert archive.playback_for("video", mp4["sha256"], "mp4")["playback_status"] == "playable"
    # 不兼容编码仍 unsupported。
    con.execute("UPDATE media_objects SET probe_json=? WHERE sha256=?",
                (json.dumps({"probe": {"status": "ok", "video_codec": "mpeg4",
                                       "audio_codec": "mp3"}}), mp4["sha256"]))
    con.commit()
    assert archive.playback_for("video", mp4["sha256"], "mp4")["playback_status"] == "unsupported"
    con.execute("UPDATE media_objects SET probe_json=? WHERE sha256=?",
                (json.dumps({"probe": {"status": "ok", "video_codec": "h264",
                                       "audio_codec": "aac"}}), mp4["sha256"]))
    con.commit()

    # 同内容去重：再加一条语音消息复用 wav。
    dup_msg = _add_message(con, chat_id, server_id="9799", local_type="34")
    dup = archive.store_reference(dup_msg, "voice", 0, "语音副本.wav", wav["path"],
                                  expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                                  generate_derivative=False)
    assert dup["deduplicated"] is True and dup["sha256"] == wav["sha256"]

    # 非 AMR 语音与视频不生成播放副本，也不写派生表。
    before = con.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0]
    assert archive.generate_derivative(wav["sha256"], "voice", "wav")["status"] == "unsupported"
    assert archive.generate_derivative(mp4["sha256"], "video", "mp4")["status"] == "unsupported"
    assert con.execute("SELECT COUNT(*) FROM media_derivatives").fetchone()[0] == before

    records = archive.records(chat_id)
    assert len(records) == 9
    required = {"id", "message_id", "timestamp", "kind", "slot", "original_name",
                "archive_status", "reason", "preferred_sha256", "bytes", "duration_ms",
                "container", "codec", "chat_id", "chat_name", "chat_username",
                "playback_status", "playback_sha256", "playback_container",
                "derivative_spec", "playback_reason", "playback_bytes"}
    assert required <= set(records[0])
    by_name = {record["original_name"]: record for record in records}
    assert by_name["语音.wav"]["playback_status"] == "playable"
    assert by_name["语音.wav"]["preferred_sha256"] == wav["sha256"]
    assert by_name["语音.wav"]["container"] == "wav"
    assert by_name["语音.amr"]["playback_status"] == "not_generated"
    assert by_name["视频.avi"]["archive_status"] == "saved"
    assert by_name["视频.avi"]["playback_status"] == "unsupported"
    assert by_name["文档.pdf"]["playback_status"] == "not_applicable"
    assert all(record["timestamp"] > 0 for record in records)
    assert archive.records(999999) == []

    stats = archive.stats(chat_id)
    assert stats["messages"] == 9
    assert stats["references"] == 9
    assert stats["requested"] == 9 and stats["not_requested"] == 0
    assert stats["saved"] == 9
    assert stats["playable"] == 6  # wav x2 + mp3 + ogg + flac + mp4
    assert stats["unsupported"] == 1
    assert stats["not_generated"] == 1
    assert stats["not_applicable"] == 1
    assert stats["unique_objects"] == 8
    assert stats["physical_bytes"] == sum(item["bytes"] for item in
                                          (wav, mp3, ogg, flac, amr, mp4, avi, pdf))
    assert stats["derivative_bytes"] == 0
    assert stats["by_kind"]["voice"]["references"] == 6
    assert stats["by_kind"]["voice"]["playable"] == 5
    assert stats["by_kind"]["voice"]["not_generated"] == 1
    assert stats["by_kind"]["video"]["playable"] == 1
    assert stats["by_kind"]["video"]["unsupported"] == 1
    assert stats["by_kind"]["file"]["not_applicable"] == 1

    result = archive.verify()
    assert result["status"] == "passed" and result["problems"] == []

    # 损坏原件 -> verify 失败；恢复后通过。
    object_file = archive.object_file(wav["sha256"])
    original = object_file.read_bytes()
    object_file.write_bytes(b"corrupted")
    result = archive.verify()
    assert result["status"] == "failed"
    assert any(problem.startswith("media_object_mismatch:") for problem in result["problems"])
    assert any(problem.startswith("message_media_missing_object:") for problem in result["problems"])
    object_file.write_bytes(original)
    assert archive.verify()["status"] == "passed"

    # 删除 AVI 原件 -> verify 失败；恢复后通过。
    avi_file = archive.object_file(avi["sha256"])
    avi_bytes = avi_file.read_bytes()
    avi_file.unlink()
    result = archive.verify()
    assert any(problem.startswith("media_object_missing:") for problem in result["problems"])
    avi_file.write_bytes(avi_bytes)
    assert archive.verify()["status"] == "passed"

    archive.close()
    con.close()


def test_archive_amr_derivative_ready_failed_and_unsupported(tmp_path, monkeypatch):
    amr_path = tmp_path / "voice.amr"
    _make_amr(amr_path)
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    amr = _write(amr_path, amr_path.read_bytes())
    m1 = _add_message(con, chat_id, server_id="9801", local_type="34")
    r1 = archive.store_reference(m1, "voice", 0, "语音.amr", amr["path"],
                                 expected_sha256=amr["sha256"], expected_bytes=amr["bytes"])
    assert r1["status"] == "saved"
    assert r1["playback"]["playback_status"] == "playable"
    assert r1["playback"]["playback_sha256"] != r1["sha256"]
    assert r1["playback"]["playback_container"] == "wav"
    assert r1["playback"]["derivative_spec"] == media_archive.DERIVATIVE_SPEC
    assert r1["derivative"]["status"] == "ready"
    assert r1["derivative"]["tool_version"].startswith("ffmpeg version")
    row = con.execute("SELECT * FROM media_derivatives WHERE source_sha256=?",
                      (r1["sha256"],)).fetchone()
    assert row["status"] == "ready" and row["spec"] == media_archive.DERIVATIVE_SPEC
    assert row["sha256"] == r1["playback"]["playback_sha256"]
    assert row["tool_version"].startswith("ffmpeg version")
    # 幂等：再次生成复用 ready 副本。
    again = archive.generate_derivative(r1["sha256"], "voice", "amr")
    assert again["status"] == "ready" and again["deduplicated"] is True
    assert again["sha256"] == row["sha256"]
    # 派生对象缺失 -> verify 失败；恢复后通过。
    derivative_file = archive.object_file(r1["playback"]["playback_sha256"])
    derivative_bytes = derivative_file.read_bytes()
    derivative_file.unlink()
    result = archive.verify()
    assert result["status"] == "failed"
    assert any(problem.startswith("derivative_missing_object:") for problem in result["problems"])
    derivative_file.write_bytes(derivative_bytes)
    assert archive.verify()["status"] == "passed"

    # 缺 FFmpeg -> unsupported，原件仍 saved。
    amr2 = _write(tmp_path / "voice2.amr", amr_path.read_bytes() + b"\x00")
    m2 = _add_message(con, chat_id, server_id="9802", local_type="34")
    monkeypatch.setattr(media_archive, "ffmpeg_available", lambda *args, **kwargs: False)
    monkeypatch.setattr(media_archive, "ffmpeg_version", lambda *args, **kwargs: "")
    r2 = archive.store_reference(m2, "voice", 0, "语音2.amr", amr2["path"],
                                 expected_sha256=amr2["sha256"], expected_bytes=amr2["bytes"])
    assert r2["status"] == "saved"
    assert r2["playback"]["playback_status"] == "unsupported"
    assert r2["playback"]["reason"] == "ffmpeg_unavailable"
    assert r2["derivative"]["status"] == "unsupported"

    # FFmpeg 失败 -> failed，原件仍 saved。
    amr3 = _write(tmp_path / "voice3.amr", amr_path.read_bytes() + b"\x00\x00")
    m3 = _add_message(con, chat_id, server_id="9803", local_type="34")
    monkeypatch.setattr(media_archive, "ffmpeg_available", lambda *args, **kwargs: True)
    monkeypatch.setattr(media_archive, "ffmpeg_version",
                        lambda *args, **kwargs: "ffmpeg version synthetic")

    class _Failed:
        returncode = 1
        stdout = ""
        stderr = "synthetic decode failure"

    monkeypatch.setattr(media_archive.subprocess, "run", lambda *args, **kwargs: _Failed())
    r3 = archive.store_reference(m3, "voice", 0, "语音3.amr", amr3["path"],
                                 expected_sha256=amr3["sha256"], expected_bytes=amr3["bytes"])
    assert r3["status"] == "saved"
    assert r3["playback"]["playback_status"] == "failed"
    assert r3["playback"]["reason"] == "ffmpeg_failed"
    assert r3["derivative"]["status"] == "failed"
    # 派生失败不是归档失败。
    assert archive.verify()["status"] == "passed"
    stats = archive.stats(chat_id)
    assert stats["saved"] == 3
    assert stats["playable"] == 1
    assert stats["unsupported"] == 1
    assert stats["playback_failed"] == 1
    assert stats["derivative_bytes"] == r1["playback"]["playback_bytes"]
    archive.close()
    con.close()


def test_archive_record_failure_retry_preserves_message_and_name(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    msg_id = _add_message(con, chat_id, server_id="9201", local_type="34",
                          content="[语音] 原始文字")
    before_count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    before_message = tuple(con.execute(
        "SELECT payload,content,local_type,timestamp,server_id FROM messages WHERE id=?",
        (msg_id,)).fetchone())
    failed = archive.record_failure(msg_id, "voice", 0, "原始名称.wav", "missing",
                                    "source_file_missing", bytes=0)
    assert failed["status"] == "missing"
    assert failed["playback"]["playback_status"] == "missing"
    row = con.execute("SELECT * FROM message_media WHERE id=?",
                      (failed["message_media_id"],)).fetchone()
    assert row["archive_status"] == "missing" and row["preferred_sha256"] is None
    assert row["original_name"] == "原始名称.wav"

    # 重试成功：不改名、不插消息、不改原消息内容。
    wav = _write(tmp_path / "retry.wav", _wav_bytes())
    retried = archive.retry_record(failed["message_media_id"], wav["path"])
    assert retried["status"] == "saved" and retried["previous_status"] == "missing"
    row = con.execute("SELECT * FROM message_media WHERE id=?",
                      (failed["message_media_id"],)).fetchone()
    assert row["archive_status"] == "saved" and row["original_name"] == "原始名称.wav"
    assert row["preferred_sha256"] == wav["sha256"]
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before_count
    after_message = tuple(con.execute(
        "SELECT payload,content,local_type,timestamp,server_id FROM messages WHERE id=?",
        (msg_id,)).fetchone())
    assert after_message == before_message

    # 已保存引用不可重试。
    with pytest.raises(MediaArchiveError) as exc:
        archive.retry_record(failed["message_media_id"], wav["path"])
    assert exc.value.code == "not_retryable"

    # 重试失败：状态 failed，原因保留，仍不改名。
    msg2 = _add_message(con, chat_id, server_id="9202", local_type="34")
    f2 = archive.record_failure(msg2, "voice", 0, "待重试.wav", "failed", "decode_failed")
    with pytest.raises(MediaStoreError) as exc:
        archive.retry_record(f2["message_media_id"], tmp_path / "not-there.wav")
    assert exc.value.code == "source_missing"
    row2 = con.execute("SELECT * FROM message_media WHERE id=?",
                       (f2["message_media_id"],)).fetchone()
    assert row2["archive_status"] == "failed" and row2["reason"] == "source_missing"
    assert row2["original_name"] == "待重试.wav"

    # 摘要不符重试 -> failed。
    bad = _write(tmp_path / "bad.wav", b"wrong-content")
    with pytest.raises(MediaStoreError) as exc:
        archive.retry_record(f2["message_media_id"], bad["path"],
                             expected_sha256="0" * 64, expected_bytes=bad["bytes"])
    assert exc.value.code == "digest_mismatch"
    row2 = con.execute("SELECT * FROM message_media WHERE id=?",
                       (f2["message_media_id"],)).fetchone()
    assert row2["archive_status"] == "failed" and row2["reason"] == "digest_mismatch"

    # review 也可重试。
    msg3 = _add_message(con, chat_id, server_id="9203", local_type="34")
    f3 = archive.record_failure(msg3, "voice", 0, "待核对.wav", "review",
                                "multiple_candidates_different_content")
    retried3 = archive.retry_record(f3["message_media_id"], wav["path"])
    assert retried3["status"] == "saved" and retried3["previous_status"] == "review"

    # 非法状态与不存在的引用。
    with pytest.raises(MediaArchiveError) as exc:
        archive.record_failure(msg3, "voice", 1, "x.wav", "saved", "bad")
    assert exc.value.code == "invalid_status"
    with pytest.raises(MediaArchiveError) as exc:
        archive.retry_record(999999, wav["path"])
    assert exc.value.code == "record_not_found"

    archive.close()
    con.close()


def test_archive_stats_counts_requested_not_requested_and_verify(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "ok.wav", _wav_bytes())
    avi = _write(tmp_path / "clip.avi", _avi_bytes())
    pdf = _write(tmp_path / "doc.pdf", _pdf_bytes())
    m_ok = _add_message(con, chat_id, server_id="9301", local_type="34")
    m_avi = _add_message(con, chat_id, server_id="9302", local_type="43")
    m_pdf = _add_message(con, chat_id, server_id="9303", local_type="49",
                         app_message={"kind": "file"})
    m_missing = _add_message(con, chat_id, server_id="9304", local_type="34")
    m_failed = _add_message(con, chat_id, server_id="9305", local_type="43")
    m_review = _add_message(con, chat_id, server_id="9306", local_type="49",
                            app_message={"kind": "file"})
    m_not = _add_message(con, chat_id, server_id="9307", local_type="34")
    archive.store_reference(m_ok, "voice", 0, "ok.wav", wav["path"],
                            expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                            generate_derivative=False)
    archive.store_reference(m_avi, "video", 0, "clip.avi", avi["path"],
                            expected_sha256=avi["sha256"], expected_bytes=avi["bytes"],
                            generate_derivative=False)
    archive.store_reference(m_pdf, "file", 0, "doc.pdf", pdf["path"],
                            expected_sha256=pdf["sha256"], expected_bytes=pdf["bytes"],
                            generate_derivative=False)
    archive.record_failure(m_missing, "voice", 0, "missing.wav", "missing", "source_file_missing")
    archive.record_failure(m_failed, "video", 0, "failed.mp4", "failed", "decode_failed")
    archive.record_failure(m_review, "file", 0, "review.pdf", "review",
                           "multiple_candidates_different_content")
    archive.record_failure(m_not, "voice", 0, "not-requested.wav", "not_requested",
                           "not_requested")

    stats = archive.stats(chat_id)
    assert stats["messages"] == 7
    assert stats["media_messages"] == 7
    assert stats["references"] == 7
    assert stats["requested"] == 6
    assert stats["not_requested"] == 1
    assert stats["saved"] == 3
    assert stats["missing"] == 1
    assert stats["failed"] == 1
    assert stats["review"] == 1
    assert stats["playable"] == 1
    assert stats["unsupported"] == 1
    assert stats["not_applicable"] == 1
    assert stats["unique_objects"] == 3
    assert stats["physical_bytes"] == wav["bytes"] + avi["bytes"] + pdf["bytes"]
    assert stats["requested_messages"] == 6
    assert stats["saved_messages"] == 3
    assert stats["by_kind"]["voice"]["requested"] == 2
    assert stats["by_kind"]["voice"]["not_requested"] == 1
    assert stats["by_kind"]["voice"]["saved"] == 1
    assert stats["by_kind"]["voice"]["playable"] == 1
    assert stats["by_kind"]["voice"]["missing"] == 1
    assert stats["by_kind"]["video"]["failed"] == 1
    assert stats["by_kind"]["video"]["unsupported"] == 1
    assert stats["by_kind"]["file"]["review"] == 1
    assert stats["by_kind"]["file"]["not_applicable"] == 1
    # 未请求单列，不算失败。
    assert stats["failed"] == 1
    assert archive.verify()["status"] == "passed"

    # 损坏对象 -> verify 失败；恢复后通过。
    obj = archive.object_file(wav["sha256"])
    original = obj.read_bytes()
    obj.write_bytes(b"corrupted")
    result = archive.verify()
    assert result["status"] == "failed"
    assert any(problem.startswith("media_object_mismatch:") for problem in result["problems"])
    assert any(problem.startswith("message_media_missing_object:") for problem in result["problems"])
    obj.write_bytes(original)
    assert archive.verify()["status"] == "passed"

    archive.close()
    con.close()


def test_archive_page_media_helpers_and_verify(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "voice.wav", _wav_bytes())
    msg = _add_message(con, chat_id, server_id="9501", local_type="34")
    stored = archive.store_reference(msg, "voice", 0, "语音.wav", wav["path"],
                                     expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                                     generate_derivative=False)
    record_id = stored["message_media_id"]
    relative = f"media/voice/voice_{wav['sha256'][:8]}.wav"
    page_dir = lib_dir / "pages" / "chat_00000001"
    page_file = page_dir / relative
    page_file.parent.mkdir(parents=True, exist_ok=True)
    page_file.write_bytes(wav["path"].read_bytes())
    count = archive.replace_page_media(chat_id, [{
        "message_media_id": record_id, "relative_path": relative,
        "sha256": wav["sha256"], "bytes": wav["bytes"], "kind": "voice"}])
    assert count == 1
    rows = archive.page_media_rows(chat_id)
    assert len(rows) == 1 and rows[0]["relative_path"] == relative
    assert archive.verify()["status"] == "passed"

    # 页面副本损坏 -> verify 失败；恢复后通过。
    page_file.write_bytes(b"broken")
    result = archive.verify()
    assert result["status"] == "failed"
    assert any(problem.startswith("page_media_file_mismatch:") for problem in result["problems"])
    page_file.write_bytes(wav["path"].read_bytes())
    assert archive.verify()["status"] == "passed"

    # 页面副本缺失 -> verify 失败。
    page_file.unlink()
    result = archive.verify()
    assert any(problem.startswith("page_media_file_missing:") for problem in result["problems"])

    # page_media 引用不存在的对象 -> verify 失败（临时关闭外键以构造损坏行）。
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute(
        "INSERT INTO page_media (chat_id,message_media_id,relative_path,sha256,bytes,kind,created_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (chat_id, record_id, "media/voice/ghost.wav", "f" * 64, 10, "voice", schema.now_iso()))
    con.commit()
    con.execute("PRAGMA foreign_keys=ON")
    result = archive.verify()
    assert any(problem.startswith("page_media_missing_object:") for problem in result["problems"])
    con.execute("DELETE FROM page_media WHERE relative_path='media/voice/ghost.wav'")
    con.commit()

    # 非法相对路径与越界引用被拒绝。
    with pytest.raises(MediaArchiveError) as exc:
        archive.replace_page_media(chat_id, [{
            "message_media_id": record_id, "relative_path": "../evil.wav",
            "sha256": wav["sha256"], "bytes": wav["bytes"], "kind": "voice"}])
    assert exc.value.code == "invalid_relative_path"
    with pytest.raises(MediaArchiveError) as exc:
        archive.replace_page_media(chat_id, [{
            "message_media_id": record_id, "relative_path": "media/voice/x.wav",
            "sha256": wav["sha256"], "bytes": wav["bytes"], "kind": "file"}])
    assert exc.value.code == "kind_mismatch"

    # 清空清单后 verify 通过（页面文件可重建，不因孤立文件报错）。
    assert archive.replace_page_media(chat_id, []) == 0
    assert archive.page_media_rows(chat_id) == []
    assert archive.verify()["status"] == "passed"

    archive.close()
    con.close()


def test_archive_backup_helpers_and_storage_estimate(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "voice.wav", _wav_bytes())
    amr = _write(tmp_path / "voice.amr", b"#!AMR\n" + b"\x00" * 64)
    msg1 = _add_message(con, chat_id, server_id="9601", local_type="34")
    msg2 = _add_message(con, chat_id, server_id="9602", local_type="34")
    archive.store_reference(msg1, "voice", 0, "语音.wav", wav["path"],
                            expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                            generate_derivative=False)
    archive.store_reference(msg2, "voice", 0, "语音.amr", amr["path"],
                            expected_sha256=amr["sha256"], expected_bytes=amr["bytes"],
                            generate_derivative=False)
    rows = archive.object_rows()
    assert {row["sha256"] for row in rows} == {wav["sha256"], amr["sha256"]}
    assert all("probe" in row and "probe_json" in row for row in rows)
    backup = archive.backup_objects()
    assert {item["sha256"] for item in backup} == {wav["sha256"], amr["sha256"]}
    assert all(item["exists"] and item["source_path"].is_file() for item in backup)
    assert all(item["is_derivative"] is False for item in backup)
    assert archive.object_file(wav["sha256"]).is_file()
    assert archive.existing_shas() == {wav["sha256"], amr["sha256"]}
    assert archive.existing_derivative_shas() == set()

    estimate = archive.storage_estimate(chat_id)
    assert estimate["new_object_bytes"] == 0
    assert estimate["page_copy_bytes"] == wav["bytes"] + amr["bytes"]
    assert estimate["derivative_bytes"] == 0
    assert estimate["unknown_derivative_count"] == 1
    assert estimate["staging_bytes"] == 0
    assert estimate["estimated_total_new_bytes"] == wav["bytes"] + amr["bytes"]

    archive.close()
    con.close()


def test_archive_external_connection_commit_and_format_fallback(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    wav = _write(tmp_path / "voice.wav", _wav_bytes())
    msg = _add_message(con, chat_id, server_id="9401", local_type="34")
    archive = MediaArchive(lib_dir, con=con, commit=False)
    result = archive.store_reference(msg, "voice", 0, "语音.wav", wav["path"],
                                     expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                                     generate_derivative=False)
    assert result["status"] == "saved"
    # close 不关闭外部连接；未提交的引用可随调用方事务回滚。
    archive.close()
    assert con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0] == 1
    con.rollback()
    assert con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0] == 0

    # commit=True 时自动提交。
    archive2 = MediaArchive(lib_dir, con=con, commit=True)
    archive2.store_reference(msg, "voice", 0, "语音.wav", wav["path"],
                             expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                             generate_derivative=False)
    archive2.close()
    assert con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0] == 1

    # 自己打开的连接由 close 关闭。
    own = MediaArchive(lib_dir)
    own_con = own.con
    assert own_con is not None
    own.close()
    assert own.con is None
    with pytest.raises(sqlite3.ProgrammingError):
        own_con.execute("SELECT 1")

    # 模拟格式 2 库（无媒体表）：只读查询优雅降级，写入报 format_required。
    con.execute("PRAGMA foreign_keys=OFF")
    for table in ("page_media", "media_preferences", "media_derivatives",
                  "media_versions", "message_media", "media_objects"):
        con.execute(f"DROP TABLE {table}")
    con.execute("UPDATE library SET format_version=2 WHERE id=1")
    con.execute("PRAGMA user_version=2")
    con.commit()
    legacy = MediaArchive(lib_dir, con=con, commit=False)
    assert legacy.available is False
    assert legacy.records(chat_id) == []
    assert legacy.stats(chat_id)["references"] == 0
    assert legacy.verify()["status"] == "not_applicable"
    with pytest.raises(MediaArchiveError) as exc:
        legacy.store_reference(msg, "voice", 0, "语音.wav", wav["path"])
    assert exc.value.code == "format_required"
    legacy.close()
    con.close()


def test_archive_never_stores_absolute_source_paths(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "private" / "voice.wav", _wav_bytes())
    msg = _add_message(con, chat_id, server_id="9901", local_type="34")
    stored = archive.store_reference(
        msg, "voice", 0, "语音.wav", wav["path"],
        expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
        source_evidence=f"local:{wav['path']}", generate_derivative=False)
    assert stored["status"] == "saved"
    version = con.execute("SELECT source_evidence FROM media_versions WHERE message_media_id=?",
                          (stored["message_media_id"],)).fetchone()
    assert str(tmp_path) not in version["source_evidence"]
    assert "voice.wav" in version["source_evidence"]
    obj = con.execute("SELECT object_path,probe_json FROM media_objects WHERE sha256=?",
                      (wav["sha256"],)).fetchone()
    assert obj["object_path"] == f"objects/media/{wav['sha256'][:2]}/{wav['sha256']}.bin"
    assert str(tmp_path) not in obj["probe_json"]
    assert str(tmp_path) not in obj["object_path"]
    # 失败原因同样不保存个人绝对路径。
    failed = archive.record_failure(msg, "voice", 1, "缺失.wav", "missing",
                                    f"missing:{wav['path']}")
    row = con.execute("SELECT reason FROM message_media WHERE id=?",
                      (failed["message_media_id"],)).fetchone()
    assert str(tmp_path) not in row["reason"]
    archive.close()
    con.close()


def test_archive_store_reference_failure_leaves_no_reference(tmp_path):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "voice.wav", _wav_bytes())
    msg = _add_message(con, chat_id, server_id="9950", local_type="34")
    with pytest.raises(MediaStoreError) as exc:
        archive.store_reference(msg, "voice", 0, "语音.wav", wav["path"],
                                expected_sha256="0" * 64, expected_bytes=wav["bytes"])
    assert exc.value.code == "digest_mismatch"
    assert con.execute("SELECT COUNT(*) FROM message_media WHERE message_id=?",
                       (msg,)).fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM media_versions").fetchone()[0] == 0
    # 取消同样不留下引用。
    event = threading.Event()
    event.set()
    with pytest.raises(MediaStoreError) as exc:
        archive.store_reference(msg, "voice", 0, "语音.wav", wav["path"], cancel_event=event)
    assert exc.value.code == "cancelled"
    assert con.execute("SELECT COUNT(*) FROM message_media WHERE message_id=?",
                       (msg,)).fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] == 0
    archive.close()
    con.close()


def test_archive_store_reference_db_failure_rolls_back_and_cleans_orphan(tmp_path, monkeypatch):
    lib_dir, con, chat_id = _media_library(tmp_path)
    archive = MediaArchive(lib_dir, con=con, commit=True)
    wav = _write(tmp_path / "voice.wav", _wav_bytes())
    msg = _add_message(con, chat_id, server_id="9951", local_type="34")

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated db failure")

    monkeypatch.setattr(archive, "_record_version", boom)
    with pytest.raises(RuntimeError):
        archive.store_reference(msg, "voice", 0, "语音.wav", wav["path"],
                                expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                                generate_derivative=False)
    assert con.execute("SELECT COUNT(*) FROM message_media").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM media_versions").fetchone()[0] == 0
    assert not archive.store.object_path(wav["sha256"]).exists()
    # 故障恢复后重试成功。
    monkeypatch.undo()
    result = archive.store_reference(msg, "voice", 0, "语音.wav", wav["path"],
                                     expected_sha256=wav["sha256"], expected_bytes=wav["bytes"],
                                     generate_derivative=False)
    assert result["status"] == "saved"
    assert archive.verify()["status"] == "passed"
    archive.close()
    con.close()
