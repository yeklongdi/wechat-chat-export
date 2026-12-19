"""v6 首次导出、批次总览隔离、手动选段与增量更新（仅临时合成数据）。"""
import hashlib
import json
import threading
from pathlib import Path

import pytest

import archive_ops as ops
import archive_schema as schema
import first_export
import render_overview


def run(argv, **kwargs):
    return ops.run_command(argv, **kwargs)


def ok(argv, **kwargs):
    result = run(argv, **kwargs)
    assert result["ok"], result
    return result["result"]


def append_message(folder: Path, *, server_id: str = "9107", content: str = "追加的一条消息") -> None:
    json_path = folder / "聊天记录.json"
    data = json.loads(json_path.read_text(encoding="utf-8"))
    messages = data["messages"]
    last = messages[-1]
    new = {
        "id": len(messages) + 1, "chat_username": data["metadata"]["chat_username"],
        "server_id": server_id, "local_id": str(len(messages) + 1),
        "source_database": "message_0.db", "timestamp": last["timestamp"] + 60,
        "time": last["time"].replace("09:05:00", "09:06:00"),
        "local_type": "1", "type": "文本", "sender": "小林", "display_sender": "小林",
        "sender_username": "wxid_demo_lin", "sender_role": "contact", "content": content,
    }
    messages.append(new)
    data["metadata"]["message_count"] = len(messages)
    data["metadata"]["range_end_exclusive"] = "2026-12-18T09:07:00+08:00"
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    json_path.write_bytes(raw)
    report = {"status": "passed", "json_sha256": hashlib.sha256(raw).hexdigest(),
              "json_bytes": len(raw), "message_count": len(messages)}
    (folder / "验证报告.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")


def make_source(root: Path, *, with_media: bool = True) -> Path:
    ops.create_synthetic_demo(root, with_media=with_media)
    return root


def test_preview_cancel_and_new_library_no_writes(tmp_path):
    source = make_source(tmp_path / "source")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--preview"])
    assert preview["status"] == "preview" and preview["new_library"] is True
    assert preview["counts"]["new"] == 6
    assert preview["overview_chats"][0]["chat"] == "合成演示群"
    assert preview["output_dir"].startswith(str(out_root))
    assert not Path(preview["output_dir"]).exists()
    assert not lib_root.exists() or not schema.discover_libraries(lib_root)
    # 确认前取消/不确认：不写资料库、不创建输出目录。
    assert not out_root.exists()
    # 过期或伪造的 preview_id 被拒绝。
    bad = run(["first-export", "--root", str(lib_root), "--input", str(source),
               "--output", str(out_root), "--apply", "--preview-id", "prev_0000000000000000"])
    assert not bad["ok"] and bad["exit_code"] == 2
    assert not lib_root.exists() or not schema.discover_libraries(lib_root)
    assert not out_root.exists()


def test_first_export_complete_and_isolated_overview(tmp_path):
    source_root = tmp_path / "source"
    chat_a = source_root / "A_20261220_aaaaaa"
    chat_b = source_root / "B_20261220_bbbbbb"
    ops.create_synthetic_demo(chat_a, chat_name="甲群", username="group_a@chatroom")
    ops.create_synthetic_demo(chat_b, chat_name="乙群", username="group_b@chatroom")
    # 输出根目录里已有无关会话，批次总览不得混入。
    unrelated = tmp_path / "exports" / "旧会话_20261219_cccccc"
    ops.create_synthetic_demo(unrelated, chat_name="无关旧会话", username="old_group@chatroom")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--chat", "A_20261220_aaaaaa", "--output", str(out_root), "--preview"])
    assert len(preview["chats"]) == 1 and preview["chats"][0]["name"] == "甲群"
    assert [c["chat"] for c in preview["overview_chats"]] == ["甲群"]
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--chat", "A_20261220_aaaaaa", "--output", str(out_root),
                  "--apply", "--preview-id", preview["preview_id"]])
    assert applied["status"] == "complete"
    batch = Path(applied["output_dir"])
    assert batch.parent == out_root and batch.name.startswith("批次_")
    assert [p.name for p in batch.iterdir() if p.is_dir()] == [applied["exports"][0]["folder"]]
    overview = json.loads((batch / "全部聊天.html").read_text(encoding="utf-8")
                          .split('<script id="overview-data" type="application/json">', 1)[1]
                          .split("</script>", 1)[0])
    assert overview["totals"]["chats"] == 1
    assert [c["title"] for c in overview["chats"]] == ["甲群"]
    assert "无关旧会话" not in (batch / "全部聊天.html").read_text(encoding="utf-8")
    # 单会话文件、验证报告、总览分别报告状态。
    export = applied["exports"][0]
    assert set(export["files"]) == {"txt", "json", "html", "report"}
    for path in export["files"].values():
        assert Path(path).is_file()
    assert applied["validation"]["status"] == "passed"
    assert applied["overview"]["status"] == "complete" and applied["overview"]["chat_count"] == 1
    # 整目录总览仍是用户明示的操作：对输出根目录运行 render_overview 只聚合该根目录的直接会话目录。
    whole = render_overview.build_overview(out_root)
    assert whole["chat_count"] == 1
    whole_data = json.loads((out_root / "全部聊天.html").read_text(encoding="utf-8")
                            .split('<script id="overview-data" type="application/json">', 1)[1]
                            .split("</script>", 1)[0])
    assert [c["title"] for c in whole_data["chats"]] == ["无关旧会话"]
    # 资料库格式仍为 3，固定网页路径存在。
    libs = schema.discover_libraries(lib_root)
    assert len(libs) == 1 and libs[0]["format_version"] == 3
    status = ok(["status", "--root", str(lib_root), "--library", libs[0]["library_id"]])
    assert status["chats"][0]["message_count"] == 6
    chat_status = ok(["status", "--root", str(lib_root), "--library", libs[0]["library_id"],
                      "--chat", status["chats"][0]["chat_id"]])
    assert chat_status["page_file"].endswith("聊天记录.html")
    assert Path(chat_status["page_file"]).is_file()


def test_duplicate_then_append_one_and_fixed_page(tmp_path):
    source = make_source(tmp_path / "source")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    first = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                "--output", str(out_root), "--preview"])
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--apply", "--preview-id", first["preview_id"]])
    lib_id = applied["library_id"]
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    chat_id = status["chats"][0]["chat_id"]
    chat_status = ok(["status", "--root", str(lib_root), "--library", lib_id, "--chat", chat_id])
    page_file = chat_status["page_file"]
    assert chat_status["message_count"] == 6
    # 重复输入：新增 0，条数不变。
    dup = ok(["first-export", "--root", str(lib_root), "--library", lib_id, "--input", str(source),
              "--output", str(out_root), "--preview"])
    assert dup["counts"]["new"] == 0
    assert dup["chats"][0]["sources_reused"] == 1
    ok(["first-export", "--root", str(lib_root), "--library", lib_id, "--input", str(source),
        "--output", str(out_root), "--apply", "--preview-id", dup["preview_id"]])
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert status["chats"][0]["message_count"] == 6
    # 追加 1 条：只增 1，原消息保留，固定网页路径不变。
    append_message(source)
    inc = ok(["first-export", "--root", str(lib_root), "--library", lib_id, "--input", str(source),
              "--output", str(out_root), "--preview"])
    assert inc["counts"]["new"] == 1 and inc["counts"]["duplicate"] == 6
    applied2 = ok(["first-export", "--root", str(lib_root), "--library", lib_id, "--input", str(source),
                   "--output", str(out_root), "--apply", "--preview-id", inc["preview_id"]])
    assert applied2["status"] == "complete"
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert status["chats"][0]["message_count"] == 7
    chat_status2 = ok(["status", "--root", str(lib_root), "--library", lib_id, "--chat", chat_id])
    assert chat_status2["page_file"] == page_file
    assert Path(page_file).is_file()
    exported = json.loads(Path(applied2["exports"][0]["files"]["json"]).read_text(encoding="utf-8"))
    contents = [m["content"] for m in exported["messages"]]
    assert len(contents) == 7 and "追加的一条消息" in contents
    assert "大家好，这是合成演示数据，不包含任何真实微信内容。" in contents
    # 每次批次目录相互独立，旧批次文件不被覆盖。
    assert applied["output_dir"] != applied2["output_dir"]
    assert Path(applied["output_dir"]).is_dir() and Path(applied2["output_dir"]).is_dir()


def test_duplicate_chat_names_require_folder_selection(tmp_path):
    source_root = tmp_path / "source"
    ops.create_synthetic_demo(source_root / "同名群_A", chat_name="同名群", username="same_a@chatroom")
    ops.create_synthetic_demo(source_root / "同名群_B", chat_name="同名群", username="same_b@chatroom")
    scan = first_export.scan_source(source_root)
    assert len(scan["chats"]) == 2 and all(c["duplicate_name"] for c in scan["chats"])
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--chat", "同名群_A", "--output", str(out_root), "--preview"])
    assert len(preview["chats"]) == 1 and preview["chats"][0]["username"] == "same_a@chatroom"
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--chat", "同名群_A", "--output", str(out_root), "--apply",
                  "--preview-id", preview["preview_id"]])
    lib_id = applied["library_id"]
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert len(status["chats"]) == 1
    preview_b = ok(["first-export", "--root", str(lib_root), "--library", lib_id,
                    "--input", str(source_root), "--chat", "同名群_B",
                    "--output", str(out_root), "--preview"])
    applied_b = ok(["first-export", "--root", str(lib_root), "--library", lib_id,
                    "--input", str(source_root), "--chat", "同名群_B",
                    "--output", str(out_root), "--apply", "--preview-id", preview_b["preview_id"]])
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert len(status["chats"]) == 2
    assert {c["name"] for c in status["chats"]} == {"同名群"}
    assert len({c["chat_id"] for c in status["chats"]}) == 2
    # 每个批次总览只包含本次选中的那个重名会话。
    for result, username in ((applied, "same_a@chatroom"), (applied_b, "same_b@chatroom")):
        batch = Path(result["output_dir"])
        document = (batch / "全部聊天.html").read_text(encoding="utf-8")
        data = json.loads(document.split('<script id="overview-data" type="application/json">', 1)[1]
                          .split("</script>", 1)[0])
        assert data["totals"]["chats"] == 1
        assert data["chats"][0]["key"] == result["exports"][0]["folder"]
        assert username not in document


def test_preview_stale_when_source_or_selection_changes(tmp_path):
    source_root = tmp_path / "source"
    ops.create_synthetic_demo(source_root / "A", chat_name="甲群", username="group_a@chatroom")
    ops.create_synthetic_demo(source_root / "B", chat_name="乙群", username="group_b@chatroom")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--chat", "A", "--output", str(out_root), "--preview"])
    # 范围改变：用旧 preview_id 应用不同选择 → 要求重新预览，且不写入。
    stale = run(["first-export", "--root", str(lib_root), "--input", str(source_root),
                 "--chat", "A", "--chat", "B", "--output", str(out_root),
                 "--apply", "--preview-id", preview["preview_id"]])
    assert not stale["ok"] and stale["exit_code"] == 2
    assert not schema.discover_libraries(lib_root) and not out_root.exists()
    # 来源改变：修改来源 JSON 后旧 preview 失效。
    append_message(source_root / "A")
    stale2 = run(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--chat", "A", "--output", str(out_root),
                  "--apply", "--preview-id", preview["preview_id"]])
    assert not stale2["ok"] and stale2["exit_code"] == 2
    assert not schema.discover_libraries(lib_root) and not out_root.exists()


def test_missing_time_is_rejected_not_guessed(tmp_path):
    folder = tmp_path / "source" / "缺时间"
    folder.mkdir(parents=True)
    data = {"metadata": {"chat": "缺时间群", "chat_username": "bad_time@chatroom", "chat_type": "group",
                         "message_count": 1, "range_start_inclusive": "2026-12-18T09:00:00+08:00",
                         "range_end_exclusive": "2026-12-18T09:10:00+08:00"},
            "messages": [{"id": 1, "chat_username": "bad_time@chatroom", "server_id": "1",
                          "type": "文本", "sender": "甲", "content": "没有时间"}]}
    (folder / "聊天记录.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    scan = first_export.scan_source(tmp_path / "source")
    assert scan["chats"] == []
    assert scan["skipped"][0]["error_code"] == "invalid_message"
    preview = run(["first-export", "--root", str(tmp_path / "libraries"),
                   "--input", str(tmp_path / "source"), "--output", str(tmp_path / "exports"), "--preview"])
    assert not preview["ok"] and preview["result"]["error_code"] == "input_not_found"
    assert not (tmp_path / "exports").exists()


def test_missing_media_preview_and_retry_media(tmp_path):
    source_missing = tmp_path / "source_missing"
    ops.create_synthetic_demo(source_missing, with_media=False)
    source_full = tmp_path / "source_full"
    ops.create_synthetic_demo(source_full, with_media=True)
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source_missing),
                  "--output", str(out_root), "--preview"])
    media = preview["chats"][0]["media"]["summary"]["by_kind"]
    assert media["voice"]["missing"] == 1 and media["file"]["missing"] == 1
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source_missing),
                  "--output", str(out_root), "--apply", "--preview-id", preview["preview_id"]])
    lib_id = applied["library_id"]
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert status["chats"][0]["message_count"] == 6
    # 补录媒体：只补媒体，不新增消息。
    rp = ok(["retry-media", "--root", str(lib_root), "--library", lib_id,
             "--input", str(source_full), "--preview"])
    assert rp["counts"]["recoverable"] == 2
    ra = ok(["retry-media", "--root", str(lib_root), "--library", lib_id,
             "--input", str(source_full), "--apply", "--preview-id", rp["preview_id"]])
    assert ra["counts"]["recovered"] == 2
    status2 = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert status2["chats"][0]["message_count"] == 6


def test_manual_export_is_partial_and_never_guesses(tmp_path):
    out_root = tmp_path / "exports"
    state = tmp_path / "state"
    text = "第一行内容\n\n第二行 <script>alert(1)</script> & 符号\n"
    text_file = tmp_path / "manual.txt"
    text_file.write_text(text, encoding="utf-8")
    preview = ok(["manual-export", "--text-file", str(text_file), "--chat", "手动选段",
                  "--output", str(out_root), "--state-dir", str(state), "--preview"])
    assert preview["partial_record"] is True and preview["incremental"] is False
    assert preview["message_count"] == 2
    assert preview["missing"] == {"time_unknown": 2, "sender_unknown": 2,
                                  "media_not_included": True, "reliable_message_id": False}
    assert not Path(preview["output_dir"]).exists()
    # 预览后修改文字 → 旧 preview 失效，不写文件。
    text_file.write_text("改过的内容\n", encoding="utf-8")
    stale = run(["manual-export", "--text-file", str(text_file), "--chat", "手动选段",
                 "--output", str(out_root), "--state-dir", str(state),
                 "--apply", "--preview-id", preview["preview_id"]])
    assert not stale["ok"] and stale["exit_code"] == 2
    assert not out_root.exists()
    # 重新预览并确认。
    text_file.write_text(text, encoding="utf-8")
    preview2 = ok(["manual-export", "--text-file", str(text_file), "--chat", "手动选段",
                   "--output", str(out_root), "--state-dir", str(state), "--preview"])
    applied = ok(["manual-export", "--text-file", str(text_file), "--chat", "手动选段",
                  "--output", str(out_root), "--state-dir", str(state),
                  "--apply", "--preview-id", preview2["preview_id"]])
    assert applied["status"] == "complete" and applied["partial_record"] is True
    folder = Path(applied["output_dir"]) / applied["exports"][0]["folder"]
    report = json.loads((folder / "验证报告.json").read_text(encoding="utf-8"))
    assert report["status"] == "passed" and report["completeness"] == "partial"
    assert report["unresolved_sender_count"] == 2
    data = json.loads((folder / "聊天记录.json").read_text(encoding="utf-8"))
    assert all(m["time"] == "" and m.get("time_unknown") is True for m in data["messages"])
    assert all("server_id" not in m and "local_id" not in m for m in data["messages"])
    assert data["metadata"]["completeness"] == "partial" and data["metadata"]["manual_record"] is True
    html = (folder / "聊天记录.html").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html and "1970" not in html
    txt = (folder / "聊天记录.txt").read_text(encoding="utf-8")
    assert "部分记录" in txt and "时间未知" in txt and "未记录发言人" in txt
    overview = json.loads((Path(applied["output_dir"]) / "全部聊天.html").read_text(encoding="utf-8")
                          .split('<script id="overview-data" type="application/json">', 1)[1]
                          .split("</script>", 1)[0])
    assert overview["totals"]["chats"] == 1 and overview["chats"][0]["completeness"] == "partial"
    assert not (tmp_path / "libraries").exists()
    # 空内容与超长输入被拒绝。
    empty = tmp_path / "empty.txt"
    empty.write_text("\n \n", encoding="utf-8")
    assert not run(["manual-export", "--text-file", str(empty), "--chat", "空", "--output", str(out_root),
                    "--state-dir", str(state), "--preview"])["ok"]
    long_file = tmp_path / "long.txt"
    long_file.write_text("字" * (first_export.MAX_MANUAL_CHARS + 1), encoding="utf-8")
    over = run(["manual-export", "--text-file", str(long_file), "--chat", "超长", "--output", str(out_root),
                "--state-dir", str(state), "--preview"])
    assert not over["ok"] and over["result"]["error_code"] == "input_too_long"


def test_overview_failure_keeps_files_and_rebuild_only(tmp_path, monkeypatch):
    source = make_source(tmp_path / "source")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--preview"])

    def broken(*_args, **_kwargs):
        raise render_overview.OverviewError("模拟总览写入失败")

    monkeypatch.setattr(render_overview, "build_overview", broken)
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--apply", "--preview-id", preview["preview_id"]])
    assert applied["status"] == "partial"
    assert applied["validation"]["status"] == "passed"
    assert applied["overview"]["status"] == "failed"
    batch = Path(applied["output_dir"])
    export = applied["exports"][0]
    assert export["status"] == "complete"
    for path in export["files"].values():
        assert Path(path).is_file()
    assert not (batch / "全部聊天.html").exists()
    digest_before = hashlib.sha256(Path(export["files"]["json"]).read_bytes()).hexdigest()
    # 只重建总览：不重读来源（移走来源目录后仍成功）。
    monkeypatch.undo()
    source.rename(tmp_path / "source_moved_away")
    rebuilt = ok(["overview", "--dir", str(batch)])
    assert rebuilt["status"] == "complete" and rebuilt["chat_count"] == 1
    assert (batch / "全部聊天.html").is_file()
    assert hashlib.sha256(Path(export["files"]["json"]).read_bytes()).hexdigest() == digest_before


def test_manual_overview_failure_and_rebuild(tmp_path, monkeypatch):
    out_root = tmp_path / "exports"
    state = tmp_path / "state"
    text_file = tmp_path / "manual.txt"
    text_file.write_text("只有一行\n", encoding="utf-8")
    preview = ok(["manual-export", "--text-file", str(text_file), "--chat", "手动",
                  "--output", str(out_root), "--state-dir", str(state), "--preview"])
    monkeypatch.setattr(render_overview, "build_overview",
                        lambda *_a, **_k: (_ for _ in ()).throw(render_overview.OverviewError("模拟失败")))
    applied = ok(["manual-export", "--text-file", str(text_file), "--chat", "手动",
                  "--output", str(out_root), "--state-dir", str(state),
                  "--apply", "--preview-id", preview["preview_id"]])
    assert applied["status"] == "partial" and applied["overview"]["status"] == "failed"
    batch = Path(applied["output_dir"])
    assert (batch / applied["exports"][0]["folder"] / "验证报告.json").is_file()
    monkeypatch.undo()
    rebuilt = ok(["overview", "--dir", str(batch)])
    assert rebuilt["status"] == "complete" and rebuilt["chat_count"] == 1


def test_cancel_before_commit_writes_nothing(tmp_path):
    source = make_source(tmp_path / "source")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--preview"])
    cancel = threading.Event()
    cancel.set()
    result = run(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--apply", "--preview-id", preview["preview_id"]],
                 cancel_event=cancel)
    assert not result["ok"] and result["cancelled"] is True
    assert result["cancel_phase"] == "before_commit"
    assert not schema.discover_libraries(lib_root)
    assert not out_root.exists()


def test_cancel_after_commit_keeps_written_files(tmp_path, monkeypatch):
    source_root = tmp_path / "source"
    ops.create_synthetic_demo(source_root / "A", chat_name="甲群", username="group_a@chatroom")
    ops.create_synthetic_demo(source_root / "B", chat_name="乙群", username="group_b@chatroom")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--output", str(out_root), "--preview"])
    cancel = threading.Event()
    import archive
    original = archive.web.export_chat

    def export_then_cancel(*args, **kwargs):
        result = original(*args, **kwargs)
        cancel.set()
        return result

    monkeypatch.setattr(archive.web, "export_chat", export_then_cancel)
    result = run(["first-export", "--root", str(lib_root), "--input", str(source_root),
                  "--output", str(out_root), "--apply", "--preview-id", preview["preview_id"]],
                 cancel_event=cancel)
    assert result["cancelled"] is True and result["cancel_phase"] == "after_commit"
    assert result["committed"] is True
    detail = result["result"]
    assert detail["overview"]["status"] == "cancelled"
    assert len(detail["exports"]) == 2
    statuses = [item["status"] for item in detail["exports"]]
    assert statuses.count("complete") == 1 and statuses.count("cancelled") == 1
    batch = Path(detail["output_dir"])
    completed = [item for item in detail["exports"] if item["status"] == "complete"][0]
    assert (batch / completed["folder"] / "聊天记录.json").is_file()
    assert not (batch / "全部聊天.html").exists()
    # 已提交到资料库的消息保留。
    status = ok(["status", "--root", str(lib_root), "--library", detail["library_id"]])
    assert sum(chat["message_count"] for chat in status["chats"]) == 12


def test_no_reliable_ids_warn_and_never_auto_merge(tmp_path):
    source = make_source(tmp_path / "source")
    json_path = source / "聊天记录.json"
    data = json.loads(json_path.read_text(encoding="utf-8"))
    for message in data["messages"]:
        for key in ("server_id", "local_id", "source_database"):
            message.pop(key, None)
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    json_path.write_bytes(raw)
    report = {"status": "passed", "json_sha256": hashlib.sha256(raw).hexdigest(),
              "json_bytes": len(raw), "message_count": len(data["messages"])}
    (source / "验证报告.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    scan = first_export.scan_source(source)
    assert scan["chats"][0]["no_reliable_id_count"] == 6
    assert scan["chats"][0]["incremental"] is False
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--preview"])
    assert any(w.get("code") == "no_reliable_id" for w in preview["warnings"])
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--apply", "--preview-id", preview["preview_id"]])
    lib_id = applied["library_id"]
    # 改变 JSON 字节（同消息）触发逐条比较：无可靠标识时不合并，只新增并标疑似重复。
    raw2 = json.dumps(data, ensure_ascii=False, indent=4).encode("utf-8")
    json_path.write_bytes(raw2)
    report2 = {"status": "passed", "json_sha256": hashlib.sha256(raw2).hexdigest(),
               "json_bytes": len(raw2), "message_count": len(data["messages"])}
    (source / "验证报告.json").write_text(json.dumps(report2, ensure_ascii=False), encoding="utf-8")
    preview2 = ok(["first-export", "--root", str(lib_root), "--library", lib_id,
                   "--input", str(source), "--output", str(out_root), "--preview"])
    assert preview2["counts"]["new"] == 6
    assert preview2["counts"]["suspected_duplicates"] == 6
    assert preview2["counts"]["duplicate"] == 0
    ok(["first-export", "--root", str(lib_root), "--library", lib_id, "--input", str(source),
        "--output", str(out_root), "--apply", "--preview-id", preview2["preview_id"]])
    status = ok(["status", "--root", str(lib_root), "--library", lib_id])
    assert status["chats"][0]["message_count"] == 12


def test_old_format_library_requires_explicit_migration(tmp_path):
    source = make_source(tmp_path / "source")
    lib_root = tmp_path / "libraries"
    created = ok(["init", "--root", str(lib_root), "--alias", "旧格式库"])
    lib_id = created["library_id"]
    db_path = Path(created["library_dir"]) / "archive.sqlite3"
    import sqlite3
    con = sqlite3.connect(db_path)
    try:
        con.execute("UPDATE library SET format_version=2 WHERE id=1")
        con.execute("PRAGMA user_version=2")
        con.commit()
    finally:
        con.close()
    result = run(["first-export", "--root", str(lib_root), "--library", lib_id,
                  "--input", str(source), "--output", str(tmp_path / "exports"), "--preview"])
    assert not result["ok"] and result["result"]["error_code"] == "migration_required"
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT format_version FROM library WHERE id=1").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        con.close()
    assert not (tmp_path / "exports").exists()


def test_backup_and_restore_to_new_copy(tmp_path):
    source = make_source(tmp_path / "source")
    lib_root = tmp_path / "libraries"
    out_root = tmp_path / "exports"
    preview = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--preview"])
    applied = ok(["first-export", "--root", str(lib_root), "--input", str(source),
                  "--output", str(out_root), "--apply", "--preview-id", preview["preview_id"]])
    lib_id = applied["library_id"]
    before = ok(["status", "--root", str(lib_root), "--library", lib_id])
    backup = ok(["backup", "--root", str(lib_root), "--library", lib_id,
                 "--output", str(tmp_path / "backup")])
    assert backup["verified"] is True and backup["message_count"] == 6
    restored_root = tmp_path / "restored_root"
    restored = ok(["restore", "--root", str(restored_root), "--backup", str(tmp_path / "backup")])
    assert restored["status"] == "restored" and restored["message_count"] == 6
    after = ok(["status", "--root", str(restored_root), "--library", restored["library_id"]])
    assert after["chats"][0]["message_count"] == 6
    assert after["chats"][0]["name"] == before["chats"][0]["name"]
    assert ok(["verify", "--root", str(lib_root), "--library", lib_id])["status"] == "passed"
