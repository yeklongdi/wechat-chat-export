"""v5.0 媒体正式入库集成测试。

全部使用合成 WAV/AMR/MP4/AVI/附件；不读取真实微信记录。需要 FFmpeg 的
AMR/MP4/AVI 用例在无 FFmpeg 时跳过对应候选，WAV 与附件仍完整覆盖。
"""
from __future__ import annotations

import hashlib
import json
import math
import shutil
import struct
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

import pytest

import archive
import archive_reader
import archive_schema as schema
from test_archive import init_library, make_export, msg
from test_archive_cli_v43 import run

FFMPEG = shutil.which("ffmpeg")
BASE = 1700000000


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_wav(path: Path, seconds: float = 1.0, freq: float = 440.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 16000
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"".join(
            struct.pack("<h", int(7000 * math.sin(2 * math.pi * freq * i / rate)))
            for i in range(frames)))


def _ffmpeg(*args: str) -> bool:
    if not FFMPEG:
        return False
    import subprocess
    completed = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args],
                               capture_output=True, timeout=120)
    return completed.returncode == 0


def _file_msg(index: int, title: str, *, server: int | None = None, local_id: str = "",
              source: str = "message_0.db", **extra):
    item = msg(index, f"<msg><appmsg><title>{title}</title><type>6</type>"
                      f"<fileext>txt</fileext></appmsg></msg>", local_type="49", type_="文件",
                server=server, local_id=local_id or index, source=source, **extra)
    item["app_message"] = {"kind": "file", "title": title, "file_name": title}
    return item


def build_media_export(folder: Path) -> dict:
    """生成含语音、视频、附件、缺失/冲突/摘要不符/本地 ID 的合成导出。"""
    folder.mkdir(parents=True, exist_ok=True)
    media_dir = folder / "媒体"
    media_dir.mkdir(exist_ok=True)
    files: dict[str, Path] = {}
    files["wav"] = media_dir / "语音_01.wav"
    _write_wav(files["wav"])
    if _ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-ar", "8000", "-ac", "1",
               "-c:a", "libopencore_amrnb", "-b:a", "12.2k", str(media_dir / "语音_02.amr")):
        files["amr"] = media_dir / "语音_02.amr"
    if _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1",
               "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
               "-movflags", "+faststart", str(media_dir / "视频_01.mp4")):
        files["mp4"] = media_dir / "视频_01.mp4"
    if _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1",
               "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
               "-c:v", "mpeg4", "-c:a", "mp3", "-shortest", str(media_dir / "视频_02.avi")):
        files["avi"] = media_dir / "视频_02.avi"
    report_a = b"%PDF-1.4\n" + b"A" * (4096 - 9)
    report_b = b"%PDF-1.4\n" + b"B" * (4096 - 9)
    (media_dir / "报告 2026.pdf").write_bytes(report_a)
    (media_dir / "报告 2026_第二份.pdf").write_bytes(report_b)
    (media_dir / "报告副本.pdf").write_bytes(report_a)
    (media_dir / "冲突A.txt").write_bytes(b"synthetic conflict candidate A\n")
    (media_dir / "冲突B.txt").write_bytes(b"synthetic conflict candidate B\n")
    (media_dir / "合成附件.txt").write_text("这是合成的中文附件，不含真实聊天内容。\n", encoding="utf-8")
    # 原件名可以是 Windows 保留名；落盘相对路径必须使用安全文件名。
    (media_dir / "保留名附件.txt").write_bytes(b"synthetic reserved name\n")
    long_name = "超长文件名_" + "测" * 70 + ".txt"
    (media_dir / long_name).write_bytes(b"synthetic long name\n")
    files["report_a"] = media_dir / "报告 2026.pdf"
    files["report_b"] = media_dir / "报告 2026_第二份.pdf"
    files["report_copy"] = media_dir / "报告副本.pdf"
    files["conflict_a"] = media_dir / "冲突A.txt"
    files["conflict_b"] = media_dir / "冲突B.txt"
    files["chinese"] = media_dir / "合成附件.txt"
    files["reserved"] = media_dir / "保留名附件.txt"
    files["long"] = media_dir / long_name

    messages = [
        msg(1, "[语音] 合成 WAV", local_type="34", type_="语音", server=9001),
        msg(2, "[语音] 合成 AMR", local_type="34", type_="语音", server=9002),
        msg(3, "[视频] 合成 MP4", local_type="43", type_="视频", server=9003),
        msg(4, "[视频] 合成 AVI", local_type="43", type_="视频", server=9004),
        _file_msg(5, "报告 2026.pdf", server=9005),
        _file_msg(6, "报告 2026.pdf", server=9006),
        _file_msg(7, "合成附件.txt", server=9007),
        _file_msg(8, "CON.txt", server=9008),
        _file_msg(9, long_name, server=9009),
        _file_msg(10, "报告副本.pdf", server=9010),
        msg(11, "合同 合成关键词", server=9011),
        _file_msg(12, "缺失后补.txt", server=9012),
        _file_msg(13, "冲突附件.txt", server=9013),
        _file_msg(14, "摘要不符.txt", server=9014),
        _file_msg(15, "本地 ID 附件.txt", server=None, local_id="15", source="message_1.db"),
        _file_msg(16, "无可靠引用.txt", server=9016),
        _file_msg(17, "不存在的消息.txt", server=9017),
        msg(18, "第二段合成文本", server=9018),
    ]
    # 本地 ID 消息不能带 server_id，避免被误当成服务端 ID 引用。
    messages[14].pop("server_id", None)
    messages[14]["source_database"] = "message_1.db"
    messages[14]["local_id"] = "15"
    # 让时间范围完整覆盖。
    for item in messages:
        item["timestamp"] = BASE + int(item["local_id"]) * 2
        item["time"] = schema.iso_ts(item["timestamp"])

    def candidate(key: str, kind: str, server: int | None, original: str, *,
                  ref: dict | None = None, relative: str | None = None,
                  sha: str | None = None, size: int | None = None) -> dict:
        path = files.get(key)
        if path is not None and path.is_file():
            data = path.read_bytes()
            rel = relative or ("媒体/" + path.name)
            digest = sha if sha is not None else _sha(data)
            length = size if size is not None else len(data)
        else:
            rel = relative or "媒体/缺失后补.txt"
            digest = sha or ("0" * 64)
            length = size if size is not None else 0
        item = {"kind": kind, "slot": 0, "original_name": original,
                "relative_path": rel, "sha256": digest, "bytes": length}
        if ref is not None:
            item["message_ref"] = ref
        else:
            item["message_ref"] = {"chat_username": "g1@chatroom", "server_id": str(server)}
        return item

    candidates = [
        candidate("wav", "voice", 9001, "语音_01.wav"),
        candidate("amr", "voice", 9002, "语音_02.amr"),
        candidate("mp4", "video", 9003, "视频_01.mp4"),
        candidate("avi", "video", 9004, "视频_02.avi"),
        candidate("report_a", "file", 9005, "报告 2026.pdf"),
        candidate("report_b", "file", 9006, "报告 2026.pdf"),
        candidate("chinese", "file", 9007, "合成附件.txt"),
        candidate("reserved", "file", 9008, "CON.txt"),
        candidate("long", "file", 9009, long_name),
        candidate("report_copy", "file", 9010, "报告副本.pdf"),
        candidate("report_a", "file", 9011, "误挂到文本的附件"),
        candidate("missing", "file", 9012, "缺失后补.txt", relative="媒体/缺失后补.txt"),
        candidate("conflict_a", "file", 9013, "冲突附件.txt"),
        candidate("conflict_b", "file", 9013, "冲突附件.txt"),
        candidate("chinese", "file", 9014, "摘要不符.txt", sha="0" * 64),
        candidate("chinese", "file", 15, "本地 ID 附件.txt",
                  ref={"chat_username": "g1@chatroom", "source_database": "message_1.db",
                       "local_id": "15"}),
        candidate("chinese", "file", 9016, "无可靠引用.txt", ref={}),
        candidate("chinese", "file", 9999, "不存在的消息.txt"),
    ]
    # 让“本地 ID”候选不因 server_id 冲突而无法匹配。
    candidates[15]["message_ref"] = {"chat_username": "g1@chatroom",
                                     "source_database": "message_1.db", "local_id": "15"}
    meta = {
        "chat": "合成研发群", "chat_username": "g1@chatroom", "chat_type": "group",
        "range_start_inclusive": schema.iso_ts(BASE),
        "range_end_exclusive": schema.iso_ts(BASE + 1000),
        "message_count": len(messages), "forwarded_message_count": 0,
        "media_summary": {"images_requested": False},
    }
    raw = json.dumps({"metadata": meta, "messages": messages, "media": candidates},
                     ensure_ascii=False, indent=2).encode("utf-8")
    (folder / "聊天记录.json").write_bytes(raw)
    (folder / "验证报告.json").write_text(json.dumps({
        "status": "passed", "json_sha256": _sha(raw), "json_bytes": len(raw),
        "message_count": len(messages)}, ensure_ascii=False), encoding="utf-8")
    return {"folder": folder, "files": files, "candidates": candidates,
            "messages": messages, "has_ffmpeg": bool(FFMPEG)}


@pytest.fixture(scope="module")
def media_export(tmp_path_factory):
    folder = tmp_path_factory.mktemp("v5_media_fixture") / "export"
    return build_media_export(folder)


@pytest.fixture()
def export_copy(media_export, tmp_path):
    target = tmp_path / "export"
    shutil.copytree(media_export["folder"], target)
    return target


def _import(capsys, root, export, *extra):
    code, preview = run(capsys, "import", "--root", root, "--input", export, "--preview", *extra)
    assert code == 0, preview
    code, applied = run(capsys, "import", "--root", root, "--input", export, "--apply",
                        "--preview-id", preview["preview_id"], *extra)
    assert code == 0, applied
    return preview, applied


def test_media_import_preview_apply_and_reimport_idempotent(capsys, tmp_path, export_copy):
    lib_dir, library_id = init_library(capsys, tmp_path)
    preview, applied = _import(capsys, tmp_path / "libs", export_copy)
    media = applied["chats"][0]["media"]
    counts = media["counts"]
    assert applied["status"] == "complete"
    assert counts["saved"] >= 11
    assert counts["missing"] == 3
    assert counts["failed"] == 1
    assert counts["review"] == 1  # 冲突候选
    assert counts["unresolved"] == 2  # 无可靠引用 + 不存在的消息
    assert counts["kind_mismatch"] == 1
    assert counts["objects_new"] >= 9
    assert counts["objects_dedup"] >= 1  # 报告副本与报告 2026 同内容
    assert media["summary"]["by_kind"]["voice"]["saved"] >= 1
    assert media["summary"]["by_kind"]["voice"]["playable"] >= 1
    assert media["summary"]["by_kind"]["file"]["saved"] >= 7
    assert preview["chats"][0]["media"]["summary"]["matrix"]["matched"] >= 11

    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] >= 9
        rows = {row["original_name"]: row for row in con.execute(
            "SELECT original_name,archive_status,preferred_sha256 FROM message_media")}
        assert rows["语音_01.wav"]["archive_status"] == "saved"
        assert rows["缺失后补.txt"]["archive_status"] == "missing"
        assert rows["摘要不符.txt"]["archive_status"] == "failed"
        assert rows["冲突附件.txt"]["archive_status"] == "review"
        assert rows["本地 ID 附件.txt"]["archive_status"] == "saved"
        assert rows["CON.txt"]["archive_status"] == "saved"
        assert con.execute("SELECT COUNT(*) FROM message_media WHERE archive_status='missing'").fetchone()[0] == 3
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 18
        # 原件状态与内播状态分开：WAV 可直接播放，AMR 生成 WAV 播放副本。
        voice = con.execute("SELECT * FROM message_media WHERE original_name='语音_01.wav'").fetchone()
        assert voice["archive_status"] == "saved"
        assert con.execute("SELECT COUNT(*) FROM media_derivatives WHERE status='ready'").fetchone()[0] >= 1
        # 网页使用相对路径，且不引用外部资源。
        page = Path(applied["chats"][0]["page_file"])
        html = page.read_text(encoding="utf-8")
        assert "media/voice/" in html
        assert "media/files/" in html
        assert "http://" not in html and "https://" not in html
        assert page.parent.joinpath("media").is_dir()
    finally:
        con.close()

    # 第二次导入：新增消息与对象均为 0；不重拷旧媒体。
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", export_copy, "--apply")
    assert code == 0, again
    assert again["counts"]["new"] == 0
    assert again["media"]["counts"]["objects_new"] == 0
    assert again["media"]["counts"]["saved"] == 0
    assert again["media"]["counts"]["derivatives_ready"] == 0
    con = schema.open_library(lib_dir)
    try:
        before = con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0]
        assert before >= 8
    finally:
        con.close()


def test_media_retry_missing_keeps_messages_and_name(capsys, tmp_path, export_copy):
    lib_dir, _ = init_library(capsys, tmp_path)
    _, applied = _import(capsys, tmp_path / "libs", export_copy)
    chat = applied["chats"][0]
    assert chat["media"]["counts"]["missing"] == 3
    page_before = Path(chat["page_file"])
    html_before = page_before.read_text(encoding="utf-8")
    con = schema.open_library(lib_dir)
    try:
        before_count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        before_name = con.execute("SELECT name FROM chats").fetchone()[0]
        before_revision = con.execute("SELECT revision FROM library").fetchone()[0]
    finally:
        con.close()

    # 补齐缺失文件后，先预览再补录；不得新增消息或改名。
    recovered = b"synthetic missing then recovered\n"
    (export_copy / "媒体" / "缺失后补.txt").write_bytes(recovered)
    # 补录清单必须声明补齐文件的摘要与大小；这与真实导出清单一致。
    data = json.loads((export_copy / "聊天记录.json").read_text(encoding="utf-8"))
    for item in data["media"]:
        if item["original_name"] == "缺失后补.txt":
            item["sha256"] = _sha(recovered)
            item["bytes"] = len(recovered)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    (export_copy / "聊天记录.json").write_bytes(raw)
    (export_copy / "验证报告.json").write_text(json.dumps({
        "status": "passed", "json_sha256": _sha(raw), "json_bytes": len(raw),
        "message_count": len(data["messages"])}, ensure_ascii=False), encoding="utf-8")
    code, preview = run(capsys, "retry-media", "--root", tmp_path / "libs",
                        "--input", export_copy, "--preview")
    assert code == 0, preview
    assert preview["status"] == "preview"
    assert preview["counts"]["recoverable"] >= 1
    code, retried = run(capsys, "retry-media", "--root", tmp_path / "libs",
                        "--input", export_copy, "--apply", "--preview-id", preview["preview_id"])
    assert code == 0, retried
    assert retried["counts"]["recovered"] >= 1
    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before_count
        assert con.execute("SELECT name FROM chats").fetchone()[0] == before_name
        row = con.execute("SELECT archive_status FROM message_media WHERE original_name='缺失后补.txt'").fetchone()
        assert row["archive_status"] == "saved"
        assert con.execute("SELECT revision FROM library").fetchone()[0] > before_revision
    finally:
        con.close()
    assert page_before.exists()
    assert page_before.read_text(encoding="utf-8") != html_before
    assert "缺失后补" in page_before.read_text(encoding="utf-8")

    # 再次补录应为 unchanged，不重复写对象。
    code, preview2 = run(capsys, "retry-media", "--root", tmp_path / "libs",
                         "--input", export_copy, "--preview")
    assert code == 0, preview2
    assert preview2["counts"]["recoverable"] == 0


def test_media_manifest_rejects_unsafe_entries(capsys, tmp_path, export_copy):
    init_library(capsys, tmp_path)
    data = json.loads((export_copy / "聊天记录.json").read_text(encoding="utf-8"))
    data["media"].extend([
        {"kind": "file", "slot": 0, "original_name": "越界.txt", "relative_path": "../越界.txt",
         "sha256": "0" * 64, "bytes": 1, "message_ref": {"chat_username": "g1@chatroom", "server_id": "9001"}},
        {"kind": "file", "slot": 0, "original_name": "绝对.txt", "relative_path": "C:\\Windows\\win.ini",
         "sha256": "0" * 64, "bytes": 1, "message_ref": {"chat_username": "g1@chatroom", "server_id": "9001"}},
        {"kind": "file", "slot": 0, "original_name": "坏摘要.txt", "relative_path": "媒体/合成附件.txt",
         "sha256": "not-a-sha", "bytes": 1, "message_ref": {"chat_username": "g1@chatroom", "server_id": "9001"}},
        {"kind": "file", "slot": 0, "original_name": "缺字段.txt", "relative_path": "媒体/合成附件.txt",
         "bytes": 1, "message_ref": {"chat_username": "g1@chatroom", "server_id": "9001"}},
    ])
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    (export_copy / "聊天记录.json").write_bytes(raw)
    (export_copy / "验证报告.json").write_text(json.dumps({
        "status": "passed", "json_sha256": _sha(raw), "json_bytes": len(raw),
        "message_count": len(data["messages"])}, ensure_ascii=False), encoding="utf-8")
    code, preview = run(capsys, "import", "--root", tmp_path / "libs", "--input", export_copy, "--preview")
    assert code == 0, preview
    warnings = preview["inputs"][0]["media_warnings"]
    codes = {item["code"] for item in warnings}
    assert {"invalid_relative_path", "invalid_sha256", "invalid_sha256"} <= codes
    assert preview["inputs"][0]["media_candidates"] == len(data["media"]) - 4


def test_migration_2_to_3_and_1_to_2_to_3(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    export = make_export(tmp_path / "a", [msg(1, "迁移前的消息")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", export, "--apply")
    assert code == 0

    def downgrade(version: int):
        con = schema.open_library(lib_dir)
        try:
            if version <= 2:
                for table in ("page_media", "media_preferences", "media_derivatives",
                              "media_versions", "message_media", "media_objects"):
                    con.execute(f"DROP TABLE IF EXISTS {table}")
            if version <= 1:
                for table in ("chat_tags", "tags", "chat_categories", "categories"):
                    con.execute(f"DROP TABLE IF EXISTS {table}")
            con.execute("UPDATE library SET format_version=? WHERE id=1", (version,))
            con.execute(f"PRAGMA user_version={version}")
            con.commit()
        finally:
            con.close()
        (lib_dir / "search.sqlite3").unlink(missing_ok=True)

    downgrade(2)
    code, dry = run(capsys, "migrate", "--root", tmp_path / "libs", "--dry-run")
    assert code == 0 and dry["dry_run"] is True
    assert dry["current_format"] == 2 and dry["target_format"] == 3
    code, migrated = run(capsys, "migrate", "--root", tmp_path / "libs")
    assert code == 0, migrated
    assert migrated["target_format"] == 3
    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT format_version FROM library").fetchone()[0] == 3
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] == 0
    finally:
        con.close()

    downgrade(1)
    code, migrated = run(capsys, "migrate", "--root", tmp_path / "libs")
    assert code == 0, migrated
    assert migrated["target_format"] == 3
    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    finally:
        con.close()

    # 旧格式库拒绝写入，提示先迁移。
    downgrade(2)
    code, refused = run(capsys, "import", "--root", tmp_path / "libs", "--input", export, "--preview")
    assert code != 0
    assert refused["error_code"] == "migration_required"


def test_media_backup_restore_verify_and_corruption(capsys, tmp_path, export_copy):
    lib_dir, _ = init_library(capsys, tmp_path)
    _, applied = _import(capsys, tmp_path / "libs", export_copy)
    backup = tmp_path / "backup"
    code, made = run(capsys, "backup", "--root", tmp_path / "libs", "--output", backup)
    assert code == 0, made
    assert made["media_object_count"] >= 8
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["media_object_count"] == made["media_object_count"]
    assert len(manifest["media_objects"]) == made["media_object_count"]
    assert (backup / "objects" / "media").is_dir()

    # 损坏备份中的媒体对象，必须拒绝恢复。
    first = next((backup / "objects" / "media").rglob("*.bin"))
    original = first.read_bytes()
    first.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))
    code, bad = run(capsys, "restore", "--backup", backup, "--root", tmp_path / "bad_restore")
    assert code != 0
    assert bad["error_code"] in {"backup_corrupt", "media_verify_failed", "backup_invalid", "restore_failed"}
    first.write_bytes(original)

    target = tmp_path / "restored"
    code, restored = run(capsys, "restore", "--backup", backup, "--root", target)
    assert code == 0, restored
    assert restored["status"] == "restored"
    assert restored["media_object_count"] == made["media_object_count"]
    restored_lib = Path(restored["library_dir"])
    code, verified = run(capsys, "verify", "--root", target)
    assert code == 0, verified
    assert verified["status"] == "passed"
    con = schema.open_library(restored_lib)
    try:
        assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] == made["media_object_count"]
        assert con.execute("SELECT COUNT(*) FROM message_media WHERE archive_status='saved'").fetchone()[0] >= 8
    finally:
        con.close()


def test_media_reader_endpoints_range_download_and_search(capsys, tmp_path, export_copy):
    lib_dir, _ = init_library(capsys, tmp_path)
    _import(capsys, tmp_path / "libs", export_copy)
    server = archive_reader.create_server(lib_dir)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    token = urllib.parse.quote(server.token)

    def request(path: str, headers: dict | None = None, method: str = "GET"):
        req = urllib.request.Request(base + path, headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    try:
        status, _, body = request("/api/media?token=" + token)
        assert status == 200
        payload = json.loads(body)
        assert payload["total"] >= 9
        voice = next(item for item in payload["items"] if item["kind"] == "voice"
                     and item["archive_status"] == "saved" and item["container"] == "wav")
        assert voice["playback_status"] == "playable"
        assert voice["download_url"]
        status, headers, body = request(voice["playback_url"])
        assert status == 200 and headers.get("Accept-Ranges") == "bytes"
        full = body
        status, headers, body = request(voice["playback_url"], {"Range": "bytes=0-99"})
        assert status == 206 and len(body) == 100
        assert headers.get("Content-Range", "").startswith("bytes 0-99/")
        status, headers, body = request(voice["playback_url"], method="HEAD")
        assert status == 200 and headers.get("Content-Length") == str(len(full))
        status, headers, body = request(voice["download_url"])
        assert status == 200 and body == full
        assert "filename*=UTF-8''" in headers.get("Content-Disposition", "")
        assert "attachment" in headers.get("Content-Disposition", "")

        # 状态与类型筛选。
        status, _, body = request("/api/media?token=" + token + "&kind=file&status=saved")
        assert status == 200
        files = json.loads(body)
        assert files["total"] >= 6 and all(item["kind"] == "file" for item in files["items"])
        status, _, body = request("/api/media?token=" + token + "&status=missing")
        assert json.loads(body)["total"] >= 1

        # 搜索按媒体类型/状态与来源筛选。
        status, _, body = request("/api/search?token=" + token + "&q=" + urllib.parse.quote("报告")
                                  + "&media_kind=file&media_status=saved")
        assert status == 200
        results = json.loads(body)["results"]
        assert results and any("file" in item.get("media_kinds", []) for item in results)

        # 聊天页使用固定网页媒体相对路径，可经阅读器读取。
        chat_key = voice["chat_id"]
        status, _, body = request(f"/chat/{chat_key}/?token={token}")
        assert status == 200
        html = body.decode("utf-8")
        assert "media/voice/" in html
        assert "media/files/" in html
    finally:
        server.shutdown()
        server.server_close()


def test_media_export_independent_and_offline(capsys, tmp_path, export_copy):
    lib_dir, _ = init_library(capsys, tmp_path)
    _import(capsys, tmp_path / "libs", export_copy)
    out = tmp_path / "exported"
    code, result = run(capsys, "export", "--root", tmp_path / "libs", "--chat", "合成研发群",
                       "--output", out, "--media", "voice,file")
    assert code == 0, result
    assert result["media_files"] >= 2
    assert (out / "media").is_dir()
    html = (out / "聊天记录.html").read_text(encoding="utf-8")
    assert "media/" in html
    assert "http://" not in html and "https://" not in html
    # 独立导出目录移动后仍使用相对路径；下载文件与原件逐字节一致。
    copied = list((out / "media").rglob("*"))
    assert any(path.is_file() for path in copied)
    moved = tmp_path / "moved"
    shutil.move(str(out), moved)
    assert (moved / "聊天记录.html").is_file()
    assert (moved / "media").is_dir()

    # 默认不复制大媒体。
    out2 = tmp_path / "exported_no_media"
    code, result2 = run(capsys, "export", "--root", tmp_path / "libs", "--chat", "合成研发群",
                        "--output", out2)
    assert code == 0, result2
    assert result2.get("media_files", 0) == 0


def test_media_cancel_before_commit_and_after_commit(capsys, tmp_path, export_copy, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    archive.set_cancel_check(lambda: True)
    try:
        code, cancelled = run(capsys, "import", "--root", tmp_path / "libs",
                              "--input", export_copy, "--apply")
        assert code == 1
        assert cancelled["error_code"] == "cancelled"
    finally:
        archive.clear_callbacks()
    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] == 0
    finally:
        con.close()

    # 提交后取消：数据已落盘，只跳过网页派生；可后续重建。
    flag = {"cancel": False}
    original_progress = archive._progress

    def progress_then_cancel(value, detail=None, **extra):
        if (detail or {}).get("stage") == "import_committed":
            flag["cancel"] = True
        return original_progress(value, detail, **extra)

    monkeypatch.setattr(archive, "_progress", progress_then_cancel)
    archive.set_cancel_check(lambda: flag["cancel"])
    try:
        args = archive.build_parser().parse_args(
            ["import", "--root", str(tmp_path / "libs"), "--input", str(export_copy), "--apply"])
        result = archive.cmd_import(args)
    finally:
        archive.clear_callbacks()
    assert result["status"] == "partial"
    assert result["chats"][0]["page_status"] == "pending"
    assert result["chats"][0]["write_status"] == "committed"
    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 18
        assert con.execute("SELECT COUNT(*) FROM media_objects").fetchone()[0] >= 8
    finally:
        con.close()
    # 重建网页后恢复完整。
    code, rebuilt = run(capsys, "rebuild-page", "--root", tmp_path / "libs")
    assert code == 0, rebuilt
    assert rebuilt["status"] == "complete"
    assert all(item["page_status"] == "published" for item in rebuilt["chats"])


def test_media_checkup_repair_rebuilds_page_media(capsys, tmp_path, export_copy):
    lib_dir, _ = init_library(capsys, tmp_path)
    _, applied = _import(capsys, tmp_path / "libs", export_copy)
    page = Path(applied["chats"][0]["page_file"])
    media_files = [path for path in (page.parent / "media").rglob("*") if path.is_file()]
    assert media_files
    victim = media_files[0]
    victim.unlink()
    code, checked = run(capsys, "checkup", "--root", tmp_path / "libs")
    assert code == 1  # 有 error
    assert any(item["id"] == "page_health" and item["severity"] == "error"
               for item in checked["checks"])
    code, repaired = run(capsys, "repair", "--root", tmp_path / "libs", "--pages", "--apply")
    assert code == 0, repaired
    assert repaired["counts"]["pages_rebuilt"] >= 1
    code, checked2 = run(capsys, "checkup", "--root", tmp_path / "libs")
    assert code == 0, checked2
    assert checked2["summary"]["errors"] == 0
