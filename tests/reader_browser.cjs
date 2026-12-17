// 仅访问 pytest 启动的本机阅读器；断言无外部请求、无脚本执行、无页面错误。
const assert = require("node:assert/strict");
const {chromium} = require("playwright");

(async () => {
  let browser;
  try {
    browser = await chromium.launch({channel: "chrome", headless: true});
  } catch (error) {
    if (/not found|doesn't exist/i.test(error.message)) return process.exitCode = 77;
    throw error;
  }
  try {
    const url = process.argv[2];
    const parsed = new URL(url);
    const base = parsed.origin;
    const token = parsed.searchParams.get("token");
    const withToken = pathname => base + pathname + "?token=" + encodeURIComponent(token);
    const page = await browser.newPage({viewport: {width: 1280, height: 950}});
    page.setDefaultTimeout(10000);
    const errors = [], requests = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("dialog", async dialog => { errors.push("dialog:" + dialog.message()); await dialog.dismiss(); });
    page.on("request", request => {
      requests.push(request.url());
      if (!request.url().startsWith(base)) errors.push("external:" + request.url());
    });

    await page.goto(url);
    await page.waitForSelector("#chat-list .chat-card");
    assert.equal(await page.locator("#chat-list .chat-card").count(), 3);
    assert.match(await page.locator("#overview-cards").textContent(), /会话/);
    assert.match(await page.locator("#overview-cards").textContent(), /消息/);
    assert.match(await page.locator("#category-tabs").textContent(), /公司工作/);

    await page.getByRole("tab", {name: /公司工作/}).click();
    await page.waitForFunction(() => document.querySelectorAll("#chat-list .chat-card").length === 1);
    assert.match(await page.locator("#chat-list").textContent(), /产品研发群/);
    await page.getByRole("tab", {name: /^全部/}).click();
    await page.waitForFunction(() => document.querySelectorAll("#chat-list .chat-card").length === 3);

    await page.fill("#search-q", "合同");
    await page.click("#search-form button[type=submit]");
    await page.waitForSelector("#search-results .result");
    assert.equal(await page.locator("#search-results .result").count(), 4);
    assert.match(await page.locator("#search-summary").textContent(), /4/);
    assert.match(await page.locator("#search-mode").textContent(), /LIKE/);
    await page.locator("#search-results .result .jump").first().click();
    await page.waitForURL(/\/chat\//);
    await page.waitForSelector("#query");
    assert.equal(await page.locator("#query").inputValue(), "合同");
    await page.waitForSelector(".located");
    assert.match(await page.locator(".located").textContent(), /合同/);
    assert.equal(await page.locator("#back").isVisible(), true);
    assert.match(await page.locator("#back").getAttribute("href"), /token=/);

    await page.goto(withToken("/images"));
    await page.waitForSelector(".image-card");
    assert.equal(await page.locator(".image-card").count(), 1);
    await page.locator(".image-card img").first().scrollIntoViewIfNeeded();
    await page.waitForFunction(() => document.querySelector(".image-card img").naturalWidth > 0);
    await page.locator(".image-card").first().click();
    await page.waitForSelector("dialog[open]");
    assert.match(await page.locator("#lightbox-jump").getAttribute("href"), /\/chat\//);
    await page.click("#lightbox-close");
    await page.waitForFunction(() => !document.querySelector("dialog[open]"));

    await page.goto(withToken("/stats"));
    await page.waitForSelector("#stats-overview .stat-box");
    await page.selectOption("#stats-chat", {label: "产品研发群"});
    await page.waitForSelector("#stats-content .chart-card");
    assert.ok(await page.locator("#stats-content .chart-card").count() >= 5);
    assert.match(await page.locator("#stats-content").textContent(), /月度消息趋势/);
    assert.match(await page.locator("#stats-content").textContent(), /发言人排行/);

    await page.goto(url);
    await page.waitForSelector("#chat-list .chat-card");
    await page.fill("#search-q", "安全测试");
    await page.click("#search-form button[type=submit]");
    await page.waitForSelector("#search-results .result");
    assert.match(await page.locator("#search-results").textContent(), /onerror/);
    assert.equal(await page.locator("#search-results img").count(), 0);
    assert.equal(await page.locator("#search-results script").count(), 0);
    assert.deepEqual(errors, []);
    assert.ok(requests.length > 0 && requests.every(item => item.startsWith(base)));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
