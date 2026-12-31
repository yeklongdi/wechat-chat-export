"""仅用合成账号、内存数据库和临时占位页验证目录和结果摘要。"""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

import chat_catalog as catalog
import export_wechat as target

GROUP = "g1@chatroom"
OTHER = "g2@chatroom"
OLD = "g3@chatroom"
UNKNOWN = "g4@chatroom"
OWNER = "wxid_SECRET_OWNER"
BODY = r"SECRET_BODY C:\Users\SecretUser\Documents\隐私"
PERSON = "真实姓名张三"
TITLE = "私密同名群"


def synthetic_account(tmp_path, monkeypatch, databases):
    storage = tmp_path / (OWNER + "_abcd") / "db_storage"
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(target, "detect_wechat_version", lambda: "4.2.1.11")
    pages, snapshots, scanned = {}, {}, []
    for i, (name, con) in enumerate(databases.items(), 1):
        path = storage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        page = bytes([i]) * target.PAGE
        path.write_bytes(page)
        pages[str(path)] = page
        snapshots[page] = con.serialize()
        con.close()

    tool = SimpleNamespace(auto_detect_db_dir=lambda: str(storage))

    def scan(directory, _):
        entries, salts = tool.collect_db_files(directory)
        scanned.append({Path(entry[0]).name for entry in entries})
        return {salt: "00" * 32 for salt in salts}

    tool._scan_memory_raw_key = scan
    monkeypatch.setattr(target, "load_key_tool", lambda: tool)
    monkeypatch.setattr(target, "read_snapshot", pages.__getitem__)
    monkeypatch.setattr(target, "decrypt_snapshot", lambda page, _: snapshots[page])
    return storage, scanned


def shard(groups, users=(OWNER,)):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE Name2Id(user_name TEXT)")
    con.executemany("INSERT INTO Name2Id VALUES(?)", [(u,) for u in users])
    for group, rows in groups.items():
        table = target.message_table(group)
        con.execute(f"CREATE TABLE {table}(local_id,server_id,create_time,local_type,real_sender_id,message_content)")
        con.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?)", rows)
    return con


@pytest.fixture
def account(tmp_path, monkeypatch):
    contacts = sqlite3.connect(":memory:")
    contacts.executescript("""
        CREATE TABLE contact(username, remark, nick_name, alias);
        CREATE TABLE stranger(username, nick_name);
        CREATE TABLE chat_room(username, owner, ext_buffer);
    """)
    contacts.executemany("INSERT INTO contact VALUES(?,?,?,?)", [
        (GROUP, TITLE, "旧群名", "alias_abc"), (OTHER, TITLE, "", ""),
        (OWNER, PERSON, "", ""), ("wxid_missing", "无记录好友", "", ""),
    ])
    contacts.executemany("INSERT INTO stranger VALUES(?,?)", [(GROUP, "陌生群名"), ("visitor", "来客")])
    contacts.execute("INSERT INTO chat_room VALUES('room@chatroom',NULL,NULL)")
    session = sqlite3.connect(":memory:")
    session.executescript("""
        CREATE TABLE SessionTable(username,last_timestamp);
        CREATE TABLE SessionNoContactInfoTable(username,session_title);
        CREATE TABLE SessionDeleteTable(username,delete_time);
        CREATE TABLE Name2Id(user_name);
        INSERT INTO SessionTable VALUES('g3@chatroom',1700000600000),('idle',1700000800);
        INSERT INTO SessionNoContactInfoTable VALUES('g3@chatroom','退群旧标题'),('visitor','次选标题'),
                                                     ('gone','无表会话');
        INSERT INTO SessionDeleteTable VALUES('g4@chatroom',999);
        INSERT INTO Name2Id VALUES('session_user');
    """)
    first = shard({
        GROUP: [(1, 11, 1700000001, 1, 1, BODY)],
        OTHER: [(2, 12, 1700000200000, 1, 1, "未选群的正文")],
        OLD: [(3, 13, 0, 1, 1, "退群消息")],
        UNKNOWN: [(4, 14, 1700000500, 1, 1, "无名消息")],
        "late": [(1, 15, 1700000150, 1, 1, "晚映射")],
        "visitor": [], "idle": [], "session_user": [], "room@chatroom": [], "unmapped": [],
    })
    second = shard({GROUP: [(5, 16, 1700000100000, 1, 1, "第二分片")]}, (OWNER, "late"))
    return synthetic_account(tmp_path, monkeypatch, {
        "contact/contact.db": contacts, "session/session.db": session,
        "message/message_0.db": first, "message/message_1.db": second,
    })


def test_catalog_authorizer_and_choices(account, tmp_path, monkeypatch):
    storage, scanned = account
    original = target.LocalAccount.database
    queries = []

    @contextmanager
    def guarded(self, path):
        with original(self, path) as con:
            def deny(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and column == "message_content":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            con.set_authorizer(deny)
            con.set_trace_callback(queries.append)
            yield con

    monkeypatch.setattr(target.LocalAccount, "database", guarded)
    out = tmp_path / "out"
    result = target.export(0, 1, out, storage, list_only=True)
    assert "session.db" in scanned[0]
    assert result["unmapped_table_count"] == 1 and not out.exists()
    chats = {row["username"]: row for row in result["chats"]}
    assert list(chats)[:5] == [OLD, UNKNOWN, OTHER, "late", GROUP]
    assert chats[OLD]["name_source"] == "session" and chats[OLD]["name"] == "退群旧标题"
    assert chats[OLD]["last_message_time"] == "2023-11-15T06:23:20+08:00"
    assert chats[UNKNOWN]["name_source"] == "fallback_id" and chats[UNKNOWN]["name"] == "群聊"
    assert chats[GROUP]["name_source"] == "contact" and chats[GROUP]["message_count"] == 2
    assert chats["visitor"]["name_source"] == "stranger" and chats["visitor"]["name"] == "来客"
    assert chats["idle"]["last_message_time"] == "" and chats["late"]["message_count"] == 1
    assert "session_user" in chats and "room@chatroom" in chats
    assert len([q for q in queries if "COUNT(*), MAX(create_time)" in q]) == len(chats) + 1
    for selector, ids in [(TITLE, [OTHER, GROUP]), ("退群", [OLD]), ("群聊", [UNKNOWN, "room@chatroom"])]:
        with pytest.raises(catalog.ChatSelectionError) as exc:
            target.export(0, 1, out, storage, [selector])
        assert exc.value.candidates == [chats[x] for x in ids]
    for term, reason in [("无记录好友", "无聊天记录表"), ("无表会话", "无聊天记录表"), ("不存在", "未找到该会话")]:
        with pytest.raises(catalog.ChatSelectionError, match=reason):
            target.export(0, 1, out, storage, [term])
    assert not out.exists() and not any("message_content" in sql for sql in queries)


def test_single_unnamed_group_still_needs_id():
    chats = catalog.build_catalog({}, {OLD}, {target.message_table(OLD).lower()})
    assert catalog.search_chats(chats, "@chatroom") == catalog.search_chats(chats, "群聊") == chats
    assert set(chats[0]["aliases"]) == {OLD, "群聊"}
    with pytest.raises(catalog.ChatSelectionError):
        catalog.resolve_chats(chats, ["群聊"])
    assert catalog.resolve_chats(chats, [OLD]) == chats


def test_only_confirmed_group_and_safe_report(account, tmp_path, capsys):
    storage, _ = account
    out = tmp_path / "out"
    assert target.main(["--db-dir", str(storage), "--output-root", str(out), "--all-history", "--chat", GROUP]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["messages"] == 2 and result["completeness"] == "complete"
    md_data = Path(result["markdown_file"]).read_text(encoding="utf-8")
    html_data = Path(result["html_file"]).read_text(encoding="utf-8")
    assert "SECRET\\_BODY" in md_data and "第二分片" in md_data and "未选群" not in md_data
    assert "SECRET_BODY" in html_data and "第二分片" in html_data and "未选群" not in html_data
    assert len([p for p in out.iterdir() if p.is_dir()]) == 1
    assert (out / "全部聊天.html").is_file()
    report = json.loads(Path(result["validation_file"]).read_text(encoding="utf-8"))
    for secret in (PERSON, TITLE, OWNER, GROUP, "SECRET_BODY", "SecretUser", "C:\\", str(tmp_path)):
        assert secret not in json.dumps(report, ensure_ascii=False) and secret not in str(report.values())
    assert report["wechat_version"] == "4.2.1.11" and report["timezone"] == "Asia/Shanghai"
    assert report["range_start_inclusive"] == "1970-01-01T08:00:00+08:00"
    assert report["status"] == "passed"
    assert all(result[key] == value for key, value in report.items() if key != "status")


def test_system_messages_do_not_count_as_unresolved_senders(tmp_path):
    messages = [
        target.format_message(dict(local_type=kind, create_time=n, local_id=n, server_id=n,
                                   sender_username=sender, message_content=body), OWNER, "fixture")
        for n, (kind, sender, body) in enumerate([
            (1, OWNER, BODY), (10000, "", "群公告已更新"), (10002, "", "撤回了一条消息"),
        ], 1)
    ]
    assert all(m["sender"] == "系统" and not m["sender_username"] for m in messages[1:])
    result = target.save_chat(dict(name=TITLE, username=GROUP, type="group"),
                              messages, [], 0, 100, tmp_path, False)
    report = json.loads(Path(result["validation_file"]).read_text(encoding="utf-8"))
    assert result["unresolved_sender_count"] == report["unresolved_sender_count"] == 0
    assert result["completeness"] == report["completeness"] == "complete"


@pytest.mark.parametrize("state,missing_sender,missing_reference", [
    ("empty", False, False), ("complete", False, False), ("partial", True, False), ("partial", False, True),
])
def test_summary_states(tmp_path, state, missing_sender, missing_reference):
    item = target.format_message(dict(local_type=1, create_time=42, local_id=1, server_id=3,
                                      sender_username="" if missing_sender else OWNER,
                                      message_content=BODY), OWNER, "fixture")
    if missing_reference:
        item["reference"] = {"source_status": "unknown", "sender": target.UNKNOWN_REFERENCE, "content": BODY}
    result = target.save_chat(dict(name=TITLE, username=GROUP, type="group"),
                              [] if state == "empty" else [item], [], 0, 100, tmp_path, False)
    report = json.loads(Path(result["validation_file"]).read_text(encoding="utf-8"))
    assert result["completeness"] == report["completeness"] == state
    assert report["message_count"] == int(state != "empty")
    assert report["unresolved_sender_count"] == int(missing_sender)
    assert report["unresolved_reference_count"] == int(missing_reference)
    assert report["media_files_exported"] is False
    assert report["html_exported"] is True
    assert report["markdown_exported"] is True
    assert report["json_exported"] is False
    assert report["text_exported"] is False
    assert set(report) == {"status", "completeness", "wechat_version", "timezone", "range_start_inclusive",
                           "range_end_exclusive", "message_count", "forwarded_message_count", "forwarded_type_counts",
                           "unresolved_sender_count", "unresolved_reference_count", "media_files_exported",
                           "media_summary", "text_exported", "json_exported", "markdown_exported", "html_exported",
                           "markdown_bytes", "markdown_sha256", "html_bytes", "html_sha256"}

