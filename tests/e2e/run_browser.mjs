// Node 22+, installed web dependencies and Chromium. All study data lives in a temporary directory.
import assert from "node:assert/strict";
import { verifyLearningWorkflow } from "./workflow_learning.mjs";
import { verifyLearningAttemptReview } from "./learning-attempt-review.mjs";
import { verifyLearningQuizRetry } from "./learning-quiz-retry.mjs";
import { verifyLearningSubmitRetry } from "./learning-submit-retry.mjs";
import { verifyMigration } from "./migration.mjs";
import { verifySourceLibrary } from "./source_library.mjs";
import { verifyMaterials } from "./materials.mjs";
import { completedStudyTurn, submitExplanation } from "./study-run.mjs";
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { delimiter, dirname, join, resolve } from "node:path";
import { createRequire } from "node:module";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { confirmChatRecipient, openNewProject } from "./ui-fixture.mjs";

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const { chromium, expect } = createRequire(join(repo, "web/package.json"))(
  "@playwright/test",
);
const organizer = process.argv.includes("--organizer");
const workflowLearning = process.argv.includes("--workflow-learning");
const migrationDev = workflowLearning || process.argv.includes("--migration-dev");
const migration = migrationDev || process.argv.includes("--migration");
const chatFixture = organizer ? "organizer" : workflowLearning ? "workflow" : migration ? "migration" : null;
const multi = process.argv.includes("--multi-materials");
const real = process.argv.includes("--real-model");
const review = process.argv.includes("--review-old-hint");
const missing = process.argv.includes("--missing-source");
const lostResponse = process.argv.includes("--lost-submit-response");
const studyV2 = process.argv.includes("--learning-study-v2");
const learningAttemptReview = process.argv.includes("--learning-attempt-review");
const learningSubmitRetry = process.argv.includes("--learning-submit-retry");
assert.ok(
  !(learningSubmitRetry || learningAttemptReview) ||
    !(organizer || migration || multi || real || review || missing || lostResponse || (learningSubmitRetry && learningAttemptReview)),
  "Learning recovery scenarios only run with the fixed model and one selected scenario",
);
assert.ok(
  !lostResponse || !(multi || real || review || missing),
  "--lost-submit-response only runs the fixed-model recovery scenario",
);
assert.ok(!migration || !(real || multi || lostResponse || review || missing), "Use the isolated migration fixture");
const data = await mkdtemp(join(tmpdir(), "study-route-browser-test-"));
const server = spawn(
  process.env.STUDYROUTE_PYTHON || join(repo, ".venv/bin/python"),
  [
    join(repo, "tests/e2e/study_server.py"),
    data,
    ...(real ? ["--real-model"] : []),
    ...(multi ? ["--multi-materials"] : []),
    ...(studyV2 ? ["--study-v2"] : []),
    ...(migration || learningSubmitRetry || studyV2 ? ["--migration"] : []),
    ...(migrationDev ? ["--transcript-only"] : []),
    ...(chatFixture ? ["--chat-fixture", chatFixture] : []),
  ],
  { cwd: repo, env: { ...process.env, STUDYROUTE_WEB_DIR: join(repo, "web/dist"), PYTHONPATH: [join(repo, "src"), join(repo, "tests"), process.env.PYTHONPATH].filter(Boolean).join(delimiter) }, stdio: [studyV2 ? "pipe" : "ignore", "pipe", "inherit"] },
);
const serverClosed = once(server, "exit");
const serverOutput = createInterface({ input: server.stdout })[
  Symbol.asyncIterator
]();
let browser;

try {
  const firstLine = await serverOutput.next();
  assert.match(firstLine.value || "", /^http:\/\/127\.0\.0\.1:\d+$/);
  const url = firstLine.value;
  browser = await chromium.launch({ headless: true, chromiumSandbox: true, ...(process.env.STUDYROUTE_CHROME ? {executablePath: process.env.STUDYROUTE_CHROME} : {}) });
  const page = await browser.newPage({
    viewport: { width: 1280, height: 920 },
  });
  if (migrationDev || learningSubmitRetry) {
    await page.context().route("**/*", route =>
      new URL(route.request().url()).origin === url
        ? route.continue() : route.abort("blockedbyclient"));
  }
  page.setDefaultTimeout(20000);
  await page.goto(url);
  await runAcceptance(page, url);
} finally {
  try {
    await browser?.close();
  } finally {
    server.kill("SIGTERM");
    await serverClosed;
    await rm(data, { recursive: true, force: true });
  }
}

async function runAcceptance(page, url) {
  if (process.argv.includes("--source-library")) return verifySourceLibrary(page, url, data, expect);
  if (studyV2) {
    await verifyLearningQuizRetry(page, url, expect, 2, () => server.stdin.write("release\n"));
    await verifyLearningAttemptReview(page, url, expect, 2);
    return;
  }
  if (learningAttemptReview) return verifyLearningAttemptReview(page, url, expect);
  if (learningSubmitRetry) {
    await verifyLearningQuizRetry(page, url, expect);
    return verifyLearningSubmitRetry(page, url, expect);
  }
  if (workflowLearning) return verifyLearningWorkflow(page, url, expect);
  if (organizer) {
    const fixture = (await (await page.request.get(url + "/fixture")).json()).chat_fixture;
    const project = fixture.projects.find(item => item.title === "合成地质观察");
    assert.ok(project, "seeded organizer project");
    const {id} = project;
    await page.goto(url+"/#/projects/"+id+"/organizer");
    await page.getByLabel("标题",{exact:true}).fill("核对砂岩记录");
    await page.getByLabel("日期",{exact:true}).fill("2026-12-08");
    await page.getByRole("button",{name:"保存",exact:true}).click();
    await page.getByRole('link',{name:'日历',exact:true}).click();
    await expect(page).toHaveURL(/tab=calendar/);
    await page.getByLabel('显示月份').fill('2026-12');
    await page.getByRole('button',{name:'2026-12-08',exact:true}).click();
    await expect(page.getByText('核对砂岩记录',{exact:true}).first()).toBeVisible();
    await page.getByRole('link',{name:'学习看板',exact:true}).click();
    const archive = page.waitForRequest(r => r.method() === 'PATCH' && r.url().includes('/organizer/entries/'));
    await page.getByLabel("状态 核对砂岩记录").selectOption("archived");
    assert.deepEqual((await archive).postDataJSON(), {state:'archived'});
    await page.reload();
    await expect(page.getByLabel("状态 核对砂岩记录")).toHaveValue("archived");
    await page.getByRole('link',{name:'导入对话',exact:true}).click();
    await page.getByLabel("来源",{exact:true}).fill("合成讨论");
    await page.getByLabel("内容",{exact:true}).fill("先比较两份记录");
    await page.getByRole("button",{name:"导入对话",exact:true}).click();
    await confirmChatRecipient(page, expect);
    await page.getByText("合成讨论",{exact:true}).click();
    await expect(page.getByText("先比较两份记录",{exact:true})).toBeVisible();
    await page.getByLabel("续聊问题").fill("这段讨论留下什么问题？");
    await page.getByLabel('续聊时允许使用记忆').uncheck();
    const [sent] = await Promise.all([
      page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/runs/activity')),
      page.getByRole("button",{name:"用这份对话续聊"}).click(),
    ]);
    assert.equal(sent.status(), 202);
    const body = sent.request().postDataJSON();
    const {run_id: runId} = await sent.json();
    assert.ok(runId);
    assert.ok(body.import_id && body.session_id);
    assert.equal(body.memory, false);
    assert.equal(body.prompt, '这段讨论留下什么问题？');
    await expect(page).toHaveURL(new RegExp("/activities$"));
    const runUrl = url+"/api/projects/"+id+"/runs/activity/"+runId;
    await expect.poll(async () => (await (await page.request.get(runUrl)).json()).state, {timeout:15000})
      .toBe('completed');
    const activity = await (await page.request.get(url+"/api/projects/"+id+"/activities/"+runId)).json();
    assert.equal(activity.state, 'completed');
    assert.equal(activity.import_id, body.import_id);
    assert.equal(activity.session_id, body.session_id);
    assert.equal(activity.prompt, '这段讨论留下什么问题？');
    assert.ok(activity.output?.text, '导入续聊应保存最终回答');
    const reveal = page.getByRole('button', {name:'打开资料问答内容'});
    await expect(reveal).toBeVisible({timeout:15000});
    await reveal.click();
    await expect(page.getByText(activity.output.text, {exact:true}).first()).toBeVisible({timeout:15000});
    const jobs=await (await page.request.get(url+"/api/projects/"+id+"/activities")).json();
    assert.ok(jobs.some(j=>j.id===runId && j.state==='completed' && j.import_id && j.session_id && j.prompt==="这段讨论留下什么问题？"));
    console.log("任务归档重开、导入来源、续聊最终回答与保存结果通过。");
    return;
  }
  if (migration) return verifyMigration(page, url, expect, { transcriptOnly: migrationDev });
  if (multi) return verifyMaterials(page, data, expect);
  await openNewProject(page, expect);
  await page.getByLabel('工作区名称').fill('汽车转弯');
  await page.getByLabel('学习目标').fill('用自己的话解释转弯时速度是否变化');
  const created = page.waitForResponse(
    (r) => r.url().endsWith("/api/projects") && r.request().method() === "POST",
  );
  await page.getByRole("button", { name: "创建项目" }).click();
  await page.getByRole("link", { name: "引导学习", exact: true }).click();
  await page.getByRole("navigation", { name: "引导学习分区" }).getByRole("link", { name: "路径与复习", exact: true }).click();
  await page.getByRole("link", { name: "开始学习", exact: true }).click();
  const project = await (await created).json();
  assert.ok(project.id);
  const path = "/api/projects/" + project.id;
  const files = lostResponse ? ["速度与方向.pdf"] : ["速度与方向.pdf", "仪表盘观察.pdf"];
  const upload = page.getByLabel("导入学习材料", { exact: true });
  for (const file of files) {
    await expect(upload).toBeEnabled();
    // Pass bytes to Chromium rather than relying on its view of the test runner's filesystem.
    const buffer = await readFile(join(repo, "examples/materials", file));
    const [saved] = await Promise.all([
      page.waitForResponse(
        (r) => new URL(r.url()).pathname === path + "/materials" && r.request().method() === "POST",
      ),
      upload.setInputFiles({ name: file, mimeType: "application/pdf", buffer }),
    ]);
    assert.equal(saved.status(), 201);
    await expect(
      page.getByRole("checkbox", { name: new RegExp(file) }),
    ).toBeChecked();
  }
  if (lostResponse) return verifyLostSubmitResponse(page, url + path, project.id);
  if (missing) {
    assert.ok(real, "缺少依据的浏览器对照需要真实模型");
    await page.getByRole("checkbox", { name: /速度与方向/ }).uncheck();
    await expect(page.getByRole("checkbox", { name: /仪表盘观察/ })).toBeChecked();
  }
  const snapshot = async () =>
    await (await page.request.get(url + path)).json();
  const explanations = [
    "汽车转弯时表针没动，我认为速度没变。我还不明白，请给我一个教材里的提示。",
    "汽车转弯时速率保持不变，但方向变了；速度既有大小也有方向，所以速度发生了变化。",
    "旋转木马上乘客的速率相同，四分之一圈后运动方向不同，因此两个时刻的速度不同。",
  ];
  if (missing) explanations.length = 1;
  if (review) explanations.push("换一个情境，移动方向变了，速度也变了。");
  const observed = [];
  for (const [index, answer] of explanations.entries()) {
    await page.getByLabel("我的解释").fill(answer);
    const turn = await submitExplanation(page, expect);
    assert.equal(turn.state, "completed", turn.error);
    assert.equal(turn.answer, answer);
    if (real) assert.ok(turn.usage.total_tokens > 0);
    if (missing) {
      assert.equal(turn.status, "unconfirmed");
      assert.equal(turn.help_kind, "clarification");
      assert.equal(turn.citations.length, 0);
      assert.match(turn.text, /材料.*缺少.*依据/);
      await expect(page.getByText(turn.text, { exact: true }).first()).toBeVisible();
    }
    observed.push({
      stage: turn.stage,
      status: turn.status,
      action: turn.next_action,
      citations: turn.citations.length,
      tokens: turn.usage.total_tokens,
    });
    await expect(page.getByRole("heading", { name: "助教回复" })).toBeVisible();
    if (turn.citations.length) {
      const cite = turn.citations[0];
      const link = page
        .getByRole("link", { name: new RegExp("第 " + cite.page + " 页") })
        .first();
      await link.scrollIntoViewIfNeeded();
      const preview = await page.request.get(
        new URL(await link.getAttribute("href"), page.url()).href,
      );
      assert.equal(preview.status(), 200);
      assert.ok((await preview.body()).subarray(0, 5).toString() === "%PDF-");
    }
    if (turn.next_action === "verify_in_new_situation") {
      await page
        .getByRole("heading", { name: turn.transfer_prompt, exact: true })
        .scrollIntoViewIfNeeded();
    }
    await expect
      .poll(async () => (await snapshot()).turns.at(-1).delivery, {
        timeout: 7000,
      })
      .toBe("delivered");
    if (index === 0) {
      if (process.env.STUDYROUTE_QA_SCREENSHOT)
        await page.screenshot({ path: process.env.STUDYROUTE_QA_SCREENSHOT });
      await page.reload();
      await expect(
        page.getByRole("heading", { name: "汽车转弯" }),
      ).toBeVisible();
    }
    if (review && index === 1) {
      await page.getByRole("navigation", { name: "引导学习分区" }).getByRole("link", { name: "学习记录", exact: true }).click();
      const seen = page.waitForResponse(
        (r) =>
          r.url().endsWith("/reviews") &&
          r.request().postDataJSON()?.delivery === "delivered",
      );
      await page
        .getByRole("button", { name: "查看先前提示", exact: true })
        .first()
        .click();
      await page
        .getByText("速度既有大小，也有方向。", { exact: true })
        .first()
        .scrollIntoViewIfNeeded();
      assert.equal((await seen).status(), 204);
      await page.getByRole("navigation", { name: "引导学习分区" }).getByRole("link", { name: "继续学习", exact: true }).click();
    }
    if (turn.next_action === "complete_goal") break;
  }
  console.log(
    JSON.stringify({
      mode: missing ? "real-model-missing-source" : real ? "real-model" : "fixed-model",
      turns: observed,
    }),
  );
  if (missing) {
    assert.deepEqual(observed.map((turn) => turn.stage), ["initial"]);
  } else {
    assert.deepEqual(
      observed.map((t) => t.status),
      review
        ? ["unconfirmed", "assisted", "assisted", "independent"]
        : ["unconfirmed", "assisted", "independent"],
    );
    assert.deepEqual(
      observed.map((t) => t.stage),
      review
        ? ["initial", "initial", "transfer", "transfer"]
        : ["initial", "initial", "transfer"],
    );
    assert.ok(observed[0].citations >= 1);
    assert.equal(observed.at(-1).action, "complete_goal");
  }
  await page.getByRole("navigation", { name: "引导学习分区" }).getByRole("link", { name: "学习记录", exact: true }).click();
  await expect(page.getByRole("heading", { name: "学习记录" })).toBeVisible();
  await expect(
    page.getByText(explanations[0], { exact: true }).first(),
  ).toBeVisible();
  assert.equal((await snapshot()).turns.length, observed.length);
}

async function verifyLostSubmitResponse(page, projectUrl, projectId) {
  // The fixed tutor asks for another explanation. This keeps the current
  // question open and the learner's original words visible in study history.
  const answer = "我觉得汽车转弯时速度没变，因为速度表的读数一样。";
  const editor = page.getByRole("textbox", { name: "我的解释" });
  const turnsUrl = projectUrl + "/runs/study";
  const isSubmission = (request) => request.url() === turnsUrl && request.method() === "POST";
  const initialResponse = await page.request.get(projectUrl);
  assert.equal(initialResponse.status(), 200);
  const initial = await initialResponse.json();
  let backend;
  const submissions = [];
  page.on("request", (request) => {
    if (isSubmission(request)) submissions.push(request.postDataJSON());
  });
  await page.route(turnsUrl, async (route) => {
    // Send the original POST exactly once. Drop the response only after the
    // server has replied. The browser itself must observe a transport error.
    const response = await route.fetch({ maxRedirects: 0, maxRetries: 0 });
    backend = { status: response.status(), run: await response.json() };
    await route.abort("connectionreset");
  }, { times: 1 });

  await editor.fill(answer);
  await Promise.all([
    page.waitForEvent("requestfailed", { predicate: isSubmission }),
    page.getByRole("button", { name: "提交解释", exact: true }).click(),
  ]);
  const [submission] = submissions;
  assert.ok(backend, "the backend must reply before the browser connection is reset");
  assert.ok(submission?.submission_id, "capture the workbench's submission key");
  assert.equal(backend.status, 202);
  assert.equal(backend.run.kind, "study");
  const turn = await completedStudyTurn(page, expect, projectUrl, backend.run.run_id);
  assert.equal(turn.state, "completed");
  assert.equal(turn.submission_id, submission.submission_id);
  assert.equal(turn.answer, answer);
  assert.equal(turn.next_action, "ask_for_explanation");
  assert.ok(turn.attempt_id);
  assert.ok(Number.isFinite(turn.submitted_at) && turn.submitted_at > 0);
  console.log(JSON.stringify({
    mode: "lost-submit-response",
    upstreamStatus: backend.status,
    state: turn.state,
    attemptId: turn.attempt_id,
    submittedAt: turn.submitted_at,
  }));
  await expect(page.getByRole("alert")).toContainText("连接中断");
  await expect(page.getByRole("button", { name: "重试提交", exact: true })).toBeEnabled();

  await page.reload();
  const restored = await page.request.get(projectUrl);
  assert.equal(restored.status(), 200);
  const snapshot = await restored.json();
  assert.equal(snapshot.turns.length, 1);
  assert.equal(snapshot.turns[0].id, turn.id);
  assert.equal(snapshot.turns[0].answer, answer);
  assert.equal(snapshot.in_reply_to, turn.id);
  assert.equal(snapshot.question.question_id, initial.question.question_id);
  assert.equal(snapshot.question.question_id, turn.question_id);
  assert.equal(snapshot.prompt, snapshot.question.prompt);
  await expect(page.getByRole("heading", { name: snapshot.question.prompt, exact: true })).toBeVisible();
  await expect(editor).toHaveValue("");
  await expect(page.getByRole("button", { name: "提交解释", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "重试提交", exact: true })).toHaveCount(0);
  await expect.poll(() => page.evaluate((id) => {
    const key = "studyroute.draft." + id;
    return [sessionStorage, localStorage].map((storage) => {
      const draft = JSON.parse(storage.getItem(key) || "null");
      return draft && [draft.answer, draft.pending];
    });
  }, projectId)).toEqual([["", null], ["", null]]);
  await page.getByRole("navigation", { name: "引导学习分区" }).getByRole("link", { name: "学习记录", exact: true }).click();
  await expect(page.getByRole("heading", { name: "学习记录", exact: true })).toBeVisible();
  const record = page.getByText(answer, { exact: true });
  await expect(record).toHaveCount(1);
  await expect(record).toBeVisible();
  assert.equal(submissions.length, 1, "刷新时不得自动重新交卷");

  // Replay the captured HTTP payload outside the page, without a second UI submit.
  const response = await page.request.post(turnsUrl, { data: submission });
  assert.equal(response.status(), 202);
  const replayed = await response.json();
  assert.equal(replayed.state, "completed");
  assert.equal(replayed.run_id, turn.id);
  const history = await completedStudyTurn(page, expect, projectUrl, replayed.run_id);
  assert.equal(history.attempt_id, turn.attempt_id);
  assert.equal(history.submitted_at, turn.submitted_at);

  const { stdout } = await promisify(execFile)(process.env.STUDYROUTE_PYTHON || join(repo, ".venv/bin/python"), ["-B", "-c", `
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

with closing(sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro", uri=True)) as db:
    rows = db.execute(
        "SELECT id, submission_id, state, answer, submitted_at FROM study_turns WHERE project_id=?",
        (sys.argv[2],),
    ).fetchall()
print(json.dumps(rows))
`, join(data, "study-route.sqlite3"), projectId]);
  assert.deepEqual(JSON.parse(stdout), [
    [turn.id, submission.submission_id, "completed", answer, turn.submitted_at],
  ]);
  console.log(JSON.stringify({
    mode: "lost-submit-response",
    recovered: true,
    browserSubmissions: submissions.length,
    databaseRows: 1,
  }));
}
