"""v4.0 本地资料库：全部使用合成 JSON、图片和临时目录。"""
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import zlib

import pytest

import archive
import archive_schema as schema
import archive_state as state
import archive_web as web
import render_html
from test_catalog_and_summary import GROUP, OWNER, PERSON, shard, synthetic_account
from test_image_export import group  # noqa: F401 复用合成图片、索引和账号夹具


def run(capsys, *args):
    code = archive.main([str(item) for item in args])
    captured = capsys.readouterr()
    text = captured.out.strip() or captured.err.strip()
    return code, json.loads(text)


def init_library(capsys, tmp_path, alias="测试库"):
    code, result = run(capsys, "init", "--root", tmp_path / "libs", "--alias", alias)
    assert code == 0, result
    return Path(result["library_dir"]), result["library_id"]


def msg(index, content, *, sender="小林", username="wxid_a", role="contact", timestamp=None,
        server=None, local_id=None, source="message_0.db", local_type="1", type_="文本", **extra):
    timestamp = 1700000000 + index if timestamp is None else timestamp
    item = {
        "timestamp": timestamp, "time": schema.iso_ts(timestamp), "sender": sender,
        "display_sender": sender, "sender_username": username, "sender_role": role,
        "type": type_, "local_type": local_type, "local_id": index if local_id is None else local_id,
        "server_id": str(1000 + index if server is None else server), "source_database": source,
        "content": content,
    }
    item.update(extra)
    return item


def make_export(folder, messages, *, name="读书会", username="g1@chatroom", chat_type="group",
                report=True, start="2023-11-15T00:00:00+08:00", end="2023-11-16T00:00:00+08:00",
                images_requested=False, extra_meta=None):
    folder.mkdir(parents=True, exist_ok=True)
    meta = {
        "chat": name, "chat_username": username, "chat_type": chat_type,
        "range_start_inclusive": start, "range_end_exclusive": end,
        "message_count": len(messages),
        "forwarded_message_count": sum(len(m.get("forwarded_messages") or []) for m in messages),
        "media_summary": {"images_requested": images_requested},
    }
    if extra_meta:
        meta.update(extra_meta)
    raw = json.dumps({"metadata": meta, "messages": messages}, ensure_ascii=False, indent=2).encode("utf-8")
    (folder / "聊天记录.json").write_bytes(raw)
    if report:
        rep = {"status": "passed", "json_sha256": hashlib.sha256(raw).hexdigest(), "json_bytes": len(raw),
               "message_count": len(messages)}
        (folder / "验证报告.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    return folder


def png_bytes(seed=b"x"):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    pixels = (b"\0" + b"\x88\x9a\x90" * 4) * 4
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels + seed)) + chunk(b"IEND", b""))


def image_message(index, data, *, variant="original", status="exported", reason="", **extra):
    digest = hashlib.sha256(data).hexdigest()
    relative = f"images/0001_{digest[:12]}.png"
    item = msg(index, f"[图片(原图): {relative}]", local_type="3", type_="图片", **extra)
    item["image_export"] = {"status": status, "variant": variant, "relative_path": relative,
                            "bytes": len(data), "sha256": digest, "deduplicated": False}
    if status == "failed":
        item["image_export"] = {"status": "failed", "reason": reason or "decode_failed"}
        item["content"] = f"[图片(导出失败: {reason or 'decode_failed'})]"
    elif status == "missing":
        item["image_export"] = {"status": "missing", "reason": reason or "file_missing"}
        item["content"] = "[图片(本地缺失)]"
    item["media_exported"] = status == "exported"
    return item, relative


def add_image(folder, data, relative):
    path = folder / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def page_of(lib_dir):
    pages = list((Path(lib_dir) / "pages").glob("*/聊天记录.html"))
    assert len(pages) == 1
    return pages[0]


def payload_rows(page_path):
    text = Path(page_path).read_text(encoding="utf-8")
    raw = text.split('<script id="chat-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    return json.loads(raw)["messages"]


def test_import_preview_apply_idempotent(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条"), msg(2, "第二条"), msg(3, "第三条")])
    original_json = (a / "聊天记录.json").read_bytes()
    original_report = (a / "验证报告.json").read_bytes()
    code, preview = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--preview")
    assert code == 0 and preview["status"] == "preview"
    assert preview["chats"][0]["counts"]["new"] == 3
    assert preview["chats"][0]["chat_id"] == "new"
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM chats").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    con.close()
    code, applied = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply",
                        "--preview-id", preview["preview_id"])
    assert code == 0 and applied["status"] == "complete"
    assert applied["counts"]["new"] == 3 and applied["chats"][0]["page_status"] == "published"
    assert (a / "聊天记录.json").read_bytes() == original_json
    assert (a / "验证报告.json").read_bytes() == original_report
    page = page_of(lib_dir)
    first_page = page.read_bytes()
    assert "3 条归档消息" in first_page.decode("utf-8")
    assert "内容生成时间" in first_page.decode("utf-8")
    # 同一输入再次导入：复用来源结果，不重复入库，不重写健康网页
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and again["counts"]["new"] == 0 and again["chats"][0]["sources_reused"] == 1
    assert again["chats"][0]["reused_page"] is True
    assert page.read_bytes() == first_page
    # 含重复与新增的第二份导出
    b = make_export(tmp_path / "b", [msg(2, "第二条"), msg(3, "第三条"), msg(4, "第四条"), msg(5, "第五条")])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["counts"]["new"] == 2 and result["counts"]["duplicate"] == 2
    assert result["chats"][0]["message_count"] == 5
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["counts"]["new"] == 0 and result["chats"][0]["message_count"] == 5
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed" and verified["problems"] == []
    assert len(list((lib_dir / "pages").glob("*/聊天记录.html"))) == 1
    assert "5 条归档消息" in page.read_text(encoding="utf-8")


def test_preview_invalidated_when_library_changes(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    b = make_export(tmp_path / "b", [msg(2, "第二条")])
    code, preview = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--preview")
    assert code == 0
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply",
                       "--preview-id", preview["preview_id"])
    assert code == 2 and result["status"] == "needs_preview"
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    con.close()


def test_conflict_keep_adopt_split(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "原文", server=1001)])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    b = make_export(tmp_path / "b", [msg(1, "改文", server=1001)])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--preview")
    assert result["chats"][0]["counts"]["conflict"] == 1
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["counts"]["conflict"] == 1 and result["chats"][0]["message_count"] == 1
    assert result["chats"][0]["pending_conflicts"] == 1
    assert "待核对 1 条" in page_of(lib_dir).read_text(encoding="utf-8")
    code, review = run(capsys, "review", "--root", tmp_path / "libs")
    assert code == 0 and len(review["conflicts"]) == 1
    conflict = review["conflicts"][0]
    assert conflict["original"]["content"] == "原文" and conflict["candidate"]["content"] == "改文"
    # 保留原版
    code, resolved = run(capsys, "resolve", "--root", tmp_path / "libs", "--conflict", conflict["id"],
                         "--decision", "keep-original")
    assert code == 0 and resolved["page_status"] == "published"
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT content FROM messages").fetchone()[0] == "原文"
    assert con.execute("SELECT status FROM conflicts").fetchone()[0] == "resolved"
    con.close()
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and again["counts"]["conflict"] == 0 and again["chats"][0]["pending_conflicts"] == 0
    b2 = make_export(tmp_path / "b2", [msg(1, "改文", server=1001), msg(99, "新消息", server=1099)])
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", b2, "--apply")
    assert code == 0 and again["counts"]["conflict"] == 0 and again["counts"]["duplicate"] == 1
    assert again["chats"][0]["pending_conflicts"] == 0
    # 采用候选
    c = make_export(tmp_path / "c", [msg(1, "候选C", server=1001)])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", c, "--apply")
    code, review = run(capsys, "review", "--root", tmp_path / "libs")
    assert len(review["conflicts"]) == 1
    code, resolved = run(capsys, "resolve", "--root", tmp_path / "libs", "--conflict", review["conflicts"][0]["id"],
                         "--decision", "adopt-candidate")
    assert code == 0
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT content FROM messages").fetchone()[0] == "候选C"
    con.close()
    # 拆为独立记录
    d = make_export(tmp_path / "d", [msg(1, "候选D", server=1001)])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", d, "--apply")
    code, review = run(capsys, "review", "--root", tmp_path / "libs")
    code, resolved = run(capsys, "resolve", "--root", tmp_path / "libs", "--conflict", review["conflicts"][0]["id"],
                         "--decision", "split")
    assert code == 0
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
    assert con.execute("SELECT COUNT(*) FROM messages WHERE server_id IS NULL").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM splits").fetchone()[0] == 1
    con.close()
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", d, "--apply")
    assert code == 0 and again["chats"][0]["sources_reused"] == 1 and again["chats"][0]["message_count"] == 3
    d2 = make_export(tmp_path / "d2", [msg(1, "候选D", server=1001), msg(98, "另一条", server=1098)])
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", d2, "--apply")
    assert code == 0 and again["counts"]["conflict"] == 0 and again["counts"]["duplicate"] == 1
    assert again["chats"][0]["message_count"] == 4
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_enrichment_and_suspected_duplicates(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    old = msg(1, "旧记录", server=2001, sender_username="", sender_role="unknown", display_sender="旧记录")
    old.pop("sender_username")
    old.pop("sender_role")
    old.pop("display_sender")
    a = make_export(tmp_path / "a", [old])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    new = msg(1, "旧记录", server=2001, sender_username="wxid_a", sender_role="contact",
              reference={"sender": "小林", "display_sender": "小林", "sender_username": "wxid_a",
                         "sender_role": "contact", "source_status": "resolved_by_svrid", "svrid": "900",
                         "type": "1", "content": "被引用原文"})
    b = make_export(tmp_path / "b", [new])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["counts"]["enriched"] == 1 and result["chats"][0]["message_count"] == 1
    con = schema.open_library(lib_dir)
    row = con.execute("SELECT sender_username,payload FROM messages").fetchone()
    assert row["sender_username"] == "wxid_a"
    assert json.loads(row["payload"])["reference"]["content"] == "被引用原文"
    con.close()
    # 缺少可靠 ID 的同秒同人同文：保留两条，只提示疑似重复
    first = msg(10, "收到", server=0, source="message_0.db", local_id=10)
    first.pop("server_id")
    second = msg(10, "收到", server=0, source="message_1.db", local_id=10)
    second.pop("server_id")
    c = make_export(tmp_path / "c", [first, second])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", c, "--apply")
    assert code == 0 and result["counts"]["new"] == 2 and result["counts"]["suspected_duplicates"] == 1
    assert result["chats"][0]["message_count"] == 3
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", c, "--apply")
    assert code == 0 and again["chats"][0]["sources_reused"] == 1 and again["chats"][0]["message_count"] == 3
    third = msg(11, "另一条", server=0, source="message_1.db", local_id=11)
    third.pop("server_id")
    c2 = make_export(tmp_path / "c2", [first, second, third])
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", c2, "--apply")
    assert code == 0 and again["counts"]["new"] == 1 and again["counts"]["duplicate"] == 2
    assert again["chats"][0]["message_count"] == 4


def test_import_validation_and_missing_image(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    # 修改 JSON 但不更新报告
    data = json.loads((a / "聊天记录.json").read_text(encoding="utf-8"))
    data["messages"][0]["content"] = "被篡改"
    (a / "聊天记录.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--preview")
    assert code == 1 and result["error_code"] == "report_mismatch"
    # 无报告时仅结构检查；缺图带警告导入文字
    data = png_bytes()
    item, relative = image_message(2, data)
    b = make_export(tmp_path / "b", [item], report=False, images_requested=True)
    code, preview = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--preview")
    assert code == 0 and preview["inputs"][0]["verification"] == "structure_only"
    assert preview["warnings"][0]["code"] == "image_file_missing"
    assert preview["chats"][0]["images"]["images_missing"] == 1
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["images"]["images_missing"] == 1
    assert result["chats"][0]["message_count"] == 1
    # 补上缺图后重新导入同一导出：只补图片，不重复增加消息
    add_image(b, data, relative)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["images"]["images_upgraded"] == 1
    assert result["chats"][0]["message_count"] == 1
    # 越界图片路径
    bad = msg(3, "坏图", local_type="3", type_="图片")
    bad["image_export"] = {"status": "exported", "variant": "original", "relative_path": "../secret.png",
                           "bytes": 1, "sha256": "0" * 64}
    c = make_export(tmp_path / "c", [bad], report=False, images_requested=True)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", c, "--preview")
    assert code == 1 and result["error_code"] == "invalid_image_path"


def test_images_object_page_export_backup_restore(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    a = make_export(tmp_path / "a", [item], images_requested=True)
    add_image(a, data, relative)
    code, preview = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--preview")
    assert code == 0 and preview["chats"][0]["images"]["images_added"] == 1
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["images"]["images_added"] == 1
    digest = hashlib.sha256(data).hexdigest()
    con = schema.open_library(lib_dir)
    asset = con.execute("SELECT * FROM assets WHERE sha256=?", (digest,)).fetchone()
    assert asset is not None and (lib_dir / asset["object_path"]).read_bytes() == data
    con.close()
    page = page_of(lib_dir)
    rows = payload_rows(page)
    assert rows[0]["kind"] == "image" and rows[0]["relative_path"].startswith("images/")
    assert (page.parent / rows[0]["relative_path"]).read_bytes() == data
    assert "可用图片 1/1" in page.read_text(encoding="utf-8")
    # 缩略图不会覆盖原图；后补原图会升级
    thumb = png_bytes(b"thumb")
    item_t, rel_t = image_message(2, thumb, variant="thumbnail")
    b = make_export(tmp_path / "b", [item_t], images_requested=True)
    add_image(b, thumb, rel_t)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["images"]["images_added"] == 1
    original2 = png_bytes(b"original")
    item_o, rel_o = image_message(2, original2, variant="original")
    c = make_export(tmp_path / "c", [item_o], images_requested=True)
    add_image(c, original2, rel_o)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", c, "--apply")
    assert code == 0 and result["images"]["images_upgraded"] == 1
    rows = payload_rows(page_of(lib_dir))
    assert [row["content"] for row in rows if row["kind"] == "image"] == ["原图", "原图"]
    # 独立另存导出
    code, exported = run(capsys, "export", "--root", tmp_path / "libs", "--chat", "读书会",
                         "--output", tmp_path / "out")
    assert code == 0 and exported["status"] == "complete" and exported["html_exported"] is True
    assert Path(exported["text_file"]).is_file() and Path(exported["json_file"]).is_file()
    assert Path(exported["html_file"]).is_file() and Path(exported["validation_file"]).is_file()
    assert len(list((tmp_path / "out" / "images").glob("*.png"))) == 2
    report = json.loads(Path(exported["validation_file"]).read_text(encoding="utf-8"))
    assert report["status"] == "passed" and report["html_exported"] is True
    # 独立备份与恢复
    code, backup = run(capsys, "backup", "--root", tmp_path / "libs", "--output", tmp_path / "backup")
    assert code == 0 and backup["verified"] is True and backup["asset_count"] == 3
    manifest = json.loads((tmp_path / "backup" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "verified" and len(manifest["objects"]) == 3
    code, restored = run(capsys, "restore", "--backup", tmp_path / "backup", "--root", tmp_path / "restored")
    assert code == 0 and restored["verified"] is True and restored["message_count"] == 2
    assert restored["pages"][0]["chat"] == "读书会" and restored["pages"][0]["message_count"] == 2
    assert restored["pages"][0]["range_start"] and restored["pages"][0]["range_end"]
    restored_lib = Path(restored["library_dir"])
    assert restored_lib != lib_dir and lib_dir.is_dir()
    assert page_of(restored_lib).is_file()
    code, verified = run(capsys, "verify", "--root", tmp_path / "restored")
    assert code == 0 and verified["status"] == "passed"
    # 损坏备份不能替换原库
    damaged = tmp_path / "damaged"
    import shutil
    shutil.copytree(tmp_path / "backup", damaged)
    obj = next((damaged / "objects").glob("*/*.png"))
    obj.write_bytes(b"corrupt")
    code, result = run(capsys, "restore", "--backup", damaged, "--root", tmp_path / "restored2")
    assert code == 1 and result["error_code"] == "backup_invalid"
    assert not (tmp_path / "restored2").exists()
    assert page_of(lib_dir).is_file()


def test_recovery_point_and_page_modified(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条"), msg(2, "第二条")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    b = make_export(tmp_path / "b", [msg(3, "第三条")])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["recovery_id"]
    points = schema.list_recovery_points(lib_dir)
    assert len(points) == 1
    code, restored = run(capsys, "restore", "--recovery", points[0]["recovery_id"], "--library", lib_dir,
                         "--root", tmp_path / "restored")
    assert code == 0 and restored["message_count"] == 2
    # 手工修改网页：默认保留并标记待刷新
    page = page_of(lib_dir)
    original = page.read_bytes()
    page.write_text("手工修改", encoding="utf-8")
    code, result = run(capsys, "rebuild-page", "--root", tmp_path / "libs")
    assert code == 0 and result["status"] == "partial"
    assert result["chats"][0]["page_status"] == "pending" and result["chats"][0]["error"] == "page_modified"
    assert page.read_text(encoding="utf-8") == "手工修改"
    code, result = run(capsys, "rebuild-page", "--root", tmp_path / "libs", "--replace-modified")
    assert code == 0 and result["status"] == "complete"
    assert "手工修改" not in page.read_text(encoding="utf-8") and "条归档消息" in page.read_text(encoding="utf-8")
    assert list(page.parent.glob("聊天记录.手工修改-*.html"))
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def live_rows(extra=()):
    rows = [(1, 101, 1700000001, 1, 2, "第一条"), (2, 102, 1700000002, 1, 1, "本人发言")]
    rows.extend(extra)
    return rows


def test_live_bind_update_backfill_clock(capsys, tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "2023-11-01T00:00:00+08:00", "--db-dir", storage)
    assert code == 0 and bound["status"] == "complete", bound
    assert bound["message_count"] == 2 and bound["write_status"] == "committed"
    assert bound["continuous_until"] == "2023-11-15T06:15:01+08:00"
    assert bound["page_status"] == "published" and Path(bound["page_file"]).is_file()
    assert "2 条归档消息" in Path(bound["page_file"]).read_text(encoding="utf-8")
    page = Path(bound["page_file"])
    first_page = page.read_bytes()
    # 空更新：推进连续进度但不重写健康网页
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["status"] == "complete"
    assert updated["counts"]["duplicate"] == 2 and updated["counts"]["new"] == 0
    assert updated["chats"][0]["reused_page"] is True and page.read_bytes() == first_page
    assert updated["chats"][0]["continuous_until"] == "2023-11-15T06:16:41+08:00"
    # 回看期内迟到消息 + 新消息
    rows = live_rows([(3, 103, 1700000050, 1, 2, "迟到消息"), (4, 104, 1700000190, 1, 2, "新消息")])
    synthetic_account(tmp_path, monkeypatch, {"message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON))})
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["counts"]["new"] == 2 and updated["chats"][0]["message_count"] == 4
    assert updated["chats"][0]["reused_page"] is False
    # 超出 7 天回看范围的旧消息不会被常规更新读取
    rows.append((5, 105, 1699000000, 1, 2, "更早迟到"))
    synthetic_account(tmp_path, monkeypatch, {"message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON))})
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000300)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["counts"]["new"] == 0 and updated["chats"][0]["message_count"] == 4
    before_backfill = updated["chats"][0]["continuous_until"]
    code, filled = run(capsys, "backfill", "--root", tmp_path / "libs", "--chat", GROUP,
                       "--start", "2023-11-03T00:00:00+08:00", "--end", "2023-11-04T00:00:00+08:00")
    assert code == 0 and filled["counts"]["new"] == 1 and filled["message_count"] == 5
    assert filled["continuous_until"] == before_backfill
    # 系统时间回退时暂停且不倒退进度
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000000)
    code, failed = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 1 and failed["status"] == "failed"
    assert failed["chats"][0]["error_code"] == "clock_rollback"
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", GROUP)
    assert status["continuous_until"] == before_backfill and status["message_count"] == 5
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_live_images_and_retry(capsys, tmp_path, monkeypatch, group):
    storage, _ = group
    monkeypatch.setattr(archive, "_now_ts", lambda: 1000)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "all", "--db-dir", storage)
    assert code == 0 and bound["status"] == "complete", bound
    assert bound["message_count"] == 10 and bound["images_enabled"] is False
    assert bound["images"]["images_added"] == 0
    code, retried = run(capsys, "retry-images", "--root", tmp_path / "libs", "--chat", GROUP, "--include-images")
    assert code == 0 and retried["status"] == "complete", retried
    assert retried["images"]["images_added"] > 0
    assert retried["images"]["images_missing"] + retried["images"]["images_failed"] > 0
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM assets").fetchone()[0] > 0
    assert con.execute("SELECT images_enabled FROM chats").fetchone()[0] == 1
    con.close()
    page = page_of(lib_dir)
    assert "可用图片" in page.read_text(encoding="utf-8")
    assert list((page.parent / "images").glob("*"))
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"
    con = schema.open_library(lib_dir)
    asset_count = con.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    con.close()
    monkeypatch.setattr(archive, "_now_ts", lambda: 1100)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP, "--no-images")
    assert code == 0 and updated["chats"][0]["images_enabled"] is False
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == asset_count
    assert con.execute("SELECT images_enabled FROM chats").fetchone()[0] == 0
    con.close()


def test_live_bind_with_images_directly(capsys, tmp_path, monkeypatch, group):
    storage, _ = group
    monkeypatch.setattr(archive, "_now_ts", lambda: 1000)
    init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "all", "--db-dir", storage, "--include-images")
    assert code == 0 and bound["status"] == "complete", bound
    assert bound["images_enabled"] is True and bound["images"]["images_added"] > 0
    assert bound["images"]["images_missing"] + bound["images"]["images_failed"] > 0
    assert bound["content_status"] == "partial"
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_import_gap_between_months_is_visible(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    jan_start = "2026-01-01T00:00:00+08:00"
    feb_start = "2026-02-01T00:00:00+08:00"
    mar_start = "2026-03-01T00:00:00+08:00"
    apr_start = "2026-04-01T00:00:00+08:00"
    jan_ts = int(schema.parse_iso("2026-01-15T12:00:00+08:00").timestamp())
    mar_ts = int(schema.parse_iso("2026-03-15T12:00:00+08:00").timestamp())
    jan = make_export(tmp_path / "jan", [msg(1, "一月消息", timestamp=jan_ts)], start=jan_start, end=feb_start)
    mar = make_export(tmp_path / "mar", [msg(2, "三月消息", timestamp=mar_ts)], start=mar_start, end=apr_start)
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", jan, "--apply")
    assert code == 0
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", mar, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 2
    assert len(result["chats"][0]["gaps"]) == 1
    page_text = page_of(lib_dir).read_text(encoding="utf-8")
    assert "已知缺口 1 段" in page_text and "2026 年 2 月未核对" in page_text
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", "读书会")
    assert status["known_gaps"] == [{"start": feb_start, "end": mar_start}]
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_long_ids_and_quotes_are_exact(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    long_one = "900719925474099312345678901234567890"
    long_two = "900719925474099312345678901234567891"
    messages = [
        msg(1, "原文", server=long_one),
        msg(2, "回复", server=long_two, reference={
            "sender": "小林", "display_sender": "小林", "sender_username": "wxid_a",
            "sender_role": "contact", "source_status": "resolved_by_svrid", "svrid": long_one,
            "type": "1", "content": "原文"}),
    ]
    a = make_export(tmp_path / "a", messages)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 2
    con = schema.open_library(lib_dir)
    ids = [row[0] for row in con.execute("SELECT server_id FROM messages ORDER BY id")]
    assert ids == [long_one, long_two]
    payload = json.loads(con.execute("SELECT payload FROM messages WHERE server_id=?", (long_two,)).fetchone()[0])
    assert payload["reference"]["svrid"] == long_one
    con.close()
    rows = payload_rows(page_of(lib_dir))
    assert rows[0]["server_id"] == long_one and rows[1]["reference"]["svrid"] == long_one


def test_library_lock_blocks_second_writer(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    with schema.LibraryLock(lib_dir):
        code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
        assert code == 2 and result["error_code"] == "library_busy"
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 1


def test_page_replace_failure_keeps_old_page_then_rebuild(capsys, tmp_path, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    page = page_of(lib_dir)
    old_page = page.read_bytes()
    b = make_export(tmp_path / "b", [msg(2, "第二条")])
    original_replace = web.os.replace

    def fail_page_replace(src, dst):
        if str(dst).endswith("聊天记录.html"):
            raise PermissionError("synthetic lock")
        return original_replace(src, dst)

    monkeypatch.setattr(web.os, "replace", fail_page_replace)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["status"] == "partial"
    assert result["chats"][0]["write_status"] == "committed"
    assert result["chats"][0]["page_status"] == "pending"
    assert result["chats"][0]["page_error"] == "page_failed"
    assert result["chats"][0]["message_count"] == 2
    assert page.read_bytes() == old_page
    monkeypatch.setattr(web.os, "replace", original_replace)
    code, rebuilt = run(capsys, "rebuild-page", "--root", tmp_path / "libs")
    assert code == 0 and rebuilt["status"] == "complete"
    assert "2 条归档消息" in page.read_text(encoding="utf-8")
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_malicious_text_is_escaped_and_feedback_is_sanitized(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    attack = "</title><script>alert(1)</script></script><img src=x onerror=alert(1)>"
    secret = "SECRET_PRIVATE_SENTINEL_9f3a"
    a = make_export(tmp_path / "a", [msg(1, attack + " " + secret)], name="<img src=x onerror=alert(1)>" + secret)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    page = page_of(lib_dir)
    text = page.read_text(encoding="utf-8")
    assert render_html.CSP in text
    assert "<script>alert(1)</script>" not in text and "onerror=alert(1)>" not in text.split("<script id=\"chat-data\"")[0]
    assert "\\u003cscript\\u003ealert(1)\\u003c/script\\u003e" in text
    assert secret not in json.dumps(result.get("feedback", {}), ensure_ascii=False)
    assert secret not in json.dumps(result["counts"], ensure_ascii=False)
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"
    assert secret not in json.dumps(verified, ensure_ascii=False)
    assert str(tmp_path) not in json.dumps(verified, ensure_ascii=False)


def test_rename_keeps_chat_id_and_same_name_groups_need_selection(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")], name="旧群名")
    code, first = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    chat_id = first["chats"][0]["chat_id"]
    page_path = Path(first["chats"][0]["page_file"])
    # R08：名称依据必须严格晚于当前名称；这里用次日导出表示真实改名。
    b = make_export(
        tmp_path / "b",
        [msg(2, "第二条", timestamp=int(schema.parse_iso("2023-11-16T12:00:00+08:00").timestamp()))],
        name="新群名", start="2023-11-16T00:00:00+08:00", end="2023-11-17T00:00:00+08:00",
    )
    code, second = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and second["chats"][0]["chat_id"] == chat_id
    assert Path(second["chats"][0]["page_file"]) == page_path
    assert "新群名" in page_path.read_text(encoding="utf-8")
    con = schema.open_library(lib_dir)
    old_names = json.loads(con.execute("SELECT old_names FROM chats WHERE chat_id=?", (chat_id,)).fetchone()[0])
    assert "旧群名" in old_names
    con.close()
    # 同名不同会话 ID：按名称选择必须返回候选
    c = make_export(tmp_path / "c", [msg(3, "另一个群")], name="新群名", username="g2@chatroom")
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", c, "--apply")
    assert code == 0 and result["chats"][0]["chat_id"] != chat_id
    code, result = run(capsys, "status", "--root", tmp_path / "libs", "--chat", "新群名")
    assert code == 2 and result["status"] == "needs_selection" and len(result["candidates"]) == 2
    code, listed = run(capsys, "list", "--root", tmp_path / "libs", "--library", "测试库")
    assert code == 0 and len(listed["chats"]) == 2


def test_archive_browser(tmp_path, capsys):
    if not shutil.which("node") or subprocess.run(
            ["node", "-e", "require.resolve('playwright')"], capture_output=True).returncode:
        pytest.skip("可选的浏览器交互测试需要 Node 和 Playwright")
    lib_dir, _ = init_library(capsys, tmp_path)
    day_one = int(schema.parse_iso("2026-12-01T12:00:00+08:00").timestamp())
    day_two = int(schema.parse_iso("2026-12-02T12:00:00+08:00").timestamp())
    messages = []
    for index in range(1000):
        content = "第二天第一条" if index == 500 else "最后一条" if index == 999 else f"第{index}条"
        timestamp = day_one + index * 60 if index < 500 else day_two + (index - 500) * 60
        messages.append(msg(index + 1, content, timestamp=timestamp))
    data = png_bytes()
    item, relative = image_message(101, data, timestamp=messages[100]["timestamp"])
    messages[100] = item
    a = make_export(tmp_path / "a", messages, start="2026-12-01T00:00:00+08:00",
                    end="2026-12-03T00:00:00+08:00", images_requested=True)
    add_image(a, data, relative)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 1000
    conflict = msg(1000, "冲突候选", timestamp=int(schema.parse_iso("2026-12-04T12:00:00+08:00").timestamp()),
                   server=1999)
    b = make_export(tmp_path / "b", [conflict], start="2026-12-04T00:00:00+08:00",
                    end="2026-12-05T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and result["chats"][0]["pending_conflicts"] == 1
    assert len(result["chats"][0]["gaps"]) == 1
    page = page_of(lib_dir)
    site = tmp_path / "site"
    shutil.copytree(page.parent, site)
    (site / "聊天记录.html").rename(site / "archive.html")
    result = subprocess.run(["node", Path(__file__).with_name("archive_browser.cjs"), str(site)], timeout=90)
    if result.returncode == 77:
        pytest.skip("可选的浏览器交互测试需要本机 Chrome")
    assert result.returncode == 0


def test_import_multiple_inputs(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "一")])
    b = make_export(tmp_path / "b", [msg(2, "二")])
    c = make_export(tmp_path / "c", [msg(3, "三")], name="另一个群", username="g2@chatroom")
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--input", b,
                       "--input", c, "--apply")
    assert code == 0 and result["status"] == "complete" and len(result["chats"]) == 2
    assert result["counts"]["new"] == 3
    by_name = {item["chat"]: item for item in result["chats"]}
    assert by_name["读书会"]["message_count"] == 2 and by_name["另一个群"]["message_count"] == 1
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_recovery_points_keep_last_three(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input",
                  make_export(tmp_path / "a", [msg(1, "一")]), "--apply")
    assert code == 0
    for index in range(2, 6):
        code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input",
                           make_export(tmp_path / f"m{index}", [msg(index, f"第{index}条")]), "--apply")
        assert code == 0 and result["recovery_id"]
    points = schema.list_recovery_points(lib_dir)
    assert len(points) == 3
    code, status = run(capsys, "status", "--root", tmp_path / "libs")
    assert len(status["recovery_points"]) == 3


def test_backup_refuses_nonempty_output(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input",
                  make_export(tmp_path / "a", [msg(1, "一")]), "--apply")
    assert code == 0
    target = tmp_path / "backup"
    target.mkdir()
    (target / "keep.txt").write_text("原有文件", encoding="utf-8")
    code, result = run(capsys, "backup", "--root", tmp_path / "libs", "--output", target)
    assert code == 1 and result["error_code"] == "output_exists"
    assert (target / "keep.txt").read_text(encoding="utf-8") == "原有文件"
    assert not (target / "manifest.json").exists()


def test_empty_chat_bind_and_update(capsys, tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: []}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "now", "--db-dir", storage)
    assert code == 0 and bound["status"] == "complete" and bound["message_count"] == 0
    assert bound["page_status"] == "published"
    page = Path(bound["page_file"])
    assert "0 条归档消息" in page.read_text(encoding="utf-8") and "空" in page.read_text(encoding="utf-8")
    first = page.read_bytes()
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["status"] == "complete" and updated["counts"]["new"] == 0
    assert updated["chats"][0]["reused_page"] is True and page.read_bytes() == first
    assert updated["chats"][0]["continuous_until"] == "2023-11-15T06:16:41+08:00"


def test_source_read_failure_does_not_advance_progress(capsys, tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "2023-11-01T00:00:00+08:00", "--db-dir", storage)
    assert code == 0
    before = bound["continuous_until"]
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)

    def fail_read(*_args, **_kwargs):
        raise RuntimeError("synthetic read failure")

    original_read = archive._read_live
    monkeypatch.setattr(archive, "_read_live", fail_read)
    code, failed = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 1 and failed["status"] == "failed"
    assert failed["chats"][0]["error_code"] == "archive_failed"
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", GROUP)
    assert status["continuous_until"] == before and status["message_count"] == 2
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM runs WHERE status='failed'").fetchone()[0] == 1
    con.close()
    monkeypatch.setattr(archive, "_read_live", original_read)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["status"] == "complete"


def test_interrupted_before_commit_rolls_back_batch(capsys, tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "2023-11-01T00:00:00+08:00", "--db-dir", storage)
    assert code == 0
    before_until = bound["continuous_until"]
    rows = live_rows([(3, 103, 1700000190, 1, 2, "中断前新消息")])
    synthetic_account(tmp_path, monkeypatch, {"message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON))})
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)
    original = archive._ingest_live

    def crash(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt()

    monkeypatch.setattr(archive, "_ingest_live", crash)
    with pytest.raises(KeyboardInterrupt):
        archive.main(["update", "--root", str(tmp_path / "libs"), "--chat", GROUP])
    capsys.readouterr()
    monkeypatch.setattr(archive, "_ingest_live", original)
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", GROUP)
    assert status["message_count"] == 2 and status["continuous_until"] == before_until
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0] == 0
    con.close()
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed" and not verified["warnings"]
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["counts"]["new"] == 1 and updated["chats"][0]["message_count"] == 3


def test_interrupted_after_commit_keeps_data_and_marks_page_pending(capsys, tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "2023-11-01T00:00:00+08:00", "--db-dir", storage)
    assert code == 0
    rows = live_rows([(3, 103, 1700000190, 1, 2, "提交后中断")])
    synthetic_account(tmp_path, monkeypatch, {"message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON))})
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)
    original_publish = web.publish_page

    def crash(*_args, **_kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(web, "publish_page", crash)
    with pytest.raises(KeyboardInterrupt):
        archive.main(["update", "--root", str(tmp_path / "libs"), "--chat", GROUP])
    capsys.readouterr()
    monkeypatch.setattr(web, "publish_page", original_publish)
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", GROUP)
    assert status["message_count"] == 3
    assert status["published_version"] < status["content_version"]
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"
    assert any(item.startswith("page_pending:") for item in verified["warnings"])
    code, rebuilt = run(capsys, "rebuild-page", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and rebuilt["status"] == "complete"
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert verified["status"] == "passed"
    assert not any(item.startswith("page_pending:") for item in verified["warnings"])
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000300)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["counts"]["new"] == 0 and updated["chats"][0]["message_count"] == 3


def test_backup_failure_leaves_no_partial_backup(capsys, tmp_path, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    a = make_export(tmp_path / "a", [item], images_requested=True)
    add_image(a, data, relative)
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    target = tmp_path / "backup"
    original = archive.shutil.copy2

    def fail_copy(*_args, **_kwargs):
        raise OSError("synthetic disk full")

    monkeypatch.setattr(archive.shutil, "copy2", fail_copy)
    code, result = run(capsys, "backup", "--root", tmp_path / "libs", "--output", target)
    assert code == 1 and result["status"] == "failed"
    assert not target.exists()
    monkeypatch.setattr(archive.shutil, "copy2", original)
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"
    code, backup = run(capsys, "backup", "--root", tmp_path / "libs", "--output", target)
    assert code == 0 and backup["verified"] is True and (target / "manifest.json").is_file()


def test_disk_space_error_reports_required_bytes_without_writing(capsys, tmp_path, monkeypatch):
    from collections import namedtuple

    Usage = namedtuple("Usage", "total used free")
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "一")])
    original = archive.shutil.disk_usage
    monkeypatch.setattr(archive.shutil, "disk_usage", lambda _path: Usage(0, 0, 0))
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 1 and result["error_code"] == "disk_space"
    assert "至少需要" in result["reason"] and "当前可用" in result["reason"]
    con = schema.open_library(lib_dir)
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    con.close()
    target = tmp_path / "backup"
    code, result = run(capsys, "backup", "--root", tmp_path / "libs", "--output", target)
    assert code == 1 and result["error_code"] == "disk_space"
    assert not target.exists()
    monkeypatch.setattr(archive.shutil, "disk_usage", original)
    code, applied = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and applied["chats"][0]["message_count"] == 1
    code, backup = run(capsys, "backup", "--root", tmp_path / "libs", "--output", target)
    assert code == 0 and backup["verified"] is True


def test_acceptance_1000_then_100_duplicates_50_new(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    start, end = "2023-11-14T00:00:00+08:00", "2023-11-16T00:00:00+08:00"
    base = [msg(index, f"第{index}条") for index in range(1, 1001)]
    a = make_export(tmp_path / "a", base, start=start, end=end)
    original_json = (a / "聊天记录.json").read_bytes()
    original_report = (a / "验证报告.json").read_bytes()
    code, first = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and first["chats"][0]["message_count"] == 1000
    second_messages = base[900:] + [msg(index, f"新{index}条") for index in range(1001, 1051)]
    b = make_export(tmp_path / "b", second_messages, start=start, end=end)
    for attempt in range(2):
        code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
        assert code == 0 and result["chats"][0]["message_count"] == 1050
        if attempt == 0:
            assert result["counts"]["new"] == 50 and result["counts"]["duplicate"] == 100
        else:
            assert result["counts"]["new"] == 0 and result["chats"][0]["sources_reused"] == 1
    for _ in range(2):
        code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
        assert code == 0 and result["chats"][0]["message_count"] == 1050
    assert (a / "聊天记录.json").read_bytes() == original_json
    assert (a / "验证报告.json").read_bytes() == original_report
    assert len(list((lib_dir / "pages").glob("*/聊天记录.html"))) == 1
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"


def test_two_libraries_same_chat_username_do_not_mix(capsys, tmp_path):
    lib_a, _ = init_library(capsys, tmp_path / "a", alias="甲")
    lib_b, _ = init_library(capsys, tmp_path / "b", alias="乙")
    a = make_export(tmp_path / "ea", [msg(1, "甲库消息")])
    b = make_export(tmp_path / "eb", [msg(2, "乙库消息")])
    code, _ = run(capsys, "import", "--root", tmp_path / "a" / "libs", "--input", a, "--apply")
    assert code == 0
    code, _ = run(capsys, "import", "--root", tmp_path / "b" / "libs", "--input", b, "--apply")
    assert code == 0
    assert "甲库消息" in page_of(lib_a).read_text(encoding="utf-8")
    assert "乙库消息" not in page_of(lib_a).read_text(encoding="utf-8")
    assert "乙库消息" in page_of(lib_b).read_text(encoding="utf-8")
    assert "甲库消息" not in page_of(lib_b).read_text(encoding="utf-8")
    con = schema.open_library(lib_a)
    assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    con.close()


def test_live_account_mismatch_stops_update(capsys, tmp_path, monkeypatch):
    import export_wechat

    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    init_library(capsys, tmp_path)
    code, _ = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                  "--from", "2023-11-01T00:00:00+08:00", "--db-dir", storage)
    assert code == 0

    class OtherAccount:
        own_username = "wxid_other_account"
        root = Path(storage)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(export_wechat, "LocalAccount", lambda _db_dir=None: OtherAccount())
    code, failed = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 1 and failed["status"] == "failed"
    assert failed["error_code"] == "account_mismatch"


def test_forwarded_messages_count_once_and_survive_reimport(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    fwd1 = msg(1, "[聊天记录]", local_type="49", type_="合并转发", forwarded_messages=[
        {"time": "2023-11-14T22:13:21+08:00", "sender": "小林", "display_sender": "小林",
         "sender_username": "wxid_a", "sender_role": "contact", "type": "文本", "content": "转发一"},
        {"time": "2023-11-14T22:13:22+08:00", "sender": "我", "display_sender": "我",
         "sender_username": OWNER, "sender_role": "self", "type": "文本", "content": "转发二"},
    ])
    fwd2 = msg(2, "[聊天记录]", local_type="49", type_="合并转发", forwarded_messages=[
        {"time": "2023-11-14T22:13:23+08:00", "sender": "小林", "display_sender": "小林",
         "sender_username": "wxid_a", "sender_role": "contact", "type": "文本", "content": "另一次转发"},
    ])
    a = make_export(tmp_path / "a", [fwd1, fwd2])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 2
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", "读书会")
    assert status["forwarded_count"] == 3
    rows = payload_rows(page_of(lib_dir))
    assert [row["kind"] for row in rows] == ["forward", "forward"]
    assert [len(row["forwarded_messages"]) for row in rows] == [2, 1]
    assert "合并转发内 3 条" in page_of(lib_dir).read_text(encoding="utf-8")
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and again["chats"][0]["message_count"] == 2
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", "读书会")
    assert status["forwarded_count"] == 3


def test_live_time_boundaries_include_start_exclude_end(capsys, tmp_path, monkeypatch):
    rows = [(1, 101, 1700000100, 1, 2, "起点消息"), (2, 102, 1700000101, 1, 2, "终点消息")]
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: rows}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "2023-11-15T06:15:00+08:00", "--db-dir", storage)
    assert code == 0 and bound["message_count"] == 1
    assert bound["continuous_until"] == "2023-11-15T06:15:01+08:00"
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["counts"]["new"] == 1
    assert updated["chats"][0]["message_count"] == 2


def test_old_message_removed_from_wechat_is_kept(capsys, tmp_path, monkeypatch):
    storage, _ = synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000100)
    lib_dir, _ = init_library(capsys, tmp_path)
    code, bound = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", GROUP,
                      "--from", "2023-11-01T00:00:00+08:00", "--db-dir", storage)
    assert code == 0 and bound["message_count"] == 2
    synthetic_account(tmp_path, monkeypatch, {
        "message/message_0.db": shard({GROUP: live_rows()[:1]}, (OWNER, PERSON)),
    })
    monkeypatch.setattr(archive, "_now_ts", lambda: 1700000200)
    code, updated = run(capsys, "update", "--root", tmp_path / "libs", "--chat", GROUP)
    assert code == 0 and updated["chats"][0]["message_count"] == 2
    assert updated["counts"]["new"] == 0 and updated["counts"]["duplicate"] == 1
    assert "本人发言" in page_of(lib_dir).read_text(encoding="utf-8")
