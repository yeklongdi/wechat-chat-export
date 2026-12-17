"""v4.2 分类/标签模块：全部使用合成导出与临时资料库，不访问真实聊天记录。"""
import argparse
import json
import sys

import pytest

import archive_schema as schema
import archive_taxonomy as tax
from test_archive import add_image, image_message, init_library, make_export, msg, png_bytes, run


# ---------------------------------------------------------------------------
# 夹具与辅助
# ---------------------------------------------------------------------------

def _make_library(capsys, tmp_path, chats=None, *, with_image=False):
    """建立资料库并导入若干合成会话，返回 (lib_dir, library_id)。"""
    lib_dir, library_id = init_library(capsys, tmp_path)
    chats = chats or [("读书会", "g1@chatroom"), ("产品群", "g2@chatroom")]
    for index, (name, username) in enumerate(chats):
        folder = tmp_path / f"export_{index}"
        messages = [msg(1, f"{name}的第一条"), msg(2, f"{name}的第二条")]
        if with_image and index == 0:
            data = png_bytes()
            item, relative = image_message(3, data)
            messages.append(item)
            folder = make_export(folder, messages, name=name, username=username, images_requested=True)
            add_image(folder, data, relative)
        else:
            folder = make_export(folder, messages, name=name, username=username)
        code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", folder, "--apply")
        assert code == 0, result
    return lib_dir, library_id


def _category_args(lib_dir, action, **extra):
    values = {
        "action": action, "root": lib_dir.parent, "library": lib_dir.name,
        "name": None, "chat": None, "category": None, "old": None, "new": None,
        "yes": False, "sort_order": None,
    }
    values.update(extra)
    return argparse.Namespace(**values)


def _tag_args(lib_dir, action, **extra):
    values = {
        "action": action, "root": lib_dir.parent, "library": lib_dir.name,
        "name": None, "chat": None, "tag": None, "yes": False,
    }
    values.update(extra)
    return argparse.Namespace(**values)


def _cat(lib_dir, action, **extra):
    return tax.cmd_category(_category_args(lib_dir, action, **extra))


def _tag(lib_dir, action, **extra):
    return tax.cmd_tag(_tag_args(lib_dir, action, **extra))


def _snapshot(lib_dir):
    con = schema.open_library(lib_dir)
    try:
        return {
            "revision": con.execute("SELECT revision FROM library WHERE id=1").fetchone()[0],
            "content_versions": {row["chat_id"]: row["content_version"]
                                 for row in con.execute("SELECT chat_id,content_version FROM chats")},
            "chat_updated_at": {row["chat_id"]: row["updated_at"]
                                for row in con.execute("SELECT chat_id,updated_at FROM chats")},
            "chat_count": con.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
            "message_count": con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "asset_count": con.execute("SELECT COUNT(*) FROM assets").fetchone()[0],
            "category_count": con.execute("SELECT COUNT(*) FROM categories").fetchone()[0],
            "tag_count": con.execute("SELECT COUNT(*) FROM tags").fetchone()[0],
            "chat_category_count": con.execute("SELECT COUNT(*) FROM chat_categories").fetchone()[0],
            "chat_tag_count": con.execute("SELECT COUNT(*) FROM chat_tags").fetchone()[0],
        }
    finally:
        con.close()


def _runs(lib_dir):
    con = schema.open_library(lib_dir)
    try:
        return [dict(row) for row in con.execute("SELECT * FROM runs ORDER BY id")]
    finally:
        con.close()


def _chats(lib_dir):
    con = schema.open_library(lib_dir)
    try:
        return {row["name"]: dict(row) for row in con.execute("SELECT * FROM chats")}
    finally:
        con.close()


class _FakeStdin:
    def __init__(self, answer=None, *, tty=True):
        self.answer = answer
        self.tty = tty
        self.reads = 0

    def isatty(self):
        return self.tty

    def readline(self):
        self.reads += 1
        if self.answer is None:
            raise EOFError
        return self.answer


# ---------------------------------------------------------------------------
# 分类 CRUD
# ---------------------------------------------------------------------------

def test_category_create_list_set_clear_rename_delete(capsys, tmp_path):
    lib_dir, library_id = _make_library(capsys, tmp_path)
    before = _snapshot(lib_dir)
    chats = _chats(lib_dir)
    reading = chats["读书会"]
    product = chats["产品群"]

    created = _cat(lib_dir, "create", name="公司工作")
    assert created["status"] == "ok"
    assert created["operation"] == "category" and created["action"] == "create"
    assert created["library_id"] == library_id
    assert created["write_status"] == "committed"
    assert created["recovery_id"] and created["run_id"]
    assert created["category"]["name"] == "公司工作"
    assert created["category"]["sort_order"] == 1
    assert created["category"]["chat_count"] == 0
    assert set(created["category"]) == {"id", "name", "sort_order", "chat_count", "created_at", "updated_at"}

    second = _cat(lib_dir, "create", name="个人生活")
    assert second["category"]["sort_order"] == 2

    runs_before = len(_runs(lib_dir))
    points_before = len(schema.list_recovery_points(lib_dir))
    listed = _cat(lib_dir, "list")
    assert listed["status"] == "ok" and listed["operation"] == "category" and listed["action"] == "list"
    assert listed["library_id"] == library_id
    assert set(listed) == {"status", "operation", "action", "library_id", "categories"}
    assert [item["name"] for item in listed["categories"]] == ["公司工作", "个人生活"]
    assert [item["chat_count"] for item in listed["categories"]] == [0, 0]
    # 列表只读：不写 run、不建恢复点
    assert len(_runs(lib_dir)) == runs_before
    assert len(schema.list_recovery_points(lib_dir)) == points_before

    assigned = _cat(lib_dir, "set", chat="读书会", category="公司工作")
    assert assigned["write_status"] == "committed"
    assert assigned["chat_id"] == reading["chat_id"] and assigned["chat"] == "读书会"
    assert assigned["category"]["name"] == "公司工作"
    assert assigned["category"]["chat_count"] == 1
    assert assigned["recovery_id"] and assigned["run_id"]

    con = schema.open_library(lib_dir)
    try:
        mapping = tax.chat_taxonomy_map(con)
        assert mapping[reading["id"]] == {
            "category": {"id": created["category"]["id"], "name": "公司工作"}, "tags": []}
        assert mapping[product["id"]] == {"category": None, "tags": []}
        assert tax.chat_taxonomy(con, reading["id"]) == mapping[reading["id"]]
        assert tax.chat_ids_for_filters(con, category="公司工作") == [reading["id"]]
    finally:
        con.close()

    # 重复 set 同一分类：unchanged，不建恢复点、不涨 revision，但写 committed run
    rev_before = _snapshot(lib_dir)["revision"]
    points_before = len(schema.list_recovery_points(lib_dir))
    again = _cat(lib_dir, "set", chat="读书会", category="公司工作")
    assert again["write_status"] == "unchanged" and again["recovery_id"] == ""
    assert again["counts"] == {"changed": 0}
    assert _snapshot(lib_dir)["revision"] == rev_before
    assert len(schema.list_recovery_points(lib_dir)) == points_before
    last_run = _runs(lib_dir)[-1]
    assert last_run["operation"] == "category-set" and last_run["status"] == "committed"
    assert json.loads(last_run["counts"]) == {"changed": 0}

    # 单选：已有分类时替换
    replaced = _cat(lib_dir, "set", chat="读书会", category="个人生活")
    assert replaced["write_status"] == "committed"
    assert replaced["category"]["name"] == "个人生活"
    con = schema.open_library(lib_dir)
    try:
        rows = con.execute("SELECT category_id FROM chat_categories WHERE chat_id=?", (reading["id"],)).fetchall()
        assert len(rows) == 1 and rows[0][0] == replaced["category"]["id"]
    finally:
        con.close()

    cleared = _cat(lib_dir, "clear", chat="读书会")
    assert cleared["write_status"] == "committed" and cleared["category"] is None
    assert cleared["chat_id"] == reading["chat_id"] and cleared["chat"] == "读书会"
    con = schema.open_library(lib_dir)
    try:
        assert tax.chat_taxonomy(con, reading["id"]) == {"category": None, "tags": []}
        assert tax.chat_ids_for_filters(con, category="未分类") == [reading["id"], product["id"]]
    finally:
        con.close()

    rev_before = _snapshot(lib_dir)["revision"]
    points_before = len(schema.list_recovery_points(lib_dir))
    cleared_again = _cat(lib_dir, "clear", chat="读书会")
    assert cleared_again["write_status"] == "unchanged" and cleared_again["recovery_id"] == ""
    assert cleared_again["category"] is None
    assert _snapshot(lib_dir)["revision"] == rev_before
    assert len(schema.list_recovery_points(lib_dir)) == points_before

    renamed = _cat(lib_dir, "rename", old="公司工作", new="工作项目")
    assert renamed["write_status"] == "committed"
    assert renamed["category"]["name"] == "工作项目"
    assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["工作项目", "个人生活"]

    same = _cat(lib_dir, "rename", old="工作项目", new="工作项目")
    assert same["write_status"] == "unchanged" and same["recovery_id"] == ""

    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "delete", name="工作项目")
    assert excinfo.value.stage == "taxonomy"
    assert excinfo.value.error_code == "confirmation_required"
    assert excinfo.value.exit_code == 2
    assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["工作项目", "个人生活"]

    deleted = _cat(lib_dir, "delete", name="工作项目", yes=True)
    assert deleted["write_status"] == "committed"
    assert deleted["deleted_category"]["name"] == "工作项目"
    assert deleted["deleted_category"]["id"] == created["category"]["id"]
    assert deleted["affected_chat_count"] == 0
    assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["个人生活"]

    after = _snapshot(lib_dir)
    assert after["chat_count"] == before["chat_count"] == 2
    assert after["message_count"] == before["message_count"] == 4
    assert after["content_versions"] == before["content_versions"]
    assert after["chat_updated_at"] == before["chat_updated_at"]
    assert after["revision"] > before["revision"]


def test_category_duplicate_names_case_only_rename_and_validation(capsys, tmp_path):
    lib_dir, _ = _make_library(capsys, tmp_path, chats=[("读书会", "g1@chatroom")])
    first = _cat(lib_dir, "create", name="Work")
    rev = _snapshot(lib_dir)["revision"]

    for duplicate in ("Work", "work", "WORK"):
        with pytest.raises(schema.ArchiveError) as excinfo:
            _cat(lib_dir, "create", name=duplicate)
        assert excinfo.value.stage == "taxonomy"
        assert excinfo.value.error_code == "duplicate_name"
        assert excinfo.value.exit_code == 1
    assert _snapshot(lib_dir)["revision"] == rev
    assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["Work"]

    # 仅大小写变化的重命名允许，且不换 ID
    renamed = _cat(lib_dir, "rename", old="Work", new="work")
    assert renamed["write_status"] == "committed"
    assert renamed["category"]["name"] == "work"
    assert renamed["category"]["id"] == first["category"]["id"]
    assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["work"]

    _cat(lib_dir, "create", name="Other")
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "rename", old="work", new="OTHER")
    assert excinfo.value.error_code == "duplicate_name"
    assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["work", "Other"]

    # strip 后保存；空名、超长、控制字符/不可见格式字符拒绝
    spaced = _cat(lib_dir, "create", name="  公司工作  ")
    assert spaced["category"]["name"] == "公司工作"
    for bad in ("", "   ", "x" * 81, "bad\nname", "bad\tname", "bad\x00name", "bad\u200bname"):
        with pytest.raises(schema.ArchiveError) as excinfo:
            _cat(lib_dir, "create", name=bad)
        assert excinfo.value.error_code == "invalid_name", repr(bad)
    assert len(_cat(lib_dir, "list")["categories"]) == 3

    longest = _cat(lib_dir, "create", name="x" * 80)
    assert longest["category"]["name"] == "x" * 80

    for action, kwargs, code in (
        ("rename", {"old": "不存在", "new": "新名"}, "category_not_found"),
        ("delete", {"name": "不存在", "yes": True}, "category_not_found"),
        ("set", {"chat": "读书会", "category": "不存在"}, "category_not_found"),
    ):
        with pytest.raises(schema.ArchiveError) as excinfo:
            _cat(lib_dir, action, **kwargs)
        assert excinfo.value.error_code == code
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "set", chat="不存在的会话", category="work")
    assert excinfo.value.error_code == "chat_not_found"


def test_category_sort_order_default_and_explicit(capsys, tmp_path):
    lib_dir, _ = _make_library(capsys, tmp_path, chats=[("读书会", "g1@chatroom")])
    assert _cat(lib_dir, "create", name="Beta")["category"]["sort_order"] == 1
    assert _cat(lib_dir, "create", name="alpha")["category"]["sort_order"] == 2
    assert _cat(lib_dir, "create", name="Gamma", sort_order=10)["category"]["sort_order"] == 10
    assert _cat(lib_dir, "create", name="Delta")["category"]["sort_order"] == 11
    assert _cat(lib_dir, "create", name="Echo", sort_order=5)["category"]["sort_order"] == 5
    assert _cat(lib_dir, "create", name="echo2", sort_order=5)["category"]["sort_order"] == 5
    listed = _cat(lib_dir, "list")["categories"]
    # sort_order 优先；相同 sort_order 按名称 COLLATE NOCASE
    assert [item["name"] for item in listed] == ["Beta", "alpha", "Echo", "echo2", "Gamma", "Delta"]

    for bad in ("abc", 1.5, True):
        with pytest.raises(schema.ArchiveError) as excinfo:
            _cat(lib_dir, "create", name="Bad", sort_order=bad)
        assert excinfo.value.error_code == "invalid_arguments"
    assert len(_cat(lib_dir, "list")["categories"]) == 6


# ---------------------------------------------------------------------------
# 标签 CRUD
# ---------------------------------------------------------------------------

def test_tag_create_attach_detach_list_delete(capsys, tmp_path):
    lib_dir, library_id = _make_library(capsys, tmp_path)
    before = _snapshot(lib_dir)
    chats = _chats(lib_dir)
    reading = chats["读书会"]
    product = chats["产品群"]

    first = _tag(lib_dir, "create", name="重要资料")
    assert first["status"] == "ok" and first["operation"] == "tag" and first["action"] == "create"
    assert first["library_id"] == library_id
    assert first["write_status"] == "committed" and first["recovery_id"] and first["run_id"]
    assert first["tag"]["name"] == "重要资料" and first["tag"]["chat_count"] == 0
    assert set(first["tag"]) == {"id", "name", "chat_count", "created_at", "updated_at"}
    alpha = _tag(lib_dir, "create", name="Alpha")["tag"]
    beta = _tag(lib_dir, "create", name="beta")["tag"]

    listed = _tag(lib_dir, "list")
    assert listed["status"] == "ok" and listed["operation"] == "tag" and listed["action"] == "list"
    assert listed["library_id"] == library_id
    assert [item["name"] for item in listed["tags"]] == ["Alpha", "beta", "重要资料"]

    for duplicate in ("alpha", "ALPHA", "重要资料"):
        with pytest.raises(schema.ArchiveError) as excinfo:
            _tag(lib_dir, "create", name=duplicate)
        assert excinfo.value.error_code == "duplicate_name"
    with pytest.raises(schema.ArchiveError) as excinfo:
        _tag(lib_dir, "create", name="bad\nname")
    assert excinfo.value.error_code == "invalid_name"
    assert len(_tag(lib_dir, "list")["tags"]) == 3

    attached = _tag(lib_dir, "attach", chat="读书会", tag="重要资料")
    assert attached["write_status"] == "committed"
    assert attached["chat_id"] == reading["chat_id"] and attached["chat"] == "读书会"
    assert attached["tag"]["name"] == "重要资料" and attached["tag"]["chat_count"] == 1
    assert attached["tags"] == [{"id": first["tag"]["id"], "name": "重要资料"}]
    _tag(lib_dir, "attach", chat="读书会", tag="Alpha")
    _tag(lib_dir, "attach", chat="产品群", tag="重要资料")

    con = schema.open_library(lib_dir)
    try:
        assert tax.chat_taxonomy(con, reading["id"])["tags"] == [
            {"id": alpha["id"], "name": "Alpha"},
            {"id": first["tag"]["id"], "name": "重要资料"},
        ]
        assert tax.chat_taxonomy(con, product["id"])["tags"] == [
            {"id": first["tag"]["id"], "name": "重要资料"}]
        assert tax.chat_ids_for_filters(con, tag="重要资料") == [reading["id"], product["id"]]
    finally:
        con.close()

    # 重复 attach：unchanged，不建恢复点、不涨 revision
    rev_before = _snapshot(lib_dir)["revision"]
    points_before = len(schema.list_recovery_points(lib_dir))
    again = _tag(lib_dir, "attach", chat="读书会", tag="重要资料")
    assert again["write_status"] == "unchanged" and again["recovery_id"] == ""
    assert again["counts"] == {"changed": 0}
    assert _snapshot(lib_dir)["revision"] == rev_before
    assert len(schema.list_recovery_points(lib_dir)) == points_before

    detached = _tag(lib_dir, "detach", chat="读书会", tag="重要资料")
    assert detached["write_status"] == "committed"
    assert detached["tag"]["name"] == "重要资料" and detached["tag"]["chat_count"] == 1
    assert detached["tags"] == [{"id": alpha["id"], "name": "Alpha"}]

    again = _tag(lib_dir, "detach", chat="读书会", tag="重要资料")
    assert again["write_status"] == "unchanged" and again["recovery_id"] == ""
    assert again["tags"] == [{"id": alpha["id"], "name": "Alpha"}]
    not_attached = _tag(lib_dir, "detach", chat="产品群", tag="beta")
    assert not_attached["write_status"] == "unchanged" and not_attached["recovery_id"] == ""

    with pytest.raises(schema.ArchiveError) as excinfo:
        _tag(lib_dir, "attach", chat="读书会", tag="不存在")
    assert excinfo.value.error_code == "tag_not_found"
    with pytest.raises(schema.ArchiveError) as excinfo:
        _tag(lib_dir, "attach", chat="不存在的会话", tag="Alpha")
    assert excinfo.value.error_code == "chat_not_found"
    with pytest.raises(schema.ArchiveError) as excinfo:
        _tag(lib_dir, "detach", chat="读书会", tag="不存在")
    assert excinfo.value.error_code == "tag_not_found"

    with pytest.raises(schema.ArchiveError) as excinfo:
        _tag(lib_dir, "delete", name="重要资料")
    assert excinfo.value.error_code == "confirmation_required"
    assert excinfo.value.exit_code == 2
    assert [item["name"] for item in _tag(lib_dir, "list")["tags"]] == ["Alpha", "beta", "重要资料"]

    deleted = _tag(lib_dir, "delete", name="重要资料", yes=True)
    assert deleted["write_status"] == "committed"
    assert deleted["deleted_tag"]["name"] == "重要资料"
    assert deleted["affected_chat_count"] == 1
    assert [item["name"] for item in _tag(lib_dir, "list")["tags"]] == ["Alpha", "beta"]

    con = schema.open_library(lib_dir)
    try:
        assert con.execute("SELECT COUNT(*) FROM chat_tags WHERE tag_id=?",
                           (first["tag"]["id"],)).fetchone()[0] == 0
        assert tax.chat_taxonomy(con, product["id"])["tags"] == []
        assert tax.chat_taxonomy(con, reading["id"])["tags"] == [{"id": alpha["id"], "name": "Alpha"}]
    finally:
        con.close()

    with pytest.raises(schema.ArchiveError) as excinfo:
        _tag(lib_dir, "delete", name="不存在", yes=True)
    assert excinfo.value.error_code == "tag_not_found"

    after = _snapshot(lib_dir)
    assert after["chat_count"] == before["chat_count"] == 2
    assert after["message_count"] == before["message_count"] == 4
    assert after["content_versions"] == before["content_versions"]
    assert after["chat_updated_at"] == before["chat_updated_at"]
    assert after["revision"] > before["revision"]


# ---------------------------------------------------------------------------
# 删除确认与数据保全
# ---------------------------------------------------------------------------

def test_delete_confirmation_interactive_and_keeps_chat_data(capsys, tmp_path, monkeypatch):
    lib_dir, _ = _make_library(capsys, tmp_path, chats=[("读书会", "g1@chatroom")], with_image=True)
    before = _snapshot(lib_dir)
    assert before["asset_count"] == 1
    con = schema.open_library(lib_dir)
    try:
        asset = dict(con.execute("SELECT * FROM assets").fetchone())
    finally:
        con.close()
    asset_path = lib_dir / asset["object_path"]
    assert asset_path.is_file()

    _cat(lib_dir, "create", name="公司工作")
    tag = _tag(lib_dir, "create", name="重要资料")["tag"]
    _cat(lib_dir, "set", chat="读书会", category="公司工作")
    _tag(lib_dir, "attach", chat="读书会", tag="重要资料")
    before_delete = _snapshot(lib_dir)
    points_before = len(schema.list_recovery_points(lib_dir))

    # 非交互（stdin 不是 TTY）：不询问，直接 confirmation_required
    stdin = _FakeStdin(tty=False)
    monkeypatch.setattr(sys, "stdin", stdin)
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "delete", name="公司工作")
    assert excinfo.value.error_code == "confirmation_required" and excinfo.value.exit_code == 2
    assert stdin.reads == 0
    assert _snapshot(lib_dir)["category_count"] == 1
    assert _snapshot(lib_dir)["chat_category_count"] == 1
    assert len(schema.list_recovery_points(lib_dir)) == points_before

    # 交互输入 n：拒绝；提示不包含聊天正文
    monkeypatch.setattr(sys, "stdin", _FakeStdin("n\n"))
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "delete", name="公司工作")
    assert excinfo.value.error_code == "confirmation_required" and excinfo.value.exit_code == 2
    captured = capsys.readouterr()
    assert "确认删除分类" in captured.err
    assert "读书会的第一条" not in captured.err and "读书会的第二条" not in captured.err
    assert _snapshot(lib_dir)["category_count"] == 1

    # 交互 EOF：同样拒绝
    monkeypatch.setattr(sys, "stdin", _FakeStdin(None))
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "delete", name="公司工作")
    assert excinfo.value.error_code == "confirmation_required" and excinfo.value.exit_code == 2
    capsys.readouterr()
    assert _snapshot(lib_dir)["category_count"] == 1

    # 交互输入 y：删除分类，只解除关联
    monkeypatch.setattr(sys, "stdin", _FakeStdin("y\n"))
    deleted = _cat(lib_dir, "delete", name="公司工作")
    captured = capsys.readouterr()
    assert "确认删除分类" in captured.err
    assert "读书会的第一条" not in captured.err
    assert deleted["write_status"] == "committed"
    assert deleted["deleted_category"]["name"] == "公司工作"
    assert deleted["affected_chat_count"] == 1
    con = schema.open_library(lib_dir)
    try:
        assert tax.chat_taxonomy(con, con.execute("SELECT id FROM chats").fetchone()[0]) == {
            "category": None, "tags": [{"id": tag["id"], "name": "重要资料"}]}
    finally:
        con.close()

    # 交互输入 YES：删除标签，只解除关联
    monkeypatch.setattr(sys, "stdin", _FakeStdin("YES\n"))
    deleted_tag = _tag(lib_dir, "delete", name="重要资料")
    captured = capsys.readouterr()
    assert "确认删除标签" in captured.err
    assert "读书会的第一条" not in captured.err
    assert deleted_tag["write_status"] == "committed"
    assert deleted_tag["deleted_tag"]["name"] == "重要资料"
    assert deleted_tag["affected_chat_count"] == 1

    after = _snapshot(lib_dir)
    assert after["chat_count"] == before["chat_count"] == 1
    assert after["message_count"] == before["message_count"] == 3
    assert after["asset_count"] == before["asset_count"] == 1
    assert after["content_versions"] == before["content_versions"]
    assert after["chat_updated_at"] == before["chat_updated_at"]
    assert after["category_count"] == 0 and after["tag_count"] == 0
    assert after["chat_category_count"] == 0 and after["chat_tag_count"] == 0
    assert after["revision"] > before_delete["revision"]
    assert asset_path.is_file() and asset_path.stat().st_size == asset["bytes"]


# ---------------------------------------------------------------------------
# 查询与过滤
# ---------------------------------------------------------------------------

def test_taxonomy_queries_and_filters(capsys, tmp_path):
    lib_dir, _ = _make_library(capsys, tmp_path, chats=[
        ("读书会", "g1@chatroom"), ("产品群", "g2@chatroom"),
        ("家庭群", "g3@chatroom"), ("未归类", "g4@chatroom"),
    ])
    chats = _chats(lib_dir)
    reading, product, family, unclassified = (
        chats[name] for name in ("读书会", "产品群", "家庭群", "未归类"))

    work = _cat(lib_dir, "create", name="Work")["category"]
    life = _cat(lib_dir, "create", name="Life")["category"]
    empty_cat = _cat(lib_dir, "create", name="Empty")["category"]
    _cat(lib_dir, "set", chat="读书会", category="Work")
    _cat(lib_dir, "set", chat="产品群", category="Work")
    _cat(lib_dir, "set", chat="家庭群", category="Life")
    important = _tag(lib_dir, "create", name="重要")["tag"]
    feedback = _tag(lib_dir, "create", name="反馈")["tag"]
    empty_tag = _tag(lib_dir, "create", name="空标签")["tag"]
    _tag(lib_dir, "attach", chat="读书会", tag="重要")
    _tag(lib_dir, "attach", chat="产品群", tag="重要")
    _tag(lib_dir, "attach", chat="产品群", tag="反馈")
    _tag(lib_dir, "attach", chat="家庭群", tag="反馈")

    con = schema.open_library(lib_dir)
    try:
        mapping = tax.chat_taxonomy_map(con)
        assert set(mapping) == {reading["id"], product["id"], family["id"], unclassified["id"]}
        assert mapping[reading["id"]] == {
            "category": {"id": work["id"], "name": "Work"},
            "tags": [{"id": important["id"], "name": "重要"}],
        }
        assert mapping[product["id"]] == {
            "category": {"id": work["id"], "name": "Work"},
            "tags": [{"id": feedback["id"], "name": "反馈"}, {"id": important["id"], "name": "重要"}],
        }
        assert mapping[family["id"]] == {
            "category": {"id": life["id"], "name": "Life"},
            "tags": [{"id": feedback["id"], "name": "反馈"}],
        }
        assert mapping[unclassified["id"]] == {"category": None, "tags": []}
        for cid, value in mapping.items():
            assert tax.chat_taxonomy(con, cid) == value

        listed = {item["name"]: item for item in tax.list_categories(con)}
        assert listed["Work"]["chat_count"] == 2
        assert listed["Life"]["chat_count"] == 1
        assert listed["Empty"]["chat_count"] == 0
        tags = {item["name"]: item for item in tax.list_tags(con)}
        assert tags["重要"]["chat_count"] == 2
        assert tags["反馈"]["chat_count"] == 2
        assert tags["空标签"]["chat_count"] == 0

        assert tax.category_by_name_or_id(con, "work")["id"] == work["id"]
        assert tax.category_by_name_or_id(con, work["id"])["id"] == work["id"]
        assert tax.category_by_name_or_id(con, "不存在") is None
        assert tax.tag_by_name_or_id(con, "重要")["id"] == important["id"]
        assert tax.tag_by_name_or_id(con, "不存在") is None

        # 没有任何筛选 -> None
        assert tax.chat_ids_for_filters(con) is None
        assert tax.chat_ids_for_filters(con, category="") is None
        assert tax.chat_ids_for_filters(con, category="all") is None
        assert tax.chat_ids_for_filters(con, category=" ALL ") is None
        assert tax.chat_ids_for_filters(con, tag="") is None
        assert tax.chat_ids_for_filters(con, category="all", tag="") is None

        work_ids = [reading["id"], product["id"]]
        assert tax.chat_ids_for_filters(con, category="Work") == work_ids
        assert tax.chat_ids_for_filters(con, category="work") == work_ids
        assert tax.chat_ids_for_filters(con, category="WORK") == work_ids
        assert tax.chat_ids_for_filters(con, category=str(work["id"])) == work_ids
        assert tax.chat_ids_for_filters(con, category=work["id"]) == work_ids
        assert tax.chat_ids_for_filters(con, category="Life") == [family["id"]]
        assert tax.chat_ids_for_filters(con, category="Empty") == []

        for selector in ("uncategorized", "UNCATEGORIZED", "未分类", "none", "NONE"):
            assert tax.chat_ids_for_filters(con, category=selector) == [unclassified["id"]]

        assert tax.chat_ids_for_filters(con, tag="重要") == [reading["id"], product["id"]]
        assert tax.chat_ids_for_filters(con, tag=str(important["id"])) == [reading["id"], product["id"]]
        assert tax.chat_ids_for_filters(con, tag=important["id"]) == [reading["id"], product["id"]]
        assert tax.chat_ids_for_filters(con, tag="反馈") == [product["id"], family["id"]]
        assert tax.chat_ids_for_filters(con, tag="空标签") == []

        # 分类与标签同时存在取交集
        assert tax.chat_ids_for_filters(con, category="Work", tag="重要") == [reading["id"], product["id"]]
        assert tax.chat_ids_for_filters(con, category="Work", tag="反馈") == [product["id"]]
        assert tax.chat_ids_for_filters(con, category="Life", tag="重要") == []
        assert tax.chat_ids_for_filters(con, category="未分类", tag="反馈") == []
        assert tax.chat_ids_for_filters(con, category="all", tag="反馈") == [product["id"], family["id"]]
        assert tax.chat_ids_for_filters(con, category="Empty", tag="空标签") == []

        with pytest.raises(schema.ArchiveError) as excinfo:
            tax.chat_ids_for_filters(con, category="不存在")
        assert excinfo.value.stage == "taxonomy"
        assert excinfo.value.error_code == "category_not_found"
        assert excinfo.value.exit_code == 1
        with pytest.raises(schema.ArchiveError) as excinfo:
            tax.chat_ids_for_filters(con, tag="不存在")
        assert excinfo.value.stage == "taxonomy"
        assert excinfo.value.error_code == "tag_not_found"
        assert excinfo.value.exit_code == 1
        with pytest.raises(schema.ArchiveError) as excinfo:
            tax.chat_ids_for_filters(con, category="99999")
        assert excinfo.value.error_code == "category_not_found"
        with pytest.raises(schema.ArchiveError) as excinfo:
            tax.chat_ids_for_filters(con, category="Work", tag="不存在")
        assert excinfo.value.error_code == "tag_not_found"
        with pytest.raises(schema.ArchiveError) as excinfo:
            tax.chat_taxonomy(con, 99999)
        assert excinfo.value.error_code == "chat_not_found"
    finally:
        con.close()

    # 数字名称：没有对应 ID 时回退按名称匹配
    _cat(lib_dir, "create", name="2024")
    _cat(lib_dir, "set", chat="未归类", category="2024")
    con = schema.open_library(lib_dir)
    try:
        assert tax.chat_ids_for_filters(con, category="2024") == [unclassified["id"]]
        assert tax.chat_ids_for_filters(con, category="2024", tag="重要") == []
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 写锁
# ---------------------------------------------------------------------------

def test_write_lock_busy_and_list_is_lock_free(capsys, tmp_path):
    lib_dir, _ = _make_library(capsys, tmp_path)
    _cat(lib_dir, "create", name="公司工作")
    _tag(lib_dir, "create", name="重要资料")
    before = _snapshot(lib_dir)
    runs_before = len(_runs(lib_dir))
    points_before = len(schema.list_recovery_points(lib_dir))

    with schema.LibraryLock(lib_dir):
        # 列表只读，不拿写锁也能读
        assert [item["name"] for item in _cat(lib_dir, "list")["categories"]] == ["公司工作"]
        assert [item["name"] for item in _tag(lib_dir, "list")["tags"]] == ["重要资料"]
        for call in (
            lambda: _cat(lib_dir, "create", name="新分类"),
            lambda: _cat(lib_dir, "set", chat="读书会", category="公司工作"),
            lambda: _tag(lib_dir, "create", name="新标签"),
            lambda: _tag(lib_dir, "attach", chat="读书会", tag="重要资料"),
        ):
            with pytest.raises(schema.LibraryBusy) as excinfo:
                call()
            assert excinfo.value.stage == "lock"
            assert excinfo.value.error_code == "library_busy"
            assert excinfo.value.exit_code == 2

    after = _snapshot(lib_dir)
    assert after["revision"] == before["revision"]
    assert after["category_count"] == 1 and after["tag_count"] == 1
    assert after["chat_category_count"] == 0 and after["chat_tag_count"] == 0
    assert len(_runs(lib_dir)) == runs_before
    assert len(schema.list_recovery_points(lib_dir)) == points_before

    # 锁释放后可以正常写入
    created = _cat(lib_dir, "create", name="新分类")
    assert created["write_status"] == "committed"


# ---------------------------------------------------------------------------
# 恢复点、revision 与 content_version
# ---------------------------------------------------------------------------

def test_recovery_points_revision_and_content_version(capsys, tmp_path):
    lib_dir, _ = _make_library(capsys, tmp_path)
    before = _snapshot(lib_dir)
    initial_points = schema.list_recovery_points(lib_dir)
    # 第二次 import 在已有数据上建立了一个 import 恢复点
    assert [item["reason"] for item in initial_points] == ["import"]
    initial_count = len(initial_points)
    rev = before["revision"]

    created = _cat(lib_dir, "create", name="公司工作")
    assert created["recovery_id"]
    points = schema.list_recovery_points(lib_dir)
    assert len(points) == initial_count + 1
    created_point = next(item for item in points if item["recovery_id"] == created["recovery_id"])
    assert created_point["reason"] == "category-create"
    assert _snapshot(lib_dir)["revision"] == rev + 1
    assert _snapshot(lib_dir)["content_versions"] == before["content_versions"]
    # 恢复点是变化前快照：里面还没有刚创建的分类
    con = schema.open_library(lib_dir / "recovery" / created["recovery_id"])
    try:
        assert con.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0
    finally:
        con.close()

    assigned = _cat(lib_dir, "set", chat="读书会", category="公司工作")
    assert assigned["recovery_id"] and assigned["recovery_id"] != created["recovery_id"]
    points = schema.list_recovery_points(lib_dir)
    assert len(points) == initial_count + 2
    assert {item["reason"] for item in points} == {"import", "category-create", "category-set"}
    # set 的恢复点（变化前）已有分类，但还没有关联
    con = schema.open_library(lib_dir / "recovery" / assigned["recovery_id"])
    try:
        assert con.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM chat_categories").fetchone()[0] == 0
    finally:
        con.close()
    assert _snapshot(lib_dir)["revision"] == rev + 2

    # 无变化：不新建恢复点、不涨 revision
    points_before = len(schema.list_recovery_points(lib_dir))
    unchanged = _cat(lib_dir, "set", chat="读书会", category="公司工作")
    assert unchanged["write_status"] == "unchanged" and unchanged["recovery_id"] == ""
    assert len(schema.list_recovery_points(lib_dir)) == points_before
    assert _snapshot(lib_dir)["revision"] == rev + 2

    # 继续修改：始终只保留最近 3 个恢复点
    for operation in (
        lambda: _tag(lib_dir, "create", name="重要资料"),
        lambda: _tag(lib_dir, "attach", chat="读书会", tag="重要资料"),
        lambda: _tag(lib_dir, "detach", chat="读书会", tag="重要资料"),
        lambda: _cat(lib_dir, "rename", old="公司工作", new="工作项目"),
    ):
        result = operation()
        assert result["write_status"] == "committed" and result["recovery_id"]
    points = schema.list_recovery_points(lib_dir)
    assert len(points) == 3
    assert {item["reason"] for item in points} == {"tag-attach", "tag-detach", "category-rename"}
    assert all((lib_dir / "recovery" / item["recovery_id"]).is_dir() for item in points)
    assert _snapshot(lib_dir)["revision"] == rev + 6
    after = _snapshot(lib_dir)
    assert after["content_versions"] == before["content_versions"]
    assert after["chat_updated_at"] == before["chat_updated_at"]
    assert after["chat_count"] == before["chat_count"]
    assert after["message_count"] == before["message_count"]


def test_no_recovery_point_when_library_has_no_chats(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    before = _snapshot(lib_dir)
    con = schema.open_library(lib_dir)
    try:
        assert tax.chat_taxonomy_map(con) == {}
        assert tax.chat_ids_for_filters(con, category="未分类") == []
    finally:
        con.close()

    created = _cat(lib_dir, "create", name="公司工作")
    assert created["write_status"] == "committed" and created["recovery_id"] == ""
    assert schema.list_recovery_points(lib_dir) == []
    assert _snapshot(lib_dir)["revision"] == before["revision"] + 1

    tagged = _tag(lib_dir, "create", name="重要资料")
    assert tagged["write_status"] == "committed" and tagged["recovery_id"] == ""
    assert schema.list_recovery_points(lib_dir) == []

    # 导入会话后，再修改就会建立恢复点
    folder = make_export(tmp_path / "a", [msg(1, "第一条")])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", folder, "--apply")
    assert code == 0, result
    assigned = _cat(lib_dir, "set", chat="读书会", category="公司工作")
    assert assigned["recovery_id"]
    assert len(schema.list_recovery_points(lib_dir)) == 1


# ---------------------------------------------------------------------------
# runs 审计与失败回滚
# ---------------------------------------------------------------------------

def test_runs_audit_success_and_failure(capsys, tmp_path, monkeypatch):
    lib_dir, _ = _make_library(capsys, tmp_path)
    chats = _chats(lib_dir)
    reading = chats["读书会"]
    product = chats["产品群"]
    import_run_count = len(_runs(lib_dir))

    created = _cat(lib_dir, "create", name="公司工作")
    assigned = _cat(lib_dir, "set", chat="读书会", category="公司工作")
    tag = _tag(lib_dir, "create", name="重要资料")
    attached = _tag(lib_dir, "attach", chat="读书会", tag="重要资料")

    runs = _runs(lib_dir)[import_run_count:]
    assert [item["operation"] for item in runs] == [
        "category-create", "category-set", "tag-create", "tag-attach"]
    assert all(item["status"] == "committed" for item in runs)
    by_op = {item["operation"]: item for item in runs}
    assert by_op["category-create"]["chat_id"] is None
    assert by_op["category-set"]["chat_id"] == reading["id"]
    assert by_op["tag-attach"]["chat_id"] == reading["id"]
    assert by_op["category-create"]["run_id"] == created["run_id"]
    assert by_op["category-set"]["run_id"] == assigned["run_id"]
    assert by_op["tag-create"]["run_id"] == tag["run_id"]
    assert by_op["tag-attach"]["run_id"] == attached["run_id"]
    assert by_op["category-set"]["recovery_id"] == assigned["recovery_id"]
    assert by_op["tag-attach"]["recovery_id"] == attached["recovery_id"]
    assert json.loads(by_op["category-create"]["counts"]) == {"changed": 1}
    assert json.loads(by_op["tag-attach"]["counts"]) == {"changed": 1}
    assert all(item["finished_at"] for item in runs)

    # 失败 1：重名 create -> failed run，数据与 revision 不变
    before = _snapshot(lib_dir)
    points_before = len(schema.list_recovery_points(lib_dir))
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "create", name="公司工作")
    assert excinfo.value.error_code == "duplicate_name"
    after = _snapshot(lib_dir)
    assert after["revision"] == before["revision"]
    assert after["category_count"] == before["category_count"]
    assert len(schema.list_recovery_points(lib_dir)) == points_before
    failed = _runs(lib_dir)[-1]
    assert failed["status"] == "failed" and failed["operation"] == "category-create"
    assert failed["stage"] == "taxonomy" and failed["error_code"] == "duplicate_name"
    assert failed["message"] and "公司工作" not in failed["message"]
    assert failed["recovery_id"] == "" and json.loads(failed["counts"]) == {"changed": 0}

    # 失败 2：未确认删除 -> failed run，数据不变
    with pytest.raises(schema.ArchiveError) as excinfo:
        _cat(lib_dir, "delete", name="公司工作")
    assert excinfo.value.error_code == "confirmation_required"
    assert _snapshot(lib_dir)["category_count"] == before["category_count"]
    failed = _runs(lib_dir)[-1]
    assert failed["status"] == "failed" and failed["operation"] == "category-delete"
    assert failed["error_code"] == "confirmation_required"

    # 失败 3：事务中途异常 -> 回滚、清理本次恢复点、写 failed run
    original_bump = tax._bump_revision

    def boom(con, now):
        raise RuntimeError("synthetic taxonomy failure")

    monkeypatch.setattr(tax, "_bump_revision", boom)
    before = _snapshot(lib_dir)
    points_before = len(schema.list_recovery_points(lib_dir))
    runs_before = len(_runs(lib_dir))
    with pytest.raises(RuntimeError, match="synthetic taxonomy failure"):
        _tag(lib_dir, "attach", chat="产品群", tag="重要资料")
    monkeypatch.setattr(tax, "_bump_revision", original_bump)
    after = _snapshot(lib_dir)
    assert after["revision"] == before["revision"]
    assert after["chat_tag_count"] == before["chat_tag_count"]
    assert len(schema.list_recovery_points(lib_dir)) == points_before
    runs = _runs(lib_dir)
    assert len(runs) == runs_before + 1
    failed = runs[-1]
    assert failed["status"] == "failed" and failed["operation"] == "tag-attach"
    assert failed["stage"] == "taxonomy" and failed["error_code"] == "taxonomy_failed"
    assert "synthetic taxonomy failure" in failed["message"]
    assert failed["chat_id"] == product["id"]
    con = schema.open_library(lib_dir)
    try:
        assert tax.chat_taxonomy(con, product["id"])["tags"] == []
    finally:
        con.close()

    # 重试成功
    retried = _tag(lib_dir, "attach", chat="产品群", tag="重要资料")
    assert retried["write_status"] == "committed"
    assert _snapshot(lib_dir)["revision"] == before["revision"] + 1

    # 失败 4：恢复点创建失败 -> 不产生任何业务变更，写 failed run
    original_create = schema.create_recovery_point

    def fail_recovery(*args, **kwargs):
        raise OSError("synthetic recovery failure")

    monkeypatch.setattr(schema, "create_recovery_point", fail_recovery)
    before = _snapshot(lib_dir)
    with pytest.raises(OSError, match="synthetic recovery failure"):
        _cat(lib_dir, "create", name="恢复点失败")
    monkeypatch.setattr(schema, "create_recovery_point", original_create)
    after = _snapshot(lib_dir)
    assert after["revision"] == before["revision"]
    assert after["category_count"] == before["category_count"]
    assert len(schema.list_recovery_points(lib_dir)) == points_before
    failed = _runs(lib_dir)[-1]
    assert failed["status"] == "failed" and failed["operation"] == "category-create"
    assert failed["error_code"] == "taxonomy_failed"
    assert "synthetic recovery failure" in failed["message"]


def test_keyboard_interrupt_rolls_back_and_cleans_recovery(capsys, tmp_path, monkeypatch):
    lib_dir, _ = _make_library(capsys, tmp_path, chats=[("读书会", "g1@chatroom")])
    _cat(lib_dir, "create", name="公司工作")
    before = _snapshot(lib_dir)
    points_before = len(schema.list_recovery_points(lib_dir))
    runs_before = len(_runs(lib_dir))

    def interrupt(con, now):
        raise KeyboardInterrupt

    monkeypatch.setattr(tax, "_bump_revision", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _cat(lib_dir, "set", chat="读书会", category="公司工作")
    after = _snapshot(lib_dir)
    assert after["revision"] == before["revision"]
    assert after["chat_category_count"] == before["chat_category_count"] == 0
    assert len(schema.list_recovery_points(lib_dir)) == points_before
    # 中断不是普通失败：不写 failed run，但事务与本次恢复点都清理干净
    assert len(_runs(lib_dir)) == runs_before


# ---------------------------------------------------------------------------
# 格式版本与迁移辅助
# ---------------------------------------------------------------------------

def test_taxonomy_requires_current_format_and_migrate_helper(capsys, tmp_path):
    lib_dir, _ = _make_library(capsys, tmp_path)
    runs_before = len(_runs(lib_dir))
    points_before = len(schema.list_recovery_points(lib_dir))

    con = schema.open_library(lib_dir)
    try:
        for table in ("chat_tags", "chat_categories", "tags", "categories"):
            con.execute(f"DROP TABLE {table}")
        con.execute("UPDATE library SET format_version=1 WHERE id=1")
        con.commit()
    finally:
        con.close()

    for call in (
        lambda: _cat(lib_dir, "list"),
        lambda: _cat(lib_dir, "create", name="公司工作"),
        lambda: _tag(lib_dir, "list"),
        lambda: _tag(lib_dir, "create", name="重要资料"),
    ):
        with pytest.raises(schema.ArchiveError) as excinfo:
            call()
        assert excinfo.value.stage == "migration"
        assert excinfo.value.error_code == "migration_required"
        assert excinfo.value.hint == "先运行 archive.py migrate"
    assert len(_runs(lib_dir)) == runs_before
    assert len(schema.list_recovery_points(lib_dir)) == points_before

    # 可选迁移辅助直接调用 archive_schema.migrate_schema
    con = schema.open_library(lib_dir)
    try:
        tax.migrate_connection(con)
        assert schema.library_info(con)["format_version"] == schema.FORMAT_VERSION
    finally:
        con.close()
    assert _cat(lib_dir, "list")["categories"] == []
    assert _tag(lib_dir, "list")["tags"] == []
    created = _cat(lib_dir, "create", name="公司工作")
    assert created["write_status"] == "committed"
