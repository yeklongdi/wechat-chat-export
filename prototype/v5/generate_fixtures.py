"""生成完全合成的语音、视频、附件、消息与关联候选。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess

from .media_probe import ffmpeg_version, probe_media


SHANGHAI = timezone(timedelta(hours=8))
BASE_TS = int(datetime(2026, 12, 18, 12, 0, tzinfo=SHANGHAI).timestamp())


def _run(args: list[str], *, timeout: float = 120.0) -> None:
    result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(args[:4])}: {result.stderr[:300]}")


def _file_info(path: Path) -> dict:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return {"path": str(path), "sha256": digest.hexdigest(), "bytes": size,
            "probe": probe_media(path)}


def generate_media(work_dir: Path, *, ffmpeg: str = "ffmpeg") -> dict:
    raw = Path(work_dir) / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    commands = {
        "voice_wav": [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                      "-i", "sine=frequency=440:duration=2", "-ar", "16000", "-ac", "1",
                      "-c:a", "pcm_s16le", str(raw / "voice.wav")],
        "voice_amr": [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                      "-i", "sine=frequency=440:duration=2", "-ar", "8000", "-ac", "1",
                      "-c:a", "libopencore_amrnb", "-b:a", "12.2k", str(raw / "voice.amr")],
        "voice_mp3": [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                      "-i", "sine=frequency=440:duration=2", "-ar", "16000", "-ac", "1",
                      "-c:a", "libmp3lame", "-b:a", "32k", str(raw / "voice.mp3")],
        "video_mp4": [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                      "-i", "testsrc=size=320x240:rate=15:duration=2", "-f", "lavfi",
                      "-i", "sine=frequency=880:duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                      "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(raw / "video.mp4")],
        "video_avi": [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                      "-i", "testsrc=size=320x240:rate=15:duration=2", "-f", "lavfi",
                      "-i", "sine=frequency=880:duration=2", "-c:v", "mpeg4", "-c:a", "mp3",
                      "-shortest", str(raw / "video.avi")],
    }
    for command in commands.values():
        _run(command)
    _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw / "voice.amr"),
          "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(raw / "voice_amr_playback.wav")])
    report_a = b"%PDF-1.4\n" + b"A" * (4096 - 9)
    report_b = b"%PDF-1.4\n" + b"B" * (4096 - 9)
    attachments = {
        "report_a": (raw / "report_a.pdf", "报告 2026.pdf", report_a),
        "report_b": (raw / "report_b.pdf", "报告 2026.pdf", report_b),
        "report_copy": (raw / "report_copy.pdf", "报告副本.pdf", report_a),
        "chinese_txt": (raw / "合成附件.txt", "合成附件.txt", "这是合成的中文附件，不含真实聊天内容。\n".encode("utf-8")),
        "reserved_txt": (raw / "CON.txt", "CON.txt", b"synthetic reserved name\n"),
        "long_txt": (raw / ("超长文件名_" + "测" * 70 + ".txt"), "超长文件名_" + "测" * 70 + ".txt",
                     b"synthetic long name\n"),
        "missing_retry": (raw / "missing_retry.txt", "缺失后补.txt", b"synthetic missing then recovered\n"),
        "failed_retry": (raw / "failed_retry.txt", "失败重试.txt", b"synthetic failed then recovered\n"),
        "conflict_a": (raw / "conflict_a.txt", "冲突附件.txt", b"synthetic conflict candidate A\n"),
        "conflict_b": (raw / "conflict_b.txt", "冲突附件.txt", b"synthetic conflict candidate B\n"),
        "wrong_digest": (raw / "wrong_digest.txt", "摘要不符.txt", b"synthetic wrong digest\n"),
    }
    for path, _name, data in attachments.values():
        path.write_bytes(data)
    files = {}
    for key, path in {
        "voice_wav": raw / "voice.wav", "voice_amr": raw / "voice.amr",
        "voice_mp3": raw / "voice.mp3", "video_mp4": raw / "video.mp4",
        "video_avi": raw / "video.avi", "voice_amr_playback": raw / "voice_amr_playback.wav",
    }.items():
        files[key] = _file_info(path)
    for key, (path, original_name, _data) in attachments.items():
        files[key] = {**_file_info(path), "original_name": original_name}
    return {"raw_dir": str(raw), "files": files, "ffmpeg_version": ffmpeg_version(ffmpeg)}


def _file_message(server_id: int, local_id: int, title: str, *, timestamp: int) -> dict:
    xml = (f"<msg><appmsg><title>{title}</title><type>6</type><fileext>txt</fileext>"
           f"<totallen>4096</totallen></appmsg></msg>")
    return {
        "id": server_id - 9000, "chat_username": "g1@chatroom", "server_id": str(server_id),
        "local_id": str(local_id), "source_database": "message_0.db", "timestamp": timestamp,
        "time": datetime.fromtimestamp(timestamp, SHANGHAI).isoformat(), "sender": "合成发送人",
        "display_sender": "合成发送人", "sender_username": "wxid_synthetic", "sender_role": "contact",
        "local_type": "49", "type": "文件", "content": xml,
        "app_message": {"kind": "file", "title": title, "file_name": title, "file_size": 4096},
    }


def build_synthetic_messages(fixture: dict) -> list[dict]:
    files = fixture["files"]
    long_name = files["long_txt"]["original_name"]
    messages = [
        {"id": 1, "chat_username": "g1@chatroom", "server_id": "9001", "local_id": "1",
         "source_database": "message_0.db", "timestamp": BASE_TS, "local_type": "34", "type": "语音",
         "content": "[语音] 合成 WAV", "sender": "合成发送人", "display_sender": "合成发送人",
         "sender_username": "wxid_synthetic", "sender_role": "contact"},
        {"id": 2, "chat_username": "g1@chatroom", "server_id": "9002", "local_id": "2",
         "source_database": "message_0.db", "timestamp": BASE_TS, "local_type": "34", "type": "语音",
         "content": "[语音] 合成 AMR", "sender": "合成发送人", "display_sender": "合成发送人",
         "sender_username": "wxid_synthetic", "sender_role": "contact"},
        {"id": 3, "chat_username": "g1@chatroom", "server_id": "9003", "local_id": "3",
         "source_database": "message_0.db", "timestamp": BASE_TS + 10, "local_type": "43", "type": "视频",
         "content": "[视频] 合成 MP4", "sender": "合成发送人", "display_sender": "合成发送人",
         "sender_username": "wxid_synthetic", "sender_role": "contact"},
        {"id": 4, "chat_username": "g1@chatroom", "server_id": "9004", "local_id": "4",
         "source_database": "message_0.db", "timestamp": BASE_TS + 20, "local_type": "43", "type": "视频",
         "content": "[视频] 合成 AVI", "sender": "合成发送人", "display_sender": "合成发送人",
         "sender_username": "wxid_synthetic", "sender_role": "contact"},
        _file_message(9005, 5, "报告 2026.pdf", timestamp=BASE_TS + 30),
        _file_message(9006, 6, "报告 2026.pdf", timestamp=BASE_TS + 40),
        _file_message(9007, 7, "合成附件.txt", timestamp=BASE_TS + 50),
        _file_message(9008, 8, "CON.txt", timestamp=BASE_TS + 60),
        _file_message(9009, 9, long_name, timestamp=BASE_TS + 70),
        _file_message(9010, 10, "报告副本.pdf", timestamp=BASE_TS + 80),
        {"id": 11, "chat_username": "g1@chatroom", "server_id": "9011", "local_id": "11",
         "source_database": "message_0.db", "timestamp": BASE_TS + 90, "local_type": "49", "type": "链接",
         "content": "<msg><appmsg><title>链接卡片</title><type>5</type></appmsg></msg>",
         "app_message": {"kind": "link", "title": "链接卡片"}, "sender": "合成发送人",
         "display_sender": "合成发送人", "sender_username": "wxid_synthetic", "sender_role": "contact"},
        {"id": 12, "chat_username": "g1@chatroom", "server_id": "9012", "local_id": "12",
         "source_database": "message_0.db", "timestamp": BASE_TS + 100, "local_type": "50", "type": "通话",
         "content": "[通话] 合成通话记录", "sender": "合成发送人", "display_sender": "合成发送人",
         "sender_username": "wxid_synthetic", "sender_role": "contact"},
        {"id": 13, "chat_username": "g1@chatroom", "server_id": "9013", "local_id": "13",
         "source_database": "message_0.db", "timestamp": BASE_TS + 110, "local_type": "1", "type": "文本",
         "content": "合成文本消息", "sender": "合成发送人", "display_sender": "合成发送人",
         "sender_username": "wxid_synthetic", "sender_role": "contact"},
        _file_message(9014, 14, "缺失后补.txt", timestamp=BASE_TS + 120),
        _file_message(9015, 15, "失败重试.txt", timestamp=BASE_TS + 130),
        _file_message(9016, 16, "冲突附件.txt", timestamp=BASE_TS + 140),
        _file_message(9017, 17, "摘要不符.txt", timestamp=BASE_TS + 150),
    ]
    for message in messages:
        message.setdefault("time", datetime.fromtimestamp(message["timestamp"], SHANGHAI).isoformat())
        message.setdefault("sender", "合成发送人")
        message.setdefault("display_sender", "合成发送人")
        message.setdefault("sender_username", "wxid_synthetic")
        message.setdefault("sender_role", "contact")
    return messages


def write_export(work_dir: Path, messages: list[dict]) -> Path:
    folder = Path(work_dir) / "export"
    folder.mkdir(parents=True, exist_ok=True)
    start = "2026-12-18T00:00:00+08:00"
    end = "2026-12-19T00:00:00+08:00"
    meta = {
        "chat": "合成研发群", "chat_username": "g1@chatroom", "chat_type": "group",
        "range_start_inclusive": start, "range_end_exclusive": end,
        "message_count": len(messages), "forwarded_message_count": 0,
        "media_summary": {"images_requested": False},
    }
    raw = json.dumps({"metadata": meta, "messages": messages}, ensure_ascii=False, indent=2).encode("utf-8")
    (folder / "聊天记录.json").write_bytes(raw)
    report = {"status": "passed", "json_sha256": hashlib.sha256(raw).hexdigest(),
              "json_bytes": len(raw), "message_count": len(messages)}
    (folder / "验证报告.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return folder


def build_association_case(fixture: dict) -> tuple[list[dict], list[dict]]:
    messages = build_synthetic_messages(fixture)
    files = fixture["files"]
    messages.append({
        "id": 18, "chat_username": "g2@chatroom", "server_id": "9201", "local_id": "1",
        "source_database": "message_0.db", "timestamp": BASE_TS + 30, "local_type": "49", "type": "文件",
        "content": "<msg><appmsg><title>报告 2026.pdf</title><type>6</type></appmsg></msg>",
        "app_message": {"kind": "file", "title": "报告 2026.pdf"},
    })
    messages.append({
        "id": 19, "chat_username": "g1@chatroom", "local_id": "18", "source_database": "message_1.db",
        "timestamp": BASE_TS + 160, "local_type": "34", "type": "语音", "content": "[语音] 无服务端 ID 合成样本",
    })

    def candidate(key: str, *, kind: str, server_id: str | None = None, chat: str = "g1@chatroom",
                  local_ref: tuple[str, str] | None = None, original_name: str | None = None,
                  expected_sha: str | None = None, source_path: str | None = None) -> dict:
        info = files[key]
        ref = {"chat_username": chat}
        if server_id is not None:
            ref["server_id"] = server_id
        elif local_ref is not None:
            ref["source_database"], ref["local_id"] = local_ref
        return {"kind": kind, "slot": 0, "message_ref": ref,
                "original_name": original_name or info.get("original_name") or key,
                "source_path": source_path or info["path"],
                "sha256": expected_sha if expected_sha is not None else info["sha256"],
                "bytes": info["bytes"]}

    candidates = [
        candidate("voice_wav", kind="voice", server_id="9001", original_name="语音_WAV.wav"),
        candidate("voice_amr", kind="voice", server_id="9002", original_name="语音_AMR.amr"),
        candidate("video_mp4", kind="video", server_id="9003", original_name="演示视频.mp4"),
        candidate("video_avi", kind="video", server_id="9004", original_name="演示视频.avi"),
        candidate("report_a", kind="file", server_id="9005", original_name="报告 2026.pdf"),
        candidate("report_b", kind="file", server_id="9006", original_name="报告 2026.pdf"),
        candidate("chinese_txt", kind="file", server_id="9007"),
        candidate("reserved_txt", kind="file", server_id="9008"),
        candidate("long_txt", kind="file", server_id="9009"),
        candidate("report_copy", kind="file", server_id="9010", original_name="报告副本.pdf"),
        candidate("voice_wav", kind="voice", server_id="9012", original_name="误挂到通话的语音"),
        candidate("failed_retry", kind="file", server_id="9015", source_path=str(Path(fixture["raw_dir"]) / "not_there.txt")),
        candidate("conflict_a", kind="file", server_id="9016"),
        candidate("conflict_b", kind="file", server_id="9016"),
        candidate("wrong_digest", kind="file", server_id="9017", expected_sha="0" * 64),
        candidate("report_a", kind="file", server_id="9201", chat="g2@chatroom", original_name="报告 2026.pdf"),
        candidate("voice_wav", kind="voice", local_ref=("message_1.db", "18"), original_name="本地 ID 语音.wav"),
        {"kind": "file", "slot": 0, "message_ref": {}, "original_name": "无可靠引用.txt",
         "source_path": files["chinese_txt"]["path"], "sha256": files["chinese_txt"]["sha256"],
         "bytes": files["chinese_txt"]["bytes"]},
    ]
    return messages, candidates
