// 仅打开合成媒体原型页面；静态模式只允许 file:，阅读器模式只允许本机 origin。
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const {pathToFileURL} = require("node:url");
const {chromium} = require("playwright");

async function playAndSeek(page, id, target = 1.25) {
  // preload="none" 时元数据要等 play() 才开始加载，不能先等 readyState。
  await page.click(`[data-play="${id}"]`);
  await page.waitForFunction(id => {
    const el = document.getElementById(id);
    return el && el.currentTime > 0.15 && !el.paused;
  }, id, {timeout: 10000});
  const before = await page.evaluate(id => {
    const el = document.getElementById(id);
    return {paused: el.paused, currentTime: el.currentTime, duration: el.duration, readyState: el.readyState};
  }, id);
  await page.click(`[data-pause="${id}"]`);
  await page.waitForFunction(id => document.getElementById(id).paused, id);
  await page.evaluate(({id, target}) => {
    const el = document.getElementById(id);
    el.currentTime = target;
  }, {id, target});
  await page.waitForFunction(({id, target}) => {
    const el = document.getElementById(id);
    return !el.seeking && el.currentTime >= target - 0.15;
  }, {id, target}, {timeout: 10000});
  const after = await page.evaluate(id => {
    const el = document.getElementById(id);
    return {paused: el.paused, currentTime: el.currentTime, duration: el.duration,
            seeking: el.seeking, videoWidth: el.videoWidth || null, videoHeight: el.videoHeight || null};
  }, id);
  return {played: before.currentTime > 0.15, paused: after.paused,
          seeked: after.currentTime >= target - 0.15, currentTime: after.currentTime,
          duration: after.duration, readyState: before.readyState,
          videoWidth: after.videoWidth, videoHeight: after.videoHeight};
}

async function mediaInfo(page) {
  return page.evaluate(() => ({
    audio: [...document.querySelectorAll("audio")].map(el => ({id: el.id, container: el.dataset.container,
      src: el.getAttribute("src"), preload: el.preload, autoplay: el.autoplay})),
    video: [...document.querySelectorAll("video")].map(el => ({id: el.id, container: el.dataset.container,
      src: el.getAttribute("src"), preload: el.preload, autoplay: el.autoplay,
      unsupported: el.dataset.unsupported || ""})),
    files: [...document.querySelectorAll("li[data-kind=file]")].map(el => el.textContent),
  }));
}

async function runStatic(browser, viewer, resultPath) {
  const page = await browser.newPage({offline: true, viewport: {width: 1100, height: 900}});
  page.setDefaultTimeout(15000);
  const errors = [], requests = [];
  page.on("pageerror", error => errors.push("pageerror:" + error.message));
  page.on("dialog", async dialog => { errors.push("dialog:" + dialog.message()); await dialog.dismiss(); });
  page.on("request", request => {
    requests.push(request.url());
    if (!request.url().startsWith("file:")) errors.push("external:" + request.url());
  });
  await page.goto(pathToFileURL(viewer).href);
  const info = await mediaInfo(page);
  const wav = info.audio.find(item => item.container === "wav");
  const amr = info.audio.find(item => item.container === "amr");
  const mp4 = info.video.find(item => item.container === "mp4");
  const avi = info.video.find(item => item.container === "avi");
  assert.ok(wav && amr && mp4 && avi, "合成媒体控件不完整");
  const wavResult = await playAndSeek(page, wav.id);
  const amrResult = await playAndSeek(page, amr.id);
  const mp4Result = await playAndSeek(page, mp4.id);
  await page.click(`[data-play="${wav.id}"]`);
  await page.waitForFunction(id => document.getElementById(id).currentTime > 0.1, wav.id);
  await page.click(`[data-play="${mp4.id}"]`);
  await page.waitForFunction(id => document.getElementById(id).currentTime > 0.1, mp4.id);
  const wavPausedByVideo = await page.evaluate(id => document.getElementById(id).paused, wav.id);
  await page.click(`[data-pause="${mp4.id}"]`);
  const aviInfo = await page.evaluate(() => {
    const el = document.querySelector('video[data-container="avi"]');
    if (!el) return null;
    el.load();
    return {canPlayType: el.canPlayType("video/x-msvideo"), unsupported: el.dataset.unsupported || ""};
  });
  await page.waitForTimeout(800);
  const aviError = await page.evaluate(() => {
    const el = document.querySelector('video[data-container="avi"]');
    return el && el.error ? {code: el.error.code, message: el.error.message} : null;
  });
  const probeErrors = await page.evaluate(() => window.__probeErrors || []);
  const preloadNone = [...info.audio, ...info.video].every(item => item.preload === "none" && item.autoplay === false);
  const result = {mode: "static", info, wav: wavResult, amr: amrResult, mp4: mp4Result,
    avi: {...aviInfo, error: aviError}, wavPausedByVideo, preloadNone, probeErrors, requests, errors,
    ok: errors.length === 0 && wavResult.played && wavResult.seeked && amrResult.played && amrResult.seeked
        && mp4Result.played && mp4Result.seeked && wavPausedByVideo && preloadNone};
  fs.writeFileSync(resultPath, JSON.stringify(result, null, 2), "utf8");
  return result;
}

async function runReader(browser, url, downloadDir, resultPath) {
  const parsed = new URL(url);
  const base = parsed.origin;
  const page = await browser.newPage({viewport: {width: 1100, height: 900}});
  page.setDefaultTimeout(15000);
  const errors = [], requests = [];
  page.on("pageerror", error => errors.push("pageerror:" + error.message));
  page.on("dialog", async dialog => { errors.push("dialog:" + dialog.message()); await dialog.dismiss(); });
  page.on("request", request => {
    requests.push(request.url());
    if (!request.url().startsWith(base)) errors.push("external:" + request.url());
  });
  await page.route("**/*", route => {
    const requestUrl = route.request().url();
    if (requestUrl.startsWith(base)) return route.continue();
    errors.push("blocked:" + requestUrl);
    return route.abort();
  });
  await page.goto(url);
  const info = await mediaInfo(page);
  const wav = info.audio.find(item => item.container === "wav");
  const amr = info.audio.find(item => item.container === "amr");
  const mp4 = info.video.find(item => item.container === "mp4");
  assert.ok(wav && amr && mp4, "阅读器媒体控件不完整");
  const wavResult = await playAndSeek(page, wav.id);
  const amrResult = await playAndSeek(page, amr.id);
  const mp4Result = await playAndSeek(page, mp4.id);
  const [download] = await Promise.all([
    page.waitForEvent("download", {timeout: 15000}),
    page.click("#download-report"),
  ]);
  const suggested = download.suggestedFilename();
  const saved = path.join(downloadDir, suggested);
  await download.saveAs(saved);
  const data = fs.readFileSync(saved);
  const downloadResult = {name: suggested, bytes: data.length,
    sha256: crypto.createHash("sha256").update(data).digest("hex"), path: saved};
  const probeErrors = await page.evaluate(() => window.__probeErrors || []);
  const result = {mode: "reader", info, wav: wavResult, amr: amrResult, mp4: mp4Result,
    download: downloadResult, probeErrors, requests, errors,
    ok: errors.length === 0 && wavResult.played && wavResult.seeked && amrResult.played && amrResult.seeked
        && mp4Result.played && mp4Result.seeked};
  fs.writeFileSync(resultPath, JSON.stringify(result, null, 2), "utf8");
  return result;
}

(async () => {
  const [mode, target, ...rest] = process.argv.slice(2);
  let browser;
  try {
    browser = await chromium.launch({channel: "chrome", headless: true});
  } catch (error) {
    if (/not found|doesn't exist/i.test(error.message)) return process.exitCode = 77;
    throw error;
  }
  try {
    let result;
    if (mode === "static") result = await runStatic(browser, target, rest[0]);
    else if (mode === "reader") result = await runReader(browser, target, rest[0], rest[1]);
    else throw new Error("unknown mode");
    console.log(JSON.stringify(result));
    if (!result.ok) process.exitCode = 1;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.stack || error); process.exitCode = 1; });
