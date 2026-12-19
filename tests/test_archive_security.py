"""v4.0 发布前修复与 v4.3 安全回归：页面图片摘要、恢复清单、失败审计。"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3

import pytest

import archive
import archive_schema as schema
from test_archive import (
    add_image, image_message, init_library, make_export, msg, page_of, payload_rows, png_bytes, run,
)


def _backup(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条"), msg(2, "第二条")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    code, backup = run(capsys, "backup", "--root", tmp_path / "libs", "--output", tmp_path / "backup")
    assert code == 0 and backup["verified"] is True
    return lib_dir, tmp_path / "backup"


def _copy_backup(tmp_path, name="bad"):
    bad = tmp_path / name
    shutil.copytree(tmp_path / "backup", bad)
    return bad


def test_page_healthy_checks_image_sha_not_only_size(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    a = make_export(tmp_path / "a", [item], images_requested=True)
    add_image(a, data, relative)
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and result["chats"][0]["page_status"] == "published"
    page = page_of(lib_dir)
    rows = payload_rows(page)
    page_image = page.parent / rows[0]["relative_path"]
    original = page_image.read_bytes()
    page_image.write_bytes(b"X" * len(original))
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and any(w.startswith("page_image_mismatch:") for w in verified["warnings"])
    # 同尺寸损坏不能再被当作健康网页复用
    code, again = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0 and again["chats"][0]["page_status"] == "published"
    assert again["chats"][0]["reused_page"] is False
    new_rows = payload_rows(page)
    assert new_rows[0]["relative_path"] != rows[0]["relative_path"]
    code, verified = run(capsys, "verify", "--root", tmp_path / "libs")
    assert code == 0 and not any(w.startswith("page_image_mismatch:") for w in verified["warnings"])


def test_store_object_rejects_same_size_corrupt_existing_object(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    data = png_bytes()
    item, relative = image_message(1, data)
    a = make_export(tmp_path / "a", [item], images_requested=True)
    add_image(a, data, relative)
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    digest = hashlib.sha256(data).hexdigest()
    target = lib_dir / "objects" / digest[:2] / f"{digest}.png"
    target.write_bytes(b"X" * len(data))
    with pytest.raises(RuntimeError):
        schema.store_object(lib_dir, data, digest, "png")


@pytest.mark.parametrize("field,value", [
    ("library_id", "../../evil"),
    ("library_id", "lib_deadbeef"),
    ("db_sha256", "not-a-sha"),
    ("db_bytes", "1"),
    ("objects", {"sha256": "0" * 64}),
    ("objects", [{"sha256": "../evil", "bytes": 1, "ext": "png"}]),
    ("objects", [{"sha256": "0" * 64, "bytes": 1, "ext": "exe"}]),
    ("objects", [{"sha256": "0" * 64, "bytes": "1", "ext": "png"}]),
])
def test_restore_rejects_malicious_manifest_fields(capsys, tmp_path, field, value):
    _lib_dir, backup = _backup(capsys, tmp_path)
    bad = _copy_backup(tmp_path)
    manifest_path = bad / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    root = tmp_path / "restored"
    code, result = run(capsys, "restore", "--backup", bad, "--root", root)
    assert code == 1 and result["error_code"] == "backup_invalid"
    assert not root.exists()
    assert not (tmp_path / "evil").exists()


def test_restore_rejects_oversized_manifest_and_symlink(capsys, tmp_path):
    _lib_dir, backup = _backup(capsys, tmp_path)
    bad = _copy_backup(tmp_path)
    (bad / "manifest.json").write_text("{" + " " * (archive.MAX_MANIFEST_BYTES + 10) + "}", encoding="utf-8")
    code, result = run(capsys, "restore", "--backup", bad, "--root", tmp_path / "restored")
    assert code == 1 and result["error_code"] == "backup_invalid"
    assert not (tmp_path / "restored").exists()
    try:
        link = tmp_path / "backup-link"
        os.symlink(backup, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建目录符号链接")
    code, result = run(capsys, "restore", "--backup", link, "--root", tmp_path / "restored")
    assert code == 1 and result["error_code"] == "backup_invalid"
    assert not (tmp_path / "restored").exists()


def test_restore_rejects_malicious_recovery_id_and_manifest(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    b = make_export(tmp_path / "b", [msg(2, "第二条")])
    code, second = run(capsys, "import", "--root", tmp_path / "libs", "--input", b, "--apply")
    assert code == 0 and second["recovery_id"]
    code, result = run(capsys, "restore", "--recovery", "../../evil", "--library", lib_dir,
                       "--root", tmp_path / "restored")
    assert code == 1 and result["error_code"] == "backup_invalid"
    assert not (tmp_path / "evil").exists() and not (tmp_path / "restored").exists()
    recovery = lib_dir / "recovery" / second["recovery_id"]
    manifest_path = recovery / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["library_id"] = "../../evil"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    code, result = run(capsys, "restore", "--recovery", second["recovery_id"], "--library", lib_dir,
                       "--root", tmp_path / "restored")
    assert code == 1 and result["error_code"] == "backup_invalid"
    assert not (tmp_path / "evil").exists() and not (tmp_path / "restored").exists()


def test_old_v40_backup_restores_and_migrates(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "旧格式消息")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    con = sqlite3.connect(lib_dir / "archive.sqlite3")
    for table in ("chat_tags", "tags", "chat_categories", "categories"):
        con.execute(f"DROP TABLE {table}")
    con.execute("UPDATE library SET format_version=1")
    con.execute("PRAGMA user_version=1")
    con.commit()
    con.close()
    code, backup = run(capsys, "backup", "--root", tmp_path / "libs", "--output", tmp_path / "old-backup")
    assert code == 0 and backup["verified"] is True
    manifest = json.loads((tmp_path / "old-backup" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format_version"] == 1
    code, restored = run(capsys, "restore", "--backup", tmp_path / "old-backup", "--root", tmp_path / "restored")
    assert code == 0 and restored["source_format_version"] == 1 and restored["format_version"] == 3
    restored_lib = Path(restored["library_dir"])
    con = schema.open_library(restored_lib)
    assert con.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0
    assert con.execute("SELECT format_version FROM library").fetchone()[0] == 3
    con.close()
    code, verified = run(capsys, "verify", "--root", tmp_path / "restored")
    assert code == 0 and verified["status"] == "passed"


def test_bind_parameter_failure_is_audited_before_account(capsys, tmp_path, monkeypatch):
    init_library(capsys, tmp_path)

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("参数校验失败时不应连接微信账号")

    monkeypatch.setattr(archive, "_open_account", fail_if_called)
    code, result = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", "读书会", "--from", "not-a-time")
    assert code == 1 and result["error_code"] == "invalid_arguments"
    code, status = run(capsys, "status", "--root", tmp_path / "libs")
    assert code == 0
    failed = [item for item in status["recent_runs"] if item["operation"] == "bind" and item["status"] == "failed"]
    assert failed and failed[0]["error_code"] == "invalid_arguments"


def test_bind_account_failure_is_audited(capsys, tmp_path, monkeypatch):
    init_library(capsys, tmp_path)

    def fail_account(*_args, **_kwargs):
        raise archive.ArchiveError("account_bind", "account_mismatch", "当前账号与资料库绑定的账号不一致", "换用正确账号")

    monkeypatch.setattr(archive, "_open_account", fail_account)
    code, result = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", "读书会", "--from", "all")
    assert code == 1 and result["error_code"] == "account_mismatch"
    code, status = run(capsys, "status", "--root", tmp_path / "libs")
    assert any(item["operation"] == "bind" and item["status"] == "failed" and item["error_code"] == "account_mismatch"
               for item in status["recent_runs"])


def test_backfill_and_retry_failures_are_audited(capsys, tmp_path, monkeypatch):
    lib_dir, _ = init_library(capsys, tmp_path)
    missing_image, _relative = image_message(2, png_bytes())
    a = make_export(tmp_path / "a", [msg(1, "第一条"), missing_image], images_requested=True)
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    code, result = run(capsys, "backfill", "--root", tmp_path / "libs", "--chat", "读书会",
                       "--start", "2026-12-01T00:00:00+08:00", "--end", "2026-12-02T00:00:00+08:00")
    assert code == 1 and result["error_code"] == "library_unbound"
    code, result = run(capsys, "retry-images", "--root", tmp_path / "libs", "--chat", "读书会")
    assert code == 1 and result["error_code"] == "library_unbound"
    code, status = run(capsys, "status", "--root", tmp_path / "libs")
    operations = {(item["operation"], item["status"], item["error_code"]) for item in status["recent_runs"]}
    assert ("backfill", "failed", "library_unbound") in operations
    assert ("retry-images", "failed", "library_unbound") in operations
    # 已绑定会话的账号失败也要进该会话的 recent_runs
    con = schema.open_library(lib_dir)
    con.execute("UPDATE library SET account_status='bound',account_username='wxid_owner',account_db_dir='x'")
    con.execute("UPDATE chats SET archive_start=1,continuous_until=2,images_enabled=1")
    con.commit()
    con.close()

    def fail_account(*_args, **_kwargs):
        raise archive.ArchiveError("account_bind", "account_mismatch", "当前账号与资料库绑定的账号不一致", "换用正确账号")

    monkeypatch.setattr(archive, "_open_account", fail_account)
    code, result = run(capsys, "backfill", "--root", tmp_path / "libs", "--chat", "读书会",
                       "--start", "2026-12-01T00:00:00+08:00", "--end", "2026-12-02T00:00:00+08:00")
    assert code == 1 and result["error_code"] == "account_mismatch"
    code, result = run(capsys, "retry-images", "--root", tmp_path / "libs", "--chat", "读书会")
    assert code == 1 and result["error_code"] == "account_mismatch"
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", "读书会")
    assert any(item["operation"] == "backfill" and item["status"] == "failed" for item in status["recent_runs"])
    assert any(item["operation"] == "retry-images" and item["status"] == "failed" for item in status["recent_runs"])


def test_bind_already_bound_failure_is_audited_for_chat(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    code, _ = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 0
    con = schema.open_library(lib_dir)
    con.execute("UPDATE chats SET archive_start=1,continuous_until=2")
    con.commit()
    con.close()
    code, result = run(capsys, "bind", "--root", tmp_path / "libs", "--chat", "读书会", "--from", "all")
    assert code == 1 and result["error_code"] == "already_bound"
    code, status = run(capsys, "status", "--root", tmp_path / "libs", "--chat", "读书会")
    assert any(item["operation"] == "bind" and item["status"] == "failed" and item["error_code"] == "already_bound"
               for item in status["recent_runs"])


def test_library_busy_is_failed_status_with_exit_two(capsys, tmp_path):
    lib_dir, _ = init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条")])
    with schema.LibraryLock(lib_dir):
        code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--apply")
    assert code == 2 and result["status"] == "failed" and result["error_code"] == "library_busy"


def test_report_message_count_mismatch_is_rejected(capsys, tmp_path):
    init_library(capsys, tmp_path)
    a = make_export(tmp_path / "a", [msg(1, "第一条"), msg(2, "第二条")])
    report_path = a / "验证报告.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report["message_count"] = 3
    report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    code, result = run(capsys, "import", "--root", tmp_path / "libs", "--input", a, "--preview")
    assert code == 1 and result["error_code"] == "report_mismatch"
