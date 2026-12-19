"""只用临时合成导出目录，验证“全部聊天.html”总览网页。"""
import json
import hashlib
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from urllib.parse import quote

import pytest

import render_overview as overview
from test_render_html import ATTACK, IMAGE, URL

PREFIX = '<script id="overview-data" type="application/json">'


def make_export(root, folder, title, messages, *, report=None, chat_type="group",
                metadata=None):
    target = root / folder
    target.mkdir(parents=True, exist_ok=True)
    meta = {
        "chat": title, "chat_type": chat_type, "chat_username": "HIDDEN_ACCOUNT",
        "range_start_inclusive": "2026-12-19T03:51:25+08:00",
        "range_end_exclusive": "2026-12-20T03:51:25+08:00",
        "message_count": len(messages), "unresolved_sender_count": 0,
        "unresolved_reference_count": 0, "media_summary": {},
    }
    if metadata:
        meta.update(metadata)
    (target / "聊天记录.json").write_text(
        json.dumps({"metadata": meta, "messages": messages}, ensure_ascii=False), encoding="utf-8")
    if report is not None:
        (target / "验证报告.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    return target


def sample_root(root: Path) -> Path:
    """三个普通会话、一个无消息会话、一个损坏目录和一个无关目录。"""
    (root / "images").mkdir(parents=True)
    image_dir = root / "读书会 #1_20261220_000000_aaaaaa" / "images"
    image_dir.mkdir(parents=True)
    (image_dir / "0001_012345abcdef.png").write_bytes(b"fixture")
    make_export(root, "读书会 #1_20261220_000000_aaaaaa", "读书会 #1", [
        {"sender": "小林", "content": "周日见，记得带上书。\n集合地点  " + URL, "type": "文本",
         "time": "2026-12-19T10:00:00+08:00", "server_id": "901", "sender_username": "HIDDEN_ACCOUNT"},
        {"sender": "我", "sender_role": "self", "content": "九点可以吗？", "type": "文本",
         "time": "2026-12-19T10:01:00+08:00",
         "reference": {"sender": "小林", "content": "周日见，记得带上书。", "svrid": "901"}},
        {"sender": "阿青", "type": "图片", "time": "2026-12-19T10:02:00+08:00",
         "image_export": {"status": "exported", "variant": "original", "relative_path": IMAGE}},
        {"sender": "阿青", "type": "图片", "time": "2026-12-19T10:03:00+08:00",
         "image_export": {"status": "missing"}},
        {"sender": "我", "sender_role": "self", "time": "2026-12-19T10:04:00+08:00",
         "content": "ATTACK", "app_message": {"kind": "link", "label": "链接", "title": ATTACK,
                                              "description": "描述", "source": "来源", "url": URL}},
        {"sender": "系统", "sender_role": "system", "content": "小林修改了群公告",
         "time": "2026-12-19T10:05:00+08:00"},
    ], report={"status": "passed", "message_count": 6, "completeness": "complete"})
    make_export(root, "空会话_20261220_000000_bbbbbb", "空会话", [], chat_type="private",
                report={"status": "passed", "message_count": 0, "completeness": "empty"})
    make_export(root, "部分会话_20261220_000000_cccccc", "部分会话", [
        {"sender": "我", "sender_role": "self", "content": "部分完成的消息", "type": "文本",
         "time": "2026-12-20T01:00:00+08:00", "unresolved_sender_count": 0},
    ], chat_type="private", metadata={"unresolved_sender_count": 2,
                                      "media_summary": {"other_media_not_exported": 3}},
                report={"status": "passed", "message_count": 1, "completeness": "partial"})
    make_export(root, "未校验_20261220_000000_dddddd", "未校验", [
        {"sender": "我", "sender_role": "self", "content": "未校验的消息", "type": "文本",
         "time": "2026-12-20T02:00:00+08:00"},
    ], chat_type="private")
    broken = root / "损坏_20261220_000000_eeeeee"
    broken.mkdir()
    (broken / "聊天记录.json").write_text("{", encoding="utf-8")
    (root / "无关目录").mkdir()
    return root


def payload(document: str) -> dict:
    raw = document.split(PREFIX, 1)[1].split("</script>", 1)[0]
    assert not set("<>&\u2028\u2029").intersection(raw)
    return json.loads(raw)


def test_build_overview_merges_checks_and_escapes(tmp_path):
    root = sample_root(tmp_path / "exports")
    result = overview.build_overview(root)
    target = root / overview.OVERVIEW_NAME
    assert result["overview_file"] == str(target) and target.is_file()
    assert result["chat_count"] == 4 and result["nonempty_chats"] == 3 and result["empty_chats"] == 1
    assert result["message_count"] == 8
    assert result["skipped"] == ["损坏_20261220_000000_eeeeee"]
    assert result["html_bytes"] == target.stat().st_size
    assert result["html_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    document = target.read_text(encoding="utf-8")
    assert overview.CSP in document and document.count("</script>") == 2
    assert "<script>alert" not in document and "HIDDEN_ACCOUNT" not in document
    assert "sender_username" not in document and "chat_username" not in document
    data = payload(document)
    assert data["totals"] == {
        "chats": 4, "active": 3, "empty": 1, "messages": 8,
        "images_total": 2, "images_available": 1, "images_missing": 0,
        "other_media": 3, "media_missing": 0, "validation_passed": 3,
        "validation_missing": 1, "validation_failed": 0, "partial": 1,
        "unresolved_senders": 2, "unresolved_references": 0, "pending_conflicts": 0,
    }
    chats = data["chats"]
    assert [chat["title"] for chat in chats] == ["未校验", "部分会话", "读书会 #1", "空会话"]
    assert [chat["validation"] for chat in chats] == ["missing", "passed", "passed", "passed"]
    assert [chat["completeness"] for chat in chats] == ["unknown", "partial", "complete", "empty"]
    reading = chats[2]
    prefix = quote("读书会 #1_20261220_000000_aaaaaa", safe="")
    assert "%20%23" in prefix and " " not in prefix and "#" not in prefix
    assert prefix.endswith("/") is False and prefix + "/" + IMAGE in document
    assert reading["stats"] == {
        "messages": 6, "images_total": 2, "images_available": 1, "images_missing": 0,
        "other_media": 0, "media_missing": 0, "unresolved_senders": 0,
        "unresolved_references": 0, "pending_conflicts": 0,
    }
    rows = reading["messages"]
    assert rows[0]["content"] == "周日见，记得带上书。\n集合地点  " + URL
    assert rows[0]["kind"] == "card" or rows[0]["content"].startswith("周日见")
    assert rows[2]["relative_path"] == prefix + "/" + IMAGE
    assert rows[3]["content"] == "[图片(本地缺失)]"
    assert rows[4]["content"] == ATTACK
    assert rows[5]["kind"] == "system"
    assert "HIDDEN" not in json.dumps(data, ensure_ascii=False)
    # 再次生成同一目标时原子替换，不留下临时文件。
    again = overview.build_overview(root)
    assert again["overview_file"] == str(target)
    assert not list(root.glob(".overview-*.tmp"))
    assert target.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_cli_and_target_checks(tmp_path, capsys):
    root = sample_root(tmp_path / "exports")
    result = subprocess.run([sys.executable, "-B", "-S", overview.__file__, str(root)],
                            encoding="utf-8", capture_output=True, timeout=20)
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout)
    assert output["status"] == "complete" and output["overview_file"] == str(root / overview.OVERVIEW_NAME)
    assert output["skipped"] == ["损坏_20261220_000000_eeeeee"]
    assert (root / overview.OVERVIEW_NAME).is_file()

    outside = tmp_path / "other" / overview.OVERVIEW_NAME
    outside.parent.mkdir()
    assert overview.main([str(root), "--output", str(outside)]) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "failed" and error["error_code"] == "overview_failed"
    assert not outside.exists()

    assert overview.main([str(tmp_path / "missing")]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "overview_failed"
    empty = tmp_path / "empty"
    empty.mkdir()
    assert overview.main([str(empty)]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "no_exports"
    with pytest.raises(SystemExit) as error:
        overview.main([])
    assert error.value.code == 2
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_arguments"

    # 目标位置是目录或链接时拒绝覆盖。
    blocked = sample_root(tmp_path / "blocked")
    (blocked / overview.OVERVIEW_NAME).mkdir()
    with pytest.raises(overview.OverviewError):
        overview.build_overview(blocked)


def _png(width=240, height=120):
    def chunk(tag, binary):
        return struct.pack(">I", len(binary)) + tag + binary + struct.pack(">I", zlib.crc32(tag + binary))

    pixels = (b"\0" + b"\x88\x9a\x90" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def browser_root(root: Path) -> Path:
    """给真实浏览器测试准备足够丰富的合成导出目录。"""
    folder = "阅读小组_20261220_000000_aaaaaa"
    target = root / folder
    (target / "images").mkdir(parents=True)
    (target / IMAGE).write_bytes(_png())
    rows = [
        {"sender": "小林", "content": "周日见，记得带上书。\n集合地点  " + URL, "type": "文本",
         "time": "2026-12-12T23:54:00+08:00", "server_id": "901"},
        {"sender": "我", "sender_role": "self", "content": "九点可以吗？", "type": "文本",
         "time": "2026-12-12T23:55:00+08:00",
         "reference": {"sender": "小林", "content": "周日见，记得带上书。", "svrid": "901"}},
        {"sender": "系统", "sender_role": "system", "content": "小林修改了群公告",
         "time": "2026-12-12T23:56:00+08:00"},
        {"sender": "阿青", "content": "上周的读书笔记", "type": "文本",
         "time": "2026-12-12T23:57:00+08:00",
         "app_message": {"kind": "chat_history", "title": "上周的读书笔记"},
         "forwarded_messages": [
             {"time": "2026-12-03T12:00:00+08:00", "sender": "小林", "type": "文字", "content": "读完了"},
             {"time": "2026-12-06T11:00:00+08:00", "sender": "阿青", "type": "文字", "content": "摘录[1]",
              "reference": {"content": "第一章"}}]},
        {"sender": "阿青", "type": "图片", "time": "2026-12-13T00:00:00+08:00",
         "image_export": {"status": "exported", "variant": "original", "relative_path": IMAGE}},
        {"sender": "小林", "type": "图片", "time": "2026-12-13T00:01:00+08:00",
         "image_export": {"status": "missing"}},
        {"sender": "我", "sender_role": "self", **{
            "app_message": {"label": "链接分享", "title": "书单", "description": "冬季选读", "source": "书店", "url": URL}},
         "time": "2026-12-13T00:02:00+08:00"},
        {"sender": "我", "sender_role": "self", "content": ATTACK + " javascript:bad file:///secret " + "x" * 500,
         "time": "2026-12-13T00:03:00+08:00"},
        {"sender": "阿青", "app_message": {"title": "危险链接", "url": "javascript:alert(1)"},
         "time": "2026-12-13T00:04:00+08:00"},
    ]
    rows.extend({"sender": "小林", "content": f"记录 {n}", "time": "2026-12-13T00:05:00+08:00"}
                for n in range(len(rows), 18))
    make_export(root, folder, "阅读小组", rows,
                report={"status": "passed", "message_count": len(rows), "completeness": "complete"},
                metadata={"range_start_inclusive": "2026-12-12T23:54:00+08:00",
                          "range_end_exclusive": "2026-12-13T00:06:00+08:00"})
    make_export(root, "空会话_20261220_000000_bbbbbb", "空会话", [], chat_type="private",
                report={"status": "passed", "message_count": 0, "completeness": "empty"})
    make_export(root, "部分会话_20261220_000000_cccccc", "部分会话", [
        {"sender": "我", "sender_role": "self", "content": "部分完成的消息", "type": "文本",
         "time": "2026-12-20T01:00:00+08:00"},
    ], chat_type="private", metadata={"unresolved_sender_count": 2,
                                      "media_summary": {"other_media_not_exported": 3}},
                report={"status": "passed", "message_count": 1, "completeness": "partial"})
    overview.build_overview(root)
    return root


def test_overview_browser(tmp_path):
    if not shutil.which("node") or subprocess.run(
        ["node", "-e", "require.resolve('playwright')"], capture_output=True
    ).returncode:
        pytest.skip("可选的浏览器交互测试需要 Node 和 Playwright")
    root = browser_root(tmp_path / "exports")
    result = subprocess.run(["node", Path(__file__).with_name("overview_browser.cjs"), str(root)],
                            timeout=90)
    if result.returncode == 77:
        pytest.skip("可选的浏览器交互测试需要本机 Chrome")
    assert result.returncode == 0
