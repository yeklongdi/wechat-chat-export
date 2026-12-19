"""v5.1 桌面客户端与共用操作层测试。

全部使用 ``tmp_path`` 合成数据（archive_ops.create_synthetic_demo），不读取真实微信
或个人资料。UI 渲染测试在无显示环境自动跳过；操作层、任务队列、取消语义、
错误分类、桌面与 CLI 计数一致性、中文长路径始终执行。
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import threading
import time
import types
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import archive
import archive_ops as ops
import archive_schema as schema
import desktop_app


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def run_cli(*args):
    """走 archive.main 的 CLI 路径，返回 (退出码, JSON)。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = archive.main([str(item) for item in args])
    text = out.getvalue().strip() or err.getvalue().strip()
    return code, json.loads(text)


def make_library(root, alias="测试库"):
    env = ops.run_command(["init", "--root", str(root), "--alias", alias])
    assert env["ok"], env
    return {"root": Path(root), "library": env["result"]["library_id"],
            "dir": Path(env["result"]["library_dir"])}


def preview_and_apply(lib, folder, *, extra=()):
    root, library = str(lib["root"]), lib["library"]
    preview = ops.run_command(["import", "--root", root, "--library", library,
                               "--input", str(folder), "--preview", *extra])
    assert preview["ok"] and preview["status"] == "preview", preview
    applied = ops.run_command(["import", "--root", root, "--library", library,
                               "--input", str(folder), "--apply",
                               "--preview-id", preview["result"]["preview_id"], *extra])
    assert applied["ok"] and applied["status"] == "complete", applied
    return preview, applied


def stats_overview(lib):
    env = ops.run_command(["stats", "--root", str(lib["root"]), "--library", lib["library"]])
    assert env["ok"], env
    return env["result"]["overview"]


@pytest.fixture
def demo(tmp_path):
    missing = tmp_path / "合成导出-缺媒体"
    pack = tmp_path / "合成导出-补录包"
    ops.create_synthetic_demo(missing, with_media=False)
    ops.create_synthetic_demo(pack, with_media=True)
    return {"missing": missing, "pack": pack}


@pytest.fixture
def lib(tmp_path):
    return make_library(tmp_path / "资料库根目录")


# ---------------------------------------------------------------------------
# 1. 空库引导 / 创建 / 概览
# ---------------------------------------------------------------------------

def test_empty_library_onboarding_state(tmp_path):
    root = tmp_path / "尚未建立的根目录"
    state = desktop_app.onboarding_state(root)
    assert state["has_library"] is False
    assert state["library_count"] == 0 and state["libraries"] == []
    assert len(state["steps"]) >= 3
    assert "聊天记录.json" in state["supported"]
    assert "明文" in state["privacy"]
    assert "隐私" in desktop_app.help_text() and "明文" in desktop_app.help_text()

    listing = ops.run_command(["list", "--root", str(root)])
    assert listing["ok"] and listing["result"]["libraries"] == []
    missing = ops.run_command(["status", "--root", str(root)])
    assert missing["ok"] is False
    assert missing["error_code"] == "library_not_found"
    assert missing["error_category"] == "library"
    assert missing["error_label"]
    assert missing["error"]["hint"]
    assert "未找到" in missing["message"] or "资料库" in missing["message"]


def test_create_library_and_empty_overview(tmp_path):
    lib = make_library(tmp_path / "资料库根目录", alias="空库测试")
    assert (lib["dir"] / "archive.sqlite3").is_file()
    listing = ops.run_command(["list", "--root", str(lib["root"])])
    assert listing["ok"] and len(listing["result"]["libraries"]) == 1
    assert listing["result"]["libraries"][0]["alias"] == "空库测试"
    overview = stats_overview(lib)
    assert overview["chat_count"] == 0 and overview["message_count"] == 0
    checkup = ops.run_command(["checkup", "--root", str(lib["root"]), "--library", lib["library"]])
    assert checkup["result"]["summary"]["errors"] == 0
    # 两个库且未指定 --library：明确要求选择，而不是猜
    make_library(tmp_path / "资料库根目录", alias="第二个库")
    ambiguous = ops.run_command(["status", "--root", str(lib["root"])])
    assert ambiguous["ok"] is False and ambiguous["exit_code"] == 2
    assert ambiguous["error_code"] == "needs_library_selection"
    assert ambiguous["error_category"] == "library"
    assert ambiguous["error"].get("candidates")


# ---------------------------------------------------------------------------
# 2. 导入预览 / 应用 / 重导幂等 / 预览过期
# ---------------------------------------------------------------------------

def test_import_preview_apply_reimport_idempotent(lib, demo):
    root, library = str(lib["root"]), lib["library"]
    original = (demo["missing"] / "聊天记录.json").read_bytes()
    preview = ops.run_command(["import", "--root", root, "--library", library,
                               "--input", str(demo["missing"]), "--preview"])
    assert preview["ok"] and preview["status"] == "preview"
    result = preview["result"]
    assert result["preview_id"].startswith("preview_")
    chat = result["chats"][0]
    assert chat["new_chat"] is True and chat["counts"]["new"] == 6
    assert chat["media"]["summary"]["by_kind"]["voice"]["missing"] == 1
    assert chat["media"]["summary"]["by_kind"]["file"]["missing"] == 1
    assert any(item.get("code") == "source_missing" for item in result["warnings"])
    # 预览不写消息
    assert stats_overview(lib)["message_count"] == 0
    assert (demo["missing"] / "聊天记录.json").read_bytes() == original

    applied = ops.run_command(["import", "--root", root, "--library", library,
                               "--input", str(demo["missing"]), "--apply",
                               "--preview-id", result["preview_id"]])
    assert applied["ok"] and applied["status"] == "complete"
    assert applied["result"]["counts"]["new"] == 6
    assert applied["result"]["chats"][0]["page_status"] == "published"
    assert applied["result"]["media"]["counts"]["missing"] == 2
    assert applied["result"]["search_index"]["status"] == "ok"
    assert stats_overview(lib)["message_count"] == 6
    assert (demo["missing"] / "聊天记录.json").read_bytes() == original

    # 同一输入再次导入：不重复入库、不重写健康网页
    again = ops.run_command(["import", "--root", root, "--library", library,
                             "--input", str(demo["missing"]), "--apply"])
    assert again["ok"] and again["status"] == "complete"
    assert again["result"]["counts"]["new"] == 0
    assert again["result"]["chats"][0]["sources_reused"] == 1
    assert again["result"]["chats"][0]["message_count"] == 6
    assert stats_overview(lib)["message_count"] == 6

    preview_again = ops.run_command(["import", "--root", root, "--library", library,
                                     "--input", str(demo["missing"]), "--preview"])
    assert preview_again["result"]["chats"][0]["counts"]["new"] == 0
    assert preview_again["result"]["chats"][0]["sources_reused"] == 1


def test_preview_stale_after_input_or_library_change(lib, demo, tmp_path):
    root, library = str(lib["root"]), lib["library"]
    other = tmp_path / "另一个导出"
    third = tmp_path / "第三份导出"
    ops.create_synthetic_demo(other, chat_name="另一个群", username="other@chatroom")
    ops.create_synthetic_demo(third, chat_name="第三群", username="third@chatroom")

    preview = ops.run_command(["import", "--root", root, "--library", library,
                               "--input", str(demo["missing"]), "--preview"])
    old_id = preview["result"]["preview_id"]
    # 输入变化：拿旧 preview_id 应用另一份输入 → 必须重新预览，且不写入
    stale = ops.run_command(["import", "--root", root, "--library", library,
                             "--input", str(other), "--apply", "--preview-id", old_id])
    assert stale["ok"] is False and stale["status"] == "needs_preview"
    assert stale["exit_code"] == 2 and stale["error_category"] == "stale_preview"
    assert stats_overview(lib)["message_count"] == 0

    preview_and_apply(lib, other)
    # 资料库变化：预览后库被另一个导入改变 → 旧 preview_id 失效
    preview2 = ops.run_command(["import", "--root", root, "--library", library,
                                "--input", str(demo["missing"]), "--preview"])
    old_id2 = preview2["result"]["preview_id"]
    preview_and_apply(lib, third)
    stale2 = ops.run_command(["import", "--root", root, "--library", library,
                              "--input", str(demo["missing"]), "--apply", "--preview-id", old_id2])
    assert stale2["ok"] is False and stale2["error_category"] == "stale_preview"
    assert stats_overview(lib)["message_count"] == 12  # 6 + 6，未写入 demo

    # 重新预览后可以应用
    preview3 = ops.run_command(["import", "--root", root, "--library", library,
                                "--input", str(demo["missing"]), "--preview"])
    applied = ops.run_command(["import", "--root", root, "--library", library,
                               "--input", str(demo["missing"]), "--apply",
                               "--preview-id", preview3["result"]["preview_id"]])
    assert applied["ok"] and applied["status"] == "complete"
    assert stats_overview(lib)["message_count"] == 18


# ---------------------------------------------------------------------------
# 3. 媒体缺失说明 / 补录
# ---------------------------------------------------------------------------

def test_missing_media_explained_and_backfilled(lib, demo):
    root, library = str(lib["root"]), lib["library"]
    preview, applied = preview_and_apply(lib, demo["missing"])
    assert applied["result"]["media"]["counts"]["missing"] == 2
    media = ops.list_media(lib["root"], library)
    assert media["ok"] and media["total"] == 2
    assert {item["archive_status"] for item in media["items"]} == {"missing"}
    assert all(item["reason"] for item in media["items"])
    assert all(item["focus"] for item in media["items"])

    # 用仍然缺文件的目录补录：没有可恢复项
    noop = ops.run_command(["retry-media", "--root", root, "--library", library,
                            "--input", str(demo["missing"]), "--preview"])
    assert noop["ok"] and noop["result"]["counts"]["recoverable"] == 0
    assert noop["result"]["counts"]["unchanged"] == 2
    assert noop["result"]["counts"]["still_missing"] == 0

    # 用带媒体文件的补录包：只补媒体，不新增消息、不改名称
    retry_preview = ops.run_command(["retry-media", "--root", root, "--library", library,
                                     "--input", str(demo["pack"]), "--preview"])
    assert retry_preview["ok"] and retry_preview["status"] == "preview"
    assert retry_preview["result"]["counts"]["recoverable"] == 2
    retry_apply = ops.run_command(["retry-media", "--root", root, "--library", library,
                                   "--input", str(demo["pack"]), "--apply",
                                   "--preview-id", retry_preview["result"]["preview_id"]])
    assert retry_apply["ok"] and retry_apply["status"] == "complete"
    assert retry_apply["result"]["counts"]["recovered"] == 2
    assert retry_apply["result"]["counts"]["still_missing"] == 0

    media = ops.list_media(lib["root"], library)
    assert {item["archive_status"] for item in media["items"]} == {"saved"}
    voice = next(item for item in media["items"] if item["kind"] == "voice")
    assert voice["playback_status"] == "playable"
    overview = stats_overview(lib)
    assert overview["message_count"] == 6
    assert overview["media_saved"] == 2 and overview["media_missing"] == 0
    assert overview["chat_count"] == 1
    chat = ops.run_command(["list", "--root", root, "--library", library])["result"]["chats"][0]
    assert chat["name"] == "合成演示群"


# ---------------------------------------------------------------------------
# 4. 搜索与阅读器定位
# ---------------------------------------------------------------------------

def test_search_and_reader_locate(lib, demo):
    preview_and_apply(lib, demo["pack"])
    root, library = str(lib["root"]), lib["library"]
    found = ops.run_command(["search", "--root", root, "--library", library, "--query", "合同"])
    assert found["ok"] and found["result"]["total"] == 1
    hit = found["result"]["results"][0]
    assert hit["focus"] == "9102"
    assert hit["chat_id"].startswith("chat_")
    assert "合同" in hit["snippet"]
    assert found["result"]["mode"] in {"fts5-trigram", "like"}

    reader = desktop_app.ReaderService(open_browser=False)
    try:
        url = reader.chat_url(lib["dir"], hit["chat_id"], focus=hit["focus"])
        assert "focus=9102" in url and "token=" in url
        with urllib.request.urlopen(url, timeout=8) as response:
            body = response.read().decode("utf-8", "replace")
        assert response.status == 200
        assert "合成演示群" in body and "合同" in body
        # 阅读器搜索接口返回同样的焦点，供「定位原消息」使用
        token = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["token"][0]
        api = f"http://127.0.0.1:{urllib.parse.urlparse(url).port}/api/search?" + urllib.parse.urlencode(
            {"token": token, "q": "合同"})
        with urllib.request.urlopen(api, timeout=8) as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["total"] == 1 and payload["results"][0]["focus"] == "9102"
        state_file = lib["dir"] / "reader.state"
        assert state_file.is_file()
    finally:
        reader.stop_all()
    assert not (lib["dir"] / "reader.state").exists()


# ---------------------------------------------------------------------------
# 5. 备份 / 恢复
# ---------------------------------------------------------------------------

def test_backup_restore_and_restored_search(lib, demo, tmp_path):
    root, library = str(lib["root"]), lib["library"]
    preview_and_apply(lib, demo["pack"])
    backup_dir = tmp_path / "独立备份-中文"
    backup = ops.run_command(["backup", "--root", root, "--library", library,
                              "--output", str(backup_dir)])
    assert backup["ok"] and backup["status"] == "complete"
    result = backup["result"]
    assert result["verified"] is True
    assert (result["message_count"], result["chat_count"], result["asset_count"],
            result["media_object_count"]) == (6, 1, 1, 2)
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "verified" and manifest["message_count"] == 6

    # 非空目录 / 覆盖已有库：明确拒绝
    conflict = ops.run_command(["backup", "--root", root, "--library", library,
                                "--output", str(backup_dir)])
    assert conflict["ok"] is False and conflict["error_code"] == "output_exists"
    assert conflict["error_category"] == "conflict"
    same = ops.run_command(["restore", "--backup", str(backup_dir), "--root", root])
    assert same["ok"] is False and same["error_code"] == "destination_exists"
    assert same["error_category"] == "conflict"

    new_root = tmp_path / "恢复后的根目录"
    restored = ops.run_command(["restore", "--backup", str(backup_dir), "--root", str(new_root)])
    assert restored["ok"] and restored["status"] == "restored"
    assert restored["result"]["verified"] is True
    assert restored["result"]["message_count"] == 6
    assert restored["result"]["pages"][0]["page_status"] == "published"
    new_lib = {"root": new_root, "library": restored["result"]["library_id"],
               "dir": Path(restored["result"]["library_dir"])}
    assert new_lib["dir"].is_dir()
    overview = stats_overview(new_lib)
    assert overview["message_count"] == 6 and overview["media_saved"] == 2
    found = ops.run_command(["search", "--root", str(new_root), "--library", new_lib["library"],
                             "--query", "合同"])
    assert found["ok"] and found["result"]["total"] == 1
    media = ops.list_media(new_root, new_lib["library"])
    assert media["ok"] and {item["archive_status"] for item in media["items"]} == {"saved"}
    checkup = ops.run_command(["checkup", "--root", str(new_root), "--library", new_lib["library"]])
    assert checkup["result"]["summary"]["errors"] == 0
    # 原库未被改动
    assert stats_overview(lib)["message_count"] == 6
    assert (lib["dir"] / "archive.sqlite3").is_file()


# ---------------------------------------------------------------------------
# 6. 取消语义（提交前 / 提交后）与重试
# ---------------------------------------------------------------------------

def test_cancel_before_commit_writes_nothing(lib, demo):
    root, library = str(lib["root"]), lib["library"]
    event = threading.Event()
    event.set()
    env = ops.run_command(["import", "--root", root, "--library", library,
                           "--input", str(demo["missing"]), "--apply"], cancel_event=event)
    assert env["ok"] is False and env["cancelled"] is True
    assert env["cancel_phase"] == "before_commit"
    assert env["committed"] is False
    assert env["error_code"] == "cancelled" and env["error_category"] == "cancelled"
    assert env["exit_code"] == 1
    assert "未写入" in env["message"]
    assert stats_overview(lib)["message_count"] == 0
    assert not (lib["dir"] / "search.sqlite3").exists()


def test_cancel_after_commit_stops_derivatives_then_repair(lib, demo):
    root, library = str(lib["root"]), lib["library"]
    event = threading.Event()
    stages = []

    def progress(value, detail=None):
        if isinstance(detail, dict):
            stages.append(detail.get("stage"))
            if detail.get("stage") == "import_committed":
                event.set()

    env = ops.run_command(["import", "--root", root, "--library", library,
                           "--input", str(demo["pack"]), "--apply"],
                          cancel_event=event, progress=progress)
    assert "import_committed" in stages
    assert env["cancelled"] is True and env["cancel_phase"] == "after_commit"
    assert env["committed"] is True and env["ok"] is True
    assert env["status"] == "partial"
    assert env["search_sync"] == "skipped_cancelled"
    assert env["result"]["search_index"]["status"] == "skipped"
    chat = env["result"]["chats"][0]
    assert chat["page_status"] == "pending"
    # 已提交的数据保留；派生（网页/索引）停止
    assert stats_overview(lib)["message_count"] == 6
    assert not (lib["dir"] / "search.sqlite3").exists()
    con = sqlite3.connect(lib["dir"] / "archive.sqlite3")
    try:
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 6
        run = con.execute(
            "SELECT page_status FROM runs WHERE operation='import' ORDER BY id DESC LIMIT 1").fetchone()
        assert run is not None and run[0] == "pending"
        pub = con.execute("SELECT status FROM publications").fetchone()
        assert pub is None or pub[0] == "pending"
    finally:
        con.close()

    # 重试派生：重建网页与索引后恢复完整
    repair = ops.run_command(["repair", "--root", root, "--library", library,
                              "--pages", "--search-index", "--apply"])
    assert repair["ok"] and repair["status"] == "complete"
    assert repair["result"]["counts"]["pages_rebuilt"] == 1
    assert repair["result"]["counts"]["search_rebuilt"] == 1
    status = ops.run_command(["status", "--root", root, "--library", library,
                              "--chat", chat["chat_id"]])
    assert status["result"]["page_status"] == "published"
    found = ops.run_command(["search", "--root", root, "--library", library, "--query", "合同"])
    assert found["ok"] and found["result"]["total"] == 1


# ---------------------------------------------------------------------------
# 7. 错误分类 / 桌面与 CLI 一致
# ---------------------------------------------------------------------------

def test_error_classification_matches_cli(lib, demo, tmp_path):
    root, library = str(lib["root"]), lib["library"]
    missing_input = tmp_path / "不存在的输入"
    env = ops.run_command(["import", "--root", root, "--library", library,
                           "--input", str(missing_input), "--preview"])
    assert env["ok"] is False and env["exit_code"] == 1
    assert env["error_code"] == "input_not_found" and env["error_category"] == "input"
    assert env["error_label"] == "输入有误" and env["error"]["hint"]
    code, payload = run_cli("import", "--root", root, "--library", library,
                            "--input", missing_input, "--preview")
    assert code == 1 and payload["error_code"] == env["error_code"]
    assert payload["reason"] == env["error"]["reason"]

    bad_args = ops.run_command(["import", "--root", root, "--library", library,
                                "--input", str(demo["missing"])])
    assert bad_args["ok"] is False and bad_args["error_code"] == "invalid_arguments"
    assert bad_args["error_category"] == "input"

    # 同库写锁被占用 → library_busy，可重试
    with schema.LibraryLock(lib["dir"]):
        busy = ops.run_command(["rebuild-page", "--root", root, "--library", library])
        assert busy["ok"] is False and busy["exit_code"] == 2
        assert busy["error_code"] == "library_busy" and busy["error_category"] == "busy"
        assert busy["retryable"] is True
        code, payload = run_cli("rebuild-page", "--root", root, "--library", library)
        assert code == 2 and payload["error_code"] == "library_busy"

    # 取消 / 预览过期分类
    assert ops.classify_error("cancelled")["category"] == "cancelled"
    assert ops.classify_error("needs_preview", status="needs_preview")["category"] == "stale_preview"
    assert ops.classify_error("disk_space")["category"] == "space"
    assert ops.classify_error("library_corrupt")["category"] == "library"
    assert ops.classify_error("archive_failed")["category"] == "internal"
    assert ops.classify_error("something_new")["category"] == "unknown"


def test_desktop_and_cli_counts_consistent(tmp_path, demo):
    # 桌面操作层路径
    desk_root = tmp_path / "桌面根目录"
    desk = make_library(desk_root, "桌面库")
    preview_and_apply(desk, demo["missing"])
    rp = ops.run_command(["retry-media", "--root", str(desk_root), "--library", desk["library"],
                          "--input", str(demo["pack"]), "--preview"])
    ops.run_command(["retry-media", "--root", str(desk_root), "--library", desk["library"],
                     "--input", str(demo["pack"]), "--apply", "--preview-id",
                     rp["result"]["preview_id"]])

    # CLI 路径（archive.main）
    cli_root = tmp_path / "CLI根目录"
    code, init = run_cli("init", "--root", cli_root, "--alias", "CLI库")
    assert code == 0
    cli_lib = init["library_id"]
    code, p = run_cli("import", "--root", cli_root, "--library", cli_lib,
                      "--input", demo["missing"], "--preview")
    assert code == 0
    code, a = run_cli("import", "--root", cli_root, "--library", cli_lib,
                      "--input", demo["missing"], "--apply", "--preview-id", p["preview_id"])
    assert code == 0
    code, rp2 = run_cli("retry-media", "--root", cli_root, "--library", cli_lib,
                        "--input", demo["pack"], "--preview")
    assert code == 0
    code, ra2 = run_cli("retry-media", "--root", cli_root, "--library", cli_lib,
                        "--input", demo["pack"], "--apply", "--preview-id", rp2["preview_id"])
    assert code == 0

    desk_overview = stats_overview(desk)
    cli_overview = stats_overview({"root": cli_root, "library": cli_lib})
    keys = ("chat_count", "message_count", "image_total", "image_available", "image_missing",
            "image_failed", "media_total", "media_saved", "media_missing", "media_failed",
            "media_review", "pending_conflicts", "known_gap_count")
    for key in keys:
        assert desk_overview[key] == cli_overview[key], key
    assert desk_overview["message_count"] == 6 and desk_overview["media_saved"] == 2

    # 对象摘要与备份清单一致
    desk_backup = tmp_path / "桌面备份"
    cli_backup = tmp_path / "CLI备份"
    b1 = ops.run_command(["backup", "--root", str(desk_root), "--library", desk["library"],
                          "--output", str(desk_backup)])
    code, b2 = run_cli("backup", "--root", cli_root, "--library", cli_lib, "--output", cli_backup)
    assert b1["ok"] and code == 0
    m1 = json.loads((desk_backup / "manifest.json").read_text(encoding="utf-8"))
    m2 = json.loads((cli_backup / "manifest.json").read_text(encoding="utf-8"))
    for key in ("message_count", "chat_count", "asset_count", "media_object_count",
                "message_media_count"):
        assert m1[key] == m2[key], key
    assert [item["sha256"] for item in m1["objects"]] == [item["sha256"] for item in m2["objects"]]
    assert [item["sha256"] for item in m1["media_objects"]] == [item["sha256"] for item in m2["media_objects"]]

    # 桌面与 CLI 对同一错误输入给出相同错误码与退出码
    code, payload = run_cli("import", "--root", cli_root, "--library", cli_lib,
                            "--input", tmp_path / "没有这个目录", "--preview")
    env = ops.run_command(["import", "--root", str(desk_root), "--library", desk["library"],
                           "--input", str(tmp_path / "没有这个目录"), "--preview"])
    assert code == env["exit_code"] == 1
    assert payload["error_code"] == env["error_code"] == "input_not_found"
    assert env["error_category"] == "input"


# ---------------------------------------------------------------------------
# 8. 任务队列：单写、进度、排队取消、重试、关闭
# ---------------------------------------------------------------------------

def test_task_queue_single_writer_progress_cancel_retry(monkeypatch, tmp_path, demo):
    state = {"active": 0, "max_active": 0, "order": [], "changes": 0}
    original = ops.run_command

    def fake_run(argv, *, cancel_event=None, progress=None, sync_search=True):
        state["active"] += 1
        state["max_active"] = max(state["max_active"], state["active"])
        state["order"].append(argv[0])
        try:
            if progress is not None:
                progress(0.5, {"stage": "test"})
            time.sleep(0.08)
            return {"ok": True, "status": "ok", "exit_code": 0, "operation": argv[0],
                    "result": {"status": "ok", "operation": argv[0]}, "error": None,
                    "error_code": "", "error_category": "", "error_label": "", "retryable": False,
                    "cancelled": False, "cancel_phase": "", "committed": False,
                    "search_sync": "done", "argv": list(argv), "elapsed_ms": 1,
                    "message": "完成"}
        finally:
            state["active"] -= 1

    monkeypatch.setattr(ops, "run_command", fake_run)
    queue = ops.TaskQueue(on_change=lambda _task: state.__setitem__("changes", state["changes"] + 1))
    try:
        ids = [queue.submit(f"任务{index}", ["search", "--query", str(index)]) for index in range(3)]
        for task_id in ids:
            task = queue.wait(task_id, 10)
            assert task["status"] == "succeeded" and task["progress"] == 1.0
        assert state["max_active"] == 1, "同一时刻只能有一个写任务"
        assert state["order"] == ["search", "search", "search"]
        assert state["changes"] > 0
        assert queue.wait_idle(5) is True
        assert queue.is_busy() is False
    finally:
        queue.shutdown()

    # 排队中取消：不执行；运行中取消：交给 archive 钩子
    state.update({"active": 0, "max_active": 0, "order": []})
    started = threading.Event()

    def slow_run(argv, *, cancel_event=None, progress=None, sync_search=True):
        state["order"].append(argv[0])
        started.set()
        time.sleep(0.35)
        return {"ok": True, "status": "ok", "exit_code": 0, "operation": argv[0],
                "result": {"status": "ok"}, "error": None, "error_code": "", "error_category": "",
                "error_label": "", "retryable": False, "cancelled": False, "cancel_phase": "",
                "committed": False, "search_sync": "done", "argv": list(argv),
                "elapsed_ms": 1, "message": "完成"}

    monkeypatch.setattr(ops, "run_command", slow_run)
    queue = ops.TaskQueue()
    try:
        first = queue.submit("慢任务", ["import"])
        assert started.wait(5), "worker 未启动"
        second = queue.submit("排队任务", ["backup"])
        assert queue.cancel(second) is True
        queued = queue.wait(second, 5)
        assert queued["status"] == "cancelled" and queued["cancel_phase"] == "before_commit"
        assert queued["result"] is None
        assert queue.wait(first, 10)["status"] == "succeeded"
        assert state["order"] == ["import"], "被取消的排队任务不应执行"
        assert queue.cancel(first) is False  # 已完成任务不可取消
    finally:
        queue.shutdown()

    # 失败 → 重试（修复输入后成功）
    monkeypatch.setattr(ops, "run_command", original)
    queue = ops.TaskQueue()
    try:
        bad = tmp_path / "稍后修复的输入"
        failed_id = queue.submit("导入", ["import", "--root", str(tmp_path / "libs"),
                                          "--library", "lib_x", "--input", str(bad), "--preview"])
        failed = queue.wait(failed_id, 30)
        assert failed["status"] == "failed" and failed["error_category"] == "library"
        assert failed["attempts"] == 1
        ops.create_synthetic_demo(bad, with_media=True)
        lib = make_library(tmp_path / "libs")
        # 用同一 argv 重试会因 library 不存在而失败；改传正确 argv 验证重试路径
        retry_id = queue.retry(failed_id, argv=["import", "--root", str(lib["root"]),
                                                "--library", lib["library"],
                                                "--input", str(bad), "--preview"])
        assert retry_id and retry_id != failed_id
        retried = queue.wait(retry_id, 30)
        assert retried["status"] == "succeeded" and retried["attempts"] == 2
        assert retried["retry_of"] == failed_id
        assert retried["result"]["result"]["status"] == "preview"
    finally:
        queue.shutdown()
        with pytest.raises(RuntimeError):
            queue.submit("关闭后", ["search"])
        assert queue.wait_idle(2) is True


def test_queue_retry_after_commit_cancel(monkeypatch, lib, demo):
    original = ops.run_command

    def cancelling_run(argv, *, cancel_event=None, progress=None, sync_search=True):
        def hooked(value, detail=None):
            if isinstance(detail, dict) and detail.get("stage") == "import_committed":
                cancel_event.set()
            if progress is not None:
                progress(value, detail)
        return original(argv, cancel_event=cancel_event, progress=hooked, sync_search=sync_search)

    monkeypatch.setattr(ops, "run_command", cancelling_run)
    queue = ops.TaskQueue()
    try:
        task_id = queue.submit("确认导入", ["import", "--root", str(lib["root"]),
                                            "--library", lib["library"],
                                            "--input", str(demo["pack"]), "--apply"],
                               library=lib["library"], root=str(lib["root"]))
        task = queue.wait(task_id, 60)
        assert task["status"] == "cancelled_after_commit"
        assert task["committed"] is True and task["cancel_phase"] == "after_commit"
        assert "已提交" in task["summary"]
        assert stats_overview(lib)["message_count"] == 6
        assert not (lib["dir"] / "search.sqlite3").exists()

        retry_id = queue.retry(task_id)
        assert retry_id
        retried = queue.wait(retry_id, 60)
        assert retried["status"] == "succeeded"
        assert retried["argv"][0] == "repair"
        assert "--pages" in retried["argv"] and "--search-index" in retried["argv"]
        assert retried["attempts"] == 2 and retried["retry_of"] == task_id
        status = ops.run_command(["status", "--root", str(lib["root"]), "--library", lib["library"]])
        assert status["result"]["chats"][0]["page_status"] == "published"
        found = ops.run_command(["search", "--root", str(lib["root"]), "--library", lib["library"],
                                 "--query", "合同"])
        assert found["ok"] and found["result"]["total"] == 1
    finally:
        queue.shutdown()


# ---------------------------------------------------------------------------
# 9. 中文长路径 / 诊断报告脱敏
# ---------------------------------------------------------------------------

def test_chinese_long_paths(tmp_path, demo):
    # 说明：Windows 未启用 LongPathsEnabled 时 MAX_PATH=260；核心模块预览暂存会
    # 在资料库目录下再拼 staging/preview_*/objects/<sha>，因此这里用约 120 字符的
    # 中文长路径（含空格）验证；超过 260 的路径限制见验收记录「限制」。
    long_root = (tmp_path / "中文资料库根目录_长路径验证_第一层"
                 / "第二层_中文目录名称_继续验证")
    assert len(str(long_root)) > 110
    lib = make_library(long_root, "中文长路径库")
    preview_and_apply(lib, demo["pack"])
    found = ops.run_command(["search", "--root", str(long_root), "--library", lib["library"],
                             "--query", "合同"])
    assert found["ok"] and found["result"]["total"] == 1
    backup_dir = tmp_path / "中文备份_长路径验证_目录名称"
    backup = ops.run_command(["backup", "--root", str(long_root), "--library", lib["library"],
                              "--output", str(backup_dir)])
    assert backup["ok"] and backup["result"]["verified"] is True
    restore_root = tmp_path / "中文恢复根目录_长路径验证_目录名称"
    restored = ops.run_command(["restore", "--backup", str(backup_dir), "--root", str(restore_root)])
    assert restored["ok"] and restored["result"]["message_count"] == 6
    assert len(str(restored["result"]["library_dir"])) > 110
    assert Path(restored["result"]["library_dir"]).is_dir()
    assert stats_overview({"root": restore_root, "library": restored["result"]["library_id"]})["message_count"] == 6


def test_diagnostics_redacted(lib, demo, tmp_path):
    preview_and_apply(lib, demo["pack"])
    report = ops.build_diagnostics(lib["root"], lib["library"])
    assert report["ok"] and report["redacted"] is True
    text = report["text"]
    assert "【体检】" in text and "【概览】" in text and "【隐私说明】" in text
    assert "消息：6" in text and "已存 2" in text
    assert "合成演示群" not in text
    assert "合同" not in text and "会议纪要" not in text and "语音_01" not in text
    assert str(tmp_path) not in text and str(lib["root"]) not in text
    assert "token=" not in text
    target = tmp_path / "诊断报告-中文.txt"
    written = ops.write_diagnostics(target, lib["root"], lib["library"])
    saved = target.read_text(encoding="utf-8")
    assert written["ok"] and saved.startswith("微信聊天导出工具 · 诊断报告")
    assert "【隐私说明】" in saved and "合成演示群" not in saved
    # 两次生成可能跨秒：除「生成时间」行外内容应一致
    strip_time = lambda value: [line for line in value.splitlines() if not line.startswith("生成时间：")]
    assert strip_time(saved) == strip_time(text)


def test_same_name_chats_stay_separate(tmp_path):
    """重名会话按 chat_username 区分，不合并；搜索命中两个会话。"""
    root = tmp_path / "重名资料库根目录"
    lib = make_library(root, "重名库")
    first = tmp_path / "重名导出A"
    second = tmp_path / "重名导出B"
    ops.create_synthetic_demo(first, chat_name="重名群", username="same_name_a@chatroom")
    ops.create_synthetic_demo(second, chat_name="重名群", username="same_name_b@chatroom")
    preview_and_apply(lib, first)
    preview_and_apply(lib, second)
    chats = ops.run_command(["list", "--root", str(root), "--library", lib["library"]])["result"]["chats"]
    assert len(chats) == 2
    assert {chat["name"] for chat in chats} == {"重名群"}
    assert len({chat["chat_id"] for chat in chats}) == 2
    assert all(chat["message_count"] == 6 for chat in chats)
    found = ops.run_command(["search", "--root", str(root), "--library", lib["library"], "--query", "合同"])
    assert found["ok"] and found["result"]["total"] == 2
    assert len({item["chat_id"] for item in found["result"]["results"]}) == 2


def test_config_roundtrip(tmp_path):
    path = tmp_path / "配置目录" / "desktop.json"
    desktop_app.save_config(path, {"root": str(tmp_path / "根"), "last_library": "lib_x"})
    assert desktop_app.load_config(path) == {"root": str(tmp_path / "根"), "last_library": "lib_x"}
    assert desktop_app.load_config(tmp_path / "不存在.json") == {}
    assert desktop_app.default_config_path().name == "desktop.json"


# ---------------------------------------------------------------------------
# 10. UI 冒烟（无显示环境跳过）与 AI 面板扩展钩子
# ---------------------------------------------------------------------------

def _make_app(tmp_path, **kwargs):
    pytest.importorskip("tkinter")
    try:
        app = desktop_app.DesktopApp(root_dir=tmp_path / "界面资料库根目录",
                                     config_path=tmp_path / "desktop.json",
                                     open_browser=False, dialogs_enabled=False, **kwargs)
    except Exception as exc:  # 无显示环境 / Tk 初始化失败
        pytest.skip(f"无法创建 Tk 窗口：{exc}")
    app.tk.withdraw()
    app.tk.update()
    return app


def test_ui_smoke_full_flow(tmp_path, demo, monkeypatch):
    app = _make_app(tmp_path)
    try:
        assert set(app.pages) == {"home", "import", "chats", "search", "media", "taxonomy",
                                  "checkup", "backup", "ai", "settings"}
        assert "AI 转写与分析" in [item[2] for item in desktop_app.NAV_ITEMS]
        assert app.pages["home"].onboarding_frame.winfo_ismapped()
        # 若 lead 已接入 scripts/desktop_ai_panel.py，则自动加载真实面板；否则显示占位。
        try:
            import desktop_ai_panel  # noqa: F401
            has_ai_panel = True
        except Exception:
            has_ai_panel = False
        assert app.pages["ai"].panel_loaded is has_ai_panel

        app.create_library("界面测试库")
        assert app.wait_until_idle(60), "创建资料库超时"
        assert app.current_library and app.current_library_dir
        assert not app.pages["home"].onboarding_frame.winfo_ismapped()

        # 导入：预览 → 应用
        app.show_page("import")
        page = app.pages["import"]
        page.set_input(str(demo["missing"]))
        page.start_preview()
        assert app.wait_until_idle(60), "预览超时"
        assert page.preview_id and page.preview is not None
        assert "新增 6 条" in page.preview_summary.cget("text")
        assert "媒体缺失" in page.preview_summary.cget("text")
        page.apply_preview()
        assert app.wait_until_idle(60), "应用超时"
        assert "导入完成" in page.result_label.cget("text")
        assert app.chats and app.chats[0]["message_count"] == 6

        # 会话：选中 → 详情 → 打开固定网页
        app.show_page("chats")
        chats = app.pages["chats"]
        app.tk.update()
        chats.tree.selection_set(app.chats[0]["chat_id"])
        app.tk.update()
        assert app.wait_until_idle(30), "会话详情超时"
        assert "合成演示群" in chats.detail_text.get("1.0", "end")
        url = app.open_chat_page(app.chats[0]["chat_id"])
        assert url and "token=" in url and app.reader.last_url == url

        # 搜索 → 定位
        app.show_page("search")
        search = app.pages["search"]
        search.set_query("合同")
        search.start_search()
        assert app.wait_until_idle(30), "搜索超时"
        assert len(search.results) == 1 and search.results[0]["focus"] == "9102"
        search.tree.selection_set("0")
        app.tk.update()
        search.locate()
        assert "focus=9102" in app.reader.last_url

        # 媒体：缺失 → 补录
        app.show_page("media")
        media = app.pages["media"]
        assert app.wait_until_idle(30), "媒体列表超时"
        assert "missing 2" in media.summary.cget("text")
        media.backfill_var.set(str(demo["pack"]))
        media.start_backfill_preview()
        assert app.wait_until_idle(30), "补录预览超时"
        assert "可恢复 2 项" in media.backfill_msg.cget("text")
        media.apply_backfill()
        assert app.wait_until_idle(30), "补录超时"
        assert "恢复 2 项" in media.backfill_msg.cget("text")
        assert app.wait_until_idle(30), "媒体刷新超时"
        assert "saved 2" in media.summary.cget("text")

        # 分类标签
        app.show_page("taxonomy")
        tax = app.pages["taxonomy"]
        app.tk.update()
        tax.tree.selection_set(app.chats[0]["chat_id"])
        app.tk.update()
        tax.new_cat_var.set("工作")
        tax.create_category()
        assert app.wait_until_idle(30), "新建分类超时"
        tax.cat_var.set("工作")
        tax.set_category()
        assert app.wait_until_idle(30), "设置分类超时"
        tax.new_tag_var.set("合同")
        tax.create_tag()
        assert app.wait_until_idle(30), "新建标签超时"
        tax.tag_var.set("合同")
        tax.attach_tag()
        assert app.wait_until_idle(30), "添加标签超时"
        assert app.chats[0]["category"] == "工作" and app.chats[0]["tags"] == ["合同"]

        # 体检
        app.show_page("checkup")
        checkup = app.pages["checkup"]
        checkup.run_checkup(False)
        assert app.wait_until_idle(60), "体检超时"
        assert "错误 0" in checkup.summary.cget("text") and len(checkup.checks) > 0

        # 备份 → 恢复
        app.show_page("backup")
        backup = app.pages["backup"]
        backup.backup_var.set(str(tmp_path / "界面备份"))
        backup.start_backup()
        assert app.wait_until_idle(60), "备份超时"
        assert "备份完成并通过校验" in backup.backup_msg.cget("text")
        backup.restore_var.set(str(tmp_path / "界面备份"))
        backup.restore_root_var.set(str(tmp_path / "界面恢复根目录"))
        backup.start_restore()
        assert app.wait_until_idle(60), "恢复超时"
        assert "已恢复到新目录" in backup.restore_msg.cget("text")

        # 设置 / 诊断 / AI 占位
        app.show_page("settings")
        app.tk.update()
        assert "隐私与明文提示" in app.pages["settings"].help_text.get("1.0", "end")
        app.show_page("ai")
        ai = app.pages["ai"]
        ai.check_ai_status()
        assert app.wait_until_idle(60), "AI 状态探测超时"
        ai_text = ai.status_text.get("1.0", "end")
        assert ("AI 状态" in ai_text) or ("未安装 AI 模块" in ai_text)

        # AI 面板扩展钩子：同一 Tk root 内换入测试桩，验证 build(parent, app) 与 app 接口
        def fake_build(parent, _app):
            label = desktop_app.tk.Label(parent, text="AI 面板已接入（测试桩）")
            label.pack()
            return label

        monkeypatch.setitem(sys.modules, "desktop_ai_panel",
                            types.SimpleNamespace(build=fake_build))
        ai.reload_ai_panel()
        app.tk.update()
        assert ai.panel_loaded is True and ai.panel_widget is not None
        for name in ("tk", "ops_root", "current_library", "current_library_dir", "queue",
                     "submit_task", "run_async", "show_message", "refresh_active_library"):
            assert hasattr(app, name), name
        task_id = app.submit_task("测试任务", ["list", "--root", str(app.current_root)], kind="read")
        assert isinstance(task_id, str) and task_id.startswith("task_")
        assert app.wait_until_idle(30)
        seen = []
        app.run_async("异步测试", lambda: {"ok": True, "value": 7}, on_done=seen.append)
        assert app.wait_until_idle(30)
        assert seen and seen[0]["value"] == 7

        # 所有页面可切换
        for key in app.pages:
            app.show_page(key)
            app.tk.update()
    finally:
        app.close(force=True)
