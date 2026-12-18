"""v4.2 统计模块：全部使用合成数据与临时资料库，不读取真实聊天记录。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import time
from types import SimpleNamespace

import pytest

import archive_schema as schema
import archive_state as state
import archive_stats as stats
from test_archive import (
    add_image, image_message, init_library, make_export, msg, png_bytes, run,
)


def ts(value: str) -> int:
    return int(schema.parse_iso(value).timestamp())


def dir_bytes(path: Path) -> int:
    """独立于被测模块的递归文件大小基准。"""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


# 单会话统计夹具：覆盖缺失月份、北京时间跨日/跨月、账号归并、旧记录、未知身份与系统消息。
T0 = ts("2025-11-15T12:00:00+08:00")
T1 = ts("2026-01-02T00:30:00+08:00")  # UTC 2026-01-01 16:30 -> 北京时间次日 00:30
T2 = ts("2026-01-05T07:30:00+08:00")  # UTC 2026-01-04 23:30 -> 北京时间周一 07:30
T3 = ts("2026-03-01T08:00:00+08:00")
T4 = ts("2026-03-15T23:59:00+08:00")
T5 = ts("2026-03-16T00:00:00+08:00")


def _stats_messages():
    reference = {"sender": "引用来源未知", "sender_username": "", "sender_role": "unknown",
                 "source_status": "unknown", "svrid": "", "type": "1", "content": "引用原文"}
    forwarded = [{"sender": "甲", "content": "转发一", "type": "文本"},
                 {"sender": "乙", "content": "转发二", "type": "文本"}]
    return [
        msg(1, "正文一", sender="小林", username="wxid_a", timestamp=T0),
        msg(7, "旧记录一", sender="旧人", username="", role="unknown", display_sender="旧人", timestamp=T0),
        msg(2, "正文二", sender="小林", username="wxid_a", timestamp=T1),
        msg(8, "旧图片", sender="旧人", username="", role="unknown", display_sender="旧人", timestamp=T1,
            local_type="3", type_="图片"),
        msg(13, "旧系统一", sender="系统", username="", role="unknown", display_sender="系统", timestamp=T1,
            local_type="10002", type_="系统消息"),
        msg(3, "改名发言", sender="林林", username="wxid_a", display_sender="林林", timestamp=T2),
        msg(9, "未知一", sender="未知", username="", role="unknown", display_sender="未知", timestamp=T2),
        msg(14, "旧系统二", sender="系统", username="", role="unknown", display_sender="系统", timestamp=T2,
            local_type="10000", type_="系统消息"),
        msg(4, "图片消息", sender="小林", username="wxid_a", timestamp=T3, local_type="3", type_="图片"),
        msg(10, "未知二", sender="引用来源未知", username="", role="unknown", display_sender="引用来源未知",
            timestamp=T3),
        msg(5, "转发消息", sender="小王", username="wxid_b", timestamp=T4, forwarded_messages=forwarded),
        msg(11, "无类型", sender="", username="", role="unknown", display_sender="", timestamp=T4, type_=""),
        msg(6, "引用消息", sender="小王", username="wxid_b", timestamp=T5, type_="引用", reference=reference),
        msg(12, "系统消息", sender="系统", username="", role="system", display_sender="系统", timestamp=T5,
            local_type="10000", type_="系统消息"),
    ]


def _build_stats_chat(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    root = tmp_path / "libs"
    export = make_export(tmp_path / "chat", _stats_messages(),
                         start="2025-11-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    conflict = make_export(tmp_path / "conflict", [
        msg(1, "冲突候选", sender="小林", username="wxid_a", timestamp=T0, server=1001)
    ], start="2025-11-01T00:00:00+08:00", end="2026-04-01T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", root, "--input", conflict, "--apply")
    assert code == 0 and result["counts"]["conflict"] == 1, result
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        con.execute("DELETE FROM coverage WHERE chat_id=?", (chat["id"],))
        now = schema.now_iso()
        for start, end in ((T0, T1), (T2, T3), (T3, T4)):
            con.execute(
                "INSERT INTO coverage (chat_id,kind,start_ts,end_ts,created_at) VALUES (?,?,?,?,?)",
                (chat["id"], "import", start, end, now))
        con.commit()
        return lib_dir, library_id, int(chat["id"])
    finally:
        con.close()


def test_empty_library_overview_and_cmd_stats(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    con = schema.open_library(lib_dir)
    try:
        result = stats.overview(con, lib_dir)
    finally:
        con.close()
    assert result["library_id"] == library_id
    assert result["alias"] == "测试库"
    assert result["format_version"] == schema.FORMAT_VERSION
    assert result["revision"] == 0
    assert result["chat_count"] == result["group_count"] == result["private_count"] == 0
    assert result["message_count"] == 0
    assert result["forwarded_count"] == 0
    assert result["image_total"] == result["image_available"] == 0
    assert result["image_missing"] == result["image_failed"] == 0
    assert result["pending_conflicts"] == 0
    assert result["known_gap_count"] == 0
    assert result["unresolved_sender_count"] == 0
    assert result["unresolved_reference_count"] == 0
    assert result["earliest_message_at"] == "" and result["latest_message_at"] == ""
    storage = result["storage"]
    assert storage["db_bytes"] == (lib_dir / "archive.sqlite3").stat().st_size > 0
    assert storage["objects_bytes"] == storage["pages_bytes"] == storage["recovery_bytes"] == 0
    assert storage["search_bytes"] == 0
    assert storage["total_bytes"] == storage["db_bytes"]
    assert datetime.fromisoformat(result["generated_at"]).utcoffset() == timedelta(hours=8)
    payload = stats.cmd_stats(SimpleNamespace(root=tmp_path / "libs", library=None, chat=None, json=True))
    assert payload["status"] == "ok" and payload["operation"] == "stats"
    assert payload["library_id"] == library_id
    assert payload["overview"]["message_count"] == 0
    assert "chat" not in payload
    with pytest.raises(schema.ArchiveError) as exc:
        stats.cmd_stats(SimpleNamespace(root=tmp_path / "libs", library=None, chat="读书会", json=False))
    assert exc.value.error_code == "chat_not_found"


def test_overview_counts_storage_and_gaps(capsys, tmp_path):
    lib_dir, library_id = init_library(capsys, tmp_path)
    root = tmp_path / "libs"
    base = ts("2026-01-01T09:00:00+08:00")
    reference = {"sender": "引用来源未知", "sender_username": "", "sender_role": "unknown",
                 "source_status": "unknown", "svrid": "", "type": "1", "content": "引用原文"}
    data1, data2, data3, data4 = (png_bytes(b"overview-%d" % index) for index in range(4))
    a5, rel5 = image_message(5, data1, timestamp=base + 4 * 60)
    a6, _rel6 = image_message(6, data2, status="missing", timestamp=base + 5 * 60)
    a7, _rel7 = image_message(7, data3, status="failed", reason="decode_failed", timestamp=base + 6 * 60)
    group_messages = [
        msg(1, "概览正文一", sender="小林", username="wxid_a", timestamp=base),
        msg(2, "概览正文二", sender="小林", username="wxid_a", timestamp=base + 60,
            forwarded_messages=[{"sender": "甲", "content": "转发一", "type": "文本"},
                                {"sender": "乙", "content": "转发二", "type": "文本"}]),
        msg(3, "系统事件", sender="系统", username="", role="system", display_sender="系统",
            local_type="10000", type_="系统消息", timestamp=base + 120),
        msg(4, "旧记录", sender="旧人", username="", role="unknown", display_sender="旧人",
            timestamp=base + 180),
        a5, a6, a7,
        msg(9, "引用回复", sender="小王", username="wxid_b", timestamp=base + 7 * 60, reference=reference),
        msg(10, "旧系统事件", sender="系统", username="", role="unknown", display_sender="系统",
            local_type="10002", type_="系统消息", timestamp=base + 8 * 60),
        msg(11, "未知身份", sender="未知", username="", role="unknown", display_sender="未知",
            timestamp=base + 9 * 60),
    ]
    export = make_export(tmp_path / "group", group_messages, images_requested=True,
                         start="2026-01-01T00:00:00+08:00", end="2026-01-02T00:00:00+08:00")
    add_image(export, data1, rel5)
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    b1 = msg(20, "私聊正文", sender="好友", username="wxid_friend", timestamp=base + 3600)
    b2, rel2 = image_message(21, data4, timestamp=base + 3660)
    b3 = msg(22, "私聊旧记录", sender="旧人", username="", role="unknown", display_sender="旧人",
             timestamp=base + 3720)
    b4 = msg(23, "私聊引用", sender="好友", username="wxid_friend", timestamp=base + 3780, reference=reference)
    export_b = make_export(tmp_path / "private", [b1, b2, b3, b4], name="好友", username="wxid_friend",
                           chat_type="private", images_requested=True,
                           start="2026-01-01T00:00:00+08:00", end="2026-01-02T00:00:00+08:00")
    add_image(export_b, data4, rel2)
    code, result = run(capsys, "import", "--root", root, "--input", export_b, "--apply")
    assert code == 0, result
    conflict = make_export(tmp_path / "conflict", [
        msg(1, "冲突候选", sender="小林", username="wxid_a", timestamp=base, server=1001)
    ], start="2026-01-01T00:00:00+08:00", end="2026-01-02T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", root, "--input", conflict, "--apply")
    assert code == 0 and result["counts"]["conflict"] == 1, result

    con = schema.open_library(lib_dir)
    try:
        chat_ids = {row["username"]: row["id"] for row in con.execute("SELECT id,username FROM chats")}
        con.execute("DELETE FROM coverage")
        now = schema.now_iso()
        for start, end in ((1000, 2000), (3000, 4000), (4000, 5000)):
            con.execute(
                "INSERT INTO coverage (chat_id,kind,start_ts,end_ts,created_at) VALUES (?,?,?,?,?)",
                (chat_ids["g1@chatroom"], "import", start, end, now))
        for start, end in ((1000, 2000), (2500, 3000), (3500, 4000)):
            con.execute(
                "INSERT INTO coverage (chat_id,kind,start_ts,end_ts,created_at) VALUES (?,?,?,?,?)",
                (chat_ids["wxid_friend"], "import", start, end, now))
        con.commit()
        recovery = lib_dir / "recovery" / "rec_manual"
        (recovery / "nested").mkdir(parents=True)
        (recovery / "manifest.json").write_text('{"kind":"recovery"}', encoding="utf-8")
        (recovery / "nested" / "blob.bin").write_bytes(b"r" * 37)
        info = schema.library_info(con)
        overview = stats.overview(con, lib_dir)
        assets_sum = con.execute("SELECT COALESCE(SUM(bytes),0) FROM assets").fetchone()[0]
        expected_gaps = sum(len(state.coverage_gaps(con, chat_id)) for chat_id in chat_ids.values())
    finally:
        con.close()

    assert overview["library_id"] == library_id
    assert overview["alias"] == "测试库"
    assert overview["format_version"] == schema.FORMAT_VERSION
    assert overview["revision"] == int(info["revision"])
    assert overview["chat_count"] == 2
    assert overview["group_count"] == 1 and overview["private_count"] == 1
    assert overview["message_count"] == 14
    assert overview["forwarded_count"] == 2
    assert overview["image_total"] == 4
    assert overview["image_available"] == 2
    assert overview["image_missing"] == 1
    assert overview["image_failed"] == 1
    assert overview["pending_conflicts"] == 1
    assert overview["known_gap_count"] == expected_gaps == 3
    assert overview["unresolved_sender_count"] == 3
    assert overview["unresolved_reference_count"] == 2
    assert overview["earliest_message_at"] == schema.iso_ts(base)
    assert overview["latest_message_at"] == schema.iso_ts(base + 3780)

    storage = overview["storage"]
    assert storage["db_bytes"] == (lib_dir / "archive.sqlite3").stat().st_size
    assert storage["objects_bytes"] == assets_sum == dir_bytes(lib_dir / "objects") > 0
    assert storage["pages_bytes"] == dir_bytes(lib_dir / "pages") > 0
    assert storage["recovery_bytes"] == dir_bytes(lib_dir / "recovery") > 0
    assert storage["search_bytes"] == (lib_dir / "search.sqlite3").stat().st_size > 0
    assert storage["total_bytes"] == sum(
        storage[key] for key in ("db_bytes", "objects_bytes", "pages_bytes", "recovery_bytes", "search_bytes"))

    serialized = json.dumps(overview, ensure_ascii=False)
    assert "概览正文" not in serialized and "私聊正文" not in serialized
    assert "读书会" not in serialized and "好友" not in serialized
    assert str(lib_dir) not in serialized
    assert "library_dir" not in overview and "root" not in overview


def test_chat_stats_breakdown_beijing_time_and_identities(capsys, tmp_path):
    lib_dir, _library_id, chat_id = _build_stats_chat(capsys, tmp_path)
    con = schema.open_library(lib_dir)
    try:
        result = stats.chat_stats(con, chat_id)
        overview = stats.overview(con, lib_dir)
    finally:
        con.close()

    assert result["chat_id"].startswith("chat_")
    assert result["name"] == "读书会" and result["chat_type"] == "group"
    assert result["message_count"] == 14
    assert result["forwarded_count"] == 2
    assert result["system_message_count"] == 3
    assert result["monthly"] == [
        {"month": "2025-11", "count": 2},
        {"month": "2025-12", "count": 0},
        {"month": "2026-01", "count": 6},
        {"month": "2026-02", "count": 0},
        {"month": "2026-03", "count": 6},
    ]

    speakers = result["speakers"]
    assert [(item["display_sender"], item["identity_type"], item["sender_username"],
             item["message_count"], item["share"]) for item in speakers] == [
        ("小林", "username", "wxid_a", 4, 36.4),
        ("未知", "unknown", "", 3, 27.3),
        ("小王", "username", "wxid_b", 2, 18.2),
        ("旧人", "display_name", "", 2, 18.2),
    ]
    assert [item["key"] for item in speakers] == ["wxid_a", "unknown", "wxid_b", "display_name:旧人"]
    assert speakers[0]["first_at"] == schema.iso_ts(T0)
    assert speakers[0]["last_at"] == schema.iso_ts(T3)
    assert speakers[1]["first_at"] == schema.iso_ts(T2)
    assert speakers[1]["last_at"] == schema.iso_ts(T4)
    assert sum(item["message_count"] for item in speakers) == 11

    hours = result["active_hours"]
    assert len(hours) == 24
    assert [item["hour"] for item in hours] == list(range(24))
    assert {item["hour"]: item["count"] for item in hours if item["count"]} == {
        0: 3, 7: 2, 8: 2, 12: 2, 23: 2}
    assert sum(item["count"] for item in hours) == 11

    weekdays = result["weekdays"]
    assert [item["weekday"] for item in weekdays] == list(range(7))
    assert [item["label"] for item in weekdays] == ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    assert [item["count"] for item in weekdays] == [3, 0, 0, 0, 2, 2, 4]

    assert result["types"] == [
        {"type": "文本", "count": 7, "share": 50.0},
        {"type": "系统消息", "count": 3, "share": 21.4},
        {"type": "图片", "count": 2, "share": 14.3},
        {"type": "引用", "count": 1, "share": 7.1},
        {"type": "未分类", "count": 1, "share": 7.1},
    ]
    assert result["image_total"] == 2
    assert result["image_available"] == result["image_missing"] == result["image_failed"] == 0
    assert result["pending_conflicts"] == 1
    assert result["unresolved_reference_count"] == 1
    assert result["known_gaps"] == [{"start": schema.iso_ts(T1), "end": schema.iso_ts(T2)}]
    assert result["coverage"] == [
        {"start": schema.iso_ts(T0), "end": schema.iso_ts(T1)},
        {"start": schema.iso_ts(T2), "end": schema.iso_ts(T4)},
    ]
    assert datetime.fromisoformat(result["generated_at"]).utcoffset() == timedelta(hours=8)

    assert overview["chat_count"] == 1
    assert overview["group_count"] == 1 and overview["private_count"] == 0
    assert overview["message_count"] == 14
    assert overview["forwarded_count"] == 2
    assert overview["image_total"] == 2
    assert overview["pending_conflicts"] == 1
    assert overview["known_gap_count"] == 1
    assert overview["unresolved_sender_count"] == 5
    assert overview["unresolved_reference_count"] == 1
    assert overview["earliest_message_at"] == schema.iso_ts(T0)
    assert overview["latest_message_at"] == schema.iso_ts(T5)


def test_image_available_missing_failed_counts(capsys, tmp_path):
    lib_dir, _library_id = init_library(capsys, tmp_path)
    root = tmp_path / "libs"
    data1, data2, data3, data4 = (png_bytes(b"img-%d" % index) for index in range(4))
    item1, rel1 = image_message(1, data1, timestamp=ts("2026-02-01T10:00:00+08:00"))
    item2, rel2 = image_message(2, data2, variant="thumbnail", timestamp=ts("2026-02-01T10:01:00+08:00"))
    item3, _rel3 = image_message(3, data3, status="missing", timestamp=ts("2026-02-01T10:02:00+08:00"))
    item4, _rel4 = image_message(4, data4, status="failed", reason="decode_failed",
                                 timestamp=ts("2026-02-01T10:03:00+08:00"))
    export = make_export(tmp_path / "images", [item1, item2, item3, item4], images_requested=True,
                         start="2026-02-01T00:00:00+08:00", end="2026-02-02T00:00:00+08:00")
    add_image(export, data1, rel1)
    add_image(export, data2, rel2)
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    plain_image = msg(5, "[图片]", local_type="3", type_="图片", timestamp=ts("2026-02-01T10:04:00+08:00"))
    export2 = make_export(tmp_path / "plain", [plain_image], images_requested=False,
                          start="2026-02-01T00:00:00+08:00", end="2026-02-02T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", root, "--input", export2, "--apply")
    assert code == 0, result

    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        now = schema.now_iso()
        # 已有可用图的图片消息即使残留 failed/missing 状态，也仍按可用计（best_asset_map 口径）。
        for server_id, variant, reason in (("1001", "failed", "decode_failed"),
                                           ("1002", "missing", "file_missing")):
            message_id = con.execute("SELECT id FROM messages WHERE server_id=?", (server_id,)).fetchone()[0]
            con.execute(
                "INSERT INTO message_assets (message_id,asset_sha256,variant,reason,origin,preferred,"
                "created_at,updated_at) VALUES (?,NULL,?,?,'test',0,?,?)",
                (message_id, variant, reason, now, now))
        con.commit()
        single = stats.chat_stats(con, chat["id"])
        overview = stats.overview(con, lib_dir)
        best = state.best_asset_map(con, chat["id"])
        image_ids = [row[0] for row in con.execute("SELECT id FROM messages WHERE is_image=1")]
        baseline = {
            "image_total": len(image_ids),
            "image_available": sum(1 for item in image_ids if best.get(item, {}).get("status") == "exported"),
            "image_missing": sum(1 for item in image_ids if best.get(item, {}).get("status") == "missing"),
            "image_failed": sum(1 for item in image_ids if best.get(item, {}).get("status") == "failed"),
        }
    finally:
        con.close()

    expected = {"image_total": 5, "image_available": 2, "image_missing": 1, "image_failed": 1}
    assert baseline == expected
    for key, value in expected.items():
        assert single[key] == value
        assert overview[key] == value
    assert single["message_count"] == 5


def test_month_boundary_uses_beijing_time(capsys, tmp_path):
    lib_dir, _library_id = init_library(capsys, tmp_path)
    root = tmp_path / "libs"
    boundary = int(datetime(2025, 11, 30, 16, 30, tzinfo=timezone.utc).timestamp())
    items = [
        msg(1, "十一月", username="wxid_a", timestamp=ts("2025-11-30T23:00:00+08:00")),
        msg(2, "十二月", username="wxid_a", timestamp=boundary),
    ]
    export = make_export(tmp_path / "month", items,
                         start="2025-11-30T00:00:00+08:00", end="2025-12-02T00:00:00+08:00")
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        result = stats.chat_stats(con, chat["id"])
    finally:
        con.close()
    assert result["monthly"] == [
        {"month": "2025-11", "count": 1},
        {"month": "2025-12", "count": 1},
    ]
    assert {item["hour"]: item["count"] for item in result["active_hours"] if item["count"]} == {0: 1, 23: 1}
    assert [item["count"] for item in result["weekdays"]] == [1, 0, 0, 0, 0, 0, 1]


def test_chat_stats_empty_chat(capsys, tmp_path):
    lib_dir, _library_id = init_library(capsys, tmp_path)
    con = schema.open_library(lib_dir)
    try:
        now = schema.now_iso()
        con.execute(
            "INSERT INTO chats (chat_id,username,name,chat_type,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("chat_empty", "empty@chatroom", "空会话", "group", now, now))
        chat_id = con.execute("SELECT id FROM chats").fetchone()[0]
        con.commit()
        result = stats.chat_stats(con, chat_id)
    finally:
        con.close()
    assert result["chat_id"] == "chat_empty" and result["name"] == "空会话"
    assert result["message_count"] == 0 and result["forwarded_count"] == 0
    assert result["system_message_count"] == 0
    assert result["monthly"] == [] and result["speakers"] == [] and result["types"] == []
    assert [item["count"] for item in result["active_hours"]] == [0] * 24
    assert [item["count"] for item in result["weekdays"]] == [0] * 7
    assert result["image_total"] == result["image_available"] == 0
    assert result["image_missing"] == result["image_failed"] == 0
    assert result["pending_conflicts"] == 0 and result["unresolved_reference_count"] == 0
    assert result["known_gaps"] == [] and result["coverage"] == []


def test_stats_match_independent_sqlite_baseline(capsys, tmp_path):
    lib_dir, _library_id, chat_id = _build_stats_chat(capsys, tmp_path)
    con = schema.open_library(lib_dir)
    try:
        result = stats.chat_stats(con, chat_id)
        total = con.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (chat_id,)).fetchone()[0]

        month_rows = con.execute(
            "SELECT strftime('%Y-%m', timestamp, 'unixepoch', '+8 hours') AS month, COUNT(*) AS count "
            "FROM messages WHERE chat_id=? GROUP BY month ORDER BY month", (chat_id,)).fetchall()
        month_counts = {row["month"]: row["count"] for row in month_rows}
        expected_monthly = []
        year, month = map(int, min(month_counts).split("-"))
        end_year, end_month = map(int, max(month_counts).split("-"))
        while (year, month) <= (end_year, end_month):
            key = f"{year:04d}-{month:02d}"
            expected_monthly.append({"month": key, "count": month_counts.get(key, 0)})
            month += 1
            if month > 12:
                month, year = 1, year + 1
        assert result["monthly"] == expected_monthly

        # 用与 strftime 不同的整数运算独立计算北京时间小时与星期。
        hour_rows = con.execute(
            "SELECT CAST(((timestamp + 28800) % 86400) / 3600 AS INTEGER) AS hour, COUNT(*) AS count "
            "FROM messages WHERE chat_id=? AND TRIM(COALESCE(sender_role,''))!='system' "
            "AND NOT (TRIM(COALESCE(sender_role,'')) IN ('','unknown') "
            "AND TRIM(COALESCE(local_type,'')) IN ('10000','10002')) GROUP BY hour", (chat_id,)).fetchall()
        hour_counts = {int(row["hour"]): int(row["count"]) for row in hour_rows}
        assert result["active_hours"] == [{"hour": hour, "count": hour_counts.get(hour, 0)}
                                          for hour in range(24)]

        weekday_rows = con.execute(
            "SELECT CAST((((timestamp + 28800) / 86400) + 3) % 7 AS INTEGER) AS weekday, COUNT(*) AS count "
            "FROM messages WHERE chat_id=? AND TRIM(COALESCE(sender_role,''))!='system' "
            "AND NOT (TRIM(COALESCE(sender_role,'')) IN ('','unknown') "
            "AND TRIM(COALESCE(local_type,'')) IN ('10000','10002')) GROUP BY weekday", (chat_id,)).fetchall()
        weekday_counts = {int(row["weekday"]): int(row["count"]) for row in weekday_rows}
        assert [item["count"] for item in result["weekdays"]] == [weekday_counts.get(day, 0) for day in range(7)]

        type_rows = con.execute(
            "SELECT type, COUNT(*) AS count FROM messages WHERE chat_id=? GROUP BY type", (chat_id,)).fetchall()
        type_counts = {}
        for row in type_rows:
            key = "未分类" if not (row["type"] or "").strip() else row["type"]
            type_counts[key] = type_counts.get(key, 0) + row["count"]
        expected_types = [{"type": key, "count": count,
                           "share": round(count * 100.0 / total, 1)} for key, count in type_counts.items()]
        expected_types.sort(key=lambda item: (-item["count"], item["type"]))
        assert result["types"] == expected_types

        # 发言人基准：逐行读取后用独立 Python 逻辑归并。
        raw = con.execute(
            "SELECT timestamp,sender_username,sender_role,display_sender,local_type "
            "FROM messages WHERE chat_id=?", (chat_id,)).fetchall()

        def is_system(row) -> bool:
            role = (row["sender_role"] or "").strip()
            if role == "system":
                return True
            if role in ("", "unknown"):
                local = str(row["local_type"] or "").strip()
                if local.isdigit() and (int(local) & 0xFFFF) in (10000, 10002):
                    return True
            return False

        grouped = {}
        for row in raw:
            if is_system(row):
                continue
            username = (row["sender_username"] or "").strip()
            display = (row["display_sender"] or "").strip()
            if username:
                key = ("username", username)
            elif display in ("", "未知", "引用来源未知"):
                key = ("unknown", "")
            else:
                key = ("display_name", display)
            entry = grouped.setdefault(key, {"count": 0, "first": row["timestamp"],
                                             "last": row["timestamp"], "names": {}})
            entry["count"] += 1
            entry["first"] = min(entry["first"], row["timestamp"])
            entry["last"] = max(entry["last"], row["timestamp"])
            if username and display and display not in ("", "未知", "引用来源未知"):
                entry["names"][display] = entry["names"].get(display, 0) + 1
        non_system = sum(entry["count"] for entry in grouped.values())
        expected_speakers = []
        for (identity, value), entry in grouped.items():
            if identity == "username":
                display = (sorted(entry["names"].items(), key=lambda item: (-item[1], item[0]))[0][0]
                           if entry["names"] else value)
            elif identity == "unknown":
                display = "未知"
            else:
                display = value
            expected_speakers.append({
                "identity_type": identity,
                "sender_username": value if identity == "username" else "",
                "display_sender": display,
                "message_count": entry["count"],
                "share": round(entry["count"] * 100.0 / non_system, 1),
                "first_at": schema.iso_ts(entry["first"]),
                "last_at": schema.iso_ts(entry["last"]),
            })
        expected_speakers.sort(key=lambda item: (-item["message_count"], item["display_sender"]))
        fields = ("identity_type", "sender_username", "display_sender", "message_count",
                  "share", "first_at", "last_at")
        assert [{key: item[key] for key in fields} for item in result["speakers"]] == expected_speakers
        assert result["message_count"] == total
        assert result["system_message_count"] == total - non_system
    finally:
        con.close()


def test_cmd_stats_no_chat_with_chat_and_default_root(capsys, tmp_path, monkeypatch):
    lib_dir, library_id = init_library(capsys, tmp_path, alias="统计库")
    root = tmp_path / "libs"
    export = make_export(tmp_path / "a", [msg(1, "正文一"), msg(2, "正文二")])
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
    finally:
        con.close()

    args = SimpleNamespace(root=root, library="统计库", chat=None, json=True)
    no_chat = stats.cmd_stats(args)
    assert no_chat["status"] == "ok" and no_chat["operation"] == "stats"
    assert no_chat["library_id"] == library_id
    assert no_chat["overview"]["message_count"] == 2
    assert "chat" not in no_chat
    args.chat = "读书会"
    by_name = stats.cmd_stats(args)
    assert by_name["chat"]["chat_id"] == chat["chat_id"]
    assert by_name["chat"]["message_count"] == 2
    assert by_name["overview"]["message_count"] == 2
    args.chat = chat["chat_id"]
    by_id = stats.cmd_stats(args)
    assert by_id["chat"]["chat_id"] == chat["chat_id"]

    monkeypatch.setattr(schema, "DEFAULT_LIBRARIES", root)
    default_root = stats.cmd_stats(SimpleNamespace(root=None, library=None, chat=None))
    assert default_root["library_id"] == library_id
    assert default_root["overview"]["message_count"] == 2

    with pytest.raises(schema.ArchiveError) as exc:
        stats.cmd_stats(SimpleNamespace(root=root, library=None, chat="不存在的会话", json=False))
    assert exc.value.error_code == "chat_not_found"
    with pytest.raises(schema.ArchiveError) as exc:
        stats.cmd_stats(SimpleNamespace(root=tmp_path / "empty-root", library=None, chat=None))
    assert exc.value.error_code == "library_not_found"


def test_stats_cli_json_without_and_with_chat(capsys, tmp_path):
    _lib_dir, library_id = init_library(capsys, tmp_path)
    export = make_export(tmp_path / "cli", [msg(1, "正文一"), msg(2, "正文二")])
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", export, "--apply")
    assert code == 0, result
    code, payload = run(capsys, "stats", "--root", tmp_path / "libs", "--json")
    assert code == 0 and payload["status"] == "ok" and payload["operation"] == "stats"
    assert payload["library_id"] == library_id
    assert payload["overview"]["message_count"] == 2
    assert "chat" not in payload
    code, payload = run(capsys, "stats", "--root", tmp_path / "libs", "--chat", "读书会", "--json")
    assert code == 0 and payload["chat"]["message_count"] == 2
    assert payload["overview"]["message_count"] == 2
    code, payload = run(capsys, "stats", "--root", tmp_path / "libs", "--chat", "不存在的会话")
    assert code == 1 and payload["error_code"] == "chat_not_found"


def test_stats_never_leak_message_bodies(capsys, tmp_path):
    lib_dir, _library_id = init_library(capsys, tmp_path)
    root = tmp_path / "libs"
    sentinel = "SECRET_BODY_SENTINEL_9f3a"
    reference = {"sender": "引用来源未知", "sender_username": "", "sender_role": "unknown",
                 "source_status": "unknown", "svrid": "", "type": "1", "content": sentinel + "_ref"}
    items = [
        msg(1, sentinel + "_main", sender="小林", username="wxid_a"),
        msg(2, sentinel + "_fwd", sender="小林", username="wxid_a",
            forwarded_messages=[{"sender": "甲", "content": sentinel + "_inner", "type": "文本"}]),
        msg(3, sentinel + "_ref_reply", sender="小林", username="wxid_a", reference=reference),
    ]
    export = make_export(tmp_path / "leak", items)
    code, result = run(capsys, "import", "--root", root, "--input", export, "--apply")
    assert code == 0, result
    con = schema.open_library(lib_dir)
    try:
        chat = con.execute("SELECT * FROM chats").fetchone()
        overview = stats.overview(con, lib_dir)
        single = stats.chat_stats(con, chat["id"])
    finally:
        con.close()
    payload = stats.cmd_stats(SimpleNamespace(root=root, library=None, chat=chat["chat_id"], json=True))
    for value in (overview, single, payload):
        text = json.dumps(value, ensure_ascii=False)
        assert sentinel not in text
        assert '"content"' not in text
        assert '"payload"' not in text
    assert str(lib_dir) not in json.dumps(overview, ensure_ascii=False)
    assert str(lib_dir) not in json.dumps(single, ensure_ascii=False)
    assert "读书会" not in json.dumps(overview, ensure_ascii=False)


def test_overview_storage_tolerates_missing_paths(capsys, tmp_path):
    lib_dir, _library_id = init_library(capsys, tmp_path)
    for name in ("pages", "recovery"):
        target = lib_dir / name
        if target.exists():
            shutil.rmtree(target)
    con = schema.open_library(lib_dir)
    try:
        result = stats.overview(con, lib_dir)
    finally:
        con.close()
    storage = result["storage"]
    assert storage["pages_bytes"] == 0
    assert storage["recovery_bytes"] == 0
    assert storage["search_bytes"] == 0
    assert storage["total_bytes"] == storage["db_bytes"] + storage["objects_bytes"]


def test_stats_20k_messages_performance(tmp_path):
    info = schema.init_library(tmp_path / "libs")
    lib_dir = Path(info["library_dir"])
    con = schema.open_library(lib_dir)
    try:
        now = schema.now_iso()
        con.execute(
            "INSERT INTO chats (chat_id,username,name,chat_type,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            ("chat_perf", "perf@chatroom", "性能群", "group", now, now))
        chat_id = con.execute("SELECT id FROM chats").fetchone()[0]
        base = ts("2024-01-01T00:00:00+08:00")
        rows = []
        for index in range(20000):
            system = index % 97 == 0
            username = "" if system else f"wxid_{index % 50:02d}"
            display = "系统" if system else f"成员{index % 50:02d}"
            rows.append((
                chat_id, str(100000 + index), base + index * 1800,
                display, username, "system" if system else "contact", display,
                ("文本", "图片", "引用", "系统消息", "")[index % 5], "1",
                "x", "", str(index), 1 if index % 11 == 0 else 0, 0, 0,
                "{}", "h", now, now,
            ))
        con.executemany(
            "INSERT INTO messages (chat_id,server_id,timestamp,sender,sender_username,sender_role,"
            "display_sender,type,local_type,content,source_database,local_id,is_image,forwarded_count,"
            "unresolved_references,payload,content_hash,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        started = time.perf_counter()
        result = stats.chat_stats(con, chat_id)
        chat_elapsed = time.perf_counter() - started
        started = time.perf_counter()
        overview = stats.overview(con, lib_dir)
        overview_elapsed = time.perf_counter() - started
    finally:
        con.close()
    assert result["message_count"] == 20000
    assert sum(item["count"] for item in result["monthly"]) == 20000
    assert sum(item["count"] for item in result["active_hours"]) == 20000 - result["system_message_count"]
    assert overview["message_count"] == 20000
    assert chat_elapsed < 5.0, f"chat_stats 20k 用时 {chat_elapsed:.2f}s"
    assert overview_elapsed < 5.0, f"overview 20k 用时 {overview_elapsed:.2f}s"
