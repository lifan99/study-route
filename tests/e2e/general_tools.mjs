// Built workbench, actual worker and SQLite. No network traffic outside loopback.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {mkdir, mkdtemp, readFile, rm} from 'node:fs/promises';
import {createServer} from 'node:http';
import {createRequire} from 'node:module';
import {tmpdir} from 'node:os';
import {delimiter, join, resolve} from 'node:path';
import {createInterface} from 'node:readline';
import { confirmChatRecipient } from "./ui-fixture.mjs";
import {fileURLToPath} from 'node:url';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const {chromium, expect} = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'studyroute-tools-'));
const artifacts = process.argv[2] ? resolve(process.argv[2]) : undefined;
if (artifacts) await mkdir(artifacts, {recursive:true});
const firstPage = 'https://docs.example.org/start';
const related = 'https://docs.example.org/related';
const queries = [];
const engine = createServer(async (req, res) => {
  if (req.method !== 'POST' || req.url !== '/search') return res.writeHead(404).end();
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  queries.push(Object.fromEntries(new URLSearchParams(Buffer.concat(chunks).toString())));
  res.writeHead(200, {'content-type':'application/json'});
  res.end(JSON.stringify({results:[{title:'FastAPI', url:firstPage, content:'Guide to database sessions.'}]}));
});
engine.listen(0, '127.0.0.1');
await once(engine, 'listening');
const children = [];
async function server(demo=false) {
  const child = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'), [
    '-B', join(repo, 'tests/e2e/general_tools_fixture.py'), data, 'http://127.0.0.1:' + engine.address().port,
  ], {cwd:repo, env:{PATH:'/usr/bin:/bin', LANG:'C.UTF-8', HOME:data, TMPDIR:data,
    STUDYROUTE_WEB_DIR:process.env.STUDYROUTE_WEB_DIR || join(repo, 'web/dist'),
    PYTHONPATH:[join(repo, 'src'), join(repo, 'tests')].join(delimiter),
    STUDYROUTE_SHARED_DEMO:demo ? '1' : '0'}, stdio:['ignore','pipe','inherit']});
  const closed = once(child,'exit');
  children.push(async () => {child.kill('SIGTERM'); await closed;});
  const {value:origin} = await createInterface({input:child.stdout})[Symbol.asyncIterator]().next();
  assert.match(origin || '', /^http:\/\/127\.0\.0\.1:\d+$/);
  return origin;
}

let browser, page;
const button = (area, name) => area.getByRole('button', {name, exact:true});
const evidence = async name => {
  if (artifacts) await page.screenshot({path:join(artifacts, name + '.png'), fullPage:true});
};
try {
  const origin = await server();
  browser = await chromium.launch({headless:true, chromiumSandbox:true,
    ...(process.env.STUDYROUTE_CHROME ? {executablePath:process.env.STUDYROUTE_CHROME} : {})});
  const context = await browser.newContext({viewport:{width:1280, height:900}});
  const local = new Set([origin]);
  await context.route(url => !local.has(url.origin), route => route.abort('blockedbyclient'));
  await context.route(related, route => route.fulfill({contentType:'text/plain', body:'Use one session per request.'}));
  page = await context.newPage();
  page.setDefaultTimeout(10000);
  const get = async path => {
    const response = await page.request.get(origin + path);
    assert.equal(response.status(), 200, path);
    return response.json();
  };
  const {project, library, material, version, prompts, lesson, recheck, followup} = await get('/fixture');
  const root = '/api/projects/' + project;
  const runs = root + '/runs/activity';
  const sends = [];
  page.on('request', req => {
    if (req.method() === 'POST' && new URL(req.url()).pathname === runs) sends.push(req.postDataJSON());
  });
  const changed = (path, method='POST') => page.waitForResponse(res =>
    new URL(res.url()).pathname === path && res.request().method() === method);
  const message = page.getByLabel('消息', {exact:true});
  async function consent(enabled) {
    await page.locator('.rail-settings').click();
    await page.getByRole('link', {name:'联网与看图', exact:true}).click();
    const form = page.locator('.settings-web-search');
    await form.getByRole('checkbox', {name:'允许搜索并阅读公开网页'}).setChecked(enabled);
    const result = changed('/api/chat-settings','PUT');
    await button(form,'保存').click();
    assert.equal((await (await result).json()).web_mode, enabled ? 'public' : 'off');
    await page.getByRole('link', {name:'返回原项目'}).click();
    await expect(message).toBeVisible();
  }
  async function send(prompt, strict=false) {
    await message.fill(prompt);
    const request = changed(runs);
    await button(page,'发送').click();
    const response = await request;
    assert.equal(response.status(), 202, await response.text());
    const body = response.request().postDataJSON();
    const receipt = await response.json();
    const id = receipt.run_id;
    assert.ok(receipt.task_id);
    assert.equal((await get(runs + '/receipts/' + body.request_id)).task_id, receipt.task_id);
    assert.equal(body.activity, 'chat');
    assert.equal(body.prompt, prompt);
    assert.deepEqual(body.tools, ['materials']);
    assert.equal(body.web_requested, strict ? false : undefined);
    if (strict) {
      assert.equal(body.materials_only, true);
      assert.equal(body.memory, false);
    }
    assert.equal((await get(runs + '/receipts/' + body.request_id)).run_id, id);
    const article = page.locator('#chat-message-' + id);
    await expect(article).toBeVisible();
    const task = page.locator('.task-row').filter({has:page.getByRole('heading',{name:prompt,exact:true})});
    return {id, article, task, run:runs + '/' + id, session:body.session_id};
  }
  async function wait(turn, state) {
    let status;
    await expect.poll(async () => {
      status = await get(turn.run);
      if (status.state === 'failed' && state !== 'failed') throw Error(JSON.stringify(status));
      return status.state;
    }, {timeout:12000}).toBe(state);
    return status.chat_runtime;
  }
  async function download(turn, {failed = false} = {}) {
    // Completed deliveries live under the answer. An interrupted answer
    // exposes its already committed receipt in the task instead.
    const area = failed ? turn.task : turn.article.getByRole('region', {name:'已保存文件'});
    const link = area.getByRole('link', {name:'下载', exact:true});
    const event = page.waitForEvent('download');
    await link.click();
    const file = await event;
    const bytes = await readFile(await file.path());
    const path = new URL(await link.getAttribute('href'), origin).pathname;
    assert.ok(path.startsWith(root + '/workspace-files/'));
    const [, id, version] = path.match(/\/workspace-files\/([a-z0-9-]+)\/versions\/(\d+)$/);
    assert.deepEqual(bytes, await readFile(join(data, 'workspace-files', project, id + '.' + version)));
    return bytes.toString('utf8');
  }
  async function newChat() {
    const created = changed(root + '/chats');
    await button(page,'新对话').click();
    const sid = (await (await created).json()).session_id;
    await expect(page).toHaveURL(new RegExp('session=' + sid));
    await expect(message).toBeVisible();
  }
  await page.goto(origin);
  await expect(message).toBeVisible();
  await confirmChatRecipient(page, expect);
  await consent(true);
  await page.getByRole('button', {name:'会话资料库'}).click();
  await page.getByLabel('选库方式').selectOption('selected');
  await page.getByRole('checkbox', {name:'数据库教材'}).check();
  const selected = page.waitForResponse(r => r.url().includes('/chat-library-selection/') && r.request().method() === 'PUT');
  await button(page,'保存会话选库').click();
  const selection = await selected;
  assert.ok(selection.ok());
  assert.deepEqual((await selection.json()).library_ids, [library]);
  await page.keyboard.press('Escape');
  const first = await send(prompts[0]);
  assert.ok(selection.url().endsWith('/' + first.session));
  const done = await wait(first, 'completed');
  const [saved] = done.effects;
  assert.equal(done.effects.length, 1);
  assert.equal(saved.target, '连接管理.md');
  assert.equal(saved.version, 1);
  assert.equal(saved.operation, 'create');
  const actual = await get('/fixture');
  const stages = [...Array(7).fill('decide'), 'verify'];
  assert.equal(actual.local, 1);
  assert.deepEqual(actual.stages, stages);
  assert.deepEqual(actual.protocol, Array(8).fill(4));
  assert.deepEqual(actual.pages.map(([url]) => url), [firstPage, related]);
  assert.deepEqual(queries, [{q:'FastAPI', format:'json'}]);
  assert.equal(sends.length, 1);
  const [record] = (await get(root + '/chats/' + first.session)).messages;
  assert.equal(record.id, first.id);
  assert.equal(record.engine, 2);
  assert.equal(record.sources.length, 1);
  assert.equal(record.web_sources.length, 1);
  const [book] = record.sources;
  const [site] = record.web_sources;
  assert.deepEqual([book.material_id, book.version, book.page], [material, version, 42]);
  assert.deepEqual([site.url, site.kind, site.web_id], [related, 'page', 'page-3']);
  await expect(first.article).toContainText('官网正文建议每个请求使用一个会话。',{timeout:14000});
  await expect(first.article.getByRole('region', {name:'已保存文件'})).toContainText('已保存 · 连接管理.md');
  await expect(first.article).toContainText('已读正文');
  const snapshot = first.article.getByRole('region', {name:'本轮网页来源快照'});
  const fingerprint = snapshot.getByText(site.version, {exact:true});
  await expect(fingerprint).toBeHidden();
  await expect(snapshot.getByText('快照详情', {exact:true})).toBeVisible();
  await evidence('mixed');
  await snapshot.getByText('快照详情', {exact:true}).click();
  await expect(fingerprint).toBeVisible();
  await snapshot.getByText('快照详情', {exact:true}).click();
  const source = first.article.getByRole('link', {name:/database.pdf.*42/}).first();
  const path = new URL(await source.getAttribute('href'), origin);
  assert.equal(path.pathname, root + '/materials/' + material + '/versions/' + version + '/units/42/view');
  assert.equal(path.searchParams.get('turn_id'), first.id);
  assert.equal(path.searchParams.get('passage_id'), book.passage_id);
  await source.click();
  await expect(page.frameLocator('dialog iframe').locator('body')).toContainText('Reuse connections in a pool.');
  await evidence('page42');
  await button(page,'关闭原文预览').click();
  const official = first.article.getByRole('link', {name:'FastAPI Sessions'});
  await expect(official).toHaveAttribute('href', related);
  const popup = context.waitForEvent('page');
  await official.click();
  const external = await popup;
  await expect(external.locator('body')).toHaveText('Use one session per request.');
  await external.close();
  const text = await download(first);
  // The chat reports the receipt. Only the comparison and its sources belong in the file.
  const comparison = '教材建议复用连接池中的连接。官网正文建议每个请求使用一个会话。';
  assert.equal(record.text, '文件已保存。\n' + comparison);
  const [note, references] = text.split('\n\n参考出处 · 保存于 ');
  assert.equal(note, comparison);
  assert.ok(references);
  for (const part of ['database.pdf', version, '第 42 页', book.quote, '已读正文', related, site.quote]) {
    assert.ok(references.includes(part), part);
  }
  assert.ok(!text.includes(firstPage));
  assert.equal((await get(root + '/workspace-files')).files.length, 1);

  const conflict = await send(prompts[1]);
  const question = (await wait(conflict, 'waiting')).pending;
  await page.reload();
  await conflict.task.getByRole('checkbox', {name:/甲版/}).check();
  const answered = changed(conflict.run + '/tool-response');
  await button(conflict.task,'提交回答').click();
  assert.equal((await answered).request().postDataJSON().wait_id, question.wait_id);
  const decision = (await wait(conflict, 'waiting')).pending;
  assert.notEqual(decision.wait_id, question.wait_id);
  assert.equal(decision.preview.operation, 'overwrite');
  await page.reload();
  const diff = conflict.task.locator('pre').filter({hasText:'+甲版对比'});
  await expect(diff).toBeVisible();
  await button(conflict.task,'收起差异').click();
  await expect(diff).toBeHidden();
  await button(conflict.task,'查看差异').click();
  await expect(diff).toBeVisible();
  await expect(conflict.task).toContainText('+甲版对比');
  await expect(button(conflict.task,'确认覆盖这一版')).toBeVisible();
  await evidence('decision');
  await button(conflict.task,'取消保存').click();
  assert.equal((await wait(conflict,'completed')).effects?.length ?? 0, 0);
  await expect(conflict.article).toContainText(comparison,{timeout:14000});
  await expect(conflict.article).toContainText('取消了保存，原件未变');
  await expect(conflict.article).not.toContainText('文件已保存。');
  assert.equal(await download(first), text);
  assert.deepEqual((await get('/fixture')).stages, stages.concat(stages.slice(1)));
  await newChat();
  const failed = await send(prompts[2]);
  const failedStatus = await wait(failed,'failed');
  assert.equal(failedStatus.effects[0].target, '回执.md');
  await page.reload();
  assert.equal(await download(failed, {failed:true}), '已提交');

  await newChat();
  const revoke = await send(prompts[3]);
  const oldCard = (await wait(revoke,'waiting')).pending;
  const before = await get('/fixture');
  await consent(false);
  await consent(true);
  await page.reload();
  await page.getByRole('button', {name:'展开会话任务', exact:true}).click();
  const revoked = page.locator('.task-row');
  await expect(button(revoked,'取消任务')).toBeVisible();
  await expect(revoked).toContainText('已变化 · 网页授权');
  await expect(revoked).not.toContainText(prompts[3]);
  await expect(button(revoked,'提交回答')).toHaveCount(0);
  const stale = await page.request.post(origin + revoke.run + '/tool-response', {data:{
    command_id:'stale', wait_id:oldCard.wait_id, expected_revision:oldCard.expected_revision,
    kind:'answer', answers:[{question_id:'course', option_ids:['a'], text:''}],
  }});
  assert.equal(stale.status(), 409);
  await button(revoked,'取消任务').click();
  await wait(revoke,'canceled');
  await consent(false);
  assert.deepEqual(await get('/fixture'), before);
  assert.equal(queries.length, 3);
  assert.ok(queries.every(q => q.q === 'FastAPI' && q.format === 'json'));
  assert.equal(sends.length, 4);
  await page.goto(origin + '/#/projects/' + project + '/chat?session=' + first.session);
  // A saved public snapshot remains readable locally without renewing the network grant.
  await expect(first.article).toContainText(record.text);
  await expect(first.article.getByRole('link', {name:'FastAPI Sessions'})).toHaveAttribute('href', related);
  await expect(first.article).toContainText(site.quote);
  assert.deepEqual(await get('/fixture'), before);
  assert.equal(queries.length, 3);
  assert.equal(sends.length, 4);
  const changedRow = page.locator('.task-row').filter({hasText:'文件操作已生效'});
  await expect(changedRow).toContainText('当前不可打开');
  await expect(changedRow.getByRole('link', {name:'下载'})).toHaveCount(0);
  assert.equal(await readFile(join(data, 'workspace-files', project, saved.file_id + '.1'), 'utf8'), text);

  // Exercise the one-turn source choice against an actual course PDF.
  await newChat();
  await consent(true);
  const picker = button(page,'会话资料库');
  async function selectLesson() {
    await picker.click();
    await page.getByLabel('选库方式').selectOption('selected');
    await page.getByRole('checkbox', {name:'数据库教材'}).uncheck();
    await page.getByRole('checkbox', {name:'物理课'}).check();
    const enrolled = page.waitForResponse(r => r.url().includes('/chat-library-selection/') && r.request().method() === 'PUT');
    await button(page,'保存会话选库').click();
    assert.ok((await enrolled).ok());
  }
  await selectLesson();
  const strict = page.getByRole('checkbox', {name:'本轮仅依据资料'});
  await strict.check();
  await page.keyboard.press('Escape');
  const physics = await send(lesson, true);
  const preview = (await wait(physics, 'waiting')).pending.preview;
  assert.equal(preview.target, '物理复习.md');
  assert.ok(preview.content.includes('速度与方向.pdf') && preview.content.includes('第 2 页'));
  await page.reload();
  const togglePreview = physics.task.getByText('待保存内容', {exact:true});
  const shown = physics.task.locator('details pre');
  await expect(shown).toBeVisible();
  await togglePreview.click();
  await expect(shown).toBeHidden();
  await togglePreview.click();
  await expect(shown).toBeVisible();
  assert.equal(await shown.textContent(), preview.content);
  await evidence('lesson-preview');
  await button(physics.task, '确认保存').click();
  const settled = await wait(physics, 'completed');
  assert.equal(settled.effects.length, 1);
  await expect(physics.article).toContainText('【讲解】转弯时');
  await expect(physics.article).toContainText('【自拟例子】想象你匀速骑车');
  assert.equal(await download(physics), preview.content);
  await evidence('lesson-delivered');
  await physics.article.getByRole('link', {name:/速度与方向.pdf.*2/}).first().click();
  await expect(page.frameLocator('dialog iframe').locator('body')).toContainText('速度既有大小，也有方向。');
  await evidence('lesson-source');
  await button(page, '关闭原文预览').click();
  await picker.click();
  await expect(strict).not.toBeChecked();
  await page.keyboard.press('Escape');
  const lessonSteps = (await get('/fixture')).stages.slice(before.stages.length);
  assert.deepEqual(lessonSteps, ['decide','decide','decide','verify']);

  // The question is identical. Preparing a grounded draft cannot dispatch,
  // copy a previous grant, or reuse the previous submission identity.
  await newChat();
  await selectLesson();
  await page.keyboard.press('Escape');
  const initial = await send(recheck);
  await wait(initial,'completed');
  await expect(initial.article).toContainText('速度只表示快慢。');
  await expect(initial.article).toContainText('这条回答未附资料引文。');
  await evidence('lesson-uncited');
  await button(initial.article,'填入原问题，按当前资料核对').click();
  await expect(message).toHaveValue(recheck);
  const offset = before.stages.length + lessonSteps.length;
  assert.deepEqual((await get('/fixture')).stages.slice(offset), ['decide']);
  const checked = await send(recheck,true);
  assert.notEqual(initial.id, checked.id);
  assert.equal(initial.session, checked.session);
  await wait(checked,'completed');
  await expect(checked.article).toContainText('速度既有大小，也有方向。');
  await expect(checked.article.getByRole('link', {name:/速度与方向.pdf.*2/}).first()).toBeVisible();
  await expect(checked.article).not.toContainText('这条回答未附资料引文。');
  await expect(initial.article).toContainText('这条回答未附资料引文。');
  await expect(initial.article.getByRole('button',{name:'填入原问题，按当前资料核对'})).toHaveCount(0);
  await evidence('lesson-rechecked');
  const recheckedSteps = (await get('/fixture')).stages.slice(offset);
  assert.deepEqual(recheckedSteps,['decide','decide','decide','verify']);
  assert.equal(queries.length, 3);
  // The original question requested a file. Reusing it for context must
  // neither repeat the action nor pass a prior answer off as a fresh lookup.
  await page.goto(origin + '/#/projects/' + project + '/activities?run=' + physics.id);
  const attach = page.getByRole('checkbox', {name:'本次附上原问题作为背景'});
  await expect(attach).not.toBeChecked();
  await attach.check();
  await expect(page.getByText('将附上「' + lesson + '」')).toBeVisible();
  await page.getByLabel('继续追问').fill(followup);
  await evidence('lesson-followup');
  const posting = changed(runs);
  await button(page, '提交追问').click();
  const answer = await posting;
  assert.equal(answer.status(), 202, await answer.text());
  const followBody = answer.request().postDataJSON();
  assert.equal(followBody.parent_run_id, physics.id);
  assert.equal(followBody.include_parent_question, true);
  assert.equal(followBody.memory, false);
  assert.equal(followBody.web_requested, false);
  assert.equal(followBody.materials_only, true);
  assert.equal(followBody.prompt, followup);
  const followId = (await answer.json()).run_id;
  const followed = await wait({run:runs + '/' + followId}, 'completed');
  assert.equal(followed?.effects?.length || 0, 0);
  const activity = await get(root + '/activities/' + followId);
  assert.equal(activity.materials_only, true);
  assert.equal(activity.output.sources[0].quote, '速度既有大小，也有方向。');
  const followSteps = (await get('/fixture')).stages.slice(offset + recheckedSteps.length);
  assert.deepEqual(followSteps,['decide','decide','verify']);
  assert.equal(queries.length, 3);
  const demo = await server(true);
  local.add(demo);
  await page.goto(demo);
  await expect(page.getByRole('button', {name:'共享样例（只读）', exact:true}).first()).toBeVisible();
  await expect(button(page,'新对话')).toBeDisabled();
  await expect(message).toHaveCount(0);
  await expect(page.getByText('工作区文件')).toHaveCount(0);
  const projects = await (await page.request.get(demo + '/api/projects')).json();
  assert.ok(projects.length && projects.every(p => p.id !== project));
  assert.equal((await page.request.post(demo + '/api/projects/' + projects[0].id + '/chats')).status(), 403);
  await evidence('readonly');
  console.log(JSON.stringify({result:'passed', first:first.id, session:first.session, saved, book:book.page,
    url:site.url, stages, conflict:conflict.id, failed:failed.id, canceled:revoke.id, queries,
    requests:before.stages.length, pages:before.pages.map(p => p[0]), demo:'read-only',
    lesson:{page:2, saved:settled.effects.length, stages:lessonSteps}, recheck:recheckedSteps, followup:followSteps}));
} catch (error) {
  if (page) {
    await evidence('failure').catch(() => {});
    console.error((await page.locator('body').innerText()).slice(-1200));
  }
  throw error;
} finally {
  await browser?.close();
  await Promise.all(children.map(stop => stop()));
  await new Promise(resolve => engine.close(resolve));
  await rm(data, {recursive:true, force:true});
}
