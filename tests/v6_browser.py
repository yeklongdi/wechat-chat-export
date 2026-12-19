"""v6 Chrome 浏览器验收（合成数据；需要 Playwright + 本机 Chrome）。

用法（需要可导入 playwright 的 Python；项目 venv 负责运行 web_launcher）：
  python tests/v6_browser.py <截图输出目录> [--launcher-python <python>]

只访问 127.0.0.1 与 file://；外部请求全部拦截并断言为 0。所有数据为临时合成数据。
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
import archive_ops as ops
import render_overview
import web_launcher as web


def snap(page, output, name):
    page.screenshot(path=str(output / (name + ".png")), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name


def new_context(browser, errors):
    ctx = browser.new_context(viewport={"width": 1280, "height": 820})
    def route(r):
        if r.request.url.startswith(("http://127.0.0.1:", "file://")):
            return r.continue_()
        errors.append("external:" + r.request.url.split(":")[0])
        r.abort()
    ctx.route("**/*", route)
    ctx.on("console", lambda m: errors.append("console:" + m.text) if m.type == "error" else None)
    ctx.on("weberror", lambda e: errors.append("weberror:" + str(e.error)))
    ctx.on("response", lambda r: errors.append(f"http:{r.status}:{r.url.split('?')[0]}")
           if r.status >= 400 else None)
    return ctx


def click_wait(page, selector, text=None, timeout=30000):
    """点击后等待一个新的任务结果（data-seq 变化且 watch 收尾完成）。"""
    seq = page.get_attribute("#result", "data-seq") or "0"
    page.click(selector)
    page.wait_for_function(
        """([seq, text]) => {
          const r = document.getElementById('result');
          const stage = document.getElementById('stage').textContent;
          const terminal = ['完成','失败','已取消','已提交，后续派生已取消'].includes(stage)
            || stage.includes('部分');
          return r.dataset.done === '1' && r.dataset.seq !== seq && terminal
            && (!text || document.getElementById('summary').textContent.includes(text));
        }""", arg=[seq, text], timeout=timeout)


def exercise_subprocess(output, launcher):
    work = tempfile.mkdtemp(prefix="v6browser-")
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        ctx = new_context(browser, errors)
        page = ctx.new_page()
        page.set_default_timeout(20000)
        page.on("dialog", lambda d: d.accept())
        process = subprocess.Popen([*launcher, "--no-browser", "--data-dir", work],
                                   stdout=subprocess.PIPE, text=True)
        try:
            url = process.stdout.readline().strip()
            assert url.startswith("http://127.0.0.1:"), url
            page.goto(url)
            page.locator("#welcome").wait_for(state="visible")
            assert page.locator("#welcome-first").is_visible()
            snap(page, output, "01-empty")
            # 空库引导 → 首次导出
            page.click("#welcome-first")
            page.locator("#firstuse").wait_for(state="visible")
            snap(page, output, "02-firstuse")
            page.click("#first-demo")
            page.locator("#first-preview-panel").wait_for(state="visible")
            body = page.inner_text("#first-preview-body")
            assert "输出目录" in body and "磁盘可用" in body and "将进入批次总览" in body, body
            assert "新增 6" in body and "合成演示群" in body, body
            snap(page, output, "03-first-preview")
            # 取消：不写库、不创建批次目录
            page.click("#first-cancel")
            page.locator("#first-preview-panel").wait_for(state="hidden")
            page.wait_for_timeout(300)
            assert page.locator("#lib option").count() == 0
            assert "还没有资料库" in page.inner_text("#counts")
            assert not (Path(work) / "exports").exists()
            snap(page, output, "04-cancelled")
            # 预览 → 确认 → 结果页
            page.click("#first-demo")
            page.locator("#first-preview-panel").wait_for(state="visible")
            click_wait(page, "#first-confirm", "首次导出完成")
            cards = page.inner_text("#resultCards")
            for text in ("单会话文件", "验证报告", "批次总览", "提交点", "明文范围提示"):
                assert text in cards, cards
            assert "TXT" in cards and "JSON" in cards and "HTML" in cards and "验证报告" in cards
            assert page.locator("#rebuild-overview").is_hidden()
            assert page.locator("#open").is_visible()
            snap(page, output, "05-first-result")
            page.wait_for_function("() => document.querySelectorAll('#lib option').length === 1")
            assert "6 条消息" in page.inner_text("#counts")
            # 重复输入：新增 0
            page.click('[data-view="firstuse"]')
            page.click("#first-demo")
            page.locator("#first-preview-panel").wait_for(state="visible")
            assert "新增 0" in page.inner_text("#first-preview-body")
            snap(page, output, "06-duplicate-preview")
            click_wait(page, "#first-confirm", "首次导出完成")
            assert "6 条消息" in page.inner_text("#counts")
            snap(page, output, "07-duplicate-result")
            # 手动选段：始终部分记录
            page.click('[data-view="firstuse"]')
            page.fill("#manual-chat", "手动选段测试")
            page.fill("#manual-text", "第一行手动内容\n第二行 <b>不是HTML</b> & 符号")
            page.click("#manual-preview")
            page.locator("#manual-preview-panel").wait_for(state="visible")
            manual_body = page.inner_text("#manual-preview-body")
            for text in ("部分记录", "时间未知", "发言人未知", "无可靠消息标识", "不写入资料库"):
                assert text in manual_body, manual_body
            snap(page, output, "08-manual-preview")
            click_wait(page, "#manual-confirm", "手动选段已导出")
            manual_cards = page.inner_text("#resultCards")
            for text in ("部分记录", "验证报告", "批次总览", "明文范围提示"):
                assert text in manual_cards, manual_cards
            snap(page, output, "09-manual-result")
            # 阅读器：搜索与媒体（独立只读服务）
            with ctx.expect_page() as opened:
                page.locator('[data-page="/search"]').first.click()
            tab = opened.value
            tab.wait_for_load_state()
            tab.fill("#search-q", "合同")
            tab.press("#search-q", "Enter")
            tab.locator("mark").first.wait_for(timeout=8000)
            snap(tab, output, "10-search")
            tab.close()
            with ctx.expect_page() as opened:
                page.locator('[data-page="/media"]').first.click()
            tab = opened.value
            tab.wait_for_load_state()
            tab.locator("audio").first.evaluate("a=>{a.muted=true;return a.play()}")
            tab.wait_for_timeout(400)
            snap(tab, output, "11-media")
            tab.close()
            # 备份
            page.click('[data-view="tools"]')
            page.click('[data-run="backup"]')
            page.locator("#summary").get_by_text("备份完成", exact=False).wait_for(timeout=30000)
            snap(page, output, "12-backup")
            # 窄屏检查
            page.set_viewport_size({"width": 390, "height": 844})
            page.click('[data-view="firstuse"]')
            snap(page, output, "13-mobile-firstuse")
            page.click('[data-view="ai"]')
            snap(page, output, "14-mobile-ai")
            page.click('[data-view="home"]')
            snap(page, output, "15-mobile-home")
            page.set_viewport_size({"width": 1280, "height": 820})
            # 停止服务
            page.click("#stop")
            page.get_by_text("本机服务已停止", exact=False).wait_for(timeout=15000)
            assert process.wait(timeout=15) == 0
            # 离线 HTML（关闭后台后）
            batches = sorted((Path(work) / "exports").iterdir())
            first_batch = next(b for b in batches if (b / "全部聊天.html").is_file()
                               and any("合成演示群" in p.read_text(encoding="utf-8", errors="ignore")
                                       for p in b.glob("*/聊天记录.json")))
            page.goto((first_batch / "全部聊天.html").as_uri())
            page.wait_for_timeout(600)
            assert "合成演示群" in page.inner_text("body")
            page.locator(".chat-item", has_text="合成演示群").click()
            page.locator("#chat-view").wait_for(state="visible")
            assert "合同" in page.inner_text("body")
            snap(page, output, "16-offline-first")
            manual_batch = next(b for b in batches if (b / "全部聊天.html").is_file()
                                and any("手动选段测试" in p.read_text(encoding="utf-8", errors="ignore")
                                        for p in b.glob("*/聊天记录.json")))
            page.goto((manual_batch / "全部聊天.html").as_uri())
            page.wait_for_timeout(600)
            assert "手动选段测试" in page.inner_text("body")
            page.locator(".chat-item", has_text="手动选段测试").click()
            page.locator("#chat-view").wait_for(state="visible")
            assert "第一行手动内容" in page.inner_text("body")
            snap(page, output, "17-offline-manual")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()
        # 重启：同一数据目录再次启动，资料库仍在
        process = subprocess.Popen([*launcher, "--no-browser", "--data-dir", work],
                                   stdout=subprocess.PIPE, text=True)
        try:
            url2 = process.stdout.readline().strip()
            assert url2.startswith("http://127.0.0.1:") and url2 != url
            page.goto(url2)
            page.locator("#chats .line").wait_for(timeout=20000)
            assert "6 条消息" in page.inner_text("#counts")
            assert page.locator("#lib option").count() == 1
            snap(page, output, "18-restarted")
            page.click("#stop")
            page.get_by_text("本机服务已停止", exact=False).wait_for(timeout=15000)
            assert process.wait(timeout=15) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()
        browser.close()
    assert not errors, errors
    print("PASS subprocess: empty, preview, cancel, success, duplicate, manual partial, "
          "search, media, backup, mobile, stop, offline HTML, restart, zero external requests")


def exercise_inprocess(output):
    """总览失败重建、备份恢复副本与 AI 模拟传输（进程内服务，便于注入模拟传输）。"""
    import ai_assistant
    base = Path(tempfile.mkdtemp(prefix="v6browser2-"))
    source = base / "source"
    ops.create_synthetic_demo(source)
    app = web.Server(base)
    thread = threading.Thread(target=app.serve_forever, daemon=True)
    thread.start()
    original_choose = web.choose_directory
    original_build = render_overview.build_overview
    requests = []

    def mock_transport(request, *, timeout):
        requests.append(request)
        body = json.loads(request["body"].decode("utf-8"))
        user = body["messages"][-1]["content"]
        if "连接成功" in user:
            reply = "连接成功"
        elif "待办" in user:
            reply = json.dumps([{"text": "确认合同条款", "owner": "小林", "due": "本周五",
                                 "citations": [1, 99]},
                                {"text": "核实负责人", "owner": "不存在的人", "due": "明天",
                                 "citations": [2]}], ensure_ascii=False)
        else:
            reply = "摘要：讨论了合同条款 <b>粗体</b>，详见 [#1] 与 [#99]。"
        payload = {"choices": [{"message": {"role": "assistant", "content": reply}}]}
        return {"status": 200, "headers": {"Content-Type": "application/json"},
                "body": json.dumps(payload, ensure_ascii=False).encode("utf-8")}

    app.ai = ai_assistant.AIService(transport=mock_transport)
    errors = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            ctx = new_context(browser, errors)
            page = ctx.new_page()
            page.set_default_timeout(20000)
            page.on("dialog", lambda d: d.accept())
            page.goto(app.ticket())
            page.locator("#welcome").wait_for(state="visible")
            # 已有文件选择（替换系统目录选择框）
            web.choose_directory = lambda: source
            page.click("#welcome-first")
            page.click("#first-pick")
            page.locator("#first-preview-panel").wait_for(state="visible")
            assert "合成演示群" in page.inner_text("#first-preview-body")
            # 模拟总览写入失败：单会话文件与验证报告仍成功，可只重建总览
            def broken(*_args, **_kwargs):
                raise render_overview.OverviewError("模拟总览写入失败")

            render_overview.build_overview = broken
            click_wait(page, "#first-confirm", "首次导出部分完成")
            cards = page.inner_text("#resultCards")
            assert "批次总览：失败" in cards, cards
            assert "单会话文件" in cards and "完成" in cards and "验证报告" in cards
            assert page.locator("#rebuild-overview").is_visible()
            snap(page, output, "20-overview-failed")
            render_overview.build_overview = original_build
            page.click("#rebuild-overview")
            page.wait_for_function(
                "() => document.getElementById('rebuild-overview').hidden === true")
            assert "批次总览：完成" in page.inner_text("#resultCards")
            snap(page, output, "21-overview-rebuilt")
            # 备份 → 从备份恢复到新副本
            page.click('[data-view="tools"]')
            page.click('[data-run="backup"]')
            page.locator("#summary").get_by_text("备份完成", exact=False).wait_for(timeout=30000)
            backups = sorted((base / "backups").iterdir())
            assert backups
            web.choose_directory = lambda: backups[-1]
            click_wait(page, "#restore", "已恢复到新目录")
            page.wait_for_function("() => document.querySelectorAll('#lib option').length === 2")
            options = page.locator("#lib option").all_inner_texts()
            assert any("恢复副本" in text for text in options), options
            snap(page, output, "22-restored")
            # 普通导出、总览重建、备份与恢复均未触发任何外部 AI 请求。
            assert requests == []
            # AI：默认关闭 → 配置 → 测试连接（固定示例）→ 选消息 → 预览 → 确认 → 清除
            page.click('[data-view="ai"]')
            assert "未配置" in page.inner_text("#ai-status")
            page.fill("#ai-url", "https://api.example.com/v1")
            page.fill("#ai-model", "demo-model")
            page.fill("#ai-key", "sk-test-not-real-123456")
            page.click("#ai-save")
            page.locator("#ai-status").get_by_text("api.example.com", exact=False).wait_for()
            assert page.input_value("#ai-key") == ""
            page.click("#ai-test")
            page.locator("#ai-test-result").get_by_text("连接成功", exact=False).wait_for()
            assert requests and "连接成功" in requests[-1]["body"].decode("utf-8")
            assert "合成演示" not in requests[-1]["body"].decode("utf-8")
            page.click("#ai-load")
            page.locator("#ai-messages .check-line").first.wait_for()
            checks = page.locator("#ai-messages input[type=checkbox]")
            checks.nth(0).check()
            checks.nth(1).check()
            page.select_option("#ai-mode", "summary")
            page.click("#ai-preview")
            page.locator("#ai-preview-panel").wait_for(state="visible")
            preview_text = page.inner_text("#ai-preview-text")
            assert "成员A：" in preview_text and "成员B：" in preview_text
            assert "阿青" not in preview_text and "小林：" not in preview_text
            meta = page.inner_text("#ai-preview-meta")
            assert "2 条" in meta and "demo-model" in meta and "api.example.com" in meta
            snap(page, output, "23-ai-preview")
            before = len(requests)
            page.click("#ai-confirm")
            page.locator("#ai-result-panel").wait_for(state="visible")
            assert len(requests) == before + 1
            sent = json.loads(requests[-1]["body"].decode("utf-8"))
            assert sent["messages"][-1]["content"] == preview_text
            result_text = page.inner_text("#ai-result-text")
            assert "摘要" in result_text and "[#99]" in result_text
            assert "<b>粗体</b>" in result_text
            assert page.locator("#ai-result-text b").count() == 0
            extra = page.inner_text("#ai-result-extra")
            assert "有效引用（本次所选序号）：#1" in extra and "#99" in extra
            assert "sk-test-not-real-123456" not in page.content()
            storage = page.evaluate("() => JSON.stringify({s:sessionStorage,l:localStorage})")
            assert "sk-test-not-real-123456" not in storage
            snap(page, output, "24-ai-result")
            # 待办：无法核实的负责人/期限留空并标待复核
            page.select_option("#ai-mode", "todos")
            page.click("#ai-preview")
            page.locator("#ai-preview-panel").wait_for(state="visible")
            page.click("#ai-confirm")
            page.locator("#ai-result-panel").wait_for(state="visible")
            extra = page.inner_text("#ai-result-extra")
            assert "负责人：小林" in extra and "期限：本周五" in extra
            assert "待复核（留空）" in extra
            snap(page, output, "25-ai-todos")
            page.click("#ai-clear")
            page.locator("#ai-status").get_by_text("未配置", exact=False).wait_for()
            assert app.ai.status()["configured"] is False
            assert "sk-test-not-real-123456" not in json.dumps(app.ai.status())
            page.click("#stop")
            page.get_by_text("本机服务已停止", exact=False).wait_for(timeout=15000)
            thread.join(timeout=15)
            assert app.stopping is True
            browser.close()
    finally:
        web.choose_directory = original_choose
        render_overview.build_overview = original_build
        if thread.is_alive():
            app.shutdown()
            thread.join(timeout=10)
    assert not errors, errors
    print("PASS inprocess: overview failure + rebuild only, backup restore copy, "
          "AI mock transport (preview/confirm/todos/clear), zero external requests")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--launcher-python", default=sys.executable,
                        help="运行 scripts/web_launcher.py 的 Python（默认当前解释器）")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    launcher = [args.launcher_python, "-B", str(REPO / "scripts" / "web_launcher.py")]
    exercise_subprocess(args.output, launcher)
    exercise_inprocess(args.output)


if __name__ == "__main__":
    main()
