"""本地媒体格式识别：魔数初判 + 可选 FFprobe 探测，不联网。

正式模块不依赖 prototype。FFmpeg/FFprobe 是可选外部工具：缺失、超时或
执行失败都只返回稳定的探测结果，不抛异常。所有探测结果字段固定，便于
写入 ``media_objects.probe_json`` 并供播放判定复用。
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess


FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

# 浏览器可直接内播的语音容器；AMR/AMR-WB 需要生成播放副本。
PLAYABLE_VOICE_CONTAINERS = frozenset({"wav", "mp3", "ogg", "flac"})
DERIVATIVE_VOICE_CONTAINERS = frozenset({"amr", "amr-wb"})
# 视频仅 MP4 且编码组合受支持时可内播；AVI/MOV 首版不支持。
PLAYABLE_VIDEO_CODECS = frozenset({"h264", "vp9", "av1"})
PLAYABLE_AUDIO_CODECS = frozenset({"aac", "mp3", "opus", ""})
AUDIO_CONTAINERS = frozenset({"wav", "mp3", "ogg", "amr", "amr-wb", "flac"})
VIDEO_CONTAINERS = frozenset({"mp4", "avi", "mov"})
ATTACHMENT_CONTAINERS = frozenset({"pdf", "png", "jpg", "gif", "webp"})

# ffprobe 结果无论成功失败都包含这些键，避免调用方按 status 分支取字段。
PROBE_KEYS = (
    "status", "error", "format_name", "duration_s", "size", "audio_codec",
    "video_codec", "width", "height", "sample_rate", "channels", "streams",
)


def _resolve_tool(name: str) -> str | None:
    """解析可选外部工具；找不到返回 None，不抛异常。"""
    if not isinstance(name, str) or not name.strip():
        return None
    found = shutil.which(name)
    if found:
        return found
    try:
        candidate = Path(name)
        if candidate.is_file():
            return str(candidate)
    except OSError:
        pass
    return None


def ffmpeg_available(ffmpeg: str = FFMPEG) -> bool:
    """本机是否可找到 FFmpeg（只查可执行文件，不验证编解码器）。"""
    return _resolve_tool(ffmpeg) is not None


def ffprobe_available(ffprobe: str = FFPROBE) -> bool:
    """本机是否可找到 FFprobe（只查可执行文件，不验证解码能力）。"""
    return _resolve_tool(ffprobe) is not None


def sniff_container(path: Path) -> str:
    """按文件头魔数初判容器；读不到文件时返回 ``unreadable``。"""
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
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].decode("ascii", "replace").strip()
        return "mov" if brand == "qt" else "mp4"
    if head.startswith(b"ID3"):
        return "mp3"
    # MPEG 音频帧同步；排除 ADTS AAC（layer 位为 00）。
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0 and (head[1] & 0x06) != 0:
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
    return "bin"


def _empty_probe(status: str, error: str = "") -> dict:
    return {
        "status": status, "error": error, "format_name": "", "duration_s": None,
        "size": 0, "audio_codec": "", "video_codec": "", "width": None,
        "height": None, "sample_rate": None, "channels": None, "streams": [],
    }


def _int_or_none(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _safe_error(text: str, path: Path) -> str:
    """裁剪 FFprobe 错误文本并去掉绝对路径，避免写入数据库时泄露个人目录。"""
    raw = (text or "").strip()
    if not raw:
        return "ffprobe_failed"
    try:
        candidates = {str(path), path.as_posix(), str(path.resolve())}
    except OSError:
        candidates = {str(path), path.as_posix()}
    for value in sorted((item for item in candidates if item), key=len, reverse=True):
        raw = raw.replace(value, "<media>")
    raw = " ".join(raw.split())
    return raw[:300] or "ffprobe_failed"


def ffprobe_media(path: Path, *, ffprobe: str = FFPROBE, timeout: float = 20.0) -> dict:
    """调用可选 FFprobe 读取容器/编码/时长；任何失败都返回稳定字段。"""
    path = Path(path)
    executable = _resolve_tool(ffprobe)
    if executable is None:
        return _empty_probe("probe_unavailable", "ffprobe_not_found")
    try:
        result = subprocess.run(
            [executable, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except FileNotFoundError:
        return _empty_probe("probe_unavailable", "ffprobe_not_found")
    except subprocess.TimeoutExpired:
        return _empty_probe("probe_failed", "ffprobe_timeout")
    except OSError:
        return _empty_probe("probe_unavailable", "ffprobe_exec_failed")
    if result.returncode != 0:
        return _empty_probe("probe_failed", _safe_error(result.stderr or "", path))
    try:
        data = json.loads(result.stdout or "")
    except ValueError:
        return _empty_probe("probe_failed", "ffprobe_invalid_json")
    if not isinstance(data, dict):
        return _empty_probe("probe_failed", "ffprobe_invalid_json")
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    streams = data.get("streams") if isinstance(data.get("streams"), list) else []
    audio = next((item for item in streams if isinstance(item, dict)
                  and item.get("codec_type") == "audio"), {})
    video = next((item for item in streams if isinstance(item, dict)
                  and item.get("codec_type") == "video"
                  and not (isinstance(item.get("disposition"), dict)
                           and item["disposition"].get("attached_pic"))), {})
    duration = fmt.get("duration") or audio.get("duration") or video.get("duration")
    return {
        "status": "ok",
        "error": "",
        "format_name": str(fmt.get("format_name") or ""),
        "duration_s": _float_or_none(duration),
        "size": _int_or_none(fmt.get("size")) or 0,
        "audio_codec": str(audio.get("codec_name") or ""),
        "video_codec": str(video.get("codec_name") or ""),
        "width": _int_or_none(video.get("width")),
        "height": _int_or_none(video.get("height")),
        "sample_rate": _int_or_none(audio.get("sample_rate")),
        "channels": _int_or_none(audio.get("channels")),
        "streams": [
            {"codec_type": str(item.get("codec_type") or ""),
             "codec_name": str(item.get("codec_name") or "")}
            for item in streams if isinstance(item, dict)
        ],
    }


def _unwrap_probe(probe) -> dict:
    if not isinstance(probe, dict):
        return {}
    inner = probe.get("probe")
    return inner if isinstance(inner, dict) else probe


def browser_hint(container: str, probe: dict) -> str:
    """按容器/编码给出浏览器内播提示，不访问网络也不启动浏览器。"""
    container = str(container or "").lower()
    info = _unwrap_probe(probe)
    if container in PLAYABLE_VOICE_CONTAINERS:
        return "likely_playable"
    if container in DERIVATIVE_VOICE_CONTAINERS:
        return "likely_unsupported"
    if container == "mp4":
        if (info.get("video_codec") in PLAYABLE_VIDEO_CODECS
                and info.get("audio_codec") in PLAYABLE_AUDIO_CODECS):
            return "likely_playable"
        return "unknown"
    if container in {"avi", "mov"}:
        return "likely_unsupported"
    return "download_only"


def is_browser_playable(kind: str, container: str, probe: dict | None = None) -> bool:
    """判断原件能否直接内播；文件附件不适用，AMR 等需另生成播放副本。"""
    kind = str(kind or "").lower()
    container = str(container or "").lower()
    info = _unwrap_probe(probe)
    if kind == "file":
        return False
    if kind == "voice":
        return container in PLAYABLE_VOICE_CONTAINERS
    if kind == "video":
        return (container == "mp4"
                and info.get("video_codec") in PLAYABLE_VIDEO_CODECS
                and info.get("audio_codec") in PLAYABLE_AUDIO_CODECS)
    return False


def probe_media(path: Path, *, ffprobe: str = FFPROBE, timeout: float = 20.0) -> dict:
    """魔数初判 + 可选 FFprobe 探测；缺 FFprobe 或文件不可读时不抛异常。"""
    path = Path(path)
    container = sniff_container(path)
    probe = ffprobe_media(path, ffprobe=ffprobe, timeout=timeout)
    if container in VIDEO_CONTAINERS:
        media_type = "video"
    elif container in AUDIO_CONTAINERS:
        media_type = "audio"
    else:
        media_type = "attachment"
    try:
        size = path.stat().st_size if path.is_file() else 0
    except OSError:
        size = 0
    duration_ms = None
    if probe.get("status") == "ok" and probe.get("duration_s") is not None:
        duration_ms = int(round(float(probe["duration_s"]) * 1000))
    return {
        "path": str(path),
        "container": container,
        "media_type": media_type,
        "bytes": int(size),
        "probe_status": probe.get("status") or "probe_failed",
        "probe": probe,
        "duration_ms": duration_ms,
        "browser_hint": browser_hint(container, probe),
        "ffprobe_available": ffprobe_available(ffprobe),
    }


def ffmpeg_version(ffmpeg: str = FFMPEG) -> str:
    """返回 FFmpeg 版本首行；缺失或执行失败返回空字符串。"""
    executable = _resolve_tool(ffmpeg)
    if executable is None:
        return ""
    try:
        result = subprocess.run([executable, "-version"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    lines = (result.stdout or "").splitlines()
    return lines[0].strip() if lines else ""
