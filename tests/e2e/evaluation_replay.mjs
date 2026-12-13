// Optional acceptance only. Create real synthetic journals, then use the public CLI.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const python = (args, env = process.env) =>
  execFileSync("python", args, { cwd: repo, env, encoding: "utf8" }).trim();
if (!python(["-c", "import shutil; print(shutil.which('langfuse-lite') or '')"]) ||
    process.env.STUDYROUTE_DISABLE_REPLAY === "1") {
  console.log("未测本机回放，Lite 未安装或已停用。");
  process.exit(0);
}

const { chromium, expect } = createRequire(join(repo, "web/package.json"))("@playwright/test");
const root = await mkdtemp(join(tmpdir(), "studyroute-replay-"));
const env = { ...process.env, STUDYROUTE_EVAL_HOME: root, PYTHONPATH: join(repo, "tests") };
let browser;
try {
  const batches = JSON.parse(python(["-c", [
    "import json, os",
    "from pathlib import Path",
    "from evaluation.test_replay_export import sample",
    "root = Path(os.environ['STUDYROUTE_EVAL_HOME'])",
    "print(json.dumps([sample(root, wrong=b).batch for b in (False, True)]))",
  ].join("\n")], env));
  const allowed = new Set();
  const unexpected = [];
  browser = await chromium.launch();
  const ctx = await browser.newContext({ offline: true, serviceWorkers: "block" });
  ctx.on("request", req => { if (!allowed.has(req.url())) unexpected.push(req.url()); });
  const page = await ctx.newPage();
  page.on("pageerror", err => unexpected.push(err.message));
  for (const [index, batch] of batches.entries()) {
    const journal = join(root, batch, "journal.sqlite3");
    const before = await readFile(journal);
    const result = JSON.parse(python(["-m", "evals", "replay", batch, "--case", "B01", "--ordinal", "1"], env));
    assert.equal(batch, result.batch);
    assert.match(result.file, /^replay-[0-9a-f]{12}\.html$/);
    const path = join(root, batch, result.file);
    assert.equal((await stat(path)).mode & 0o777, 0o600);
    assert.ok(before.equals(await readFile(journal)), "回放改写了原账本");
    const url = pathToFileURL(path).href;
    allowed.add(url);
    await page.goto(url);
    await expect(page.locator(".tree .node")).toHaveCount(6);
    await page.locator(".tree .node").filter({ hasText: "回答" }).click();
    await expect(page.locator("#detail h3")).toHaveText("回答");
    await expect(page.locator("#detail pre").nth(0)).toContainText("第 2 页 · MICA730");
    const code = index ? "MICA999" : "MICA730";
    await expect(page.locator("#detail pre").nth(1)).toHaveText(code);
    await expect(page.locator('a[href^="http"], #move-open')).toHaveCount(0);
    console.log(`B01 · 输入 MICA730 · 输出 ${code} · 断网回放通过`);
  }
  assert.deepEqual(unexpected, []);
} finally {
  await browser?.close();
  await rm(root, { recursive: true, force: true });
}
