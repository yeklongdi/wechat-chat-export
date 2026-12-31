"""合成同名群成员、跨人引用、丢失来源及分片内外的原消息。"""
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

import appmsg
import export_wechat as target


GROUP = "123@chatroom"
CONTACTS = {"a": {"remark": "小林"}, "b": {"nick_name": "小林"}, "c": {"remark": "小陈"}}


def quote(title="收到", **fields):
    app = ET.Element("appmsg")
    ET.SubElement(app, "type").text = "57"
    ET.SubElement(app, "title").text = title
    ref = ET.SubElement(app, "refermsg")
    for key, value in fields.items():
        ET.SubElement(ref, key).text = str(value)
    return ET.tostring(app, encoding="unicode")


def reply(**fields):
    return target.format_message(
        {"server_id": 98, "local_id": 1, "local_type": 49, "sender_username": "c",
         "create_time": 123, "message_content": quote(**fields)}, "owner", "fake.db", CONTACTS
    )


def test_card_fields_group_filter_and_missing_original():
    item = reply(type=1, fromusr=GROUP, svrid=91, content="原文")
    assert item["sender"] == "小陈" and item["content"] == "收到"
    card = item["app_message"]
    assert {k: v for k, v in card.items() if k.startswith("quoted_")} == {
        "quoted_svrid": "91", "quoted_chatusr": "", "quoted_fromusr": GROUP,
        "quoted_displayname": "", "quoted_content": "原文", "quoted_type": 1, "quoted_sender": "",
    }
    assert item["reference"] == {
        "sender": "引用来源未知", "display_sender": "引用来源未知", "sender_username": "",
        "sender_role": "unknown",
        "type": "1", "svrid": "91", "content": "原文", "source_status": "unknown",
    }
    missing = reply(title="", fromusr=GROUP)
    assert missing["content"] == "[引用消息]"
    assert missing["reference"]["content"] == "[原消息内容缺失]"
    assert missing["reference"]["type"] == "0"
    card = appmsg.parse_app_message("<appmsg><type>57</type><fromusr>c</fromusr></appmsg>")
    assert not card["quoted_sender"] and not card["quoted_type"]


@pytest.mark.parametrize("fields,username,sender,status", [
    ({"chatusr": "a", "fromusr": "c", "displayname": "过期名片"}, "a", "小林", "resolved_by_username"),
    ({"chatusr": GROUP, "fromusr": "owner"}, "owner", "我", "resolved_by_username"),
    ({"chatusr": "wxid_x", "fromusr": GROUP}, "wxid_x", "wxid_x", "resolved_by_username"),
    ({"fromusr": GROUP, "displayname": "旧名片"}, "", "旧名片", "displayname_only"),
    ({"chatusr": GROUP, "fromusr": GROUP}, "", "引用来源未知", "unknown"),
])
def test_username_priority(fields, username, sender, status):
    item = reply(**fields)
    ref = item["reference"]
    assert (ref["sender_username"], ref["sender"], ref["source_status"]) == (username, sender, status)
    assert item["app_message"]["quoted_sender"] == fields.get("displayname", username)


@pytest.mark.parametrize("kind,expected", [(3, "[图片]"), (34, "[语音]"), (43, "[视频]"), (47, "[表情]")])
def test_media_reference(kind, expected):
    item = reply(type=kind, content='<msg><img aeskey="SECRET_TRANSPORT"/></msg>')
    assert item["reference"]["content"] == expected
    assert "SECRET_TRANSPORT" not in json.dumps(item)


def test_quoted_text_and_recovered_xml_declaration():
    body = "  &amp; 原文\n  末行  "
    assert reply(type=1, content=body)["reference"]["content"] == body
    malformed = '<msg><?xml version="1.0"?>' + quote(chatusr="a", type=1, content="原文") + "</msg>"
    card = appmsg.parse_app_message(malformed)
    assert card["quoted_chatusr"] == "a" and card["quoted_content"] == "原文"


def test_nested_quote_stops_at_reply_and_link_gets_summary():
    nested = quote("内层回复", type=1, content="更早的内容")
    item = reply(type=49, content=nested)
    assert item["reference"]["content"] == "内层回复"
    assert "更早的内容" not in json.dumps(item, ensure_ascii=False)
    link = "<appmsg><type>5</type><title>标题</title><des>说明</des></appmsg>"
    assert reply(type=49, content=link)["reference"]["content"] == "标题 | 说明"


def shard(names, rows, queries):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE Name2Id(user_name TEXT)")
    con.executemany("INSERT INTO Name2Id VALUES (?)", [(name,) for name in names])
    table = target.message_table(GROUP)
    con.execute(f'CREATE TABLE "{table}"(local_id INTEGER, server_id INTEGER, create_time INTEGER, '
                'local_type INTEGER, real_sender_id INTEGER, message_content TEXT)')
    con.executemany(f'INSERT INTO "{table}" VALUES (?,?,?,?,?,?)', rows)
    other = target.message_table("other")
    con.execute(f'CREATE TABLE "{other}" AS SELECT * FROM "{table}"')
    con.execute("PRAGMA query_only=ON")
    con.set_trace_callback(queries.append)

    def authorize(action, name, column, *_):
        if action == sqlite3.SQLITE_READ and name == other:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    return con


def test_per_chat_original_lookup_disambiguation_and_unconfirmed_count(tmp_path, monkeypatch):
    queries = []
    data = [
        (["b", "a"], [(1, 10, 50, 1, 1, "SECRET_OUTSIDE"), (2, 11, 101, 1, 2, "第一行\n第二行")]),
        (["a", "c", "owner"], [
            (3, 12, 110, 49, 2, quote(type=1, svrid=11, chatusr="c", content="第一行\n第二行")),
            (4, 13, 120, 49, 3, quote(type=1, svrid=10, fromusr=GROUP, content="引用片段")),
            (5, 14, 130, 49, 2, quote(type=1, displayname="小林", content="仅旧名")),
            (6, 15, 140, 49, 2, quote(type=1, svrid=99, fromusr=GROUP)),
            (7, 16, 150, 49, 2, quote(type=1, svrid=17, content="同分片")),
            (8, 17, 70, 1, 3, "SECRET_OUTSIDE"),
        ]),
    ]
    paths = [tmp_path / f"shard{i}" for i in range(len(data))]
    for path in paths:
        path.write_text("fixture", encoding="utf-8")

    @contextmanager
    def database(path):
        con = shard(*data[paths.index(path)], queries)
        try:
            yield con
        finally:
            con.close()

    chat = {"username": GROUP, "type": "group", "name": "测试群", "aliases": []}
    account = SimpleNamespace(files=paths, database=database, own_username="owner", contact_file=tmp_path / "none",
                              catalog=lambda _: (CONTACTS, [chat], 0))
    monkeypatch.setattr(target, "LocalAccount", lambda _: nullcontext(account))
    result = target.export(100, 200, tmp_path, chats=[GROUP], include_json=True, include_txt=True)
    txt = Path(result["text_file"]).read_text(encoding="utf-8")
    payload = json.loads(Path(result["json_file"]).read_text(encoding="utf-8"))
    original, first, second, ambiguous, missing, own = payload["messages"]
    assert original["sender"] == "小林" and original["display_sender"] == "小林 (a)"
    assert first["sender"] == "小陈" and first["content"] == "收到"
    assert first["reference"]["sender_username"] == "a"
    assert first["reference"]["source_status"] == "resolved_by_svrid"
    assert second["sender"] == "我" and second["reference"]["display_sender"] == "小林 (b)"
    assert second["reference"]["source_status"] == "resolved_by_svrid"
    assert own["reference"]["sender"] == "我"
    assert ambiguous["reference"]["source_status"] == "ambiguous_displayname"
    assert ambiguous["reference"]["sender_username"] == ""
    assert missing["reference"]["source_status"] == "unknown"
    assert payload["metadata"]["unresolved_reference_count"] == 2
    assert json.loads(Path(result["validation_file"]).read_text(encoding="utf-8"))["unresolved_reference_count"] == 2
    assert "[小林 (a)] [文本]" in txt
    assert "[小陈] [引用消息]\n收到\n  引用 小林 (a)：第一行\n    第二行" in txt
    assert "  引用 小林 (b)：引用片段" in txt
    assert "  引用 小林：仅旧名" in txt
    assert "  引用 引用来源未知：[原消息内容缺失]" in txt
    assert "↩" not in txt and "SECRET_OUTSIDE" not in txt + json.dumps(payload)
    lookups = [sql for sql in queries if "WHERE server_id IN" in sql]
    assert len(lookups) == 2
    assert all("message_content" not in sql and "'11'" not in sql for sql in lookups)
    assert all(target.message_table(GROUP) in sql and "'10'" in sql for sql in lookups)


def forwarded():
    outer = ET.Element("msg")
    ET.SubElement(outer, "recorditem").text = (
        '<recordinfo><datalist count="1"><dataitem datatype="1"><sourcename>小陈</sourcename>'
        '<datadesc>转发回复</datadesc><refermsgitem><type>1</type><content>第一行\n第二行</content>'
        '</refermsgitem></dataitem></datalist></recordinfo>'
    )
    records = target.parse_forwarded_records(ET.tostring(outer, encoding="unicode"))
    return {"time": "11:00", "forwarded_messages": records, "forwarded_message_count": 1}


@pytest.mark.parametrize("index,part", [(0, "sender"), (0, "content"), (1, "sender"), (1, "content")])
def test_validate_every_reference_including_forwarded(tmp_path, index, part):
    bundle = forwarded()
    ref = bundle["forwarded_messages"][0]["reference"]
    assert ref["display_sender"] == ref["sender"] == "引用来源未知"
    assert ref["source_status"] == "unknown"
    meta = {"range_start_inclusive": "09:00", "range_end_exclusive": "12:00", "message_count": 2}
    messages = [reply(type=1, content="第一行\n第二行"), bundle]
    txt, structured = target.write_exports(tmp_path / "test", meta, messages)
    assert target.validate_exports(txt, structured)["unresolved_reference_count"] == 2
    block = "  引用 引用来源未知：第一行\n    第二行"
    pieces = txt.read_text(encoding="utf-8").split(block)
    assert len(pieces) == 3
    wrong = block.replace("引用来源未知", "小陈") if part == "sender" else block.replace("第二行", "错误")
    blocks = [block, block]
    blocks[index] = wrong
    txt.write_text(pieces[0] + blocks[0] + pieces[1] + blocks[1] + pieces[2], encoding="utf-8")
    with pytest.raises(ValueError, match="引用"):
        target.validate_exports(txt, structured)


@pytest.mark.parametrize("damage", ["sender", "reference", "count"])
def test_validate_json_reference_integrity(tmp_path, damage):
    meta = {"range_start_inclusive": "09:00", "range_end_exclusive": "12:00", "message_count": 1}
    txt, path = target.write_exports(tmp_path / "test", meta, [reply(type=1, content="原文")])
    data = json.loads(path.read_text(encoding="utf-8"))
    if damage == "sender":
        data["messages"][0]["reference"]["sender"] = "小陈"
    elif damage == "reference":
        del data["messages"][0]["reference"]
    else:
        data["metadata"]["unresolved_reference_count"] = 0
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="引用"):
        target.validate_exports(txt, path)
