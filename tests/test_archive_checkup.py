"""v4.3 归档体检与安全修复：合成数据、临时目录、故障注入。

说明：100k 条性能基准不在本测试文件内强制运行；本文件只覆盖正确性、
隐私边界、修复安全性与故障隔离。性能基准脚本/说明由 lead 另行接入。
"""
import argparse
from datetime import datetime, timedelta
import hashlib
import json
import sqlite3

import pytest

import archive
import archive_checkup as checkup_mod
import archive_schema as schema
import archive_search as search
import archive_state as state
import archive_web as web
from test_archive import (
    add_image, image_message, init_library, make_export, msg, page_of, payload_rows, png_bytes,
)


# ---------------------------------------------------------------------------
# 小助手
# ---------------------------------------------------------------------------

def run(capsys, *args):
    code = archive.main([str(item) for item in args])
    captured = capsys.readouterr()
    text = captured.out.strip() or captured.err.strip()
    return code, json.loads(text)


def ns_checkup(root, *, library=None, chat=None, deep=False, details=False):
    return argparse.Namespace(root=root, library=library, chat=chat, deep=deep,
                              json=True, details=details)


def ns_repair(root, *, library=None, pages=False, search_index=False, staging=False,
              dry_run=False, apply=False, replace_modified=False):
    return argparse.Namespace(root=root, library=library, pages=pages, search_index=search_index,
                              staging=staging, dry_run=dry_run, apply=apply,
                              replace_modified=replace_modified)


def by_id(result):
    return {item["id"]: item for item in result["checks"]}


def snapshot(lib_dir):
    root = lib_dir
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()}


def sync_gaps(con, chat_id):
    gaps = state.coverage_gaps(con, chat_id)
    con.execute("UPDATE chats SET known_gaps=? WHERE id=?", (state.gaps_to_json(gaps), chat_id))
    con.commit()


def import_one(capsys, tmp_path, messages, *, folder="a", name="读书会", username="g1@chatroom",
               images_requested=False, image_files=()):
    export = make_export(tmp_path / folder, messages, name=name, username=username,
                         images_requested=images_requested)
    for data, relative in image_files:
        add_image(export, data, relative)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", export, "--apply")
    assert code == 0, result
    return export, result


def rebuild_search(lib_dir):
    con = schema.open_library(lib_dir)
    try:
        search.rebuild_index(con, lib_dir)
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 正常库：不误报 error、summary/status、隐私边界
# ---------------------------------------------------------------------------

def test_checkup_healthy_library_no_error_and_no_leak(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    secret = "SECRET_BODY_7f3a"
    data = png_bytes()
    item, relative = image_message(1, data)
    import_one(capsys, tmp_path, [msg(2, secret), item], images_requested=True,
               image_files=[(data, relative)])
    rebuild_search(lib_dir)

    result = checkup_mod.cmd_checkup(ns_checkup(tmp_path / "libs", deep=True))
    assert result["operation"] == "checkup"
    assert result["library_id"] == library_id
    assert result["format_version"] == 3
    assert result["generated_at"]
    assert result["status"] in {"ok", "warning"}
    assert result["summary"]["errors"] == 0
    assert result["summary"]["checks"] == len(result["checks"]) == 16
    assert (result["summary"]["errors"] + result["summary"]["warnings"]
            + result["summary"]["infos"] == 16)
    checks = by_id(result)
    for expected in ("sqlite_integrity", "format_version", "message_integrity", "coverage",
                     "pending_review", "images_missing_failed", "image_objects", "page_health",
                     "search_index", "runs_sources", "orphan_files", "space_recovery",
                     "media_missing_failed", "media_objects", "media_orphans"):
        assert expected in checks
    assert all(item["severity"] != "error" for item in result["checks"])
    for item in result["checks"]:
        assert {"id", "severity", "count", "message", "hint"} <= set(item)
        assert "details" not in item
    blob = json.dumps(result, ensure_ascii=False)
    assert secret not in blob
    assert "读书会" not in blob
    assert str(tmp_path) not in blob
    assert str(lib_dir) not in blob

    space = checks["space_recovery"]
    assert space["severity"] == "info"
    assert space["bytes"]["db"] > 0
    assert space["bytes"]["objects"] > 0
    assert space["bytes"]["pages"] > 0
    assert space["bytes"]["search"] > 0
    assert space["bytes"]["total"] >= space["bytes"]["db"]
    assert space["recovery_count"] == 0

    # details=True 才出现相对路径；仍不出现绝对路径
    detailed = checkup_mod.cmd_checkup(ns_checkup(tmp_path / "libs", details=True))
    detailed_blob = json.dumps(detailed, ensure_ascii=False)
    assert "search.sqlite3" in detailed_blob
    assert str(tmp_path) not in detailed_blob
    assert secret not in detailed_blob
    assert by_id(detailed)["search_index"]["details"][0]["path"] == "search.sqlite3"


def test_checkup_message_integrity_and_chat_filter(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "甲会话正文")], folder="a", name="甲群", username="g1@chatroom")
    import_one(capsys, tmp_path, [msg(2, "乙会话正文")], folder="b", name="乙群", username="g2@chatroom")

    con = schema.open_library(lib_dir)
    try:
        chats = {row["name"]: dict(row) for row in con.execute("SELECT * FROM chats")}
        row = con.execute("SELECT id,payload FROM messages WHERE chat_id=?",
                          (chats["乙群"]["id"],)).fetchone()
        payload = json.loads(row["payload"])
        payload["content"] = "被篡改的内容"
        con.execute("UPDATE messages SET payload=? WHERE id=?",
                    (json.dumps(payload, ensure_ascii=False), row["id"]))
        con.commit()

        result = checkup_mod.checkup(con, lib_dir)
        checks = by_id(result)
        assert result["status"] == "error"
        assert checks["message_integrity"]["severity"] == "error"
        assert checks["message_integrity"]["count"] == 1
        assert checks["message_integrity"]["chat_ids"] == [chats["乙群"]["chat_id"]]
        assert checks["message_integrity"]["breakdown"]["content_hash_mismatch"] == 1
        assert "乙群" not in json.dumps(result, ensure_ascii=False)

        # 只查甲群：逐会话检查为空，全局检查仍执行
        only_a = checkup_mod.checkup(con, lib_dir, chat_ids=[chats["甲群"]["id"]])
        ca = by_id(only_a)
        assert ca["message_integrity"]["count"] == 0
        assert ca["message_integrity"]["severity"] == "info"
        assert ca["page_health"]["count"] == 0
        assert "sqlite_integrity" in ca and "search_index" in ca
        assert only_a["status"] in {"ok", "warning"}

        # 空列表：逐会话检查为空
        empty = checkup_mod.checkup(con, lib_dir, chat_ids=[])
        ce = by_id(empty)
        for check_id in ("message_integrity", "coverage", "pending_review",
                         "images_missing_failed", "page_health"):
            assert ce[check_id]["count"] == 0
            assert ce[check_id]["severity"] == "info"

        # cmd_checkup 解析会话名称 / 公开 ID / 列表
        by_name = checkup_mod.cmd_checkup(ns_checkup(tmp_path / "libs", chat=["甲群"]))
        assert by_id(by_name)["message_integrity"]["count"] == 0
        by_public = checkup_mod.cmd_checkup(
            ns_checkup(tmp_path / "libs", chat=chats["乙群"]["chat_id"]))
        assert by_id(by_public)["message_integrity"]["count"] == 1

        # details=True 才含会话名
        detailed = checkup_mod.checkup(con, lib_dir, details=True)
        detail_blob = json.dumps(by_id(detailed)["message_integrity"]["details"], ensure_ascii=False)
        assert "乙群" in detail_blob
        assert "被篡改的内容" not in detail_blob
        assert str(tmp_path) not in json.dumps(detailed, ensure_ascii=False)
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 缺图/失败图片、待核对事项
# ---------------------------------------------------------------------------

def test_checkup_missing_failed_images_and_pending_review(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "原文", server=1001)], folder="a")
    import_one(capsys, tmp_path, [msg(1, "候选", server=1001)], folder="b")

    missing_item, _ = image_message(2, png_bytes(b"missing"), status="missing")
    failed_item, _ = image_message(3, png_bytes(b"failed"), status="failed", reason="decode_failed")
    old = msg(4, "旧消息", username="", role="unknown")
    reply = msg(5, "回复", reference={
        "sender": "小林", "display_sender": "小林", "sender_username": "wxid_a",
        "sender_role": "contact", "source_status": "unknown", "svrid": "999",
        "type": "1", "content": "被引用"})
    import_one(capsys, tmp_path, [missing_item, failed_item, old, reply], folder="c",
               images_requested=True)

    con = schema.open_library(lib_dir)
    try:
        result = checkup_mod.checkup(con, lib_dir)
        checks = by_id(result)
        pending = checks["pending_review"]
        assert pending["severity"] == "warning"
        assert pending["count"] == 3
        assert pending["breakdown"] == {"pending_conflicts": 1, "unresolved_sender": 1,
                                        "unresolved_reference": 1}
        images = checks["images_missing_failed"]
        assert images["severity"] == "warning"
        assert images["count"] == 2
        assert images["breakdown"] == {"missing": 1, "failed": 1}
        assert pending["chat_ids"] == images["chat_ids"]
        assert "读书会" not in json.dumps(result, ensure_ascii=False)

        detailed = checkup_mod.checkup(con, lib_dir, details=True)
        detail_blob = json.dumps(by_id(detailed)["pending_review"]["details"], ensure_ascii=False)
        assert "读书会" in detail_blob
        assert "原文" not in detail_blob and "候选" not in detail_blob
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 覆盖区间、缺口与连续进度
# ---------------------------------------------------------------------------

def test_checkup_coverage_rules(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "一")])

    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["coverage"]["severity"] == "info"

        # known_gaps 与实际覆盖不一致 -> error
        con.execute("UPDATE chats SET known_gaps='[[1,2]]' WHERE id=?", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["coverage"]["severity"] == "error"
        assert checks["coverage"]["breakdown"]["gaps_mismatch"] == 1

        # 恢复 known_gaps；非法覆盖区间（start >= end）-> error
        sync_gaps(con, chat["id"])
        con.execute("INSERT INTO coverage (chat_id,kind,start_ts,end_ts,created_at) "
                    "VALUES (?, 'import', 2000, 2000, 'x')", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["coverage"]["severity"] == "error"
        assert checks["coverage"]["breakdown"]["coverage_invalid"] == 1

        # 连续进度落后于 continuous 覆盖 -> warning（保持 known_gaps 一致）
        con.execute("DELETE FROM coverage WHERE end_ts<=start_ts")
        con.execute("UPDATE chats SET archive_start=1000, continuous_until=1500 WHERE id=?",
                    (chat["id"],))
        con.execute("INSERT INTO coverage (chat_id,kind,start_ts,end_ts,created_at) "
                    "VALUES (?, 'continuous', 1000, 2000, 'x')", (chat["id"],))
        con.commit()
        sync_gaps(con, chat["id"])
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["coverage"]["severity"] == "warning"
        assert checks["coverage"]["breakdown"]["continuous_behind_coverage"] == 1

        # continuous_until 早于 archive_start -> error
        con.execute("UPDATE chats SET continuous_until=900 WHERE id=?", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["coverage"]["severity"] == "error"
        assert checks["coverage"]["breakdown"]["continuous_rollback"] == 1

        # 有 continuous 覆盖但 continuous_until 为空 -> warning
        con.execute("UPDATE chats SET continuous_until=NULL WHERE id=?", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["coverage"]["severity"] == "warning"
        assert checks["coverage"]["breakdown"]["continuous_missing"] == 1
    finally:
        con.close()


def test_checkup_reports_known_gap_warning(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    jan = make_export(tmp_path / "jan", [msg(1, "一月", timestamp=int(schema.parse_iso("2026-01-15T12:00:00+08:00").timestamp()))],
                      start="2026-01-01T00:00:00+08:00", end="2026-02-01T00:00:00+08:00")
    mar = make_export(tmp_path / "mar", [msg(2, "三月", timestamp=int(schema.parse_iso("2026-03-15T12:00:00+08:00").timestamp()))],
                      start="2026-03-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")
    code, _ = run(capsys, "import", "--root", tmp_path / "libs",
                  "--input", jan, "--input", mar, "--apply")
    assert code == 0
    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir, details=True))
        coverage = checks["coverage"]
        assert coverage["severity"] == "warning"
        assert coverage["breakdown"].get("known_gap") == 1
        assert coverage["count"] >= 1
        assert coverage["details"][0]["code"] == "known_gap"
        assert "2026-02-01" in coverage["details"][0]["start"]
        assert "2026-03-01" in coverage["details"][0]["end"]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 网页：pending/stale、页面图片同尺寸损坏、手工修改
# ---------------------------------------------------------------------------

def test_checkup_page_pending_and_image_digest(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    import_one(capsys, tmp_path, [item], images_requested=True, image_files=[(data, relative)])

    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "info"

        # 内容版本前进但网页未刷新 -> warning
        con.execute("UPDATE chats SET content_version=content_version+1 WHERE id=?", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "warning"
        assert checks["page_health"]["count"] == 1
        assert checks["page_health"]["breakdown"].get("page_stale") == 1

        # publication pending -> warning
        con.execute("UPDATE publications SET status='pending' WHERE chat_id=?", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "warning"
        assert checks["page_health"]["breakdown"].get("page_pending") == 1

        # 恢复健康
        con.execute("UPDATE publications SET status='published' WHERE chat_id=?", (chat["id"],))
        con.execute("UPDATE chats SET content_version=content_version-1 WHERE id=?", (chat["id"],))
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "info"

        # 页面图片同尺寸损坏 -> error（必须 SHA-256，不只比大小）
        page = page_of(lib_dir)
        image = next((page.parent / "images").glob("*.png"))
        original = image.read_bytes()
        corrupted = bytes([original[0] ^ 0xFF]) + original[1:]
        assert len(corrupted) == len(original)
        image.write_bytes(corrupted)
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "error"
        assert checks["page_health"]["breakdown"].get("page_image_mismatch") == 1
        assert checks["page_health"]["chat_ids"] == [chat["chat_id"]]
        detailed = checkup_mod.checkup(con, lib_dir, details=True)
        detail_paths = [issue["path"] for issue in by_id(detailed)["page_health"]["details"][0]["issues"]]
        assert detail_paths and all(path.startswith("pages/") for path in detail_paths)
        assert str(tmp_path) not in json.dumps(detailed, ensure_ascii=False)

        # 页面文件被手工修改 -> error page_modified
        image.write_bytes(original)
        page.write_text("手工修改", encoding="utf-8")
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "error"
        assert checks["page_health"]["breakdown"].get("page_modified") == 1
    finally:
        con.close()


def test_checkup_page_missing_and_repair_rebuilds(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    import_one(capsys, tmp_path, [item], images_requested=True, image_files=[(data, relative)])
    page = page_of(lib_dir)
    page.unlink()

    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "error"
        assert checks["page_health"]["breakdown"].get("page_missing") == 1
    finally:
        con.close()
    result = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True, apply=True))
    assert result["status"] == "complete"
    assert result["counts"]["pages_rebuilt"] == 1
    assert page.is_file() and "条归档消息" in page.read_text(encoding="utf-8")

    # 页面图片副本缺失 -> error page_image_missing -> 重建后恢复
    image = next((page.parent / "images").glob("*.png"))
    image.unlink()
    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "error"
        assert checks["page_health"]["breakdown"].get("page_image_missing") == 1
    finally:
        con.close()
    result = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True, apply=True))
    assert result["status"] == "complete"
    assert result["counts"]["pages_rebuilt"] == 1
    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "info"
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 图片对象：deep 摘要差异、孤立对象、缺失
# ---------------------------------------------------------------------------

def test_checkup_deep_object_digest_and_orphans(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    import_one(capsys, tmp_path, [item], images_requested=True, image_files=[(data, relative)])

    con = schema.open_library(lib_dir)
    try:
        asset = con.execute("SELECT * FROM assets").fetchone()
        obj = lib_dir / asset["object_path"]
        original = obj.read_bytes()
        corrupted = bytes([original[0] ^ 0xFF]) + original[1:]
        assert len(corrupted) == len(original)
        obj.write_bytes(corrupted)

        # deep=False 只查路径/存在/字节数；deep=True 才全量 SHA-256
        shallow = by_id(checkup_mod.checkup(con, lib_dir, deep=False))
        assert shallow["image_objects"]["severity"] == "info"
        assert shallow["image_objects"]["count"] == 0
        deep = by_id(checkup_mod.checkup(con, lib_dir, deep=True))
        assert deep["image_objects"]["severity"] == "error"
        assert deep["image_objects"]["count"] == 1
        assert deep["image_objects"]["breakdown"].get("object_digest_mismatch") == 1

        # 恢复对象；正常对象不应被误报为孤立
        obj.write_bytes(original)
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["image_objects"]["count"] == 0
        assert checks["orphan_objects"]["count"] == 0

        # 孤立对象；.tmp_* 忽略
        stray = lib_dir / "objects" / "aa" / ("a" * 64 + ".png")
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_bytes(b"stray")
        (lib_dir / "objects" / "aa" / ".tmp_keep").write_bytes(b"temp")
        checks = by_id(checkup_mod.checkup(con, lib_dir, details=True))
        assert checks["orphan_objects"]["severity"] == "warning"
        assert checks["orphan_objects"]["count"] == 1
        assert checks["orphan_objects"]["details"][0]["path"] == "objects/aa/" + "a" * 64 + ".png"
        assert checks["image_objects"]["count"] == 0

        # 缺失对象 -> error
        obj.unlink()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["image_objects"]["severity"] == "error"
        assert checks["image_objects"]["breakdown"].get("object_missing") == 1
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 搜索索引：缺失、落后、损坏、摘要不一致
# ---------------------------------------------------------------------------

def test_checkup_search_index_missing_stale_corrupt_and_digest(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "第一条"), msg(2, "第二条")])
    rebuild_search(lib_dir)

    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "info"
        assert checks["search_index"]["state"] == "ready"

        # 改 docs.content_hash -> error
        scon = sqlite3.connect(str(search.index_path(lib_dir)))
        try:
            scon.execute("UPDATE docs SET content_hash=? WHERE message_id=(SELECT MIN(message_id) FROM docs)",
                         ("0" * 64,))
            scon.commit()
        finally:
            scon.close()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "error"
        assert checks["search_index"]["state"] == "mismatch"
        assert "docs_digest_mismatch" in checks["search_index"]["problems"]

        # 重建后删除一条 docs -> warning（落后）
        search.rebuild_index(con, lib_dir)
        scon = sqlite3.connect(str(search.index_path(lib_dir)))
        try:
            scon.execute("DELETE FROM docs WHERE message_id=(SELECT MIN(message_id) FROM docs)")
            scon.commit()
        finally:
            scon.close()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "warning"
        assert checks["search_index"]["state"] == "stale"
        assert "docs_missing" in checks["search_index"]["problems"]

        # revision 落后 -> warning
        search.rebuild_index(con, lib_dir)
        con.execute("UPDATE library SET revision=revision+1 WHERE id=1")
        con.commit()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "warning"
        assert "revision_stale" in checks["search_index"]["problems"]

        # 缺失 -> warning
        search.index_path(lib_dir).unlink()
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "warning"
        assert checks["search_index"]["state"] == "missing"

        # 损坏 -> error；只读检查不自动重建
        search.index_path(lib_dir).write_bytes(b"not a sqlite database")
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "error"
        assert checks["search_index"]["state"] == "corrupt"
        assert search.index_path(lib_dir).read_bytes() == b"not a sqlite database"

        # 默认不输出路径；details=True 才给相对路径
        plain = by_id(checkup_mod.checkup(con, lib_dir))
        assert "search.sqlite3" not in json.dumps(plain, ensure_ascii=False)
        detailed = by_id(checkup_mod.checkup(con, lib_dir, details=True))
        assert detailed["search_index"]["details"][0]["path"] == "search.sqlite3"
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 中断任务、未完成来源、孤立文件与临时文件
# ---------------------------------------------------------------------------

def test_checkup_runs_sources_and_orphan_files(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    import_one(capsys, tmp_path, [item], images_requested=True, image_files=[(data, relative)])

    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        page = page_of(lib_dir)
        con.execute("INSERT INTO runs (run_id,operation,started_at,status,stage) "
                    "VALUES ('run_interrupted_test','update','2026-01-01T00:00:00+08:00','interrupted','interrupted')")
        con.execute("INSERT INTO runs (run_id,operation,started_at,status,error_code) "
                    "VALUES ('run_failed_test','import','2026-01-01T00:00:00+08:00','failed','archive_failed')")
        con.execute("INSERT INTO sources (chat_id,kind,digest,status,created_at) "
                    "VALUES (?, 'live','pending-digest','pending','2026-01-01T00:00:00+08:00')",
                    (chat["id"],))
        con.commit()

        orphan = page.parent / "images" / "9999_deadbeef0000.png"
        orphan.write_bytes(b"orphan")
        manual = page.parent / "聊天记录.手工修改-20260101_000000-abcd.html"
        manual.write_text("manual", encoding="utf-8")

        staging = lib_dir / "staging"
        previews = staging / "previews"
        previews.mkdir(parents=True, exist_ok=True)
        now = datetime.now(schema.SHANGHAI)
        old = (now - timedelta(days=8)).isoformat(timespec="seconds")
        fresh = now.isoformat(timespec="seconds")
        (previews / "preview_0123456789abcdef.json").write_text(
            json.dumps({"preview_id": "preview_0123456789abcdef", "created_at": old}),
            encoding="utf-8")
        (previews / "preview_1111111111111111.json").write_text("{not json", encoding="utf-8")
        (previews / "preview_fedcba9876543210.json").write_text(
            json.dumps({"preview_id": "preview_fedcba9876543210", "created_at": fresh}),
            encoding="utf-8")
        preview_dir = staging / "preview_tmpdir"
        preview_dir.mkdir()
        (preview_dir / "inside.txt").write_text("x", encoding="utf-8")
        (staging / ".tmp_staging").write_text("x", encoding="utf-8")
        (staging / "partial.tmp").write_text("x", encoding="utf-8")
        (page.parent / ".page_abc.tmp").write_text("x", encoding="utf-8")
        (page.parent / "images" / ".img_abc").write_text("x", encoding="utf-8")

        result = checkup_mod.checkup(con, lib_dir, details=True)
        assert str(tmp_path) not in json.dumps(result, ensure_ascii=False)
        checks = by_id(result)

        rs = checks["runs_sources"]
        assert rs["severity"] == "warning"
        assert rs["count"] == 3
        assert rs["breakdown"]["runs_interrupted"] == 1
        assert rs["breakdown"]["runs_failed"] == 1
        assert rs["breakdown"]["sources_pending"] == 1
        assert "run_interrupted_test" in json.dumps(rs["recent"])

        of = checks["orphan_files"]
        assert of["severity"] == "warning"
        paths = {entry["path"] for entry in of["details"]}
        prefix = "pages/" + chat["chat_id"]
        assert prefix + "/images/9999_deadbeef0000.png" in paths
        assert "staging/previews/preview_0123456789abcdef.json" in paths
        assert "staging/previews/preview_1111111111111111.json" in paths
        assert "staging/preview_tmpdir" in paths
        assert "staging/.tmp_staging" in paths
        assert "staging/partial.tmp" in paths
        assert prefix + "/.page_abc.tmp" in paths
        assert prefix + "/images/.img_abc" in paths
        assert "staging/previews/preview_fedcba9876543210.json" not in paths
        assert all("手工修改" not in path for path in paths)
        assert of["breakdown"]["orphan_page_image"] == 1
        assert of["breakdown"]["preview_expired"] == 1
        assert of["breakdown"]["preview_corrupt"] == 1
        assert of["breakdown"]["preview_temp_dir"] == 1
        assert of["breakdown"]["page_temp"] == 2
        assert of["breakdown"]["staging_temp"] == 2

        # 默认输出不含路径/会话名
        plain = checkup_mod.checkup(con, lib_dir)
        plain_blob = json.dumps(plain, ensure_ascii=False)
        assert "9999_deadbeef0000" not in plain_blob
        assert "preview_0123456789abcdef" not in plain_blob
        assert "读书会" not in plain_blob
    finally:
        con.close()


# ---------------------------------------------------------------------------
# repair：dry-run 不改文件；apply 修复页面/索引/staging 且不减少正式数据
# ---------------------------------------------------------------------------

def test_repair_dry_run_then_apply(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    import_one(capsys, tmp_path, [msg(2, "原文", server=1002), item],
               images_requested=True, image_files=[(data, relative)])
    import_one(capsys, tmp_path, [msg(2, "候选", server=1002)], folder="b")

    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        page = page_of(lib_dir)
        # 页面图片同尺寸损坏 + 内容版本前进（待刷新）
        image = next((page.parent / "images").glob("*.png"))
        original = image.read_bytes()
        image.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])
        con.execute("UPDATE chats SET content_version=content_version+1 WHERE id=?", (chat["id"],))
        con.commit()
        # 孤立页图 + 手工修改副本 + 网页临时文件
        orphan = page.parent / "images" / "9999_deadbeef0000.png"
        orphan.write_bytes(b"orphan")
        manual = page.parent / "聊天记录.手工修改-20260101_000000-abcd.html"
        manual.write_text("manual", encoding="utf-8")
        page_tmp = page.parent / ".page_abc.tmp"
        page_tmp.write_text("x", encoding="utf-8")
        # staging：过期/损坏/新鲜预览、临时目录、临时文件
        staging = lib_dir / "staging"
        previews = staging / "previews"
        previews.mkdir(parents=True, exist_ok=True)
        now = datetime.now(schema.SHANGHAI)
        old = (now - timedelta(days=8)).isoformat(timespec="seconds")
        fresh = now.isoformat(timespec="seconds")
        expired = previews / "preview_0123456789abcdef.json"
        expired.write_text(json.dumps({"preview_id": "preview_0123456789abcdef",
                                       "created_at": old}), encoding="utf-8")
        corrupt = previews / "preview_1111111111111111.json"
        corrupt.write_text("{not json", encoding="utf-8")
        fresh_path = previews / "preview_fedcba9876543210.json"
        fresh_path.write_text(json.dumps({"preview_id": "preview_fedcba9876543210",
                                          "created_at": fresh}), encoding="utf-8")
        preview_dir = staging / "preview_tmpdir"
        preview_dir.mkdir()
        (preview_dir / "inside.txt").write_text("x", encoding="utf-8")
        staging_tmp = staging / ".tmp_staging"
        staging_tmp.write_text("x", encoding="utf-8")
        # 搜索索引缺失
        search.index_path(lib_dir).unlink()

        def counts():
            return {
                "messages": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                "assets": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
                "conflicts": con.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0],
                "recoveries": len(schema.list_recovery_points(lib_dir)),
                "objects": len([p for p in (lib_dir / "objects").rglob("*") if p.is_file()]),
            }

        before_counts = counts()
        before_recovery_ids = {point["recovery_id"] for point in schema.list_recovery_points(lib_dir)}
        before_runs = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        before_files = snapshot(lib_dir)

        # --dry-run：不写任何文件、不建恢复点、不写 runs
        dry = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True,
                                               search_index=True, staging=True, dry_run=True))
        assert dry["status"] == "ok" and dry["dry_run"] is True
        assert "recovery_id" not in dry and "run_id" not in dry
        assert dry["counts"]["pages_planned"] == 1
        assert dry["counts"]["pages_rebuilt"] == 0
        assert dry["counts"]["page_images_planned"] == 1
        assert dry["counts"]["page_temp_planned"] == 1
        assert dry["counts"]["search_planned"] == 1 and dry["counts"]["search_rebuilt"] == 0
        assert dry["counts"]["staging_planned"] == 4 and dry["counts"]["staging_removed"] == 0
        assert all(action["status"] == "planned" for action in dry["actions"])
        assert snapshot(lib_dir) == before_files
        assert counts() == before_counts
        assert con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == before_runs
        assert {point["recovery_id"] for point in schema.list_recovery_points(lib_dir)} == before_recovery_ids

        # --apply
        applied = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True,
                                                   search_index=True, staging=True, apply=True))
        assert applied["status"] == "complete"
        assert applied["dry_run"] is False
        assert applied["recovery_id"] and applied["run_id"]
        assert applied["counts"]["pages_rebuilt"] == 1
        assert applied["counts"]["pages_failed"] == 0
        assert applied["counts"]["page_images_removed"] == 2
        assert applied["counts"]["page_temp_removed"] == 1
        assert applied["counts"]["search_rebuilt"] == 1
        assert applied["counts"]["staging_removed"] == 4
        assert applied["counts"]["actions_total"] == len(applied["actions"])
        assert all(action["status"] == "done" for action in applied["actions"])

        # 正式数据、对象、冲突、恢复点不减少
        after_counts = counts()
        assert after_counts["messages"] == before_counts["messages"]
        assert after_counts["assets"] == before_counts["assets"]
        assert after_counts["conflicts"] == before_counts["conflicts"]
        assert after_counts["objects"] == before_counts["objects"]
        assert after_counts["recoveries"] >= before_counts["recoveries"]
        recovery_ids = {point["recovery_id"] for point in schema.list_recovery_points(lib_dir)}
        assert applied["recovery_id"] in recovery_ids
        assert before_recovery_ids <= recovery_ids

        # 页面已修复：清单图片为正确摘要，坏副本不再复用
        rebuild_search(lib_dir)
        checks = by_id(checkup_mod.checkup(con, lib_dir, deep=True))
        assert checks["page_health"]["severity"] == "info"
        assert checks["search_index"]["severity"] == "info"
        assert checks["orphan_files"]["count"] == 0
        assert checks["image_objects"]["severity"] == "info"
        rows = payload_rows(page)
        image_rows = [row for row in rows if row.get("kind") == "image"]
        assert image_rows
        new_relative = image_rows[0]["relative_path"]
        assert hashlib.sha256((page.parent / new_relative).read_bytes()).hexdigest() == hashlib.sha256(data).hexdigest()
        assert not image.exists()
        assert not orphan.exists()
        assert not page_tmp.exists()
        assert not expired.exists() and not corrupt.exists() and not preview_dir.exists()
        assert not staging_tmp.exists()
        assert fresh_path.exists()
        assert manual.exists()

        # run 审计
        run_row = con.execute("SELECT * FROM runs WHERE run_id=?", (applied["run_id"],)).fetchone()
        assert run_row["operation"] == "repair"
        assert run_row["status"] == "committed"
        assert run_row["recovery_id"] == applied["recovery_id"]
        run_counts = json.loads(run_row["counts"])
        assert run_counts["pages_rebuilt"] == 1
        assert run_counts["search_rebuilt"] == 1
        assert run_counts["staging_removed"] == 4
        assert run_counts["actions_total"] == len(applied["actions"])
        assert "actions" in run_counts
    finally:
        con.close()

    # verify 通过；checkup 无 error（仍有待核对冲突 warning）
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"
    final = checkup_mod.cmd_checkup(ns_checkup(tmp_path / "libs", deep=True))
    assert final["status"] in {"ok", "warning"}
    assert final["summary"]["errors"] == 0
    final_checks = by_id(final)
    assert final_checks["page_health"]["severity"] == "info"
    assert final_checks["search_index"]["severity"] == "info"
    assert final_checks["orphan_files"]["severity"] == "info"


# ---------------------------------------------------------------------------
# 手工修改网页：默认不覆盖；replace_modified=True 才覆盖
# ---------------------------------------------------------------------------

def test_repair_modified_page_default_and_replace(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "第一条"), msg(2, "第二条")])
    page = page_of(lib_dir)
    page.write_text("手工修改", encoding="utf-8")

    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "error"
        assert "page_modified" in checks["page_health"]["breakdown"]
    finally:
        con.close()

    dry = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True, dry_run=True))
    assert dry["status"] == "ok"
    assert dry["counts"]["pages_skipped"] == 1
    assert dry["counts"]["pages_planned"] == 0
    assert dry["actions"][0]["status"] == "skipped"
    assert dry["actions"][0]["reason"] == "page_modified"
    assert page.read_text(encoding="utf-8") == "手工修改"

    applied = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True, apply=True))
    assert applied["status"] == "partial"
    assert applied["counts"]["pages_skipped"] == 1
    assert applied["counts"]["pages_rebuilt"] == 0
    assert applied["actions"][0]["status"] == "skipped"
    assert page.read_text(encoding="utf-8") == "手工修改"
    assert not list(page.parent.glob("聊天记录.手工修改-*.html"))

    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["severity"] == "error"
    finally:
        con.close()

    replaced = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True, apply=True,
                                                replace_modified=True))
    assert replaced["status"] == "complete"
    assert replaced["counts"]["pages_rebuilt"] == 1
    assert "条归档消息" in page.read_text(encoding="utf-8")
    backups = list(page.parent.glob("聊天记录.手工修改-*.html"))
    assert backups and backups[0].read_text(encoding="utf-8") == "手工修改"

    con = schema.open_library(lib_dir)
    try:
        checks = by_id(checkup_mod.checkup(con, lib_dir, details=True))
        assert checks["page_health"]["severity"] == "info"
        assert all("手工修改" not in entry["path"]
                   for entry in checks["orphan_files"].get("details", []))
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 故障注入：单页失败保留旧页并继续其他项
# ---------------------------------------------------------------------------

def test_repair_page_failure_is_isolated(capsys, tmp_path, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "甲一")], folder="a", name="甲群", username="g1@chatroom")
    import_one(capsys, tmp_path, [msg(2, "乙一")], folder="b", name="乙群", username="g2@chatroom")

    con = schema.open_library(lib_dir)
    try:
        chats = {row["name"]: dict(row) for row in con.execute("SELECT * FROM chats")}
        con.execute("UPDATE chats SET content_version=content_version+1")
        con.commit()
        pages = {name: web.page_dir(lib_dir, chat["chat_id"]) / schema.PAGE_NAME
                 for name, chat in chats.items()}
        old_a = pages["甲群"].read_bytes()
        original_publish = web.publish_page

        def fake_publish(conn, directory, chat_id, **kwargs):
            if chat_id == chats["甲群"]["id"]:
                return {"page_status": "pending", "reused": False,
                        "page_file": str(pages["甲群"]), "error": "page_failed",
                        "message": "网页生成失败", "old_page_preserved": True}
            return original_publish(conn, directory, chat_id, **kwargs)

        monkeypatch.setattr(web, "publish_page", fake_publish)
        result = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", pages=True, apply=True))
        assert result["status"] == "partial"
        assert result["counts"]["pages_failed"] == 1
        assert result["counts"]["pages_rebuilt"] == 1
        rebuilds = {action["chat_id"]: action for action in result["actions"]
                    if action["action"] == "rebuild"}
        assert rebuilds[chats["甲群"]["chat_id"]]["status"] == "failed"
        assert rebuilds[chats["甲群"]["chat_id"]]["reason"] == "page_failed"
        assert rebuilds[chats["乙群"]["chat_id"]]["status"] == "done"
        assert pages["甲群"].read_bytes() == old_a
        assert "条归档消息" in pages["乙群"].read_text(encoding="utf-8")
        pub_b = con.execute("SELECT * FROM publications WHERE chat_id=?",
                            (chats["乙群"]["id"],)).fetchone()
        assert pub_b["status"] == "published"
        current_b = con.execute("SELECT content_version FROM chats WHERE id=?",
                                (chats["乙群"]["id"],)).fetchone()[0]
        assert pub_b["published_version"] == current_b

        run_row = con.execute("SELECT * FROM runs WHERE run_id=?", (result["run_id"],)).fetchone()
        assert run_row["operation"] == "repair" and run_row["status"] == "partial"
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["page_health"]["chat_ids"] == [chats["甲群"]["chat_id"]]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 故障注入：搜索重建失败保留旧索引
# ---------------------------------------------------------------------------

def test_repair_search_failure_keeps_old_index(capsys, tmp_path, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "第一条"), msg(2, "第二条")])
    rebuild_search(lib_dir)

    con = schema.open_library(lib_dir)
    try:
        target = search.index_path(lib_dir)
        old_bytes = target.read_bytes()
        original = search.rebuild_index

        def fail(*args, **kwargs):
            raise RuntimeError("synthetic search failure")

        monkeypatch.setattr(search, "rebuild_index", fail)
        result = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", search_index=True, apply=True))
        assert result["status"] == "partial"
        assert result["counts"]["search_failed"] == 1
        assert result["counts"]["search_rebuilt"] == 0
        assert result["actions"][0]["kind"] == "search"
        assert result["actions"][0]["status"] == "failed"
        assert target.read_bytes() == old_bytes
        run_row = con.execute("SELECT * FROM runs WHERE run_id=?", (result["run_id"],)).fetchone()
        assert run_row["status"] == "partial"

        monkeypatch.setattr(search, "rebuild_index", original)
        again = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", search_index=True, apply=True))
        assert again["status"] == "complete"
        assert again["counts"]["search_rebuilt"] == 1
        checks = by_id(checkup_mod.checkup(con, lib_dir))
        assert checks["search_index"]["severity"] == "info"
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 故障注入：staging 清理失败要记录并继续
# ---------------------------------------------------------------------------

def test_repair_staging_failure_recorded(capsys, tmp_path, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "一")])
    staging = lib_dir / "staging"
    staging.mkdir(exist_ok=True)
    first = staging / ".tmp_first"
    second = staging / ".tmp_second"
    first.write_text("x", encoding="utf-8")
    second.write_text("x", encoding="utf-8")
    original_unlink = checkup_mod._unlink
    state_box = {"failed": False}

    def flaky_unlink(path):
        if not state_box["failed"]:
            state_box["failed"] = True
            raise PermissionError("synthetic")
        return original_unlink(path)

    monkeypatch.setattr(checkup_mod, "_unlink", flaky_unlink)
    result = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", staging=True, apply=True))
    assert result["status"] == "partial"
    assert result["counts"]["staging_failed"] == 1
    assert result["counts"]["staging_removed"] == 1
    assert sorted(action["status"] for action in result["actions"]) == ["done", "failed"]
    assert first.exists() != second.exists()

    con = schema.open_library(lib_dir)
    try:
        run_row = con.execute("SELECT * FROM runs WHERE run_id=?", (result["run_id"],)).fetchone()
        assert run_row["status"] == "partial"
        assert json.loads(run_row["counts"])["staging_failed"] == 1
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 参数校验、默认范围、格式版本与损坏库
# ---------------------------------------------------------------------------

def test_repair_argument_validation_and_default_scope(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "一")])
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        con.execute("UPDATE chats SET content_version=content_version+1 WHERE id=?", (chat["id"],))
        con.commit()
    finally:
        con.close()
    staging = lib_dir / "staging"
    previews = staging / "previews"
    previews.mkdir(parents=True, exist_ok=True)
    old = (datetime.now(schema.SHANGHAI) - timedelta(days=8)).isoformat(timespec="seconds")
    (previews / "preview_0123456789abcdef.json").write_text(
        json.dumps({"preview_id": "preview_0123456789abcdef", "created_at": old}), encoding="utf-8")

    with pytest.raises(schema.ArchiveError) as excinfo:
        checkup_mod.cmd_repair(ns_repair(tmp_path / "libs"))
    assert excinfo.value.stage == "arg_validate"
    assert excinfo.value.error_code == "invalid_arguments"
    with pytest.raises(schema.ArchiveError) as excinfo:
        checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", dry_run=True, apply=True))
    assert excinfo.value.stage == "arg_validate"
    assert excinfo.value.error_code == "invalid_arguments"

    # 三个范围都未指定 -> 默认全部
    dry = checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", dry_run=True))
    assert dry["status"] == "ok"
    assert {action["kind"] for action in dry["actions"]} == {"page", "search", "staging"}


def test_format_version_one_reports_migration_error(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "一")])
    con = schema.open_library(lib_dir)
    try:
        con.executescript("DROP TABLE chat_tags; DROP TABLE tags; "
                          "DROP TABLE chat_categories; DROP TABLE categories;")
        con.execute("UPDATE library SET format_version=1 WHERE id=1")
        con.execute("PRAGMA user_version=1")
        con.commit()
        result = checkup_mod.checkup(con, lib_dir)
        checks = by_id(result)
        assert result["format_version"] == 1
        assert result["status"] == "error"
        assert checks["format_version"]["severity"] == "error"
        assert "migrate" in checks["format_version"]["hint"]
        assert checks["message_integrity"]["severity"] == "info"
    finally:
        con.close()
    with pytest.raises(schema.ArchiveError) as excinfo:
        checkup_mod.cmd_repair(ns_repair(tmp_path / "libs", dry_run=True))
    assert excinfo.value.error_code == "migration_required"


def test_checkup_corrupt_database_returns_error(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "一")])
    (lib_dir / schema.LIBRARY_DB).write_bytes(b"this is not a sqlite database" * 100)

    explicit = checkup_mod.cmd_checkup(ns_checkup(tmp_path / "libs", library=str(lib_dir)))
    assert explicit["status"] == "error"
    assert explicit["operation"] == "checkup"
    assert explicit["summary"]["errors"] >= 1
    assert any(item["id"] == "sqlite_integrity" and item["severity"] == "error"
               for item in explicit["checks"])
    assert str(tmp_path) not in json.dumps(explicit, ensure_ascii=False)

    # 默认根目录只有一个损坏库时也不崩溃
    implicit = checkup_mod.cmd_checkup(ns_checkup(tmp_path / "libs"))
    assert implicit["status"] == "error"
    assert any(item["id"] == "sqlite_integrity" for item in implicit["checks"])


def test_repair_function_direct_dry_run_and_apply(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    import_one(capsys, tmp_path, [msg(1, "一")])
    con = schema.open_library(lib_dir)
    try:
        search.index_path(lib_dir).unlink()
        dry = checkup_mod.repair(con, lib_dir, search_index=True, dry_run=True)
        assert dry["status"] == "ok" and dry["dry_run"] is True
        assert not search.index_path(lib_dir).exists()
        applied = checkup_mod.repair(con, lib_dir, search_index=True, dry_run=False)
        assert applied["status"] == "complete"
        assert search.index_path(lib_dir).exists()
    finally:
        con.close()
