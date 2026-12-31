"""只用临时合成记录。独立入口以 -S 运行，确认不依赖微信或第三方包。"""
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
from types import SimpleNamespace
import zlib

import pytest

import export_wechat as exporter
import render_html as viewer
from test_catalog_and_summary import BODY, GROUP, OWNER, PERSON, TITLE, shard, synthetic_account
from test_image_export import group  # noqa: F401 复用合成图片、索引和账号夹具

CSP = """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' data:; media-src 'self' file:; style-src 'unsafe-inline'; script-src 'unsafe-inline';">"""
ATTACK = """</title><script>alert(1)</script></script><img src=x onerror=alert(1)><!--&"'\u2028\u2029{{payload}}"""
IMAGE = "images/0001_012345abcdef.png"
URL = "https://example.invalid/notes?a=1&b=2"


def data(*messages, title="周末读书会"):
    return {"metadata": {"chat": title, "chat_type": "group"}, "messages": list(messages)}


def payload(document):
    raw = document.split('<script id="chat-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    assert not set("<>&\u2028\u2029").intersection(raw)
    return json.loads(raw)["messages"]


def image(path=IMAGE, variant="original"):
    return {"type": "图片", "content": "[图片] " + path,
            "image_export": {"status": "exported", "variant": variant, "relative_path": path}}


def test_xss_and_offline():
    message = {"sender": ATTACK, "content": ATTACK, "reference": {"sender": ATTACK, "content": ATTACK},
               "sender_username": "HIDDEN_ACCOUNT", "source_database": "HIDDEN_DB"}
    record = data(message, {"forwarded_messages": [message]}, {"app_message": {
        "title": ATTACK, "source": ATTACK, "description": ATTACK, "thumb_url": URL}}, title=ATTACK)
    record["metadata"].update(range_start_inclusive=ATTACK, range_end_exclusive=ATTACK)
    doc = viewer.render_html_document(record)
    assert CSP in doc and "<title>" + html.escape(ATTACK, quote=True) + "</title>" in doc
    assert doc.count("</script>") == 2
    assert not re.search(r"<(link|img|iframe|base)\b|<script[^>]+\bsrc=|@import|@font-face|url\(\s*https?:", doc, re.I)
    for bad in ("<!--", "<script>alert", "innerHTML", "outerHTML", "insertAdjacentHTML",
                "document.write", "fetch(", "XMLHttpRequest", URL, "HIDDEN_"):
        assert bad not in doc
    for escaped in (r"\u003c", r"\u003e", r"\u0026", r"\u2028", r"\u2029"):
        assert escaped in doc
    rows = payload(doc)
    assert rows[0]["content"] == rows[0]["reference"]["display_sender"] == ATTACK
    assert rows[1]["forwarded_messages"][0]["reference"]["content"] == rows[2]["source"] == ATTACK


@pytest.mark.parametrize("url", ["javascript:alert(1)", "DATA:text/html,x", "vbscript:unsafe", "file:///secret",
                                 "//host/path", "httPs://", "https:///empty", "http://[", "https://a:99999/x",
                                 "https://a\njavascript:x", r"https:\\example.invalid"])
def test_card_drops_unsafe_urls_and_untrusted_summary(url):
    doc = viewer.render_html_document(data({"content": url, "app_message": {"url": url, "summary": url}}))
    assert payload(doc)[0]["url"] == ""
    assert url not in doc


@pytest.mark.parametrize("path", ["../x.jpg", "images/../../secret.jpg", "/tmp/" + IMAGE, "C:/" + IMAGE,
                                  "file:///" + IMAGE, "https://host/" + IMAGE, IMAGE + ".svg", IMAGE + "\n",
                                  IMAGE.replace("/", "\\"), IMAGE.upper(), IMAGE.replace("0001", "1"), IMAGE + "?a"])
def test_reject_bad_paths_even_without_base_dir(path):
    row = payload(viewer.render_html_document(data(image(path))))[0]
    assert "relative_path" not in row and row["content"] == "[图片(本地缺失)]"


@pytest.mark.parametrize("directory", [True, False])
def test_reject_symlinks_even_inside_export(tmp_path, monkeypatch, directory):
    path = tmp_path / IMAGE
    path.parent.mkdir()
    path.write_bytes(b"fixture")
    record = data(image())
    assert payload(viewer.render_html_document(record, base_dir=tmp_path))[0]["relative_path"] == IMAGE
    link = path.parent if directory else path
    real = link.rename(link.with_name("real"))
    try:
        link.symlink_to(real, target_is_directory=directory)
    except OSError:  # Windows 未开启创建符号链接权限时模拟相同 lstat 结果。
        real.rename(link)
        original = Path.lstat
        monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFLNK) if p == link else original(p))
    assert IMAGE not in viewer.render_html_document(record, base_dir=tmp_path)


def test_images_and_missing_files(tmp_path):
    record = data(image(), image(variant="thumbnail"), {"type": "图片"},
                  {"image_export": {"status": "missing"}},
                  {"image_export": {"status": "failed", "reason": "decode_failed"}})
    rows = payload(viewer.render_html_document(record))
    assert [r["content"] for r in rows] == ["原图", "缩略图", "[图片]", "[图片(本地缺失)]", "[图片(导出失败: decode_failed)]"]
    assert IMAGE not in viewer.render_html_document(record, base_dir=tmp_path)
    (tmp_path / "images").mkdir()
    (tmp_path / IMAGE).touch()
    assert IMAGE not in viewer.render_html_document(record, base_dir=tmp_path)


def test_text_reference_and_system_fields():
    # 超出 JS 安全整数范围的消息 ID 也须准确关联。
    sid = 9007199254740993
    doc = viewer.render_html_document(data(
        dict(sender="小林", display_sender="小林 (a)", server_id=sid, type="文本", content="两行\n  " + URL),
        dict(sender="我", content="收到", reference=dict(display_sender="小林 (a)", svrid=sid, content="两行")),
        dict(sender="系统", local_type=10000, content="加入群聊"),
        dict(sender="我", forwarded_messages=[dict(content="回复", reference=dict(content="来源缺失"))])))
    text, reply, system, forward = payload(doc)
    assert [row["kind"] for row in (text, reply, system, forward)] == ["text", "quote", "system", "forward"]
    assert text["content"] == "两行\n  " + URL
    assert reply["reference"]["display_sender"] == text["display_sender"] == "小林 (a)"
    assert reply["reference"]["svrid"] == text["server_id"] == str(sid)
    assert forward["forwarded_messages"][0]["reference"]["display_sender"] == "引用来源未知"


@pytest.mark.parametrize("kind,label", [("link", "链接分享"), ("file", "文件"), ("finder", "视频号"),
                                       ("mini_program", "小程序"), ("payment", "转账/收款"), ("red_packet", "红包")])
def test_share(kind, label):
    card = dict(kind=kind, label=label, title="标题", description="描述", source="来源", url=URL)
    row = payload(viewer.render_html_document(data({"app_message": card})))[0]
    assert (row["kind"], row["type"], row["content"], row["description"], row["source"], row["url"]) == (
        "card", label, "标题", "描述", "来源", URL)


def cli(*args):
    return subprocess.run([sys.executable, "-B", "-S", viewer.__file__, *args],
                          encoding="utf-8", capture_output=True, timeout=15)


def test_cli_and_overwrite(tmp_path):
    source = tmp_path / "聊天记录.json"
    source.write_text(json.dumps(data({"content": "你好"})), encoding="utf-8")
    target = source.with_suffix(".html")
    result = cli(tmp_path)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {"status": "complete", "message_count": 1, "html_file": str(target),
                                        "html_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                                        "html_bytes": target.stat().st_size}
    target.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        viewer.write_html_export(source)
    error = cli(source)
    assert error.returncode == 1 and json.loads(error.stderr)["error_code"] == "file_exists"
    assert target.read_bytes() == b"keep"
    assert cli(source, "--overwrite").returncode == 0
    other = tmp_path / "自定义.html"
    assert cli(source, "--output", other).returncode == 0
    assert other.read_bytes() == target.read_bytes() and b"keep" != other.read_bytes()
    assert cli(source, "--output", source, "--overwrite").returncode == 1
    assert json.loads(source.read_bytes())["messages"] == [{"content": "你好"}]
    assert not (tmp_path / "验证报告.json").exists()


def test_cli_failures(tmp_path):
    result = cli()
    assert result.returncode == 2 and json.loads(result.stderr)["error_code"] == "invalid_arguments"
    source = tmp_path / "聊天记录.json"
    for body in (None, "{", "[]", '{"metadata": {}, "messages": [null]}'):
        if body is not None:
            source.write_text(body, encoding="utf-8")
        result = cli(tmp_path)
        assert result.returncode == 1 and json.loads(result.stderr)["status"] == "failed"
        assert str(tmp_path) not in result.stderr and not result.stdout
        assert not source.with_suffix(".html").exists()


def test_listing_conflict_before_access(monkeypatch, capsys):
    monkeypatch.setattr(exporter, "LocalAccount", lambda *_: pytest.fail("不应访问账号"))
    monkeypatch.setattr(exporter, "detect_wechat_version", lambda: None)
    assert exporter.main(["--html", "--list-chats"]) == 2
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_arguments"


@pytest.mark.parametrize("enabled", [True, False])
def test_export_html_and_private_report(tmp_path, monkeypatch, capsys, enabled):
    rows = [(1, 11, 1700000001, 1, 2, BODY)]
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON))})
    args = ["--db-dir", str(storage), "--chat", GROUP, "--all-history", "--output-root", str(tmp_path / TITLE)]
    assert exporter.main(args + ([] if enabled else ["--no-html"])) == 0
    result = json.loads(capsys.readouterr().out)
    report = json.loads(Path(result["validation_file"]).read_bytes())
    assert report["html_exported"] is result["html_exported"] is enabled
    assert report["markdown_exported"] is result["markdown_exported"] is True
    assert report["json_exported"] is False and "json_file" not in result
    assert report["text_exported"] is False and "text_file" not in result
    assert all(secret not in str(report) and secret not in json.dumps(report, ensure_ascii=False)
               for secret in (GROUP, PERSON, OWNER, TITLE, "SECRET_BODY", "SecretUser", str(tmp_path), "C:\\"))
    path = Path(result["validation_file"]).with_name("聊天记录.html")
    overview = tmp_path / TITLE / "全部聊天.html"
    if not enabled:
        assert not path.exists() and "html_file" not in result
        assert "html_bytes" not in report and "html_sha256" not in report
        assert "overview_file" not in result and not overview.exists()
        return
    assert Path(result["html_file"]) == path
    assert report["html_bytes"] == len(path.read_bytes())
    assert report["html_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert payload(path.read_text(encoding="utf-8"))[0]["content"] == BODY
    assert result["overview_file"] == str(overview)
    overview_data = json.loads(overview.read_text(encoding="utf-8").split(
        '<script id="overview-data" type="application/json">', 1)[1].split("</script>", 1)[0])
    assert overview_data["totals"]["chats"] == 1 and overview_data["totals"]["messages"] == 1
    assert overview_data["chats"][0]["messages"][0]["content"] == BODY


def test_export_with_images(group, tmp_path, capsys):
    storage, _ = group
    assert exporter.main(["--db-dir", str(storage), "--chat", GROUP, "--output-root", str(tmp_path / "out"),
                          "--start", "1970-01-01T00:01:40Z", "--end", "1970-01-01T00:02:00Z",
                          "--html", "--include-images"]) == 0
    result = json.loads(capsys.readouterr().out)
    doc = Path(result["html_file"]).read_text(encoding="utf-8")
    assert result["media_files_exported"] and result["html_exported"]
    rows = payload(doc)
    assert {r["content"] for r in rows if "relative_path" in r} == {"原图", "缩略图"}
    assert rows[7]["kind"] == "forward" and len(rows[7]["forwarded_messages"]) == 2
    assert "SECRET_TRANSPORT" not in doc and "部分完成" in doc


def test_validate_empty_chat_and_corruption(tmp_path):
    result = exporter.save_chat(dict(name=TITLE, username=GROUP, type="group"),
                                [], [], 0, 100, tmp_path, False, include_html=True,
                                include_json=True, include_txt=True)
    path = Path(result["html_file"])
    doc = path.read_text(encoding="utf-8")
    assert payload(doc) == [] and "该会话暂无消息" in doc
    for bad in ("", doc.replace(CSP, ""), doc.replace('"messages":[]', '"messages":[{}]'), doc[:-20], None):
        if bad is None:
            path.unlink()
        else:
            path.write_text(bad, encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match="HTML"):
            exporter.validate_exports(Path(result["text_file"]), Path(result["json_file"]), path)


def reserved_names():
    from test_quotes_and_refs import quote
    contacts = {"a": {"remark": "我"}, "b": {"nick_name": "系统"}}
    entries = [(1, "owner", "本人发言"), (1, "a", "其他人发言"), (1, "b", "普通文本"),
               (10000, "", "群公告已更新"), (49, "owner", quote(type=1, chatusr="a", content="其他人发言")),
               (49, "b", quote(type=1, displayname="我", content="不确定"))]
    return [exporter.format_message(dict(local_type=kind, sender_username=sender, message_content=content,
                                         create_time=i, local_id=i, server_id=i), "owner", "fixture", contacts)
            for i, (kind, sender, content) in enumerate(entries, 1)]


def test_reserved_names_and_references(tmp_path):
    result = exporter.save_chat(dict(name=TITLE, username=GROUP, type="group"), reserved_names(),
                                [], 0, 100, tmp_path, True, include_html=True,
                                include_json=True, include_txt=True)
    items = json.loads(Path(result["json_file"]).read_bytes())["messages"]
    assert [r["sender_role"] for r in items[:4]] == ["self", "contact", "contact", "system"]
    assert [r["display_sender"] for r in items[:4]] == ["我", "我 (a)", "系统 (b)", "系统"]
    assert items[4]["reference"]["display_sender"] == "我 (a)"
    assert result["unresolved_reference_count"] == 1 and result["completeness"] == "partial"
    txt = Path(result["text_file"]).read_text(encoding="utf-8")
    assert "[我 (a)] [文本]" in txt and "[系统 (b)] [文本]" in txt
    assert "引用 我 (a)：其他人发言" in txt and "引用 我（身份未确认）：不确定" in txt
    rows = payload(Path(result["html_file"]).read_text(encoding="utf-8"))
    assert [r["mine"] for r in rows[:4]] == [True, False, False, False]
    assert rows[2]["kind"] == "text" and rows[3]["kind"] == "system"


def test_old_names_and_missing_archive(tmp_path):
    sample = data(dict(sender="我", sender_username="A", local_type=1),
                  dict(sender="我", sender_username="B", local_type=1),
                  dict(sender="系统", local_type=1), image())
    sample["metadata"].update(completeness="complete")
    doc = viewer.render_html_document(sample, base_dir=tmp_path)
    rows = payload(doc)
    assert not any(r["mine"] for r in rows) and rows[2]["kind"] == "text"
    assert rows[0]["author"] != rows[1]["author"] and "身份未确认" in rows[0]["display_sender"]
    assert "原导出完整" in doc and "缺少 1 张已归档图片" in doc


CALL = ('<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[通话时长 01:03]]></msg>'
        '<room_type>1</room_type><identity>PRIVATE_SENTINEL</identity><duration>0</duration>'
        '</VoIPBubbleMsg></voipmsg>')


@pytest.mark.parametrize("code,raw,expected", [
    (50, CALL, "[通话] 通话时长 01:03"),
    (50, CALL.replace("通话时长 01:03", "对方已拒绝"), "[通话] 对方已拒绝"),
    (50, html.escape(CALL), "[通话] 通话时长 01:03"),
    (50, "未接听", "未接听"),
    (50, "<voipmsg><broken>PRIVATE_SENTINEL", "[通话记录]"),
    (50, "<voipmsg><roomid>PRIVATE_SENTINEL</roomid></voipmsg>", "[通话记录]"),
    (42, '<msg nickname="小林" username="PRIVATE_SENTINEL"/>', "[名片] 小林"),
    (48, '<msg><location label="西门" poiname="公园" x="PRIVATE_SENTINEL"/></msg>', "[位置] 公园 西门"),
    (10000, '<sysmsg><title>小林拍了拍你</title></sysmsg>', "小林拍了拍你"),
    (10000, '<sysmsg><title>群公告已更新</title></sysmsg>', "群公告已更新"),
    (10000, '<sysmsg><content>邀请你加入群聊</content></sysmsg>', "邀请你加入群聊"),
    (10000, '<sysmsg><extra>PRIVATE_SENTINEL</extra></sysmsg>', "[系统消息]"),
    (888, '<custom data="PRIVATE_SENTINEL"/>', "[其他消息]"),
    (1, "<msg>用户主动发送的代码</msg>", "<msg>用户主动发送的代码</msg>"),
])
def test_structured_new_and_legacy(tmp_path, code, raw, expected):
    msg = exporter.format_message(dict(local_type=code, local_id=1, server_id=2, create_time=3,
                                       sender_username="owner", message_content=raw), "owner", "fixture")
    assert msg["content"] == expected
    result = exporter.save_chat(dict(name=TITLE, username=GROUP, type="group"), [msg], [], 0, 10,
                                tmp_path, True, include_html=True, include_json=True, include_txt=True)
    for key in ("text_file", "json_file", "html_file", "markdown_file"):
        output = Path(result[key]).read_text(encoding="utf-8")
        assert "PRIVATE_SENTINEL" not in output
        if key == "html_file":
            assert payload(output)[0]["content"] == expected
        elif key == "markdown_file":
            import render_markdown as md_viewer
            expected_md = (md_viewer._escape_md_single_line(expected)
                           if msg.get("sender_role") == "system"
                           else md_viewer._escape_md_text(expected))
            assert expected_md in output
        else:
            assert expected in output
    old = data(dict(local_type=str(code), type=msg["type"], content=raw))
    assert payload(viewer.render_html_document(old))[0]["content"] == expected


def test_new_forward_and_quote_calls():
    from test_quotes_and_refs import reply
    quoted = reply(type=50, content=CALL)
    assert quoted["reference"]["content"] == "[通话] 通话时长 01:03"
    assert "PRIVATE_SENTINEL" not in str(quoted)
    entry = f'<dataitem datatype="99"><datadesc>{html.escape(CALL)}</datadesc></dataitem>'
    records = f'<recordinfo><datalist count="1">{entry}</datalist></recordinfo>'
    outer = f"<msg><recorditem>{html.escape(records)}</recorditem></msg>"
    assert exporter.parse_forwarded_records(outer)[0]["content"] == "[通话] 通话时长 01:03"


def test_legacy_json_cli_and_embedded_calls(tmp_path):
    old = data(dict(type="通话", content=CALL), dict(content="回复", reference=dict(type=50, content=CALL)),
               dict(forwarded_messages=[dict(type="其他", content="[其他] " + CALL)]))
    source = tmp_path / "聊天记录.json"
    original = json.dumps(old).encode()
    source.write_bytes(original)
    assert cli(source).returncode == 0
    assert source.read_bytes() == original
    page = source.with_suffix(".html").read_text(encoding="utf-8")
    assert "PRIVATE_SENTINEL" not in page
    call, reply, forward = payload(page)
    assert call["kind"] == "call"
    assert (call["content"] == reply["reference"]["content"] == forward["forwarded_messages"][0]["content"]
            == exporter.reference_content("50", CALL) == "[通话] 通话时长 01:03")


def test_browser(tmp_path):
    """有 Node、Playwright 与本机 Chrome 时，用真正的 file:// 页面验证 JS 和布局。"""
    if not shutil.which("node") or subprocess.run(
        ["node", "-e", "require.resolve('playwright')"], capture_output=True
    ).returncode:
        pytest.skip("可选的浏览器交互测试需要 Node 和 Playwright")
    (tmp_path / "images").mkdir()

    def chunk(tag, binary):
        return struct.pack(">I", len(binary)) + tag + binary + struct.pack(">I", zlib.crc32(tag + binary))

    pixels = (b"\0" + b"\x88\x9a\x90" * 240) * 120
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 240, 120, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
    (tmp_path / IMAGE).write_bytes(png)
    rows = [
        dict(sender="小林", content="周日见，记得带上书。\n集合地点  https://example.invalid/map。", type="文本"),
        dict(sender="我", content="九点可以吗？", reference=dict(sender="小林", content="周日见，记得带上书。", svrid="901")),
        dict(sender="系统", sender_role="system", content="小林修改了群公告"),
        dict(sender="阿青", app_message=dict(kind="chat_history", title="上周的读书笔记"), forwarded_messages=[
            dict(time="2026-12-03T12:00:00+08:00", sender="小林", type="文字", content="读完了"),
            dict(time="2026-12-06T11:00:00+08:00", sender="阿青", type="文字", content="摘录[1]",
                 reference=dict(content="第一章"))]),
        dict(sender="阿青", **image()),
        dict(sender="我", app_message=dict(label="链接分享", title="书单", description="冬季选读", source="书店", url=URL)),
        dict(sender="小林", **image(variant="thumbnail")),
        dict(sender="我", content=ATTACK + "javascript:bad file:///secret " + "x" * 500),
        dict(sender="阿青", app_message=dict(title="危险链接", url="javascript:alert(1)")),
        dict(sender="小林", type="图片"),
        dict(sender="我", image_export=dict(status="failed", reason="decode_failed")),
        dict(sender="小林", **image("images/../../secret.png")),
        dict(sender="我", image_export=dict(status="missing")),
    ]
    rows.extend(dict(sender="小林", content=f"记录 {n}") for n in range(len(rows), 405))
    for i, row in enumerate(rows):
        if row["sender"] == "我":
            row["sender_role"] = "self"
        row["time"] = "2026-12-" + ("12T23:54:00" if i < 2 else "12T23:59:00" if i < 270 else "13T00:00:00") + "+08:00"
    rows[350].update(server_id=901, content="周日见，记得带上书。")
    record = data(*rows)
    record["metadata"].update(unresolved_sender_count=0, unresolved_reference_count=1)
    (tmp_path / "sample.html").write_text(viewer.render_html_document(record, base_dir=tmp_path), encoding="utf-8")
    (tmp_path / "empty.html").write_text(viewer.render_html_document(data()), encoding="utf-8")
    calls = data(dict(type="通话", content=CALL), dict(type="文本", content="其他消息"))
    (tmp_path / "calls.html").write_text(viewer.render_html_document(calls), encoding="utf-8")
    moved = data(image("images/0020_123456789abc.jpg"))
    (tmp_path / "moved.html").write_text(viewer.render_html_document(moved), encoding="utf-8")
    names = reserved_names()
    exporter.disambiguate_senders(names)
    (tmp_path / "names.html").write_text(viewer.render_html_document(data(*names)), encoding="utf-8")
    history = [dict(sender="小林", content=f"第{i}条", time="2026-12-01T12:00:00+08:00") for i in range(20000)]
    history[-1]["time"] = "2026-12-02T12:00:00+08:00"
    (tmp_path / "history.html").write_text(viewer.render_html_document(data(*history)), encoding="utf-8")
    result = subprocess.run(["node", Path(__file__).with_name("viewer_browser.cjs"), tmp_path], timeout=60)
    if result.returncode == 77:
        pytest.skip("可选的浏览器交互测试需要本机 Chrome")
    assert result.returncode == 0
