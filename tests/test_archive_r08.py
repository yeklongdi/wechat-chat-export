"""v4.3.2 R08 回归：历史媒体补录不得让会话名称与网页标题回退。

全部使用合成 JSON、合成 PNG 与临时资料库，不读取真实微信数据。
"""
import hashlib
import json
from pathlib import Path

import archive_schema as schema
from test_archive import (
    add_image, image_message, init_library, make_export, msg, page_of, png_bytes, run,
)


def ts(value: str) -> int:
    return int(schema.parse_iso(value).timestamp())


def _day(day: str, hour: int = 12) -> int:
    return ts(f"2023-11-{day}T{hour:02d}:00:00+08:00")


def _range(day: str) -> tuple[str, str]:
    start = f"2023-11-{day}T00:00:00+08:00"
    end_day = int(day) + 1
    return start, f"2023-11-{end_day:02d}T00:00:00+08:00"


def _export(folder: Path, *, name: str, day: str, index: int, content: str):
    start, end = _range(day)
    return make_export(folder, [msg(index, content, timestamp=_day(day))],
                       name=name, start=start, end=end)


def _image_export(folder: Path, *, name: str, day: str, seed: bytes = b"r08"):
    data = png_bytes(seed)
    item, relative = image_message(1, data, timestamp=_day(day))
    start, end = _range(day)
    export = make_export(folder, [item], name=name, start=start, end=end,
                         images_requested=True)
    return export, data, relative


def _chat_row(lib_dir: Path) -> dict:
    con = schema.open_library(lib_dir)
    try:
        row = con.execute("SELECT * FROM chats").fetchone()
        return dict(row)
    finally:
        con.close()


def _counts(lib_dir: Path) -> dict:
    con = schema.open_library(lib_dir)
    try:
        return {
            "messages": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "assets": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
            "message_assets": con.execute("SELECT COUNT(*) FROM message_assets").fetchone()[0],
        }
    finally:
        con.close()


def _page_hash(page: Path) -> str:
    return hashlib.sha256(page.read_bytes()).hexdigest()


def _assert_alias_search(capsys, root: Path, *, alias: str, query: str):
    code, status = run(capsys, "status", "--root", root, "--chat", alias)
    assert code == 0 and status["chat"] == "新群名"
    code, found = run(capsys, "search", "--root", root, "--query", query, "--chat", alias)
    assert code == 0 and found["total"] == 1


def test_r08_image_backfill_keeps_new_name_and_survives_backup_restore(capsys, tmp_path):
    base = tmp_path / "r08_backfill"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    old, data, relative = _image_export(base / "old", name="旧群名", day="14")
    code, first = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0, first
    assert first["chats"][0]["content_status"] == "partial"
    assert first["images"]["images_missing"] == 1
    chat_id = first["chats"][0]["chat_id"]
    page_path = Path(first["chats"][0]["page_file"])

    new = _export(base / "new", name="新群名", day="15", index=2, content="新消息")
    code, second = run(capsys, "import", "--root", root, "--input", new, "--apply")
    assert code == 0, second
    assert second["chats"][0]["chat_id"] == chat_id
    assert second["chats"][0]["chat"] == "新群名"
    assert Path(second["chats"][0]["page_file"]) == page_path
    assert "新群名" in page_path.read_text(encoding="utf-8")

    page_before = _page_hash(page_path)
    code, replay = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0, replay
    assert replay["chats"][0]["chat"] == "新群名"
    assert replay["chats"][0]["write_status"] == "unchanged"
    assert replay["chats"][0]["reused_page"] is True
    assert replay["chats"][0]["message_count"] == 2
    assert _page_hash(page_path) == page_before

    # 补齐旧包缺失的原图后，输入摘要变化，但名称证据仍早于当前名称。
    add_image(old, data, relative)
    code, preview = run(capsys, "import", "--root", root, "--input", old, "--preview")
    assert code == 0, preview
    chat_preview = preview["chats"][0]
    assert chat_preview["name"] == "新群名"
    assert chat_preview["content_changed"] is True
    assert chat_preview["counts"]["new"] == 0
    assert chat_preview["counts"]["duplicate"] == 1
    assert chat_preview["images"]["images_upgraded"] == 1
    assert chat_preview["name_status"] == "kept_historical"
    assert _page_hash(page_path) == page_before

    code, applied = run(capsys, "import", "--root", root, "--input", old,
                        "--apply", "--preview-id", preview["preview_id"])
    assert code == 0, applied
    chat_applied = applied["chats"][0]
    assert chat_applied["chat"] == "新群名"
    assert chat_applied["chat_id"] == chat_id
    assert Path(chat_applied["page_file"]) == page_path
    assert chat_applied["message_count"] == 2
    assert applied["counts"]["new"] == 0 and applied["counts"]["duplicate"] == 1
    assert applied["images"]["images_upgraded"] == 1
    assert chat_applied["content_status"] == "complete"
    assert _counts(lib_dir) == {"messages": 2, "assets": 1, "message_assets": 1}
    row = _chat_row(lib_dir)
    assert row["name"] == "新群名"
    assert "旧群名" in json.loads(row["old_names"])
    page_text = page_path.read_text(encoding="utf-8")
    assert "新群名" in page_text and "旧群名" not in page_text
    _assert_alias_search(capsys, root, alias="旧群名", query="新消息")

    # 独立备份、恢复到新目录后，名称、别名、消息、图片与网页保持一致。
    code, backup = run(capsys, "backup", "--root", root, "--output", base / "backup")
    assert code == 0 and backup["verified"] is True
    code, restored = run(capsys, "restore", "--backup", base / "backup",
                         "--root", base / "restored")
    assert code == 0 and restored["verified"] is True
    restored_lib = Path(restored["library_dir"])
    restored_row = _chat_row(restored_lib)
    assert restored_row["name"] == "新群名"
    assert "旧群名" in json.loads(restored_row["old_names"])
    assert _counts(restored_lib) == {"messages": 2, "assets": 1, "message_assets": 1}
    restored_page = page_of(restored_lib)
    assert restored_page.parent.name == page_path.parent.name
    assert "新群名" in restored_page.read_text(encoding="utf-8")
    con = schema.open_library(restored_lib)
    try:
        sha = con.execute("SELECT sha256 FROM assets").fetchone()[0]
    finally:
        con.close()
    assert sha == hashlib.sha256(data).hexdigest()
    code, found = run(capsys, "search", "--root", base / "restored",
                      "--query", "新消息", "--chat", "旧群名")
    assert code == 0 and found["total"] == 1
    code, verified = run(capsys, "verify", "--root", base / "restored")
    assert code == 0 and verified["status"] == "passed"
    assert _chat_row(lib_dir)["name"] == "新群名"


def test_r08_first_historical_import_after_new_keeps_new_name(capsys, tmp_path):
    base = tmp_path / "r08_history"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    new = _export(base / "new", name="新群名", day="15", index=2, content="新消息")
    code, first = run(capsys, "import", "--root", root, "--input", new, "--apply")
    assert code == 0, first
    chat_id = first["chats"][0]["chat_id"]
    page_path = Path(first["chats"][0]["page_file"])

    old, _data, _relative = _image_export(base / "old", name="旧群名", day="14")
    add_image(old, _data, _relative)
    code, preview = run(capsys, "import", "--root", root, "--input", old, "--preview")
    assert code == 0, preview
    assert preview["chats"][0]["name"] == "新群名"
    assert preview["chats"][0]["name_status"] == "kept_historical"
    assert preview["chats"][0]["counts"]["new"] == 1
    assert preview["chats"][0]["images"]["images_added"] == 1

    code, applied = run(capsys, "import", "--root", root, "--input", old,
                        "--apply", "--preview-id", preview["preview_id"])
    assert code == 0, applied
    chat = applied["chats"][0]
    assert chat["chat_id"] == chat_id and chat["chat"] == "新群名"
    assert chat["message_count"] == 2
    assert applied["counts"]["new"] == 1
    assert applied["images"]["images_added"] == 1
    assert Path(chat["page_file"]) == page_path
    assert "新群名" in page_path.read_text(encoding="utf-8")
    row = _chat_row(lib_dir)
    assert row["name"] == "新群名" and "旧群名" in json.loads(row["old_names"])
    _assert_alias_search(capsys, root, alias="旧群名", query="新消息")


def test_r08_true_newer_rename_and_out_of_order_packages(capsys, tmp_path):
    base = tmp_path / "r08_rename"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    old = _export(base / "old", name="旧群名", day="14", index=1, content="旧消息")
    code, _ = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0
    newer = _export(base / "newer", name="新群名", day="16", index=2, content="新消息")
    code, second = run(capsys, "import", "--root", root, "--input", newer, "--apply")
    assert code == 0 and second["chats"][0]["chat"] == "新群名"
    page_path = Path(second["chats"][0]["page_file"])

    middle = _export(base / "middle", name="中间群名", day="15", index=3, content="中间消息")
    code, preview = run(capsys, "import", "--root", root, "--input", middle, "--preview")
    assert code == 0 and preview["chats"][0]["name"] == "新群名"
    assert preview["chats"][0]["name_status"] == "kept_historical"
    code, applied = run(capsys, "import", "--root", root, "--input", middle, "--apply")
    assert code == 0 and applied["chats"][0]["chat"] == "新群名"
    assert "新群名" in page_path.read_text(encoding="utf-8")

    latest = _export(base / "latest", name="最新群名", day="17", index=4, content="最新消息")
    code, third = run(capsys, "import", "--root", root, "--input", latest, "--apply")
    assert code == 0 and third["chats"][0]["chat"] == "最新群名"
    assert "最新群名" in page_path.read_text(encoding="utf-8")
    row = _chat_row(lib_dir)
    old_names = json.loads(row["old_names"])
    assert {"旧群名", "新群名", "中间群名"} <= set(old_names)
    for alias in ("旧群名", "新群名", "中间群名"):
        code, status = run(capsys, "status", "--root", root, "--chat", alias)
        assert code == 0 and status["chat"] == "最新群名"


def test_r08_multi_package_out_of_order_uses_latest_evidence(capsys, tmp_path):
    base = tmp_path / "r08_multi"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    old = _export(base / "old", name="旧群名", day="14", index=1, content="旧消息")
    code, _ = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0
    late = _export(base / "late", name="较新群名", day="16", index=2, content="较新消息")
    early = _export(base / "early", name="较早群名", day="15", index=3, content="较早消息")
    code, result = run(capsys, "import", "--root", root, "--input", late,
                       "--input", early, "--apply")
    assert code == 0, result
    assert result["chats"][0]["chat"] == "较新群名"
    row = _chat_row(lib_dir)
    assert row["name"] == "较新群名"
    old_names = json.loads(row["old_names"])
    assert {"旧群名", "较早群名"} <= set(old_names)
    assert "较新群名" not in old_names
    code, status = run(capsys, "status", "--root", root, "--chat", "较早群名")
    assert code == 0 and status["chat"] == "较新群名"


def test_r08_same_period_conflict_keeps_current_and_requests_review(capsys, tmp_path):
    base = tmp_path / "r08_conflict"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    first = _export(base / "first", name="甲群名", day="15", index=1, content="甲消息")
    code, _ = run(capsys, "import", "--root", root, "--input", first, "--apply")
    assert code == 0
    page_path = page_of(lib_dir)
    page_before = _page_hash(page_path)
    conflict = _export(base / "conflict", name="乙群名", day="15", index=2, content="乙消息")
    code, preview = run(capsys, "import", "--root", root, "--input", conflict, "--preview")
    assert code == 0, preview
    assert preview["chats"][0]["name"] == "甲群名"
    assert preview["chats"][0]["name_status"] == "needs_review"
    assert preview["chats"][0]["name_review"]["reason"] == "same_period_name_conflict"
    assert _page_hash(page_path) == page_before

    code, applied = run(capsys, "import", "--root", root, "--input", conflict,
                        "--apply", "--preview-id", preview["preview_id"])
    assert code == 0, applied
    chat = applied["chats"][0]
    assert chat["chat"] == "甲群名"
    assert chat["name_status"] == "needs_review"
    assert chat["name_review"]["reason"] == "same_period_name_conflict"
    assert "甲群名" in page_path.read_text(encoding="utf-8")
    row = _chat_row(lib_dir)
    assert row["name"] == "甲群名" and "乙群名" in json.loads(row["old_names"])
    code, status = run(capsys, "status", "--root", root, "--chat", "乙群名")
    assert code == 0 and status["chat"] == "甲群名"

    # 冲突不阻断之后有明确更新依据的真实改名。
    later = _export(base / "later", name="丙群名", day="16", index=3, content="丙消息")
    code, renamed = run(capsys, "import", "--root", root, "--input", later, "--apply")
    assert code == 0 and renamed["chats"][0]["chat"] == "丙群名"
    assert renamed["chats"][0]["name_status"] == "renamed"


def test_r08_legacy_no_boundary_and_unknown_time_are_conservative(capsys, tmp_path):
    base = tmp_path / "r08_legacy"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    new = _export(base / "new", name="新群名", day="15", index=2, content="新消息")
    code, _ = run(capsys, "import", "--root", root, "--input", new, "--apply")
    assert code == 0
    page_path = page_of(lib_dir)

    legacy = make_export(
        base / "legacy",
        [msg(1, "旧消息", timestamp=_day("14"))],
        name="旧群名",
        extra_meta={"range_start_inclusive": None, "range_end_exclusive": None},
    )
    code, result = run(capsys, "import", "--root", root, "--input", legacy, "--apply")
    assert code == 0, result
    assert result["chats"][0]["chat"] == "新群名"
    assert result["chats"][0]["name_status"] == "kept_historical"
    assert "新群名" in page_path.read_text(encoding="utf-8")

    empty = make_export(
        base / "empty", [], name="无时间群名",
        extra_meta={"range_start_inclusive": None, "range_end_exclusive": None},
    )
    code, preview = run(capsys, "import", "--root", root, "--input", empty, "--preview")
    assert code == 0, preview
    assert preview["chats"][0]["name"] == "新群名"
    assert preview["chats"][0]["name_status"] == "needs_review"
    assert preview["chats"][0]["name_review"]["reason"] == "name_time_unknown"
    code, applied = run(capsys, "import", "--root", root, "--input", empty, "--apply")
    assert code == 0, applied
    assert applied["chats"][0]["chat"] == "新群名"
    assert "新群名" in page_path.read_text(encoding="utf-8")
    row = _chat_row(lib_dir)
    assert {"旧群名", "无时间群名"} <= set(json.loads(row["old_names"]))


def test_r08_bound_chat_historical_import_does_not_override_current_name(capsys, tmp_path):
    base = tmp_path / "r08_bound"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    current = _export(base / "current", name="绑定群名", day="15", index=2, content="当前消息")
    code, first = run(capsys, "import", "--root", root, "--input", current, "--apply")
    assert code == 0
    con = schema.open_library(lib_dir)
    try:
        con.execute("UPDATE chats SET archive_start=?,continuous_until=?",
                    (ts("2023-11-15T00:00:00+08:00"), ts("2023-11-16T00:00:00+08:00")))
        con.commit()
    finally:
        con.close()
    page_path = page_of(lib_dir)
    old = _export(base / "old", name="历史群名", day="14", index=1, content="历史消息")
    code, preview = run(capsys, "import", "--root", root, "--input", old, "--preview")
    assert code == 0, preview
    assert preview["chats"][0]["name"] == "绑定群名"
    assert preview["chats"][0]["name_status"] == "needs_review"
    assert preview["chats"][0]["name_review"]["reason"] == "bound_chat_name_preserved"
    code, applied = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0, applied
    assert applied["chats"][0]["chat"] == "绑定群名"
    assert "绑定群名" in page_path.read_text(encoding="utf-8")
    row = _chat_row(lib_dir)
    assert row["name"] == "绑定群名" and "历史群名" in json.loads(row["old_names"])


def test_r08_legacy_source_meta_without_name_fields_stays_conservative(capsys, tmp_path):
    """模拟 v4.3.1 已有库：来源 meta 没有 chat_name/name_accepted 字段。"""
    base = tmp_path / "r08_legacy_meta"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    old, data, relative = _image_export(base / "old", name="旧群名", day="14")
    code, _ = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0
    new = _export(base / "new", name="新群名", day="15", index=2, content="新消息")
    code, _ = run(capsys, "import", "--root", root, "--input", new, "--apply")
    assert code == 0
    con = schema.open_library(lib_dir)
    try:
        for row in con.execute("SELECT id,meta FROM sources").fetchall():
            meta = json.loads(row["meta"])
            meta.pop("chat_name", None)
            meta.pop("name_accepted", None)
            con.execute("UPDATE sources SET meta=? WHERE id=?",
                        (json.dumps(meta, ensure_ascii=False), row["id"]))
        con.commit()
    finally:
        con.close()
    add_image(old, data, relative)
    code, preview = run(capsys, "import", "--root", root, "--input", old, "--preview")
    assert code == 0, preview
    assert preview["chats"][0]["name"] == "新群名"
    assert preview["chats"][0]["name_status"] == "kept_historical"
    code, applied = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0, applied
    assert applied["chats"][0]["chat"] == "新群名"
    assert _chat_row(lib_dir)["name"] == "新群名"
