// 仅打开 pytest 生成的本地“全部聊天.html”，禁止联网。
const assert = require("node:assert/strict");
const path = require("node:path");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright");
const root = process.argv[2];
const pageUrl = pathToFileURL(path.join(root, "全部聊天.html")).href;
const URL = "https://example.invalid/notes?a=1&b=2";

async function check(browser) {
  const page = await browser.newPage({offline: true, viewport: {width: 1180, height: 900}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (!request.url().startsWith("file:")) errors.push(request.url()); });
  page.on("dialog", async dialog => { errors.push(dialog.message()); await dialog.dismiss(); });
  const count = selector => page.locator(selector).count();
  const text = selector => page.locator(selector).textContent();
  const click = selector => page.locator(selector).first().click();
  const hasText = async (selector, value) => assert.match(await text(selector), value);
  const open = async (url = pageUrl) => { await page.goto(url); await page.waitForLoadState("load"); };

  await open();
  assert.equal(await page.locator("#overview").isVisible(), true);
  assert.equal(await page.locator("#chat-view").isVisible(), false);
  assert.equal(await text("#brand-summary"), "3 个会话 · 19 条消息");
  await hasText("#totals", /3个会话/);
  await hasText("#totals", /19条消息/);
  await hasText("#totals", /3\/3校验通过/);
  await hasText("#totals", /1个会话部分完成/);
  await hasText("#totals", /3条其他媒体未提取/);
  assert.deepEqual(await page.locator("#check-filters button").allTextContents(),
    ["全部 3", "有消息 2", "无消息 1", "需留意 2"]);
  assert.deepEqual(await page.locator("#overview-list .check-name").allTextContents(),
    ["部分会话", "阅读小组", "空会话"]);
  assert.equal(await count("#overview-list .check-row"), 3);
  await hasText("#overview-list .check-row >> nth=0", /部分完成/);
  await hasText("#overview-list .check-row >> nth=0", /其他媒体未提取 3/);
  await hasText("#overview-list .check-row >> nth=1", /校验通过/);
  await hasText("#overview-list .check-row >> nth=1", /图片 1\/2/);
  await click('#check-filters button[data-check="active"]');
  assert.equal(await count("#overview-list .check-row"), 2);
  await click('#check-filters button[data-check="empty"]');
  assert.deepEqual(await page.locator("#overview-list .check-name").allTextContents(), ["空会话"]);
  await click('#check-filters button[data-check="attention"]');
  assert.deepEqual(await page.locator("#overview-list .check-name").allTextContents(), ["部分会话", "阅读小组"]);
  await click('#check-filters button[data-check="all"]');
  assert.equal(await count("#overview-list .check-row"), 3);
  await page.screenshot({path: path.join(root, "overview-desktop.png")});

  // 无消息会话：默认折叠，展开后可打开。
  assert.equal(await text(".empty-chats summary"), "无消息的会话（1）");
  await click(".empty-chats summary");
  assert.equal(await count(".empty-chats .chat-item"), 1);
  await click(".empty-chats .chat-item");
  assert.equal(await text("#chat-title"), "空会话");
  assert.equal(await text("#empty"), "该会话在这个时间段没有消息");
  await click("#back");

  // 部分完成会话：检查徽标与单条消息。
  await click("#overview-list .check-row >> nth=0");
  assert.equal(await page.locator("#chat-view").isVisible(), true);
  assert.equal(await page.locator("#overview").isVisible(), false);
  assert.equal(await text("#chat-title"), "部分会话");
  await hasText("#chat-badges", /部分完成/);
  await hasText("#chat-badges", /其他媒体未提取 3 条/);
  assert.equal(await count(".message"), 1);
  assert.equal(await text(".bubble"), "部分完成的消息");
  await click("#back");
  assert.equal(await page.locator("#overview").isVisible(), true);

  // 有图片、引用、合并转发和链接的群聊。
  await page.locator(".chat-item", {hasText: "阅读小组"}).click();
  assert.equal(await text("#chat-title"), "阅读小组");
  assert.equal(await count(".message"), 18);
  assert.equal(await count(".stamp"), 2);
  assert.equal(await text(".system"), "小林修改了群公告");
  assert.equal(await page.locator(".mine .bubble").first().evaluate(node => getComputedStyle(node).backgroundColor),
               "rgb(149, 236, 105)");
  assert.deepEqual(await page.locator('a[target="_blank"]').evaluateAll(
    nodes => nodes.map(anchor => anchor.getAttribute("href"))), [URL, URL]);
  assert.equal(await count('a[href^="javascript"]'), 0);
  await hasText('.bubble:has-text("javascript:bad")', /javascript:bad file:\/\/\/secret/);

  await page.selectOption("#kind", "image");
  assert.equal(await count(".message"), 2);
  assert.equal(await count(".photo img"), 1);
  assert.deepEqual(await page.locator(".placeholder").allTextContents(), ["[图片(本地缺失)]"]);
  await page.waitForFunction(() => document.querySelector(".photo img")?.naturalWidth === 240);
  await click(".photo");
  assert.equal(await count("dialog[open]"), 1);
  await click("#zoom");
  assert.equal(await text("#zoom"), "适配窗口");
  await page.keyboard.press("Escape");
  assert.equal(await count("dialog[open]"), 0);
  await click("#reset");

  // 引用跳转原消息。
  await click("button.quote");
  await hasText(".located", /周日见，记得带上书/);
  await click("#reset");

  // 合并转发展开与收起。
  await click(".toggle");
  assert.equal(await count(".entry"), 2);
  await hasText(".card.open", /2026-12-03 至 2026-12-06/);
  assert.match(await page.locator(".card.open").textContent(), /摘录\[1\]/);
  await click(".toggle");
  assert.equal(await count(".entry:visible"), 0);

  // 当前会话搜索、发言人筛选、日期跳转。
  await page.fill("#query", "周日");
  assert.equal(await text("#hits"), "2 条");
  await page.press("#query", "Enter");
  assert.equal(await text("#hits"), "1/2 条");
  await click("#next");
  await hasText(".located", /九点可以吗/);
  await click("#reset");
  await page.selectOption("#sender", {label: "我"});
  assert.equal(await count(".message"), 3);
  await page.selectOption("#sender", "");
  await page.selectOption("#date", "2026-12-13");
  await page.waitForFunction(() => document.querySelector(".located")?.textContent.includes("原图"));
  assert.equal(await page.locator("#date").inputValue(), "2026-12-13");
  await click("#reset");

  // 跨会话搜索：点击结果打开对应会话并定位高亮。
  await page.fill("#global-query", "部分完成的消息");
  await page.waitForSelector("#global-results:not([hidden])");
  await page.waitForFunction(() => document.querySelectorAll("#global-hits .hit").length === 1);
  assert.equal(await page.locator("#side-nav").isVisible(), false);
  assert.equal(await text("#global-summary"), "找到 1 条消息，来自 1 个会话");
  assert.equal(await page.locator("#global-hits mark").first().textContent(), "部分完成的消息");
  await click("#global-hits .hit");
  assert.equal(await text("#chat-title"), "部分会话");
  assert.equal(await page.locator("#query").inputValue(), "部分完成的消息");
  await hasText(".located", /部分完成的消息/);
  assert.equal(await text("#hits"), "1/1 条");

  await page.fill("#global-query", "周日");
  await page.waitForFunction(() => document.querySelectorAll("#global-hits .hit").length === 2);
  assert.equal(await text("#global-summary"), "找到 2 条消息，来自 1 个会话");
  await click("#global-hits .hit");
  assert.equal(await text("#chat-title"), "阅读小组");
  assert.equal(await page.locator("#query").inputValue(), "周日");
  await hasText(".located", /周日见/);
  assert.equal(await text("#hits"), "1/2 条");
  await click("#global-clear");
  assert.equal(await page.locator("#side-nav").isVisible(), true);
  assert.equal(await page.locator("#global-results").isVisible(), false);
  assert.equal(await page.locator("#global-query").inputValue(), "");

  // 手机宽度不产生横向溢出，返回总览仍正常。
  await click("#overview-btn");
  await page.setViewportSize({width: 390, height: 844});
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  await page.screenshot({path: path.join(root, "overview-mobile.png")});
  await page.locator(".chat-item", {hasText: "阅读小组"}).click();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);
  await page.setViewportSize({width: 320, height: 760});
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);
  await click("#back");
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 320);

  // 直接打开带 #chat= 的地址仍进入对应会话。
  await page.setViewportSize({width: 1180, height: 900});
  await open(pageUrl + "#chat=" + encodeURIComponent("阅读小组_20261220_000000_aaaaaa"));
  assert.equal(await page.locator("#chat-view").isVisible(), true);
  assert.equal(await text("#chat-title"), "阅读小组");
  assert.equal(await count(".message"), 18);
  assert.deepEqual(errors, []);
}

(async () => {
  let browser;
  try {
    browser = await chromium.launch({channel: "chrome", headless: true});
  } catch (error) {
    if (/not found|doesn't exist/i.test(error.message)) return process.exitCode = 77;
    throw error;
  }
  try { await check(browser); } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
