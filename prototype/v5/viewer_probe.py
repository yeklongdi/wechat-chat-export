"""生成断网静态网页与本机阅读器网页的媒体原型。"""
from __future__ import annotations

import html
from pathlib import Path
from urllib.parse import quote

from .media_store import copy_stream, safe_export_name


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _size(value) -> str:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    if number >= 1024 * 1024:
        return f"{number / (1024 * 1024):.2f} MiB"
    if number >= 1024:
        return f"{number / 1024:.1f} KiB"
    return f"{number} B"


def _ext(container: str, kind: str) -> str:
    mapping = {"wav": "wav", "mp3": "mp3", "amr": "amr", "amr-wb": "amr", "mp4": "mp4",
               "avi": "avi", "ogg": "ogg", "flac": "flac"}
    return mapping.get(container, "bin" if kind != "file" else "bin")


def _static_view(archive, record: dict, out_dir: Path, used_names: set[str], copied: dict) -> dict:
    kind = record["kind"]
    sha = record.get("preferred_sha256")
    view = {"record": record, "src": "", "playback_src": "", "download_src": "", "name": ""}
    if record["archive_status"] != "saved" or not sha:
        return view
    if kind == "file":
        name = safe_export_name(record["original_name"], sha, used_names)
        relative = f"media/files/{name}"
    else:
        name = f"{kind}_{sha[:8]}.{_ext(record.get('container') or '', kind)}"
        relative = f"media/{kind}/{name}"
    target = out_dir / relative
    if sha not in copied:
        copy_stream(archive.store.object_path(sha), target, expected_sha256=sha)
        copied[sha] = relative
    view["src"] = copied[sha]
    view["download_src"] = copied[sha]
    view["name"] = name
    playback_sha = record.get("playback_sha256")
    if playback_sha and playback_sha != sha:
        if playback_sha not in copied:
            playback_name = f"{kind}_{playback_sha[:8]}_playback.{_ext(record.get('playback_container') or '', kind)}"
            playback_relative = f"media/{kind}/{playback_name}"
            copy_stream(archive.store.object_path(playback_sha), out_dir / playback_relative,
                        expected_sha256=playback_sha)
            copied[playback_sha] = playback_relative
        view["playback_src"] = copied[playback_sha]
    elif record.get("playback_status") == "playable":
        view["playback_src"] = view["src"]
    return view


def _reader_view(record: dict, token: str) -> dict:
    view = {"record": record, "src": "", "playback_src": "", "download_src": "", "name": record["original_name"]}
    if record["archive_status"] != "saved" or not record.get("preferred_sha256"):
        return view
    token_q = quote(token, safe="")
    view["src"] = f"/media/{record['preferred_sha256']}?token={token_q}"
    view["download_src"] = f"/download/{record['id']}?token={token_q}"
    if record.get("playback_sha256"):
        view["playback_src"] = f"/media/{record['playback_sha256']}?token={token_q}"
    return view


def render_viewer_html(views: list[dict], *, mode: str) -> str:
    voice = [view for view in views if view["record"]["kind"] == "voice"]
    video = [view for view in views if view["record"]["kind"] == "video"]
    files = [view for view in views if view["record"]["kind"] == "file"]
    parts = [
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        "<title>v5.0 合成媒体离线原型</title>",
        "<style>body{font-family:system-ui,'Microsoft YaHei',sans-serif;max-width:980px;margin:24px auto;padding:0 16px;line-height:1.6}"
        ".card{border:1px solid #d8dee9;border-radius:10px;padding:14px;margin:12px 0}"
        ".muted{color:#586174}.unsupported{color:#9a4b00}.file-list{padding-left:20px}"
        "audio,video{max-width:100%;display:block;margin:8px 0}button{margin:2px 4px 2px 0}"
        "code{background:#f2f4f8;padding:1px 4px;border-radius:4px}</style></head><body>",
        "<h1>v5.0 合成媒体离线原型</h1>",
        "<p class=\"muted\">仅使用合成数据；未读取真实微信聊天记录。模式：",
        _esc(mode), "。媒体默认不预载、不自动播放。</p>",
    ]
    if not views:
        parts.append("<p>没有已归档媒体。</p>")
    if voice:
        parts.append("<h2>语音</h2>")
        for view in voice:
            record = view["record"]
            dom = f"voice-{record['id']}"
            parts.append(f"<div class=\"card\" data-kind=\"voice\" data-id=\"{record['id']}\">")
            parts.append(f"<div><strong>{_esc(record['original_name'])}</strong> · {_esc(record.get('container'))} · "
                         f"{_size(record.get('bytes'))} · {record.get('duration_ms') or '?'} ms · 归档 {_esc(record['archive_status'])}</div>")
            if record.get("playback_status") == "playable" and view.get("playback_src"):
                parts.append(f"<audio id=\"{dom}\" data-kind=\"voice\" data-container=\"{_esc(record.get('container'))}\" "
                             f"controls preload=\"none\" src=\"{_esc(view['playback_src'])}\"></audio>")
                parts.append(f"<button data-play=\"{dom}\">播放</button><button data-pause=\"{dom}\">暂停</button>")
                if view.get("playback_src") != view.get("src"):
                    parts.append("<p class=\"muted\">原件已保存；浏览器不原生支持该语音容器，播放使用本地 FFmpeg 生成的 WAV 副本。</p>")
            else:
                parts.append("<p class=\"unsupported\">原件已保存，但当前没有可播放副本；不会破坏原件。</p>")
            if view.get("download_src"):
                parts.append(f"<a href=\"{_esc(view['download_src'])}\" download>下载语音原件</a>")
            parts.append("</div>")
    if video:
        parts.append("<h2>视频</h2>")
        for view in video:
            record = view["record"]
            dom = f"video-{record['id']}"
            parts.append(f"<div class=\"card\" data-kind=\"video\" data-id=\"{record['id']}\">")
            parts.append(f"<div><strong>{_esc(record['original_name'])}</strong> · {_esc(record.get('container'))} · "
                         f"{_size(record.get('bytes'))} · {record.get('duration_ms') or '?'} ms · 归档 {_esc(record['archive_status'])}</div>")
            if record.get("playback_status") == "playable" and view.get("playback_src"):
                parts.append(f"<video id=\"{dom}\" data-kind=\"video\" data-container=\"{_esc(record.get('container'))}\" "
                             f"controls preload=\"none\" src=\"{_esc(view['playback_src'])}\"></video>")
                parts.append(f"<button data-play=\"{dom}\">播放</button><button data-pause=\"{dom}\">暂停</button>")
            else:
                parts.append(f"<video id=\"{dom}\" data-kind=\"video\" data-container=\"{_esc(record.get('container'))}\" "
                             f"data-unsupported=\"true\" preload=\"none\" src=\"{_esc(view.get('src') or '')}\"></video>")
                parts.append("<p class=\"unsupported\">此视频容器或编码暂不支持浏览器内播放；原件已保存，可下载后使用本机播放器。</p>")
            if view.get("download_src"):
                parts.append(f"<a href=\"{_esc(view['download_src'])}\" download>下载视频原件</a>")
            parts.append("</div>")
    if files:
        parts.append("<h2>文件附件</h2><ul class=\"file-list\">")
        for index, view in enumerate(files):
            record = view["record"]
            anchor_id = "download-report" if index == 0 and record["original_name"] == "报告 2026.pdf" else f"download-file-{record['id']}"
            parts.append(f"<li data-kind=\"file\" data-id=\"{record['id']}\"><span class=\"file-name\">{_esc(record['original_name'])}</span> · "
                         f"{_size(record.get('bytes'))} · <code>{_esc((record.get('preferred_sha256') or '')[:12])}</code> · "
                         f"归档 {_esc(record['archive_status'])} · <a id=\"{anchor_id}\" href=\"{_esc(view.get('download_src') or '#')}\" download>下载</a></li>")
        parts.append("</ul>")
    parts.append("""<script>
window.__probeErrors = [];
document.querySelectorAll('audio,video').forEach(el => {
  el.addEventListener('play', () => {
    document.querySelectorAll('audio,video').forEach(other => { if (other !== el && !other.paused) other.pause(); });
  });
  el.addEventListener('error', () => { window.__probeErrors.push((el.id || 'media') + ':media_error'); });
});
document.querySelectorAll('[data-play]').forEach(btn => btn.addEventListener('click', () => {
  const el = document.getElementById(btn.dataset.play);
  if (el) { const p = el.play(); if (p && p.catch) p.catch(e => window.__probeErrors.push('play:' + e.name)); }
}));
document.querySelectorAll('[data-pause]').forEach(btn => btn.addEventListener('click', () => {
  const el = document.getElementById(btn.dataset.pause); if (el) el.pause();
}));
</script></body></html>""")
    return "".join(parts)


def render_static_viewer(archive, out_dir: Path) -> dict:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    copied: dict[str, str] = {}
    views = [_static_view(archive, record, out_dir, used_names, copied) for record in archive.records()]
    page = out_dir / "viewer.html"
    page.write_text(render_viewer_html(views, mode="static"), encoding="utf-8")
    return {"viewer": str(page), "files": len(copied), "records": len(views)}


def render_reader_viewer(archive, token: str) -> str:
    views = [_reader_view(record, token) for record in archive.records()]
    return render_viewer_html(views, mode="reader")
