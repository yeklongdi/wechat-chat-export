"""全部输入来自临时目录、合成配置或假读取模块。"""
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

import export_wechat as target


@pytest.fixture
def reader(tmp_path, monkeypatch):
    tool = target.load_key_tool()
    documents = tmp_path / "迁移文档"
    config = tmp_path / "Tencent" / "xwechat" / "config"
    config.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(tmp_path))

    def shell_path(hwnd, csidl, token, flags, buf):
        assert (hwnd, csidl, token, flags) == (0, 5, 0, 0)
        buf.value = str(documents)
        return 0

    shell = SimpleNamespace(SHGetFolderPathW=shell_path)
    monkeypatch.setattr(tool.ctypes, "windll", SimpleNamespace(shell32=shell), raising=False)
    monkeypatch.setattr(target, "load_key_tool", lambda: tool)
    monkeypatch.setattr(target, "detect_wechat_version", lambda: "4.2.1.11")
    monkeypatch.setattr(tool, "_scan_memory_raw_key", lambda *_: pytest.fail("不允许读取真实进程"))
    return tool, documents, config


def storage(root, name, timestamp=0):
    directory = root / "xwechat_files" / name / "db_storage"
    (directory / "message").mkdir(parents=True)
    if timestamp:
        path = directory / "message" / "message_0.db"
        path.touch()
        os.utime(path, (timestamp, timestamp))
    return directory


def test_documents_custom_root_wal_sort_and_fallback(reader, tmp_path, monkeypatch):
    tool, docs, config = reader
    assert tool._get_windows_documents_dir() == str(docs)
    assert tool.auto_detect_db_dir() is None
    (config / "a.ini").write_text(" \tMYdocument: \n", encoding="utf-8-sig")
    first = storage(docs, "first", 100)
    assert tool.auto_detect_db_dir() == str(first.resolve())
    custom = tmp_path / "自定义"
    second = storage(custom, "second", 200)
    empty = storage(custom, "empty")
    (config / "b.ini").write_text(str(custom), encoding="gbk")
    (config / "c.ini").write_text(str(custom), encoding="utf-8")
    wal = first / "message" / "message_0.db-wal"
    wal.touch()
    os.utime(wal, (300, 300))
    (empty / "ignore.db-shm").touch()
    assert tool.find_db_dir_candidates() == [
        {"account_dir": p.parent.name, "db_dir": str(p.resolve()), "last_active_ts": ts}
        for p, ts in [(first, 300.0), (second, 200.0), (empty, 0.0)]
    ]
    assert tool.auto_detect_db_dir() == str(first.resolve())
    monkeypatch.setenv("APPDATA", str(tmp_path / "no-config"))
    assert tool.auto_detect_db_dir() == str(first.resolve())
    monkeypatch.setattr(tool.ctypes.windll.shell32, "SHGetFolderPathW", lambda *_: 1)
    assert tool._get_windows_documents_dir() == str(Path.home() / "Documents")


def test_account_selection_before_scan_and_explicit_override(reader, tmp_path, capsys):
    tool, docs, config = reader
    first = storage(docs, "old", 100)
    custom = tmp_path / "custom"
    new = storage(custom, "recent", 200)
    empty = storage(docs, "empty")
    (config / "dir.ini").write_text(str(custom), encoding="utf-8")
    assert target.main(["--list-chats", "--output-root", str(tmp_path)]) == 2
    result = json.loads(capsys.readouterr().err)
    assert (result["status"], result["stage"]) == ("needs_account_selection", "account_select")
    assert "多个账号" in result["reason"]
    assert result["hint"] and result["error_code"] == "multiple_accounts"
    assert result["wechat_version"] == "4.2.1.11"
    assert result["candidates"] == [
        {"account_dir": path.parent.name, "db_dir": str(path.resolve()),
         "last_active": datetime.fromtimestamp(ts, target.SHANGHAI).isoformat() if ts else ""}
        for path, ts in [(new, 200), (first, 100), (empty, 0)]
    ]
    assert target.LocalAccount(first).root == first.resolve()


@pytest.mark.parametrize("scenario,stage,code", [
    ("arguments", "arg_validate", "invalid_arguments"),
    ("missing", "db_locate", "db_dir_not_found"),
    ("no_messages", "db_locate", "message_db_not_found"),
    ("empty_scan", "key_scan", "no_verified_db_key"),
    ("scan_error", "key_scan", "no_verified_db_key"),
    ("sqlite", "db_decrypt", "sqlite_check_failed"),
])
def test_failure_is_one_safe_json(reader, tmp_path, monkeypatch, capsys, scenario, stage, code):
    tool, docs, _ = reader
    args = ["--list-chats", "--output-root", str(tmp_path)]
    if scenario == "arguments":
        args += ["--chat", "SECRET_BODY"]
    elif scenario != "missing":
        storage(docs, "SECRET_ACCOUNT", 0 if scenario == "no_messages" else 200)

    def fake_scan(*_):
        if scenario == "scan_error":
            raise RuntimeError("SECRET_BODY")
        if scenario == "sqlite":
            return {"00" * 16: "01" * 32}
        return {}

    monkeypatch.setattr(tool, "_scan_memory_raw_key", fake_scan)
    if scenario == "sqlite":
        (docs / "xwechat_files" / "SECRET_ACCOUNT" / "db_storage" / "message" / "message_0.db").write_bytes(bytes(4096))
        monkeypatch.setattr(target, "read_snapshot", lambda _: bytes(4096))
        monkeypatch.setattr(target, "decrypt_snapshot", lambda *_: b"not sqlite")
    assert target.main(args) == 1
    captured = capsys.readouterr()
    assert not captured.out and "SECRET" not in captured.err
    error = json.loads(captured.err)
    assert (error["status"], error["stage"], error["error_code"]) == ("failed", stage, code)
    assert error["wechat_version"] == "4.2.1.11" and error["reason"] and error["hint"]


@pytest.mark.parametrize("err", [OSError, RuntimeError, ValueError, sqlite3.DatabaseError, target.ChatSelectionError])
def test_main_fallback_and_chat_selection(reader, tmp_path, monkeypatch, capsys, err):
    def fail(*_):
        if err is target.ChatSelectionError:
            raise err("测试", [{"name": "群", "type": "group", "username": "g@chatroom"}])
        raise err("SECRET_BODY")

    monkeypatch.setattr(target, "export", fail)
    code = target.main(["--output-root", str(tmp_path)])
    raw = capsys.readouterr().err
    assert "SECRET_BODY" not in raw
    error = json.loads(raw)
    assert error["wechat_version"] == "4.2.1.11"
    if err is target.ChatSelectionError:
        assert (code, error["status"], error["stage"]) == (2, "needs_selection", "chat_select")
        assert error["query"] == "测试" and error["candidates"][0]["name"] == "群"
    else:
        assert code == 1 and error["status"] == "failed"
        assert all(error[key] for key in ("stage", "error_code", "reason", "hint"))


@pytest.mark.parametrize("failure,stage,code", [
    ("private_output_folder", "output_write", "output_permission_failed"),
    ("validate_exports", "output_validate", "validation_failed"),
])
def test_output_stage_errors(tmp_path, monkeypatch, failure, stage, code):
    def fail(*_):
        raise ValueError("SECRET_BODY")

    monkeypatch.setattr(target, failure, fail)
    with pytest.raises(target.ExportError) as exc:
        target.save_chat({"name": "测试", "type": "private", "username": "a"}, [], [], 1, 2, tmp_path, False)
    assert (exc.value.stage, exc.value.error_code) == (stage, code)
    assert "SECRET_BODY" not in str(exc.value)
    if stage == "output_write":
        assert not list(tmp_path.rglob("聊天记录.*"))


def test_registry_version_and_missing_version(monkeypatch, tmp_path):
    from contextlib import nullcontext

    monkeypatch.setattr(sys, "platform", "win32")
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(tmp_path))
    seen = []

    def open_key(root, name):
        seen.append(name)
        if "WOW6432Node" in name:
            raise OSError
        return nullcontext(name)

    fake = SimpleNamespace(HKEY_LOCAL_MACHINE=1, OpenKey=open_key, QueryValueEx=lambda *_: ("4.2.1.11", 1))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    assert target.detect_wechat_version() == "4.2.1.11"
    assert len(seen) == 2
    fake.QueryValueEx = lambda *_: ("SECRET_BODY", 1)
    assert target.detect_wechat_version() is None

    exe = tmp_path / "Tencent" / "Weixin" / "Weixin.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    monkeypatch.setattr(target, "_file_version", lambda path: "4.2.1.11" if path == exe else None)
    assert target.detect_wechat_version() == "4.2.1.11"
