"""本地媒体格式识别：魔数初判 + 可选 FFprobe 探测，不联网。"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess


def sniff_container(path: Path) -> str:
    path = Path(path)
    try:
        with path.open("rb") as stream:
            head = stream.read(64)
    except OSError:
        return "unreadable"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"RIFF") and head[8:12] == b"AVI ":
        return "avi"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].decode("ascii", "replace").strip()
        return "mp4" if brand not in {"qt  "} else "mov"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"#!AMR-WB\n"):
        return "amr-wb"
    if head.startswith(b"#!AMR\n"):
        return "amr"
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp"
    return "bin"


def ffprobe_media(path: Path, *, ffprobe: str = "ffprobe", timeout: float = 20.0) -> dict:
    executable = shutil.which(ffprobe) or ffprobe
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except FileNotFoundError:
        return {"status": "probe_unavailable", "error": "ffprobe_not_found"}
    except subprocess.TimeoutExpired:
        return {"status": "probe_failed", "error": "ffprobe_timeout"}
    if result.returncode != 0:
        return {"status": "probe_failed", "error": (result.stderr or "ffprobe_failed").strip()[:300]}
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return {"status": "probe_failed", "error": "ffprobe_invalid_json"}
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    streams = data.get("streams") if isinstance(data.get("streams"), list) else []
    audio = next((item for item in streams if item.get("codec_type") == "audio"), {})
    video = next((item for item in streams if item.get("codec_type") == "video"), {})
    duration = fmt.get("duration") or audio.get("duration") or video.get("duration")
    try:
        duration_s = float(duration) if duration not in (None, "") else None
    except (TypeError, ValueError):
        duration_s = None
    return {
        "status": "ok", "format_name": fmt.get("format_name", ""),
        "duration_s": duration_s, "size": int(fmt.get("size") or 0),
        "audio_codec": audio.get("codec_name", ""), "video_codec": video.get("codec_name", ""),
        "width": video.get("width"), "height": video.get("height"),
        "sample_rate": audio.get("sample_rate"), "channels": audio.get("channels"),
        "streams": [{"codec_type": item.get("codec_type", ""), "codec_name": item.get("codec_name", "")}
                    for item in streams],
    }


def browser_hint(container: str, probe: dict) -> str:
    if container in {"wav", "mp3", "ogg"}:
        return "likely_playable"
    if container in {"amr", "amr-wb"}:
        return "likely_unsupported"
    if container == "mp4":
        if probe.get("video_codec") in {"h264", "vp9", "av1"} and probe.get("audio_codec") in {"aac", "mp3", "opus", ""}:
            return "likely_playable"
        return "unknown"
    if container in {"avi", "mov"}:
        return "likely_unsupported"
    return "download_only"


def probe_media(path: Path, *, ffprobe: str = "ffprobe") -> dict:
    path = Path(path)
    container = sniff_container(path)
    probe = ffprobe_media(path, ffprobe=ffprobe)
    if container in {"wav", "mp3", "ogg", "amr", "amr-wb", "mp4", "avi", "mov", "flac"}:
        media_type = "video" if container in {"mp4", "avi", "mov"} else "audio"
    elif container in {"pdf", "png", "jpg", "gif", "webp"}:
        media_type = "attachment"
    else:
        media_type = "attachment"
    duration_ms = None
    if probe.get("status") == "ok" and probe.get("duration_s") is not None:
        duration_ms = int(round(probe["duration_s"] * 1000))
    return {
        "path": str(path), "container": container, "media_type": media_type,
        "bytes": path.stat().st_size if path.is_file() else 0,
        "probe_status": probe.get("status"), "probe": probe,
        "duration_ms": duration_ms, "browser_hint": browser_hint(container, probe),
    }


def ffmpeg_version(ffmpeg: str = "ffmpeg") -> str:
    executable = shutil.which(ffmpeg) or ffmpeg
    try:
        result = subprocess.run([executable, "-version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return (result.stdout or "").splitlines()[0].strip() if result.stdout else ""
