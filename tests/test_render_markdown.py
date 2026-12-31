"""测试精简对话流 Markdown 渲染、默认 HTML+MD 导出以及无 JSON 总览页生成。"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

import export_wechat as exporter
import render_markdown as md_viewer
import render_overview as overview
from test_catalog_and_summary import BODY, GROUP, OWNER, PERSON, TITLE, shard, synthetic_account
from test_image_export import group  # noqa: F401 复用合成图片与账号夹具

IMAGE = "images/0001_012345abcdef.png"
URL = "https://example.invalid/notes?a=1&b=2"


def sample_data(*messages, title="周末读书会"):
    return {
        "metadata": {
            "chat": title,
            "chat_type": "group",
            "range_start_inclusive": "2026-10-22T09:00:00+08:00",
            "range_end_exclusive": "2026-10-23T18:00:00+08:00",
        },
        "messages": list(messages),
    }


def test_markdown_conversation_flow_dates_quotes_forwards_and_cards(tmp_path):
    (tmp_path / "images").mkdir()
    (tmp_path / IMAGE).write_bytes(b"fake-png")
    record = sample_data(
        {"time": "2026-10-22T09:05:12+08:00", "sender": "小林", "sender_role": "contact",
         "sender_username": "HIDDEN_WXID", "source_database": "HIDDEN_DB", "type": "文本", "content": "早安\n第二行正文"},
        {"time": "2026-10-22T09:06:00+08:00", "sender": "系统", "sender_role": "system",
         "local_type": "10000", "type": "系统消息", "content": "小林加入了群聊"},
        {"time": "2026-10-22T09:10:00+08:00", "sender": "我", "sender_role": "self", "type": "引用消息",
         "content": "同意！",
         "reference": {"display_sender": "小林", "content": "明早九点开会。\n请带上文档。", "type": "1"}},
        {"time": "2026-10-22T09:12:00+08:00", "sender": "小林", "sender_role": "contact", "type": "图片",
         "image_export": {"status": "exported", "variant": "original", "relative_path": IMAGE}},
        {"time": "2026-10-22T09:15:00+08:00", "sender": "小林", "sender_role": "contact", "type": "链接分享",
         "app_message": {"kind": "link", "label": "链接分享", "title": "项目方案", "description": "概要说明",
                         "source": "公众号", "url": URL}},
        {"time": "2026-10-22T09:16:00+08:00", "sender": "小林", "sender_role": "contact", "type": "链接分享",
         "app_message": {"kind": "link", "label": "链接分享", "title": "坏链接", "url": "javascript:alert(1)"}},
        {"time": "2026-10-23T14:20:00+08:00", "sender": "张三", "sender_role": "contact", "type": "聊天记录",
         "app_message": {"kind": "chat_history", "title": "讨论记录"},
         "forwarded_messages": [
             {"time": "2026-10-20T08:30:00+08:00", "sender": "王五", "type": "文字", "content": "原始发言",
              "reference": {"display_sender": "赵六", "content": "原引用"}},
             {"time": "2026-10-20T08:35:00+08:00", "sender": "张三", "type": "文件", "content": "[文件] 方案.pdf"},
         ]},
    )
    doc = md_viewer.render_markdown_document(record, base_dir=tmp_path)
    assert doc.startswith("# 周末读书会\n")
    assert "## 2026-10-22" in doc and "## 2026-10-23" in doc
    assert "**09:05 小林**：早安\n第二行正文" in doc
    assert "- *09:06* [系统] 小林加入了群聊" in doc
    assert "**09:10 我**：同意！\n> 引用 小林：明早九点开会。\n> 请带上文档。" in doc
    assert f"**09:12 小林**：![原图]({IMAGE})" in doc
    assert f"**09:15 小林**：[链接分享] [项目方案]({URL})" in doc
    assert "概要说明｜来源：公众号" in doc
    assert "javascript:alert" not in doc
    assert "**14:20 张三**：[合并转发] 讨论记录（2 条）" in doc
    assert "> **[2026-10-20 08:30] 王五**：原始发言\n> > 引用 赵六：原引用" in doc
    assert "> **[2026-10-20 08:35] 张三**：\\[文件\\] 方案.pdf" in doc
    assert "HIDDEN_WXID" not in doc and "HIDDEN_DB" not in doc


def test_markdown_escapes_raw_html_comments_and_untrusted_syntax(tmp_path):
    attack = "<img src=x onerror=alert(1)><!-- ![track](https://evil.invalid/p.png) **bold**"
    record = sample_data(
        {"time": "2026-10-22T09:01:00+08:00", "sender": attack, "sender_role": "contact",
         "type": "文本", "content": attack,
         "reference": {"display_sender": attack, "content": "<script>alert(1)</script><!--"}},
        {"time": "2026-10-22T09:02:00+08:00", "sender": "我", "sender_role": "self",
         "type": "文本", "content": "## 假标题\n后续消息仍然可见"},
        {"time": "2026-10-22T09:03:00+08:00", "sender": "张三", "sender_role": "contact",
         "type": "聊天记录", "app_message": {"kind": "chat_history", "title": attack},
         "forwarded_messages": [
             {"time": "2026-10-20T08:00:00+08:00", "sender": attack, "type": "文字", "content": attack},
         ]},
        title=attack,
    )
    doc = md_viewer.render_markdown_document(record, base_dir=tmp_path)
    assert "<img" not in doc
    assert "<script" not in doc
    assert "<!--" not in doc
    assert "![track](https://evil.invalid/p.png)" not in doc
    assert "&lt;img" in doc and "&lt;!--" in doc and "&lt;script&gt;" in doc
    assert "\\## 假标题" in doc
    assert "后续消息仍然可见" in doc


def test_markdown_encodes_link_and_attachment_destinations(tmp_path):
    files_dir = tmp_path / "media" / "files"
    files_dir.mkdir(parents=True)
    attachment = "media/files/report (1).pdf"
    (tmp_path / attachment).write_bytes(b"%PDF-1.4")
    card_url = "https://example.invalid/path/a)b(c"
    record = sample_data(
        {"time": "2026-10-22T09:10:00+08:00", "sender": "小林", "sender_role": "contact",
         "type": "链接分享",
         "app_message": {"kind": "link", "label": "链接分享", "title": "带括号链接", "url": card_url}},
        {"time": "2026-10-22T09:11:00+08:00", "sender": "小林", "sender_role": "contact",
         "type": "文件", "content": "[文件] report (1).pdf",
         "media": [{"id": "m1", "kind": "file", "original_name": "report (1).pdf",
                    "archive_status": "saved", "playback_status": "not_applicable",
                    "download_path": attachment, "bytes": 8}]},
    )
    doc = md_viewer.render_markdown_document(record, base_dir=tmp_path)
    assert "[带括号链接](https://example.invalid/path/a%29b%28c)" in doc
    assert "[report \\(1\\).pdf](media/files/report%20%281%29.pdf)" in doc


def test_overview_skips_html_folder_with_malformed_row_time(tmp_path):
    import render_html as html_viewer

    good_dir = tmp_path / "good_chat"
    good_dir.mkdir()
    good_data = sample_data({"time": "2026-10-22T09:00:00+08:00", "sender": "我",
                             "sender_role": "self", "type": "文本", "content": "正常消息"}, title="正常会话")
    html_viewer.write_html_from_data(good_data, good_dir / "聊天记录.html")

    bad_dir = tmp_path / "bad_chat"
    bad_dir.mkdir()
    bad_data = sample_data({"time": "2026-10-22T09:05:00+08:00", "sender": "我",
                            "sender_role": "self", "type": "文本", "content": "异常消息"}, title="异常会话")
    bad_html = html_viewer.write_html_from_data(bad_data, bad_dir / "聊天记录.html")
    corrupted = bad_html.read_text(encoding="utf-8").replace('"time":"2026-10-22T09:05:00+08:00"', '"time":123', 1)
    bad_html.write_text(corrupted, encoding="utf-8")

    built = overview.build_overview(tmp_path)
    assert built["status"] == "complete"
    assert built["chat_count"] == 1
    assert built["message_count"] == 1
    assert built["skipped"] == ["bad_chat"]


def test_markdown_standalone_cli_and_overwrite(tmp_path):
    source = tmp_path / "聊天记录.json"
    source.write_text(json.dumps(sample_data({"time": "2026-10-22T09:00:00+08:00", "sender": "我",
                                              "sender_role": "self", "type": "文本", "content": "你好"}),
                                 ensure_ascii=False), encoding="utf-8")
    target = source.with_suffix(".md")
    res = subprocess.run([sys.executable, "-B", "-S", md_viewer.__file__, str(tmp_path)],
                         encoding="utf-8", capture_output=True, timeout=15)
    assert res.returncode == 0 and not res.stderr
    info = json.loads(res.stdout)
    assert info["status"] == "complete" and Path(info["markdown_file"]) == target
    assert info["markdown_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    assert "**09:00 我**：你好" in target.read_text(encoding="utf-8")
    dup = subprocess.run([sys.executable, "-B", "-S", md_viewer.__file__, str(source)],
                         encoding="utf-8", capture_output=True, timeout=15)
    assert dup.returncode == 1 and json.loads(dup.stderr)["error_code"] == "file_exists"
    over = subprocess.run([sys.executable, "-B", "-S", md_viewer.__file__, str(source), "--overwrite"],
                          encoding="utf-8", capture_output=True, timeout=15)
    assert over.returncode == 0


def test_default_export_generates_md_html_overview_without_json_or_txt(group, tmp_path, capsys):
    storage, _ = group
    out = tmp_path / "out"
    assert exporter.main(["--db-dir", str(storage), "--chat", GROUP, "--output-root", str(out),
                          "--start", "1970-01-01T00:01:40Z", "--end", "1970-01-01T00:02:00Z",
                          "--include-images"]) == 0
    result = json.loads(capsys.readouterr().out)
    folder = Path(result["output_dir"])
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["images", "聊天记录.html", "聊天记录.md", "验证报告.json"]
    assert "json_file" not in result and "text_file" not in result
    assert result["markdown_exported"] is True and result["html_exported"] is True
    assert result["json_exported"] is False and result["text_exported"] is False
    md_text = Path(result["markdown_file"]).read_text(encoding="utf-8")
    assert "![原图](images/" in md_text and "![缩略图](images/" in md_text
    assert "始终保留文字" in md_text and "SECRET_TRANSPORT" not in md_text
    # 即使没有 聊天记录.json，总览页也能成功生成与离线重建
    overview_file = Path(result["overview_file"])
    assert overview_file == out / "全部聊天.html" and overview_file.is_file()
    rebuilt = overview.build_overview(out)
    assert rebuilt["status"] == "complete" and rebuilt["chat_count"] == 1 and rebuilt["message_count"] == 9
    assert rebuilt["skipped"] == []


def test_markdown_tampering_caught_by_validation(tmp_path):
    msg = exporter.format_message(dict(local_type=1, local_id=1, server_id=2, create_time=1700000001,
                                       sender_username=OWNER, message_content=BODY), OWNER, "fixture")
    result = exporter.save_chat(dict(name=TITLE, username=GROUP, type="group"), [msg], [], 0, 1700000100,
                                tmp_path, True)
    md_path = Path(result["markdown_file"])
    html_path = Path(result["html_file"])
    data = {"metadata": {"chat": TITLE, "chat_username": GROUP, "chat_type": "group",
                         "message_count": 1, "forwarded_message_count": 0,
                         "unresolved_sender_count": 0, "unresolved_reference_count": 0,
                         "range_start_inclusive": result["range_start_inclusive"],
                         "range_end_exclusive": result["range_end_exclusive"],
                         "media_summary": result["media_summary"]},
            "messages": [msg]}
    md_path.write_text("# 被篡改", encoding="utf-8")
    with pytest.raises(ValueError, match="Markdown"):
        exporter.validate_exports(None, None, html_path, md_path, data)


def test_format_flags_and_conflicts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(exporter, "LocalAccount", lambda *_: pytest.fail("不应访问账号"))
    monkeypatch.setattr(exporter, "detect_wechat_version", lambda: None)
    assert exporter.main(["--no-html", "--no-md"]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_arguments"
    for bad_flag in ("--html", "--no-html", "--md", "--no-md", "--json", "--txt"):
        assert exporter.main([bad_flag, "--list-chats"]) == 2
        assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_arguments"


def test_explicit_json_and_txt_flags(tmp_path, monkeypatch, capsys):
    rows = [(1, 11, 1700000001, 1, 2, BODY)]
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON))})
    out = tmp_path / "explicit"
    assert exporter.main(["--db-dir", str(storage), "--chat", GROUP, "--all-history",
                          "--output-root", str(out), "--json", "--txt", "--no-html"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["json_exported"] and result["text_exported"] and result["markdown_exported"]
    assert not result["html_exported"] and "overview_file" not in result
    assert Path(result["json_file"]).is_file() and Path(result["text_file"]).is_file()
    assert Path(result["markdown_file"]).is_file()
