"""v6 Chrome 管理端集成：首次导出、手动选段、总览重建、消息读取与 AI 模拟传输。"""
import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ai_assistant
import archive_ops as ops
import render_overview
import web_launcher as web


@pytest.fixture
def server(tmp_path):
    with web.Server(tmp_path) as app:
        thread = threading.Thread(target=app.serve_forever, daemon=True)
        thread.start()
        try:
            yield app
        finally:
            app.shutdown()
            thread.join()


def call(app, token, path="/api", origin=None, host=None, **data):
    conn = http.client.HTTPConnection("127.0.0.1", app.server_port, timeout=30)
    conn.request("POST", path, json.dumps(data), {"Host": host or app.host,
                 "Origin": origin or app.origin, "Content-Type": "application/json", "X-Session": token})
    response = conn.getresponse()
    body = json.loads(response.read())
    conn.close()
    return response.status, body


def api(app, action, **args):
    status, body = call(app, app.session, action=action, **args)
    assert status == 200, body
    return body


def wait(app, task_id, timeout=60):
    assert app.queue.wait(task_id, timeout=timeout)
    return api(app, "task", id=task_id)


def test_first_export_manual_and_rebuild_web_roundtrip(server, tmp_path, monkeypatch):
    app = server
    source = tmp_path / "source"
    ops.create_synthetic_demo(source)
    monkeypatch.setattr(web, "choose_directory", lambda: source)
    picked = api(app, "pick")
    assert picked["key"] and picked["label"] == "source"
    # 预览：不创建资料库，不创建输出目录。
    preview_task = api(app, "first-preview", key=picked["key"], library="", alias="我的微信记录")["id"]
    preview = wait(app, preview_task)
    assert preview["ok"] and preview["confirm"] is True, preview
    detail = preview["detail"]
    assert detail["status"] == "preview" and detail["new_library"] is True
    assert detail["counts"]["new"] == 6
    assert not Path(detail["output_dir"]).exists()
    assert api(app, "libraries")["libraries"] == []
    # 范围改变（取消全部选择）→ 服务端拒绝空选择；重新预览后确认。
    preview2_task = api(app, "first-preview", key=picked["key"], library="", alias="我的微信记录",
                        chats=["source"])["id"]
    preview2 = wait(app, preview2_task)
    assert preview2["ok"] and preview2["detail"]["selected_folders"] == ["source"]
    apply_task = api(app, "apply", id=preview2_task, library="")["id"]
    applied = wait(app, apply_task)
    assert applied["ok"] and applied["detail"]["status"] == "complete", applied
    result = applied["detail"]
    assert result["validation"]["status"] == "passed"
    assert result["overview"]["status"] == "complete"
    batch = Path(result["output_dir"])
    assert batch.is_dir() and (batch / "全部聊天.html").is_file()
    assert Path(result["exports"][0]["files"]["report"]).is_file()
    assert applied["output"] == str(batch)
    libs = api(app, "libraries")["libraries"]
    assert len(libs) == 1 and libs[0]["messages"] == 6
    lib_id = libs[0]["id"]
    # 打开文件夹（替换系统调用，不真的打开资源管理器）。
    opened = []
    monkeypatch.setattr(web.os, "startfile", lambda path, mode="": opened.append((path, mode)))
    api(app, "open", id=apply_task)
    assert opened and opened[0][0] == batch
    # 重复输入：新增 0。
    dup_task = api(app, "first-preview", key=picked["key"], library=lib_id)["id"]
    dup = wait(app, dup_task)
    assert dup["ok"] and dup["detail"]["counts"]["new"] == 0
    dup_apply = wait(app, api(app, "apply", id=dup_task, library=lib_id)["id"])
    assert dup_apply["ok"] and dup_apply["detail"]["status"] == "complete"
    assert api(app, "status", library=lib_id)["chats"][0]["message_count"] == 6
    # 只重建总览（不重读来源）。
    rebuilt_task = api(app, "rebuild-overview", id=apply_task)["id"]
    rebuilt = wait(app, rebuilt_task)
    assert rebuilt["ok"] and rebuilt["detail"]["status"] == "complete"
    assert rebuilt["detail"]["chat_count"] == 1 and rebuilt["detail"]["message_count"] == 6
    assert Path(rebuilt["detail"]["overview_file"]).is_file()
    # 读取消息（供 AI 选择，只读）。
    chat_id = api(app, "status", library=lib_id)["chats"][0]["chat_id"]
    messages = api(app, "messages", library=lib_id, chat=chat_id)
    assert len(messages["messages"]) == 6
    assert messages["messages"][0]["index"] == 1 and messages["messages"][0]["content"]
    # 手动选段：始终部分记录，不写入资料库。
    manual_task = api(app, "manual-preview", text="第一行\n第二行 <b>x</b>", chat="手动选段")["id"]
    manual_preview = wait(app, manual_task)
    assert manual_preview["ok"] and manual_preview["confirm"] is True
    assert manual_preview["detail"]["partial_record"] is True
    manual_apply = wait(app, api(app, "apply", id=manual_task, library="")["id"])
    assert manual_apply["ok"] and manual_apply["detail"]["status"] == "complete", manual_apply
    manual = manual_apply["detail"]
    assert manual["partial_record"] is True and manual["incremental"] is False
    assert manual["validation"]["completeness"] == "partial"
    assert manual["overview"]["status"] == "complete"
    assert Path(manual["output_dir"]).is_dir()
    assert len(api(app, "libraries")["libraries"]) == 1
    # 安全边界：未知 key/id、空文本、非法名称、库不匹配均被拒绝。
    assert call(app, app.session, action="first-preview", key="nope", library="")[0] == 400
    assert call(app, app.session, action="rebuild-overview", id="task_9999")[0] == 400
    assert call(app, app.session, action="manual-preview", text="", chat="x")[0] == 409
    assert call(app, app.session, action="manual-preview", text="abc", chat="-bad")[0] == 409
    assert call(app, app.session, action="messages", library=lib_id, chat="../")[0] == 400
    assert call(app, app.session, action="apply", id=preview2_task, library=lib_id)[0] == 400
    # 未授权 Host/Origin 仍被拒绝。
    assert call(app, app.session, action="libraries", host="evil.test")[0] == 403
    assert call(app, app.session, action="libraries", origin="null")[0] == 403
    # 离线 HTML 不包含管理端或 AI 调用能力。
    offline = (batch / "全部聊天.html").read_text(encoding="utf-8")
    for marker in ("ai-confirm", "chat/completions", "Authorization", "X-Session"):
        assert marker not in offline


def test_overview_failure_web_rebuild_only(server, tmp_path, monkeypatch):
    app = server
    source = tmp_path / "source"
    ops.create_synthetic_demo(source)
    monkeypatch.setattr(web, "choose_directory", lambda: source)
    key = api(app, "pick")["key"]
    preview_task = api(app, "first-preview", key=key, library="")["id"]
    assert wait(app, preview_task)["ok"]
    original = render_overview.build_overview

    def broken(*_args, **_kwargs):
        raise render_overview.OverviewError("模拟总览写入失败")

    monkeypatch.setattr(render_overview, "build_overview", broken)
    apply_task = api(app, "apply", id=preview_task, library="")["id"]
    applied = wait(app, apply_task)
    assert applied["ok"] and applied["detail"]["status"] == "partial"
    assert applied["detail"]["overview"]["status"] == "failed"
    assert applied["detail"]["exports"][0]["status"] == "complete"
    assert applied["detail"]["validation"]["status"] == "passed"
    batch = Path(applied["detail"]["output_dir"])
    assert not (batch / "全部聊天.html").exists()
    assert Path(applied["detail"]["exports"][0]["files"]["json"]).is_file()
    # 只重建总览：恢复函数后从批次目录重建，不重读来源。
    monkeypatch.setattr(render_overview, "build_overview", original)
    rebuilt = wait(app, api(app, "rebuild-overview", id=apply_task)["id"])
    assert rebuilt["ok"] and rebuilt["detail"]["status"] == "complete"
    assert (batch / "全部聊天.html").is_file()


def test_busy_stop_rejected_and_stop_clears_state(server, monkeypatch):
    app = server
    monkeypatch.setattr(app.queue, "is_busy", lambda: True)
    status, body = call(app, app.session, action="stop")
    assert status == 409 and not app.stopping
    monkeypatch.undo()
    assert call(app, app.session, action="stop")[0] == 200
    assert app.stopping is True


def test_ai_web_default_off_mock_transport_and_key_handling(server):
    app = server
    key = "sk-web-test-not-real-987654"
    requests = []

    def mock_transport(request, *, timeout):
        requests.append(request)
        body = json.loads(request["body"].decode("utf-8"))
        user = body["messages"][-1]["content"]
        reply = "连接成功" if "连接成功" in user else "摘要结果 [#1] [#99]"
        payload = {"choices": [{"message": {"role": "assistant", "content": reply}}]}
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": json.dumps(payload, ensure_ascii=False).encode("utf-8")}

    app.ai = ai_assistant.AIService(transport=mock_transport)
    status = api(app, "ai-status")
    assert status["configured"] is False and status["has_key"] is False
    assert key not in json.dumps(status)
    # 默认关闭：未配置时预览/测试/确认均不发送请求。
    assert call(app, app.session, action="ai-preview", messages=[{"index": 1, "sender": "甲", "time": "", "content": "你好"}], mode="summary")[0] == 409
    assert call(app, app.session, action="ai-test")[0] == 409
    assert requests == []
    # 非 HTTPS / 内网地址被拒绝。
    for bad in ("http://api.example.com/v1", "https://127.0.0.1/v1", "https://10.0.0.1/v1",
                "https://localhost/v1", "https://api.example.com/v1?x=1"):
        status_code, body = call(app, app.session, action="ai-configure",
                                 base_url=bad, model="demo", api_key=key)
        assert status_code == 409 and body["code"] in {"invalid_url", "blocked_host"}, (bad, body)
    assert api(app, "ai-status")["configured"] is False
    # 配置成功；密钥不出现在响应或状态中。
    configured = api(app, "ai-configure", base_url="https://api.example.com/v1",
                     model="demo-model", api_key=key)
    assert configured["configured"] is True and configured["host"] == "api.example.com"
    assert key not in json.dumps(configured)
    # 更换 URL 必须重新输入密钥；同 URL 空密钥保留。
    status_code, body = call(app, app.session, action="ai-configure",
                             base_url="https://api2.example.com/v1", model="demo-model", api_key="")
    assert status_code == 409 and body["code"] == "api_key_required"
    assert api(app, "ai-configure", base_url="https://api.example.com/v1",
               model="demo-model-2", api_key="")["configured"] is True
    # 测试连接只发固定示例，不含聊天。
    tested = api(app, "ai-test")
    assert tested["ok"] is True and tested["reply"] == "连接成功"
    assert len(requests) == 1
    sent_test = json.loads(requests[0]["body"].decode("utf-8"))
    assert sent_test["messages"] == [{"role": "user", "content": ai_assistant.TEST_PROMPT}]
    assert requests[0]["url"] == "https://api.example.com/v1/chat/completions"
    assert requests[0]["headers"]["Authorization"] == "Bearer " + key
    # 预览：昵称脱敏、只含选中文字；确认发送内容与预览完全一致。
    messages = [
        {"index": 1, "sender": "小林", "time": "2026-12-18T09:00:00+08:00", "content": "第一条内容"},
        {"index": 2, "sender": "阿青", "time": "2026-12-18T09:01:00+08:00", "content": "第二条内容"},
    ]
    preview = api(app, "ai-preview", messages=messages, mode="summary", question="")
    assert preview["message_count"] == 2 and preview["model"] == "demo-model-2"
    assert preview["host"] == "api.example.com"
    assert "成员A" in preview["text"] and "成员B" in preview["text"]
    assert "小林" not in preview["text"] and "阿青" not in preview["text"]
    assert key not in json.dumps(preview)
    confirmed = api(app, "ai-confirm", preview_id=preview["preview_id"])
    assert confirmed["ok"] is True and confirmed["citations"] == [1]
    assert confirmed["invalid_citations"] == [99] and confirmed["needs_review"] is True
    assert key not in json.dumps(confirmed)
    assert len(requests) == 2
    sent = json.loads(requests[1]["body"].decode("utf-8"))
    assert sent["messages"][-1]["content"] == preview["text"]
    assert sent["messages"][0]["role"] == "system"
    assert "小林" not in requests[1]["body"].decode("utf-8")
    # 一次性预览：重复确认被拒绝，不重复发送。
    assert call(app, app.session, action="ai-confirm", preview_id=preview["preview_id"])[0] == 409
    assert len(requests) == 2
    # 取消预览后不能确认。
    preview2 = api(app, "ai-preview", messages=messages, mode="custom", question="有哪些结论？")
    assert api(app, "ai-cancel-preview", preview_id=preview2["preview_id"])["cancelled"] is True
    assert call(app, app.session, action="ai-confirm", preview_id=preview2["preview_id"])[0] == 409
    assert len(requests) == 2
    # 超长输入被拒绝，不发送。
    long_messages = [{"index": 1, "sender": "甲", "time": "", "content": "字" * 13000}]
    status_code, body = call(app, app.session, action="ai-preview", messages=long_messages, mode="summary")
    assert status_code == 409 and body["code"] == "input_too_long"
    assert len(requests) == 2
    # 清除配置：状态与密钥清空，旧预览不可用。
    cleared = api(app, "ai-clear")
    assert cleared["configured"] is False and cleared["has_key"] is False
    assert key not in json.dumps(cleared)
    assert call(app, app.session, action="ai-confirm", preview_id=preview2["preview_id"])[0] == 409
    # 未授权会话不能调用 AI 接口。
    assert call(app, "wrong-session", action="ai-status")[0] == 403
    assert call(app, app.session, action="ai-status", host="evil.test")[0] == 403
    assert call(app, app.session, action="ai-status", origin="null")[0] == 403


def test_ai_web_error_mapping_and_core_unaffected(server):
    app = server
    key = "sk-error-test-not-real"
    state = {"mode": "401"}

    def mock_transport(request, *, timeout):
        if state["mode"] == "401":
            return {"status": 401, "headers": {}, "body": b"{}"}
        if state["mode"] == "429":
            return {"status": 429, "headers": {}, "body": b"{}"}
        if state["mode"] == "302":
            return {"status": 302, "headers": {"Location": "https://evil.example.com"}, "body": b""}
        raise TimeoutError("simulated timeout")

    app.ai = ai_assistant.AIService(transport=mock_transport)
    api(app, "ai-configure", base_url="https://api.example.com/v1", model="demo", api_key=key)
    messages = [{"index": 1, "sender": "甲", "time": "", "content": "你好"}]
    for mode, expected in (("401", "invalid_key"), ("429", "rate_limited"),
                           ("302", "redirect_blocked"), ("timeout", "timeout")):
        state["mode"] = mode
        preview = api(app, "ai-preview", messages=messages, mode="summary")
        status_code, body = call(app, app.session, action="ai-confirm", preview_id=preview["preview_id"])
        assert status_code == 409 and body["code"] == expected, (mode, body)
        assert key not in json.dumps(body)
    # 外部 AI 失败不影响核心功能：资料库列表与诊断仍可用。
    assert api(app, "libraries")["libraries"] == []
    assert api(app, "diagnostics")["version"] == "6.0.0"


def test_offline_templates_have_no_ai_capability():
    root = Path(__file__).resolve().parents[1] / "scripts"
    for name in ("viewer.html", "overview.html", "reader.html"):
        text = (root / name).read_text(encoding="utf-8")
        for marker in ("ai-confirm", "chat/completions", "Authorization", "X-Session"):
            assert marker not in text, (name, marker)
    manage = (root / "manage.html").read_text(encoding="utf-8")
    assert "ai-confirm" in manage and "AI 分析" in manage
