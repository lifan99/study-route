// Exercise the stand-alone artifact itself. No StudyRoute server or provider.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const { chromium, expect } = createRequire(join(repo, "web/package.json"))("@playwright/test");
const directory = await mkdtemp(join(tmpdir(), "studyroute-report-"));
let browser;
try {
  execFileSync("python", ["-c", [
    "import sys",
    "from pathlib import Path",
    "from evaluation.test_report import browser_samples",
    "from evaluation.test_stage_report import stage_browser_samples",
    "browser_samples(Path(sys.argv[1]))",
    "stage_browser_samples(Path(sys.argv[1]))",
  ].join("\n"), directory], {cwd: repo, env: {...process.env, PYTHONPATH: join(repo, "tests")}});
  browser = await chromium.launch();
  const context = await browser.newContext({offline: true});
  const page = await context.newPage();
  const unexpectedRequests = [], executedPayloads = [], errors = [];
  const file = name => pathToFileURL(join(directory, name)).href;
  const allowed = [file("report.html"), file("empty.html"), file("revised.html"), file("stages.html"), file("untriggered.html")];
  page.on("request", request => {
    if (!allowed.includes(request.url())) unexpectedRequests.push(request.url());
  });
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", msg => { if (msg.type() === "error") errors.push(msg.text()); });
  await page.exposeFunction("pwned", () => executedPayloads.push("script"));
  await page.goto(allowed[0]);
  await expect(page.getByRole("heading", {name: "任务测评"})).toBeVisible();
  await expect(page.locator("body")).toContainText("离线演练");
  await expect(page.locator("body")).toContainText("仍不稳定");
  await expect(page.locator("body")).toContainText("本次出现波动");
  await expect(page.locator("body")).toContainText("首试退步");
  const cases = page.locator("#cases > details");
  await expect(cases).toHaveCount(6);
  for (const [name, label, count] of [
    ["题类","多轮连续任务",2],["原因","回答与引用",1],
    ["工具","search_materials",1],["严重度","需排查",1],
  ]) {
    await page.getByRole("combobox", {name}).selectOption({label});
    await expect(cases).toHaveCount(count);
  }
  const summary = cases.locator(":scope > summary");
  await summary.focus();
  await page.keyboard.press("Enter");
  await expect(cases).toContainText("独立 2/3");
  await expect(cases).toContainText("交付 3/3");
  await expect(cases).toContainText("纠错 1/1");
  await expect(cases).toContainText("标准查询不唯一");
  await expect(cases).toContainText("原查询未命中");
  await expect(cases).toContainText("标准查询第 2 位");
  await expect(cases).toContainText("服务渠道不同");
  await expect(cases).toContainText("思考档位不同");
  await expect(cases).toContainText("路径不同");
  await expect(cases).toContainText("核对交付稿");
  await expect(cases).toContainText("javascript:alert(1)");
  await expect(page.locator("img, a, iframe, link")).toHaveCount(0);
  await page.setViewportSize({width: 360, height: 760});
  await page.evaluate(() => { for (const el of document.querySelectorAll("details")) el.open = true; });
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.getByRole("button",{name:"清空筛选"}).click();
  await expect(cases).toHaveCount(6);
  await page.goto(allowed[1]);
  await expect(page.locator("body")).toContainText("暂无可判样本");
  await expect(page.locator("body")).toContainText("未开始");
  await expect(page.locator(".metric").first()).toContainText("暂无可判样本");
  await expect(page.locator(".metric").first()).not.toContainText("0%");
  await expect(page.locator(".metric").nth(1)).toContainText("0/1");
  await page.goto(allowed[2]);
  const reviewed = cases.filter({hasText:"G01"});
  await reviewed.locator("summary").first().click();
  await expect(reviewed).toContainText("原判 · 独立失败 · 交付待复核 · 纠错待复核");
  await expect(reviewed).toContainText("复判 · 独立失败 · 交付成功 · 纠错成功");
  await expect(reviewed).toContainText("重复供证");
  await expect(reviewed).toContainText("search_materials → kb_files");
  await expect(reviewed).toContainText("阶段输出有变化");
  await expect(reviewed).toContainText("对照未领取名额");
  await expect(reviewed).toContainText("未获授权");
  for (const id of ["A02","G02"]) {
    const row = cases.filter({hasText:id});
    await row.locator("summary").first().click();
    await expect(row.getByText("规则重评 标准二　证据不足，需重测")).toBeVisible();
  }
  await expect(page.locator("body")).not.toContainText("损坏内容请勿显示");
  await page.goto(allowed[3]);
  const metrics = page.locator(".metrics");
  await expect(metrics).toContainText("0/1");
  await expect(metrics).toContainText("100%");
  await expect(page.locator(".line")).toContainText("提示后交付　1/1");
  await expect(page.locator(".history")).toContainText("不可比");
  await expect(page.locator(".history")).toContainText("题目修订");
  await cases.locator(":scope > summary").click();
  await expect(cases.getByText("首次作答 · 失败", {exact:false})).toBeVisible();
  await expect(cases.getByText("第 1 次提示后 · 失败", {exact:false})).toBeVisible();
  await expect(cases.getByText("第 2 次提示后 · 通过", {exact:false})).toBeVisible();
  await expect(cases).toContainText("独立失败");
  await expect(cases).toContainText("交付成功");
  await page.goto(allowed[4]);
  await cases.locator(":scope > summary").click();
  await expect(cases.getByText("应变　未触发", {exact:false})).toBeVisible();
  await expect(metrics).toContainText("1/1");
  assert.deepEqual(errors, []);
  assert.equal(unexpectedRequests.length, 0);
  assert.equal(executedPayloads.length, 0);
  console.log("Chromium file: 4 filters, keyboard, narrow screen, empty sample, review, remeasurement, v2 stage decisions and coverage. 0 unexpected requests, 0 executed payloads.");
} finally {
  await browser?.close();
  await rm(directory, {recursive:true,force:true});
}
