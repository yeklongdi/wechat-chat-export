"""v4.1 跨会话搜索：索引生命周期、过滤、跳转焦点与安全边界。"""
import json
from pathlib import Path
import sqlite3

import pytest

import archive
import archive_schema as schema
import archive_search as search
from test_archive import (
    add_image, image_message, init_library, make_export, msg, page_of, payload_rows, png_bytes, run,
)


def _three_chats(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    product = make_export(tmp_path / "product", [
        msg(1, "合同已签署，请查收附件", server=1001),
        msg(2, "收到合同，我下午处理", server=1002, sender="小王", username="wxid_b"),
        msg(3, "hello world release", server=1003, sender="小王", username="wxid_b"),
    ], name="产品研发群", username="g1@chatroom")
    family = make_export(tmp_path / "family", [
        msg(10, "周末回家吃饭", server=2001, sender="妈妈", username="wxid_mom"),
        msg(11, "合同放在书房了", server=2002, sender="妈妈", username="wxid_mom"),
    ], name="家庭群", username="g2@chatroom")
    ops = make_export(tmp_path / "ops", [
        msg(20, "运营合同模板更新", server=3001, sender="小陈", username="wxid_c"),
    ], name="运营群", username="g3@chatroom")
    code, result = run(capsys, "import", "--root", tmp_path / "libs",
                       "--input", product, "--input", family, "--input", ops, "--apply")
    assert code == 0 and result["status"] == "complete"
    return lib_dir


def test_cross_chat_search_and_filters(capsys, tmp_path):
    lib_dir = _three_chats(capsys, tmp_path)
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同")
    assert code == 0 and result["status"] == "ok" and result["total"] == 4
    assert {item["chat"] for item in result["results"]} == {"产品研发群", "家庭群", "运营群"}
    assert sum(item["count"] for item in result["chat_counts"]) == 4
    assert result["mode"] == "like"  # 2 字走 LIKE 兜底
    assert all(item["snippet"] and item["focus"] for item in result["results"])
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--chat", "产品研发群")
    assert code == 0 and result["total"] == 2
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--sender", "小王")
    assert code == 0 and result["total"] == 1 and result["results"][0]["sender_username"] == "wxid_b"
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--sender", "wxid_mom")
    assert code == 0 and result["total"] == 1 and result["results"][0]["chat"] == "家庭群"
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--type", "text")
    assert code == 0 and result["total"] == 4
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--type", "image")
    assert code == 0 and result["total"] == 0
    # 时间范围左闭右开
    start = schema.iso_ts(1700000002)
    end = schema.iso_ts(1700000003)
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同",
                       "--start", start, "--end", end)
    assert code == 0 and result["total"] == 1 and result["results"][0]["message_id"] == 2
    # 分页与时间排序
    code, page1 = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--limit", 2,
                      "--offset", 0, "--sort", "time")
    code, page2 = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--limit", 2,
                      "--offset", 2, "--sort", "time")
    assert page1["total"] == 4 and len(page1["results"]) == 2 and len(page2["results"]) == 2
    assert {item["message_id"] for item in page1["results"]}.isdisjoint(
        {item["message_id"] for item in page2["results"]})


def test_fts_and_like_return_same_results(capsys, tmp_path, monkeypatch):
    lib_dir = _three_chats(capsys, tmp_path)
    code, fts = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同已签")
    assert code == 0 and fts["mode"] == "fts5-trigram" and fts["total"] == 1
    assert fts["results"][0]["message_id"] == 1
    code, fts_en = run(capsys, "search", "--root", tmp_path / "libs", "--query", "hello world")
    assert code == 0 and fts_en["mode"] == "fts5-trigram" and fts_en["total"] == 1
    # 强制降级为 LIKE，结果应一致
    monkeypatch.setattr(search, "detect_fts", lambda: (False, False))
    code, rebuilt = run(capsys, "reindex", "--root", tmp_path / "libs", "--force")
    assert code == 0 and rebuilt["mode"] == "like"
    code, like = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同已签")
    assert code == 0 and like["mode"] == "like" and like["total"] == 1
    assert like["results"][0]["message_id"] == fts["results"][0]["message_id"]
    code, like_en = run(capsys, "search", "--root", tmp_path / "libs", "--query", "hello world")
    assert code == 0 and like_en["mode"] == "like" and like_en["total"] == 1
    assert like_en["results"][0]["message_id"] == fts_en["results"][0]["message_id"]


def test_reference_forward_card_and_pending_conflict(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    image, relative = image_message(5, data)
    messages = [
        msg(1, "原始正文", server=5001),
        msg(2, "回复内容", server=5002, reference={
            "sender": "小林", "display_sender": "小林", "sender_username": "wxid_a",
            "sender_role": "contact", "source_status": "resolved_by_svrid", "svrid": "5001",
            "type": "1", "content": "引用中的独特词"}),
        msg(3, "[聊天记录]", server=5003, local_type="49", type_="合并转发", forwarded_messages=[
            {"time": "2023-11-15T06:13:23+08:00", "sender": "小林", "display_sender": "小林",
             "sender_username": "wxid_a", "sender_role": "contact", "type": "文本", "content": "转发里的秘密词"}]),
        msg(4, "卡片标题", server=5004, local_type="49", type_="分享卡片", app_message={
            "kind": "link", "label": "文章", "title": "卡片标题", "description": "卡片描述里的关键词",
            "source": "某公众号", "url": "https://example.com/a"}),
        image,
    ]
    a = make_export(tmp_path / "a", messages, images_requested=True)
    add_image(a, data, relative)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 5
    # 引用、转发、卡片文本可搜，命中返回外层消息
    for query, expected in [("引用中的独特词", 2), ("转发里的秘密词", 3), ("卡片描述里的关键词", 4)]:
        code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", query)
        assert code == 0 and found["total"] == 1, (query, found)
        assert found["results"][0]["message_id"] == expected
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "秘密词", "--type", "forward")
    assert code == 0 and found["total"] == 1
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "关键词", "--type", "card")
    assert code == 0 and found["total"] == 1
    # 待核对候选不进入索引
    conflict = make_export(tmp_path / "conflict", [msg(1, "候选里的不应出现词", server=5001)])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", conflict, "--apply")
    assert code == 0 and result["counts"]["conflict"] == 1
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "不应出现词")
    assert code == 0 and found["total"] == 0
    # 图片消息可搜且类型过滤正确
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "图片", "--type", "image")
    assert code == 0 and found["total"] >= 1


def test_malicious_and_long_queries_are_safe(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    attack = "</script><img src=x onerror=alert(1)> 合同"
    a = make_export(tmp_path / "a", [msg(1, attack), msg(2, '引号 " 和 % _ 下划线')])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    for query in ['"合同"', "'; DROP TABLE docs; --", "<script>alert(1)</script>", "%", "_", "合同 OR 1=1", "a" * 200]:
        code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", query)
        assert code == 0 and result["status"] == "ok", (query, result)
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "a" * 201)
    assert code == 1 and result["error_code"] == "invalid_arguments"
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同", "--limit", 0)
    assert code == 1 and result["error_code"] == "invalid_arguments"
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "合同",
                       "--start", "2026-12-02T00:00:00+08:00", "--end", "2026-12-01T00:00:00+08:00")
    assert code == 1 and result["error_code"] == "invalid_arguments"
    assert archive.main(["search", "--root", str(tmp_path / "libs"), "--query", "合同", "--sort", "bad"]) == 2
    capsys.readouterr()


def test_focus_uses_server_id_or_stable_ordinal(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    old = msg(1, "没有服务端编号的旧消息")
    old.pop("server_id")
    old["local_id"] = 1
    a = make_export(tmp_path / "a", [old, msg(2, "有编号的消息", server=9002)])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "旧消息")
    assert code == 0 and result["results"][0]["focus"] == "row:0"
    code, result = run(capsys, "search", "--root", tmp_path / "libs", "--query", "有编号")
    assert code == 0 and result["results"][0]["focus"] == "9002"
    # 固定网页消息顺序与 row 序号一致
    rows = payload_rows(page_of(lib_dir))
    assert rows[0]["content"] == "没有服务端编号的旧消息"


def test_index_lifecycle_rebuild_and_restore(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "生命周期测试消息")])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["search_index"]["status"] == "ok"
    index_file = lib_dir / "search.sqlite3"
    assert index_file.is_file()
    code, status = run(capsys, "status", "--root", tmp_path / "libs")
    assert status["search_index"]["state"] == "ready" and status["search_index"]["stale"] is False
    # 新增消息后自动同步
    b = make_export(tmp_path / "b", [msg(2, "新增的同步消息")])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "同步消息")
    assert code == 0 and found["total"] == 1
    # 索引丢失自动重建
    index_file.unlink()
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "生命周期")
    assert code == 0 and found["total"] == 1 and index_file.is_file()
    # 索引损坏自动重建
    index_file.write_bytes(b"not a sqlite database")
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "生命周期")
    assert code == 0 and found["total"] == 1
    # 单会话 reindex
    code, rebuilt = run(capsys, "reindex", "--root", tmp_path / "libs", "--chat", "读书会")
    assert code == 0 and rebuilt["rebuilt"] is True
    # 备份不含搜索索引，恢复后可重建
    code, backup = run(capsys, "backup", "--root", tmp_path / "libs", "--output", tmp_path / "backup")
    assert code == 0 and not (tmp_path / "backup" / "search.sqlite3").exists()
    code, restored = run(capsys, "restore", "--backup", tmp_path / "backup", "--root", tmp_path / "restored")
    assert code == 0
    restored_lib = Path(restored["library_dir"])
    assert not (restored_lib / "search.sqlite3").exists()
    code, found = run(capsys, "search", "--root", tmp_path / "restored", "--query", "生命周期")
    assert code == 0 and found["total"] == 1 and (restored_lib / "search.sqlite3").is_file()


def test_v40_library_search_works_before_migration(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "旧库也能搜索")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    con = sqlite3.connect(lib_dir / "archive.sqlite3")
    for table in ("chat_tags", "tags", "chat_categories", "categories"):
        con.execute(f"DROP TABLE {table}")
    con.execute("UPDATE library SET format_version=1")
    con.execute("PRAGMA user_version=1")
    con.commit()
    con.close()
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "旧库也能")
    assert code == 0 and found["total"] == 1
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 1 and result["error_code"] == "migration_required"
