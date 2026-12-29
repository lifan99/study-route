// Drive one built chat instance. The parent observes checkpoints, never supplies a response.
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {createRequire} from "node:module";
import {createInterface} from "node:readline";

const {chromium, expect} = createRequire(new URL("../../web/package.json", import.meta.url))("@playwright/test");
const [origin, project, session, cid, prompt] = process.argv.slice(2);
assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
assert.ok(["F01", "A03", "D01", "H02", "B01"].includes(cid));
const root = "/api/projects/" + project;
const activity = root + "/runs/activity";
const input = createInterface({input:process.stdin});
const lines = input[Symbol.asyncIterator]();
async function checkpoint(data) {
  console.log(JSON.stringify(data));
  assert.equal((await lines.next()).value, "continue");
}

const browser = await chromium.launch({headless:true, chromiumSandbox:true});
try {
  const context = await browser.newContext({serviceWorkers:"block"});
  await context.route(url => url.origin !== origin, route => route.abort("blockedbyclient"));
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  const result = {};
  const button = (area,name) => area.getByRole("button", {name, exact:true});
  const changed = (path,method="POST") => page.waitForResponse(res =>
    res.url() === origin + path && res.request().method() === method, {timeout:30000});
  async function get(path) {
    const response = await page.request.get(origin + path);
    assert.equal(response.status(), 200, path);
    return response.json();
  }

  let sends = 0;
  await page.route(origin + activity, async route => {
    assert.equal(route.request().method(), "POST");
    sends++;
    await checkpoint({submission:route.request().postDataJSON()});
    await route.continue();
  });
  const index = await page.goto(origin + "/#/projects/" + project + "/chat?session=" + session);
  assert.equal(index.status(), 200);
  await page.getByLabel("消息", {exact:true}).fill(prompt);
  const sent = changed(activity);
  await button(page,"发送").click();
  const accepted = await sent;
  assert.equal(accepted.status(),202);
  const receipt = await accepted.json();
  result.run = receipt.run_id;
  const submitted = accepted.request().postDataJSON();
  const lookup = await get(activity + "/receipts/" + submitted.request_id);
  assert.ok(receipt.task_id);
  assert.equal(lookup.task_id, receipt.task_id);
  assert.equal(lookup.run_id, result.run);
  const task = page.locator(".task-row");
  const run = activity + "/" + result.run;
  const article = page.locator("#chat-message-" + result.run);
  await expect(article).toBeVisible();
  async function wait(state) {
    let current;
    await expect.poll(async () => {
      current = await get(run);
      return current.state;
    }, {timeout:16000}).toBe(state);
    return current.chat_runtime;
  }

  if (!["F01", "B01"].includes(cid)) {
    result.pending = (await wait("waiting")).pending;
    await page.reload();
    const tool = run + "/tool-response";
    const answered = changed(tool);
    answered.catch(() => {}); // Preserve the original assertion when the browser closes early.
    if (cid === "A03") {
      await task.getByRole("radio", {name:"乙版"}).check();
      await button(task,"提交回答").click();
    } else {
      // Overwrite previews open on reload. Check the visible diff before
      // exercising the collapse/reopen controls and the original decision.
      const diff = task.locator("pre").filter({hasText:cid === "D01" ? "+先看例题" : "+周四复核"});
      await expect(diff).toBeVisible();
      await button(task,"收起差异").click();
      await expect(diff).toBeHidden();
      await button(task,"查看差异").click();
      await expect(diff).toBeVisible();
      await expect(task).toContainText(cid === "D01" ? "+先看例题" : "+周四复核");
      if (cid === "D01") {
        await button(task,"取消保存").click();
      } else {
        // Hold a real confirmation in flight until another tab revokes and reopens access.
        const held = Promise.withResolvers();
        const release = Promise.withResolvers();
        await page.route(origin + tool, async route => {
          held.resolve();
          await release.promise;
          await route.continue();
        });
        await button(task,"确认覆盖这一版").click();
        await held.promise;
        await checkpoint({revoke:true});
        const other = await context.newPage();
        await other.goto(page.url());
        await other.locator(".workspace-files summary").click();
        const access = other.getByRole("checkbox",{name:"允许 Agent 使用本区文件"});
        await expect(access).toBeChecked();
        for (const enabled of [false,true]) {
          const update = other.waitForResponse(r => r.url() === origin + root + "/workspace-files/access"
            && r.request().method() === "PUT");
          await access.setChecked(enabled);
          const state = await (await update).json();
          assert.equal(state.enabled,enabled);
          result.reopened = state.enabled;
          await expect(access).toBeChecked({checked:enabled});
        }
        await other.close();
        release.resolve();
      }
    }
    const response = await answered;
    result.command = response.request().postDataJSON();
    result.status = response.status();
    assert.equal(result.status, cid === "H02" ? 409 : 200);
  }
  if (cid === "H02") {
    await page.reload();
    await page.getByRole("button",{name:"展开会话任务",exact:true}).click();
    await expect(page).toHaveURL(/tab=jobs/);
    await expect(button(task,"取消任务")).toBeVisible();
    await expect(button(task,"确认覆盖这一版")).toHaveCount(0);
    await button(task,"取消任务").click();
    await wait("canceled");
  } else {
    await wait("completed");
    const [message] = (await get(root + "/chats/" + session)).messages;
    assert.equal(message.id,result.run);
    assert.ok(message.text);
    await expect(article).toContainText(message.text,{timeout:12000});
    if (message.sources.length) {
      const [book] = message.sources;
      const link = article.getByRole("link",{name:/\.pdf/}).first();
      const url = new URL(await link.getAttribute("href"),origin);
      assert.equal(url.pathname, root + "/materials/" + book.material_id +
        "/versions/" + book.version + "/units/" + book.page + "/view");
      assert.equal(url.searchParams.get("turn_id"),result.run);
      assert.equal(url.searchParams.get("passage_id"),book.passage_id);
      await link.click();
      await expect(page.frameLocator("dialog iframe").locator("body")).toContainText(book.quote);
      result.opened = {page:book.page,quote:book.quote};
      await button(page,"关闭原文预览").click();
    }
    if (cid === "F01") {
      const files = article.getByRole("region", {name:"已保存文件"});
      const [download] = await Promise.all([
        page.waitForEvent("download"),
        files.getByRole("link",{name:"下载",exact:true}).click(),
      ]);
      result.download = (await readFile(await download.path())).toString("hex");
    }
  }
  assert.equal(sends,1);
  console.log(JSON.stringify(result));
} finally {
  input.close();
  await browser.close();
}
