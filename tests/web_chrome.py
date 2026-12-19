"""Run with Python Playwright + local Chrome. Only temporary synthetic data."""
import argparse
from pathlib import Path
import subprocess
import tempfile
from playwright.sync_api import sync_playwright


def exercise(cmd, output):
    output.mkdir(parents=True, exist_ok=True)
    errors = []
    with tempfile.TemporaryDirectory() as work, sync_playwright() as playwright:
        process = subprocess.Popen([*cmd, "--no-browser", "--data-dir", work],
                                   stdout=subprocess.PIPE, text=True)
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        try:
            url = process.stdout.readline().strip()
            assert url.startswith("http://127.0.0.1:")
            ctx = browser.new_context(viewport={"width":1280,"height":820})
            def route(r):
                if r.request.url.startswith(("http://127.0.0.1:", "file://")):
                    return r.continue_()
                errors.append(r.request.url.split(":")[0])
                r.abort()
            ctx.route("**/*", route)
            ctx.on("console", lambda m: errors.append(m.text) if m.type=="error" else None)
            ctx.on("weberror", lambda e: errors.append(str(e.error)))
            ctx.on("response", lambda r: errors.append((r.status,r.url.split("?")[0])) if r.status>=400 else None)
            page = ctx.new_page()
            page.set_default_timeout(12000)
            page.on("dialog", lambda d:d.accept())
            page.goto(url)
            def snap(name, target=page):
                target.screenshot(path=output/(name+".png"),full_page=True)
                assert target.evaluate("document.documentElement.scrollWidth <= innerWidth")
            def done():
                page.locator("#dismiss").wait_for()
                assert page.locator("#stage").inner_text()=="完成", page.locator("#summary").inner_text()
            page.locator("#first").wait_for()
            snap("01-start")
            page.click("#first")
            page.fill("#name","项目讨论")
            page.click("#save")
            page.locator("#demo").wait_for()
            snap("02-library")
            for i in (1,2):
                page.click("#demo")
                page.locator("#apply").wait_for()
                assert f"新增 {6 if i==1 else 0}" in page.inner_text("#summary")
                snap("03-preview"+str(i))
                page.click("#apply")
                page.locator("#apply").wait_for(state="hidden")
                done()
                assert "6 条消息" in page.inner_text("#counts")
            page.reload()
            page.locator("#chats .line").wait_for()
            snap("04-chats")
            page.set_viewport_size({"width":390,"height":844})
            snap("05-mobile")
            page.set_viewport_size({"width":1280,"height":820})
            for selector,name in [("#chats button:first-of-type","chat"),('[data-page="/search"]',"search"),
                                  ('[data-page="/media"]',"media"),('[data-page="/stats"]',"stats")]:
                with ctx.expect_page() as opened:
                    page.locator(selector).first.click()
                tab = opened.value
                tab.wait_for_load_state()
                if name=="chat":
                    tab.wait_for_function("Array.from(document.images).some(i=>i.naturalWidth>0)")
                    tab.locator("audio").first.evaluate("a=>{a.muted=true;return a.play()}")
                if name=="media":
                    tab.locator("audio").first.evaluate("a=>{a.muted=true;return a.play()}")
                if name=="search":
                    tab.fill("#search-q","合同")
                    tab.press("#search-q","Enter")
                    tab.locator("mark").first.wait_for(timeout=5000)
                tab.wait_for_timeout(400)
                snap("06-"+name,tab)
                tab.close()
            page.get_by_role("button",name="导出",exact=True).click()
            page.locator("#open").wait_for()
            snap("07-export")
            page.click('[data-view="tools"]')
            page.click('[data-run="backup"]')
            page.locator("#summary").get_by_text("备份完成",exact=False).wait_for()
            snap("08-backup")
            page.click("#dismiss")
            page.click('[data-view="env"]')
            snap("09-check")
            page.click("#stop")
            assert process.wait(timeout=10)==0
            html=next((Path(work)/"exports").rglob("*.html"))
            page.goto(html.as_uri())
            page.wait_for_timeout(500)
            assert "合同" in page.inner_text("body")
            snap("10-offline")
            assert not errors, errors
            print("PASS: Chrome, 6 messages, duplicate replay, reader/search/media/stats, backup, offline export, zero external requests")
        finally:
            if errors:
                print(errors)
            browser.close()
            if process.poll() is None:
                process.terminate()
                process.wait()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("output",type=Path)
    parser.add_argument("command",nargs=argparse.REMAINDER)
    args=parser.parse_args()
    exercise(args.command,args.output)
