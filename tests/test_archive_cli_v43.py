"""v4.2/v4.3 CLI 集成测试：migrate、分类/标签、stats、checkup/repair。

模块级测试已覆盖各实现细节；这里只验证 archive.main 的参数接线、退出码、
自动搜索同步与跨命令状态，使用合成数据与临时目录。
"""
import json

import archive
import archive_schema as schema
from test_archive import init_library, make_export, msg


def run(capsys, *args):
    code = archive.main([str(item) for item in args])
    captured = capsys.readouterr()
    text = captured.out.strip() or captured.err.strip()
    return code, json.loads(text)


def downgrade_to_format_one(lib_dir):
    con = schema.open_library(lib_dir)
    try:
        con.executescript("DROP TABLE chat_tags; DROP TABLE tags; "
                          "DROP TABLE chat_categories; DROP TABLE categories;")
        con.execute("UPDATE library SET format_version=1 WHERE id=1")
        con.execute("PRAGMA user_version=1")
        con.commit()
    finally:
        con.close()
    (lib_dir / "search.sqlite3").unlink(missing_ok=True)


def test_migrate_cli_dry_run_apply_and_noop(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    export = make_export(tmp_path / "a", [msg(1, "迁移前的消息")])
    code, imported = run(capsys, "import", "--root", tmp_path / "libs", "--input", export, "--apply")
    assert code == 0, imported
    downgrade_to_format_one(lib_dir)

    code, dry = run(capsys, "migrate", "--root", tmp_path / "libs", "--dry-run")
    assert code == 0 and dry["status"] == "ok"
    assert dry["dry_run"] is True and dry["needs_migration"] is True
    assert dry["current_format"] == 1 and dry["target_format"] == 3
    assert dry["recovery_required"] is True
    assert "categories" in dry["pending_changes"]
    con = schema.open_library(lib_dir)
    try:
        assert schema.library_info(con)["format_version"] == 1
    finally:
        con.close()

    code, applied = run(capsys, "migrate", "--root", tmp_path / "libs")
    assert code == 0 and applied["status"] == "ok"
    assert applied["needs_migration"] is True and applied["write_status"] == "committed"
    assert applied["recovery_id"].startswith("rec_") and applied["run_id"]
    con = schema.open_library(lib_dir)
    try:
        assert schema.library_info(con)["format_version"] == 3
        assert int(con.execute("PRAGMA user_version").fetchone()[0]) == 3
        assert con.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0
        run_row = con.execute("SELECT operation,status FROM runs WHERE run_id=?",
                              (applied["run_id"],)).fetchone()
        assert run_row["operation"] == "migrate" and run_row["status"] == "committed"
    finally:
        con.close()

    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "迁移前")
    assert code == 0 and found["total"] == 1
    code, again = run(capsys, "migrate", "--root", tmp_path / "libs")
    assert code == 0 and again["needs_migration"] is False
    assert again["write_status"] == "unchanged"


def test_category_tag_cli_filters_and_search(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "项目合同评审")], name="读书会", username="g1@chatroom")
    b = make_export(tmp_path / "b", [msg(2, "周末聚餐")], name="家人", username="wxid_friend",
                    chat_type="private")
    code, imported = run(capsys, "import", "--root", tmp_path / "libs",
                         "--input", a, "--input", b, "--apply")
    assert code == 0, imported

    code, created = run(capsys, "category", "create", "工作", "--root", tmp_path / "libs")
    assert code == 0 and created["status"] == "ok"
    code, listed = run(capsys, "category", "list", "--root", tmp_path / "libs")
    assert code == 0 and any(item["name"] == "工作" for item in listed["categories"])
    code, set_result = run(capsys, "category", "set", "--root", tmp_path / "libs",
                           "--chat", "读书会", "--category", "工作")
    assert code == 0 and set_result["status"] == "ok"

    code, tag_created = run(capsys, "tag", "create", "重要", "--root", tmp_path / "libs")
    assert code == 0 and tag_created["status"] == "ok"
    code, attached = run(capsys, "tag", "attach", "--root", tmp_path / "libs",
                         "--chat", "读书会", "--tag", "重要")
    assert code == 0 and attached["status"] == "ok"

    code, chats = run(capsys, "list", "--root", tmp_path / "libs", "--library", library_id,
                      "--category", "工作", "--tag", "重要")
    assert code == 0 and [chat["name"] for chat in chats["chats"]] == ["读书会"]
    assert chats["chats"][0]["category"]["name"] == "工作"
    assert [tag["name"] for tag in chats["chats"][0]["tags"]] == ["重要"]

    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "项目",
                      "--category", "工作", "--tag", "重要")
    assert code == 0 and found["total"] == 1
    assert found["results"][0]["category"]["name"] == "工作"
    assert "重要" in [tag["name"] for tag in found["results"][0]["tags"]]

    # 删除分类/标签只解除关联，消息仍在。
    code, cleared = run(capsys, "category", "clear", "--root", tmp_path / "libs", "--chat", "读书会")
    assert code == 0
    code, detached = run(capsys, "tag", "detach", "--root", tmp_path / "libs",
                         "--chat", "读书会", "--tag", "重要")
    assert code == 0
    code, deleted = run(capsys, "category", "delete", "工作", "--root", tmp_path / "libs", "--yes")
    assert code == 0
    code, tag_deleted = run(capsys, "tag", "delete", "重要", "--root", tmp_path / "libs", "--yes")
    assert code == 0
    code, found = run(capsys, "search", "--root", tmp_path / "libs", "--query", "项目")
    assert code == 0 and found["total"] == 1


def test_stats_checkup_repair_cli_smoke(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "统计测试一")], name="读书会", username="g1@chatroom")
    b = make_export(tmp_path / "b", [msg(2, "统计测试二")], name="家人", username="wxid_friend",
                    chat_type="private")
    code, imported = run(capsys, "import", "--root", tmp_path / "libs",
                         "--input", a, "--input", b, "--apply")
    assert code == 0, imported

    code, overview = run(capsys, "stats", "--root", tmp_path / "libs")
    assert code == 0 and overview["operation"] == "stats"
    assert overview["overview"]["message_count"] == 2
    assert overview["overview"]["chat_count"] == 2
    code, chat_stats = run(capsys, "stats", "--root", tmp_path / "libs", "--chat", "读书会")
    assert code == 0 and chat_stats["chat"]["message_count"] == 1

    code, checked = run(capsys, "checkup", "--root", tmp_path / "libs", "--json")
    assert code == 0 and checked["status"] == "ok"
    assert len(checked["checks"]) == 16
    code, dry = run(capsys, "repair", "--root", tmp_path / "libs", "--dry-run")
    assert code == 0 and dry["status"] == "ok" and dry["dry_run"] is True
    code, applied = run(capsys, "repair", "--root", tmp_path / "libs", "--apply")
    assert code == 0 and applied["status"] == "complete"
    assert applied["recovery_id"].startswith("rec_")
    # repair 不改消息内容；搜索索引由 --search-index 自己负责，失败时不应被
    # 写后自动同步掩盖。
    assert "search_index" not in applied
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and verified["status"] == "passed"
