// 仅打开 pytest 生成的本地资料库网页，禁止联网。
const assert = require("node:assert/strict");
const path = require("node:path");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright");
const file = name => path.join(process.argv[2], name);

(async () => {
  let browser;
  try {
    browser = await chromium.launch({channel: "chrome", headless: true});
  } catch (error) {
    if (/not found|doesn't exist/i.test(error.message)) return process.exitCode = 77;
    throw error;
  }
  try {
    const page = await browser.newPage({offline: true, viewport: {width: 1180, height: 950}});
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    page.on("request", req => { if (!req.url().startsWith("file:")) errors.push(req.url()); });
    page.on("dialog", async dialog => { errors.push(dialog.message()); await dialog.dismiss(); });
    await page.goto(pathToFileURL(file("archive.html")).href);
    assert.equal(await page.locator(".message").count(), 200);
    const info = await page.locator("#archive-info").textContent();
    assert.match(info, /内容生成时间/);
    assert.match(info, /已归档消息 1000 条/);
    assert.match(info, /待核对 1 条/);
    assert.match(info, /已知缺口 1 段/);
    assert.match(await page.locator(".summary").textContent(), /1000 条归档消息/);
    await page.selectOption("#date", "2026-12-02");
    assert.equal(await page.locator(".message").count(), 400);
    assert.equal(await page.locator(".located").textContent(), "第二天第一条");
    await page.click("#reset");
    await page.fill("#query", "最后一条");
    assert.equal(await page.locator("#hits").textContent(), "1 条");
    await page.click("#reset");
    await page.locator(".photo").first().scrollIntoViewIfNeeded();
    await page.locator(".photo img").first().waitFor();
    await page.waitForFunction(() => document.querySelector(".photo img").naturalWidth > 0);
    await page.locator(".photo").first().click();
    assert.equal(await page.locator("dialog[open]").count(), 1);
    await page.keyboard.press("Escape");
    assert.equal(await page.locator("dialog[open]").count(), 0);
    // v4.1：URL 查询参数可带关键词与服务端 ID 定位，无参数行为不变。
    await page.goto(pathToFileURL(file("archive.html")).href + "?q=" + encodeURIComponent("最后一条") + "&focus=2000");
    assert.equal(await page.locator("#query").inputValue(), "最后一条");
    assert.equal(await page.locator("#hits").textContent(), "1/1 条");
    assert.equal(await page.locator(".located").textContent(), "最后一条");
    assert.equal(await page.locator("#back").isHidden(), true);
    // 无 server_id 的旧记录使用稳定序号 row:<从 0 开始的序号>
    await page.goto(pathToFileURL(file("archive.html")).href + "?q=" + encodeURIComponent("第二天第一条") + "&focus=row%3A500");
    assert.equal(await page.locator(".located").textContent(), "第二天第一条");
    // 从阅读器进入时显示返回资料库入口
    await page.goto(pathToFileURL(file("archive.html")).href + "?reader=1&token=test-token");
    assert.equal(await page.locator("#back").isVisible(), true);
    assert.match(await page.locator("#back").getAttribute("href"), /\/\?token=test-token$/);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
