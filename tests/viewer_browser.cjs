// 仅打开 pytest 生成的本地页面，禁止联网。
const assert = require("node:assert/strict");
const path = require("node:path");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright");
const file = name => path.join(process.argv[2], name);

async function check(browser) {
  const page = await browser.newPage({offline: true, viewport: {width: 1180, height: 950}});
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("request", req => { if (!req.url().startsWith("file:")) errors.push(req.url()); });
  page.on("dialog", async dialog => { errors.push(dialog.message()); await dialog.dismiss(); });
  const open = name => page.goto(pathToFileURL(file(name)).href);
  const count = selector => page.locator(selector).count();
  const text = selector => page.locator(selector).textContent();
  const click = selector => page.locator(selector).first().click();
  const search = value => page.fill("#query", value);
  const size = async width => {
    await page.setViewportSize({width, height: 844});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
  };

  await open("sample.html");
  assert.equal(await count(".message"), 200);
  assert.equal(await count(".stamp"), 2);
  assert.equal(await count("#sender option"), 4);
  assert.equal(await count("#date option"), 3);
  assert.equal(await text(".system"), "小林修改了群公告");
  assert.equal(await page.locator(".mine .bubble").first().evaluate(n => getComputedStyle(n).backgroundColor),
               "rgb(149, 236, 105)");
  assert.equal(await page.locator(".bubble").first().evaluate(n => getComputedStyle(n).backgroundColor),
               "rgb(255, 255, 255)");
  assert.equal(await count("a"), 2);
  assert.deepEqual(await page.locator('a[target="_blank"][rel="noopener noreferrer"]').evaluateAll(
    nodes => nodes.map(a => a.href)), ["https://example.invalid/map", "https://example.invalid/notes?a=1&b=2"]);
  assert.match(await page.locator(".body").first().textContent(), /\n集合地点  https:/);
  assert.equal(await count("[onerror]"), 0);
  assert.equal(await count(".photo img[loading=lazy]"), 2);
  await page.waitForFunction(() => document.querySelector(".photo img").naturalWidth === 240);
  await page.screenshot({path: file("desktop.png")});
  await size(320);
  await size(390);
  await page.screenshot({path: file("mobile.png")});
  await click(".toggle");
  assert.equal(await count(".entry"), 2);
  assert.match(await text(".entry .quote"), /引用来源未知：第一章/);
  assert.match(await text(".card.open"), /2026-12-03 至 2026-12-06/);
  await click(".toggle");
  assert.equal(await count(".entry:visible"), 0);
  await click(".photo");
  await click("#zoom");
  assert.equal(await text("#zoom"), "适配窗口");
  await page.keyboard.press("Escape");
  assert.equal(await count("dialog[open]"), 0);
  await click(".photo");
  await page.locator("#stage").click({position: {x: 10, y: 10}});
  assert.equal(await count("dialog[open]"), 0);
  await click(".photo");
  await click("#close");
  assert.equal(await count("dialog[open]"), 0);
  await page.selectOption("#kind", "image");
  assert.equal(await count(".message"), 6);
  assert.deepEqual(await page.locator(".caption").allTextContents(), ["原图", "缩略图"]);
  assert.deepEqual(await page.locator(".placeholder").allTextContents(),
    ["[图片]", "[图片(导出失败: decode_failed)]", "[图片(本地缺失)]", "[图片(本地缺失)]"]);
  await click("#reset");
  await search("记录 ");
  await click("#prev");
  assert.equal(await text(".located"), "记录 404");
  await click("#reset");
  await search("摘录[1]");
  assert.equal(await text(".entry mark"), "摘录[1]");
  assert.equal(await count(".entry:visible"), 2);
  await search("周日");
  assert.equal(await text("#hits"), "3 条");
  await page.press("#query", "Enter");
  assert.equal(await text("#hits"), "1/3 条");
  await click("#prev");
  assert.equal(await text("#hits"), "3/3 条");
  await click("#next");
  assert.equal(await text("#hits"), "1/3 条");
  await page.selectOption("#sender", {label: "我"});
  assert.equal(await count(".message"), 1);
  await page.selectOption("#kind", "image");
  assert.equal(await text("#empty"), "没有符合筛选条件的消息");
  await page.selectOption("#kind", "quote");
  await click('[data-target-svrid="901"]');
  assert.equal(await count(".message"), 400);
  assert.equal(await text(".located"), "周日见，记得带上书。");
  await click("#reset");
  await page.selectOption("#date", "2026-12-13");
  assert.equal(await count(".stamp"), 3);
  assert.equal(await text(".located"), "记录 270");
  await page.waitForFunction(() => {
    const rect = document.querySelector(".located")?.getBoundingClientRect();
    return rect && rect.top > document.querySelector("nav").offsetHeight && rect.bottom < innerHeight;
  });
  await click("#reset");
  await click("#more");
  assert.equal(await count(".message"), 400);
  assert.equal(await text("#more"), "加载更多（剩余 5 条）");
  await click("#all");
  assert.equal(await count(".message"), 405);
  assert.equal(await count("footer:visible"), 0);
  await open("empty.html");
  assert.equal(await text("#empty"), "该会话暂无消息");
  await open("calls.html");
  await page.selectOption("#kind", "call");
  assert.equal(await count(".message"), 1);
  assert.equal(await text(".bubble"), "[通话] 通话时长 01:03");
  await open("moved.html");
  await page.waitForSelector("#unavailable:not(:empty)");
  assert.match(await text("#unavailable"), /1 个图片文件无法显示/);
  assert.equal(await text(".placeholder"), "[图片无法显示]");
  await open("names.html");
  assert.equal(await count(".mine"), 2);
  assert.equal(await text(".system"), "群公告已更新");
  await page.selectOption("#sender", {label: "我 (a)"});
  assert.equal(await text(".bubble"), "其他人发言");
  assert.equal(await count(".mine"), 0);
  await page.selectOption("#sender", {label: "系统 (b)"});
  assert.equal(await count(".message"), 2);
  assert.equal(await count(".system"), 0);
  await open("history.html");
  assert.equal(await count(".message"), 200);
  await page.selectOption("#date", "2026-12-02");
  assert.equal(await count(".message"), 400);
  assert.equal(await text(".located"), "第19999条");
  await click("#earlier");
  assert.equal(await count(".message"), 600);
  assert.equal(await page.locator(".body").first().textContent(), "第19400条");
  await page.selectOption("#date", "2026-12-01");
  assert.equal(await text(".located"), "第0条");
  assert.equal(await count(".message"), 200);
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
