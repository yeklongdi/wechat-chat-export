"""v4.3.1 稳定性回归：R01–R07，全部使用合成数据和临时目录。"""
import hashlib
import json
from pathlib import Path

import pytest

import archive
import archive_schema as schema
import archive_state as state
import archive_web as web
from test_archive import (
    add_image, image_message, init_library, make_export, msg, page_of, payload_rows, png_bytes, run,
)


def ts(value: str) -> int:
    return int(schema.parse_iso(value).timestamp())


def _snapshot(lib_dir: Path) -> dict:
    con = schema.open_library(lib_dir)
    try:
        chats = [tuple(row) for row in con.execute(
            "SELECT chat_id,username,name,old_names,chat_type,archive_start,continuous_until,"
            "images_enabled,content_version,known_gaps FROM chats ORDER BY id")]
        messages = [tuple(row) for row in con.execute(
            "SELECT id,chat_id,server_id,timestamp,sender,sender_username,sender_role,display_sender,"
            "type,local_type,content,source_database,local_id,payload,content_hash FROM messages ORDER BY id")]
        coverage = [tuple(row) for row in con.execute(
            "SELECT chat_id,kind,start_ts,end_ts FROM coverage ORDER BY id")]
        categories = [tuple(row) for row in con.execute(
            "SELECT id,name,sort_order FROM categories ORDER BY id")]
        chat_categories = [tuple(row) for row in con.execute(
            "SELECT chat_id,category_id FROM chat_categories ORDER BY chat_id")]
        tags = [tuple(row) for row in con.execute("SELECT id,name FROM tags ORDER BY id")]
        chat_tags = [tuple(row) for row in con.execute(
            "SELECT chat_id,tag_id FROM chat_tags ORDER BY chat_id,tag_id")]
        assets = [tuple(row) for row in con.execute(
            "SELECT sha256,bytes,ext,object_path FROM assets ORDER BY sha256")]
        message_assets = [tuple(row) for row in con.execute(
            "SELECT message_id,asset_sha256,variant,preferred FROM message_assets ORDER BY id")]
        revision = con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0]
        runs = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    finally:
        con.close()
    pages = {path.parent.name: hashlib.sha256(path.read_bytes()).hexdigest()
             for path in (lib_dir / "pages").glob("*/聊天记录.html")}
    return {
        "chats": chats, "messages": messages, "coverage": coverage,
        "categories": categories, "chat_categories": chat_categories,
        "tags": tags, "chat_tags": chat_tags, "assets": assets,
        "message_assets": message_assets, "revision": revision,
        "runs": runs, "pages": pages,
    }


def _business_snapshot(lib_dir: Path) -> dict:
    snap = _snapshot(lib_dir)
    for key in ("revision", "runs", "pages"):
        snap.pop(key, None)
    return snap


def _r01_pair():
    timestamp = ts("2026-12-01T12:00:00+08:00")
    a = msg(19, "收到", timestamp=timestamp, server=0, source="message_0.db", local_id=19)
    b = msg(20, "收到", timestamp=timestamp, server=860000001, source="message_1.db", local_id=20)
    return a, b


def test_r01_different_sources_same_second_not_merged_in_either_order(capsys, tmp_path):
    a, b = _r01_pair()
    for label, first, second in (("ab", a, b), ("ba", b, a)):
        base = tmp_path / label
        lib_dir, _ = init_library(capsys, base)
        root = base / "libs"
        first_file = make_export(base / "first", [first],
                                 start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
        second_file = make_export(base / "second", [second],
                                  start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
        code, one = run(capsys, "import", "--root", root, "--input", first_file, "--apply")
        assert code == 0, one
        assert one["chats"][0]["message_count"] == 1
        code, two = run(capsys, "import", "--root", root, "--input", second_file, "--apply")
        assert code == 0, two
        assert two["chats"][0]["message_count"] == 2
        assert two["counts"]["new"] == 1 and two["counts"]["suspected_duplicates"] == 1
        assert two["chats"][0]["pending_conflicts"] == 0
        con = schema.open_library(lib_dir)
        try:
            observations = con.execute(
                "SELECT outcome,match_basis,related_message_id FROM observations "
                "WHERE source_id=(SELECT MAX(id) FROM sources)").fetchall()
        finally:
            con.close()
        assert len(observations) == 1
        assert observations[0]["outcome"] == "new"
        assert observations[0]["match_basis"] == "suspected"
        assert observations[0]["related_message_id"] is not None
        code, found = run(capsys, "search", "--root", root, "--query", "收到")
        assert code == 0 and found["total"] == 2
        code, stats = run(capsys, "stats", "--root", root, "--chat", "读书会")
        assert code == 0 and stats["chat"]["message_count"] == 2
        code, again = run(capsys, "import", "--root", root, "--input", first_file,
                          "--input", second_file, "--apply")
        assert code == 0 and again["counts"]["new"] == 0
        assert again["chats"][0]["message_count"] == 2


def test_r01_same_source_local_id_links_server_id(capsys, tmp_path):
    base = tmp_path / "link"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    timestamp = ts("2026-12-01T12:00:00+08:00")
    old = msg(19, "收到", timestamp=timestamp, server=0, source="message_0.db", local_id=19)
    new = msg(19, "收到", timestamp=timestamp, server=860000001, source="message_0.db", local_id=19)
    old_file = make_export(base / "old", [old],
                           start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    new_file = make_export(base / "new", [new],
                           start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, first = run(capsys, "import", "--root", root, "--input", old_file, "--apply")
    assert code == 0 and first["chats"][0]["message_count"] == 1
    code, second = run(capsys, "import", "--root", root, "--input", new_file, "--apply")
    assert code == 0 and second["counts"]["enriched"] == 1
    assert second["chats"][0]["message_count"] == 1
    con = schema.open_library(lib_dir)
    try:
        row = con.execute("SELECT server_id FROM messages").fetchone()
    finally:
        con.close()
    assert row["server_id"] == "860000001"
    code, found = run(capsys, "search", "--root", root, "--query", "收到")
    assert code == 0 and found["total"] == 1


def _typed_export(folder, *, name="同名群", username="g1@chatroom", chat_type="group", content="消息"):
    return make_export(
        folder, [msg(1, content, timestamp=ts("2026-12-01T12:00:00+08:00"))],
        name=name, username=username, chat_type=chat_type,
        start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00",
    )


def test_r02_chat_type_conflict_rejected_in_preview_apply_and_stale_preview(capsys, tmp_path):
    for first_type, second_type in (("group", "private"), ("private", "group")):
        base = tmp_path / f"type_{first_type}_{second_type}"
        lib_dir, _ = init_library(capsys, base)
        root = base / "libs"
        first = _typed_export(base / "first", chat_type=first_type, content="第一条")
        second = _typed_export(base / "second", chat_type=second_type, content="第二条")
        code, _ = run(capsys, "import", "--root", root, "--input", first, "--apply")
        assert code == 0
        snapshot = _snapshot(lib_dir)
        for mode in ("--preview", "--apply"):
            code, result = run(capsys, "import", "--root", root, "--input", second, mode)
            assert code == 1 and result["error_code"] == "chat_type_conflict"
            assert _snapshot(lib_dir) == snapshot

    # 整批预检：第二份输入冲突时，第一份新会话也不能被写入。
    base = tmp_path / "batch"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    code, _ = run(capsys, "import", "--root", root, "--input",
                  _typed_export(base / "base", chat_type="group"), "--apply")
    assert code == 0
    snapshot = _snapshot(lib_dir)
    new_group = _typed_export(base / "new", name="新群", username="g2@chatroom", chat_type="group")
    bad_private = _typed_export(base / "bad", chat_type="private")
    code, result = run(capsys, "import", "--root", root, "--input", new_group,
                       "--input", bad_private, "--apply")
    assert code == 1 and result["error_code"] == "chat_type_conflict"
    assert _snapshot(lib_dir) == snapshot

    # 预览后库状态变化：旧预览不能绕过类型检查。
    base = tmp_path / "preview_id"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    private = _typed_export(base / "private", chat_type="private")
    code, preview = run(capsys, "import", "--root", root, "--input", private, "--preview")
    assert code == 0
    group = _typed_export(base / "group", chat_type="group")
    code, _ = run(capsys, "import", "--root", root, "--input", group, "--apply")
    assert code == 0
    snapshot = _snapshot(lib_dir)
    code, result = run(capsys, "import", "--root", root, "--input", private, "--apply",
                       "--preview-id", preview["preview_id"])
    assert code == 1 and result["error_code"] == "chat_type_conflict"
    assert _snapshot(lib_dir) == snapshot


def test_r02_same_name_different_username_creates_separate_chats(capsys, tmp_path):
    base = tmp_path / "same_name"
    init_library(capsys, base)
    root = base / "libs"
    group = _typed_export(base / "group", name="同名群", username="g1@chatroom", chat_type="group")
    private = _typed_export(base / "private", name="同名群", username="wxid_friend", chat_type="private")
    code, result = run(capsys, "import", "--root", root, "--input", group, "--input", private, "--apply")
    assert code == 0 and len(result["chats"]) == 2
    code, listed = run(capsys, "list", "--root", root, "--library", "测试库")
    assert code == 0 and len(listed["chats"]) == 2
    assert {item["chat_type"] for item in listed["chats"]} == {"group", "private"}


def _image_export(folder, data: bytes, *, variant="original", server=5001, timestamp=None,
                  local_id=1, name="图片群", username="g1@chatroom"):
    timestamp = timestamp or ts("2026-12-01T12:00:00+08:00")
    item, relative = image_message(local_id, data, variant=variant, server=server,
                                   timestamp=timestamp, local_id=local_id)
    export = make_export(folder, [item], name=name, username=username, images_requested=True,
                         start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    add_image(export, data, relative)
    return export


def _import_image(capsys, root, folder):
    code, result = run(capsys, "import", "--root", root, "--input", folder, "--apply")
    assert code == 0, result
    return result


def _chat_image_sha(lib_dir: Path) -> str:
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT id FROM chats").fetchone()
        best = state.best_asset_map(con, chat["id"])
    finally:
        con.close()
    assert len(best) == 1
    return next(iter(best.values()))["sha256"]


def _page_image_sha(lib_dir: Path) -> str:
    page = page_of(lib_dir)
    rows = payload_rows(page)
    image = next(row for row in rows if row["kind"] == "image")
    return hashlib.sha256((page.parent / image["relative_path"]).read_bytes()).hexdigest()


def _pending_conflict(capsys, root):
    code, review = run(capsys, "review", "--root", root)
    assert code == 0
    pending = [item for item in review["conflicts"] if item["status"] == "pending"]
    assert len(pending) == 1
    return pending[0]


def _resolve(capsys, root, conflict_id, decision):
    code, result = run(capsys, "resolve", "--root", root, "--conflict", conflict_id,
                       "--decision", decision)
    assert code == 0, result
    return result


def test_r03_image_conflict_keeps_latest_adopted_choice(capsys, tmp_path):
    base = tmp_path / "r03_original"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    data_a, data_b, data_c = png_bytes(b"A"), png_bytes(b"B"), png_bytes(b"C")
    sha_b = hashlib.sha256(data_b).hexdigest()
    _import_image(capsys, root, _image_export(base / "a", data_a))
    _import_image(capsys, root, _image_export(base / "b", data_b))
    conflict = _pending_conflict(capsys, root)
    assert conflict["original_image"]["sha256"] == hashlib.sha256(data_a).hexdigest()
    assert conflict["candidate_image"]["sha256"] == sha_b
    _resolve(capsys, root, conflict["id"], "adopt-candidate")
    assert _chat_image_sha(lib_dir) == sha_b
    _import_image(capsys, root, _image_export(base / "c", data_c))
    conflict = _pending_conflict(capsys, root)
    assert conflict["original_image"]["sha256"] == sha_b
    assert conflict["candidate_image"]["sha256"] == hashlib.sha256(data_c).hexdigest()
    _resolve(capsys, root, conflict["id"], "keep-original")
    assert _chat_image_sha(lib_dir) == sha_b
    assert _page_image_sha(lib_dir) == sha_b

    code, exported = run(capsys, "export", "--root", root, "--chat", "图片群",
                         "--output", base / "out")
    assert code == 0, exported
    files = list((base / "out" / "images").glob("*.png"))
    assert len(files) == 1 and hashlib.sha256(files[0].read_bytes()).hexdigest() == sha_b

    code, backup = run(capsys, "backup", "--root", root, "--output", base / "backup")
    assert code == 0 and backup["verified"] is True
    code, restored = run(capsys, "restore", "--backup", base / "backup", "--root", base / "restored")
    assert code == 0 and restored["verified"] is True
    restored_lib = Path(restored["library_dir"])
    assert _chat_image_sha(restored_lib) == sha_b
    assert _page_image_sha(restored_lib) == sha_b
    code, verified = run(capsys, "verify", "--root", base / "restored")
    assert code == 0 and verified["status"] == "passed"

    code, again = run(capsys, "resolve", "--root", root, "--conflict", conflict["id"],
                      "--decision", "keep-original")
    assert code == 1 and again["error_code"] == "conflict_not_pending"
    assert _chat_image_sha(lib_dir) == sha_b


def test_r03_thumbnail_conflict_keeps_latest_adopted_choice(capsys, tmp_path):
    base = tmp_path / "r03_thumbnail"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    data_a, data_b, data_c = png_bytes(b"ta"), png_bytes(b"tb"), png_bytes(b"tc")
    sha_b = hashlib.sha256(data_b).hexdigest()
    _import_image(capsys, root, _image_export(base / "a", data_a, variant="thumbnail"))
    _import_image(capsys, root, _image_export(base / "b", data_b, variant="thumbnail"))
    conflict = _pending_conflict(capsys, root)
    _resolve(capsys, root, conflict["id"], "adopt-candidate")
    _import_image(capsys, root, _image_export(base / "c", data_c, variant="thumbnail"))
    conflict = _pending_conflict(capsys, root)
    assert conflict["original_image"]["sha256"] == sha_b
    _resolve(capsys, root, conflict["id"], "keep-original")
    assert _chat_image_sha(lib_dir) == sha_b
    assert _page_image_sha(lib_dir) == sha_b


def test_r03_stale_conflict_cannot_override_newer_choice(capsys, tmp_path):
    base = tmp_path / "r03_stale"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    data_a, data_b, data_c = png_bytes(b"sa"), png_bytes(b"sb"), png_bytes(b"sc")
    sha_c = hashlib.sha256(data_c).hexdigest()
    _import_image(capsys, root, _image_export(base / "a", data_a))
    _import_image(capsys, root, _image_export(base / "b", data_b))
    first_conflict = _pending_conflict(capsys, root)
    _import_image(capsys, root, _image_export(base / "c", data_c))
    code, review = run(capsys, "review", "--root", root, "--all")
    assert code == 0
    by_id = {item["id"]: item for item in review["conflicts"]}
    assert by_id[first_conflict["id"]]["status"] == "resolved"
    assert by_id[first_conflict["id"]]["decision"] == "superseded"
    second_conflict = _pending_conflict(capsys, root)
    _resolve(capsys, root, second_conflict["id"], "adopt-candidate")
    assert _chat_image_sha(lib_dir) == sha_c
    # 旧冲突已过期，不能再处理。
    code, stale = run(capsys, "resolve", "--root", root, "--conflict", first_conflict["id"],
                      "--decision", "keep-original")
    assert code == 1 and stale["error_code"] == "conflict_not_pending"
    assert _chat_image_sha(lib_dir) == sha_c
    # 模拟旧库中仍残留的待处理过期冲突：即使强行打开，也不能覆盖新选择。
    con = schema.open_library(lib_dir)
    try:
        con.execute("UPDATE conflicts SET status='pending',decision='',resolved_at='' WHERE id=?",
                    (first_conflict["id"],))
        con.commit()
    finally:
        con.close()
    code, stale = run(capsys, "resolve", "--root", root, "--conflict", first_conflict["id"],
                      "--decision", "keep-original")
    assert code == 1 and stale["error_code"] == "conflict_stale"
    assert _chat_image_sha(lib_dir) == sha_c


def _page_completeness(lib_dir: Path) -> str:
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        stats = state.chat_stats(con, chat["id"])
        return web._completeness(stats, bool(chat["images_enabled"]))
    finally:
        con.close()


def test_r04_missing_image_replay_stays_partial_until_filled(capsys, tmp_path):
    base = tmp_path / "r04"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    data = png_bytes(b"missing-image")
    item, relative = image_message(1, data, timestamp=ts("2026-12-01T12:00:00+08:00"))
    export = make_export(base / "export", [item], images_requested=True,
                         start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, first = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, first
    assert first["images"]["images_missing"] == 1
    assert first["chats"][0]["content_status"] == "partial"
    assert first["chats"][0]["message_count"] == 1
    assert "可用图片 0/1" in page_of(lib_dir).read_text(encoding="utf-8")
    assert _page_completeness(lib_dir) == "partial"
    con = schema.open_library(lib_dir)
    try:
        stats = state.chat_stats(con, con.execute("SELECT id FROM chats").fetchone()[0])
    finally:
        con.close()
    assert stats["image_missing"] == 1 and stats["image_failed"] == 0

    code, replay = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, replay
    assert replay["chats"][0]["sources_reused"] == 1
    assert replay["images"]["images_missing"] == 0
    assert replay["chats"][0]["content_status"] == "partial"
    assert replay["chats"][0]["message_count"] == 1
    assert "可用图片 0/1" in page_of(lib_dir).read_text(encoding="utf-8")
    assert _page_completeness(lib_dir) == "partial"

    add_image(export, data, relative)
    code, filled = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, filled
    assert filled["images"]["images_upgraded"] == 1
    assert filled["chats"][0]["content_status"] == "complete"
    assert filled["chats"][0]["message_count"] == 1
    assert "可用图片 1/1" in page_of(lib_dir).read_text(encoding="utf-8")
    assert _page_completeness(lib_dir) == "complete"


def test_r04_unrequested_images_do_not_mark_partial(capsys, tmp_path):
    base = tmp_path / "r04_plain"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    plain = msg(1, "[图片]", local_type="3", type_="图片",
                timestamp=ts("2026-12-01T12:00:00+08:00"))
    export = make_export(base / "export", [plain], images_requested=False,
                         start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    assert result["chats"][0]["content_status"] == "complete"
    assert _page_completeness(lib_dir) == "complete"
    con = schema.open_library(lib_dir)
    try:
        stats = state.chat_stats(con, con.execute("SELECT id FROM chats").fetchone()[0])
    finally:
        con.close()
    assert stats["image_missing"] == 0 and stats["image_failed"] == 0


def test_r05_old_source_replay_does_not_revert_new_name(capsys, tmp_path):
    base = tmp_path / "r05"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    old = make_export(base / "old", [msg(1, "旧消息", timestamp=ts("2023-11-14T12:00:00+08:00"))],
                      name="旧群名", start="2023-11-14T00:00:00+08:00", end="2023-11-15T00:00:00+08:00")
    new = make_export(base / "new", [msg(2, "新消息", timestamp=ts("2023-11-15T12:00:00+08:00"))],
                      name="新群名", start="2023-11-15T00:00:00+08:00", end="2023-11-16T00:00:00+08:00")
    newer = make_export(base / "newer", [msg(3, "最新消息", timestamp=ts("2023-11-16T12:00:00+08:00"))],
                        name="最新群名", start="2023-11-16T00:00:00+08:00", end="2023-11-17T00:00:00+08:00")
    code, first = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0
    chat_id = first["chats"][0]["chat_id"]
    page_path = Path(first["chats"][0]["page_file"])
    code, second = run(capsys, "import", "--root", root, "--input", new, "--apply")
    assert code == 0 and second["chats"][0]["chat_id"] == chat_id
    assert Path(second["chats"][0]["page_file"]) == page_path
    assert "新群名" in page_path.read_text(encoding="utf-8")

    code, preview = run(capsys, "import", "--root", root, "--input", old, "--preview")
    assert code == 0
    assert preview["chats"][0]["name"] == "新群名"
    assert preview["chats"][0]["content_changed"] is False

    code, replay = run(capsys, "import", "--root", root, "--input", old, "--apply")
    assert code == 0
    assert replay["chats"][0]["chat"] == "新群名"
    assert replay["chats"][0]["write_status"] == "unchanged"
    assert replay["chats"][0]["reused_page"] is True
    assert Path(replay["chats"][0]["page_file"]) == page_path
    assert "新群名" in page_path.read_text(encoding="utf-8")
    assert "旧群名" not in page_path.read_text(encoding="utf-8")
    code, alias = run(capsys, "status", "--root", root, "--chat", "旧群名")
    assert code == 0 and alias["chat"] == "新群名"

    code, third = run(capsys, "import", "--root", root, "--input", newer, "--apply")
    assert code == 0 and third["chats"][0]["chat"] == "最新群名"
    assert "最新群名" in page_path.read_text(encoding="utf-8")
    con = schema.open_library(lib_dir)
    try:
        old_names = json.loads(con.execute("SELECT old_names FROM chats WHERE chat_id=?", (chat_id,)).fetchone()[0])
    finally:
        con.close()
    assert "旧群名" in old_names and "新群名" in old_names
    for alias_name in ("旧群名", "新群名"):
        code, alias = run(capsys, "status", "--root", root, "--chat", alias_name)
        assert code == 0 and alias["chat"] == "最新群名"


def test_r06_declared_range_rejects_out_of_range_messages(capsys, tmp_path):
    base = tmp_path / "r06"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    start = "2026-12-01T00:00:00+08:00"
    end = "2026-12-02T00:00:00+08:00"
    valid = make_export(base / "valid", [msg(1, "起点消息", timestamp=ts(start))], start=start, end=end)
    code, preview = run(capsys, "import", "--root", root, "--input", valid, "--preview")
    assert code == 0
    code, result = run(capsys, "import", "--root", root, "--input", valid, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 1
    snapshot = _snapshot(lib_dir)
    for label, timestamp in (
            ("end", ts(end)),
            ("before", ts("2023-11-14T12:00:00+08:00")),
            ("after", ts(end) + 3600)):
        bad = make_export(base / label, [msg(1, f"越界-{label}", timestamp=timestamp)], start=start, end=end)
        for mode in ("--preview", "--apply"):
            code, result = run(capsys, "import", "--root", root, "--input", bad, mode)
            assert code == 1 and result["error_code"] == "range_mismatch"
            assert _snapshot(lib_dir) == snapshot


def test_r06_forwarded_internal_time_and_legacy_inputs_are_allowed(capsys, tmp_path):
    base = tmp_path / "r06_allow"
    init_library(capsys, base)
    root = base / "libs"
    start = "2026-12-01T00:00:00+08:00"
    end = "2026-12-02T00:00:00+08:00"
    forwarded = msg(1, "[聊天记录]", timestamp=ts(start), local_type="49", type_="合并转发",
                    forwarded_messages=[{
                        "time": "2023-11-14T22:13:21+08:00", "sender": "小林",
                        "display_sender": "小林", "sender_username": "wxid_a", "sender_role": "contact",
                        "type": "文本", "content": "转发内旧时间",
                    }])
    export = make_export(base / "fwd", [forwarded], start=start, end=end)
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 1
    code, status = run(capsys, "status", "--root", root, "--chat", "读书会")
    assert code == 0 and status["forwarded_count"] == 1

    legacy = make_export(
        base / "legacy",
        [msg(2, "旧格式消息", timestamp=ts("2023-11-15T12:00:00+08:00"), server=2002)],
        extra_meta={"range_start_inclusive": None, "range_end_exclusive": None},
    )
    code, result = run(capsys, "import", "--root", root, "--input", legacy, "--apply")
    assert code == 0 and result["chats"][0]["message_count"] == 2


def test_r06_verify_reports_legacy_coverage_contradiction(capsys, tmp_path):
    base = tmp_path / "r06_verify"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    export = make_export(base / "valid", [msg(1, "消息", timestamp=ts("2026-12-01T12:00:00+08:00"))],
                         start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, _ = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0
    con = schema.open_library(lib_dir)
    try:
        con.execute("UPDATE coverage SET start_ts=?,end_ts=?",
                    (ts("2023-11-14T00:00:00+08:00"), ts("2023-11-15T00:00:00+08:00")))
        con.commit()
    finally:
        con.close()
    code, verified = run(capsys, "verify", "--root", root)
    assert code == 1 and verified["status"] == "failed"
    assert any(item.startswith("message_outside_coverage:") for item in verified["problems"])
    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    finally:
        con.close()


def test_r07_no_change_import_has_no_dangling_recovery_point(capsys, tmp_path):
    base = tmp_path / "r07_nochange"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    export = make_export(base / "a", [msg(1, "第一条", timestamp=ts("2026-12-01T12:00:00+08:00"))],
                         start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, first = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0 and first["recovery_id"] == ""
    code, replay = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0
    assert replay["recovery_id"] == ""
    assert replay["chats"][0]["recovery_id"] == ""
    assert schema.list_recovery_points(lib_dir) == []
    con = schema.open_library(lib_dir)
    try:
        runs = con.execute("SELECT recovery_id FROM runs WHERE operation='import'").fetchall()
    finally:
        con.close()
    assert all(row["recovery_id"] == "" for row in runs)


def test_r07_multi_chat_change_keeps_one_restorable_recovery_point(capsys, tmp_path):
    base = tmp_path / "r07_multi"
    lib_dir, _ = init_library(capsys, base)
    root = base / "libs"
    first = make_export(base / "first", [msg(1, "第一条", timestamp=ts("2026-12-01T12:00:00+08:00"))],
                        start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, _ = run(capsys, "import", "--root", root, "--input", first, "--apply")
    assert code == 0
    code, _ = run(capsys, "category", "create", "工作", "--root", root)
    assert code == 0
    code, _ = run(capsys, "category", "set", "--chat", "读书会", "--category", "工作", "--root", root)
    assert code == 0
    code, _ = run(capsys, "tag", "create", "重要", "--root", root)
    assert code == 0
    code, _ = run(capsys, "tag", "attach", "--chat", "读书会", "--tag", "重要", "--root", root)
    assert code == 0
    before = _business_snapshot(lib_dir)
    points_before = {item["recovery_id"] for item in schema.list_recovery_points(lib_dir)}
    second = make_export(base / "second", [msg(2, "第二条", timestamp=ts("2026-12-02T12:00:00+08:00"))],
                         start="2026-12-02T00:00:00+08:00", end="2026-12-03T00:00:00+08:00")
    other = make_export(base / "other", [msg(3, "另一会话", timestamp=ts("2026-12-01T12:00:00+08:00"))],
                        name="另一群", username="g2@chatroom",
                        start="2026-12-01T00:00:00+08:00", end="2026-12-02T00:00:00+08:00")
    code, changed = run(capsys, "import", "--root", root, "--input", second, "--input", other, "--apply")
    assert code == 0 and len(changed["chats"]) == 2
    recovery_id = changed["recovery_id"]
    assert recovery_id
    assert {item["recovery_id"] for item in changed["chats"]} == {recovery_id}
    points_after = {item["recovery_id"] for item in schema.list_recovery_points(lib_dir)}
    assert points_after - points_before == {recovery_id}
    con = schema.open_library(lib_dir)
    try:
        runs = con.execute(
            "SELECT recovery_id FROM runs WHERE operation='import' ORDER BY id DESC LIMIT 2").fetchall()
    finally:
        con.close()
    assert {row["recovery_id"] for row in runs} == {recovery_id}
    after = _business_snapshot(lib_dir)

    code, restored = run(capsys, "restore", "--recovery", recovery_id, "--library", lib_dir,
                         "--root", base / "restored")
    assert code == 0 and restored["verified"] is True
    restored_lib = Path(restored["library_dir"])
    assert _business_snapshot(restored_lib) == before
    assert _business_snapshot(lib_dir) == after
    code, verified = run(capsys, "verify", "--root", base / "restored")
    assert code == 0 and verified["status"] == "passed"
