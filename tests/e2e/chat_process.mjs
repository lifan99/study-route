// Built UI, real local API, saved SQLite, and in-memory model responses only.
import assert from 'node:assert/strict';
import {verifyHandoff} from './learning-handoff.mjs';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { delimiter, dirname, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const {chromium, expect} = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'study-route-chat-process-'));
const note = '月标规程记载：纸轮的部件号是青七。';
const question = '根据规程补查：纸轮编号和工时是什么？';
const hash = (pid, session) => '/#/projects/' + pid + '/chat?session=' + session;
let browser;
let active;

async function open(revoked = false) {
  const server = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'),
    [join(repo, 'tests/e2e/chat_process_server.py'), data, ...(revoked ? ['--revoked'] : [])],
    {cwd: repo, env: {...process.env, STUDYROUTE_WEB_DIR: join(repo, 'web/dist'),
      PYTHONPATH: [join(repo, 'src'), join(repo, 'tests'), repo].join(delimiter)},
    stdio: ['pipe', 'pipe', 'inherit']});
  const closed = once(server, 'exit');
  active = async () => { if (server.exitCode === null) server.stdin.end('\n'); await closed; };
  const out = createInterface({input: server.stdout})[Symbol.asyncIterator]();
  const ready = await out.next();
  assert.ok(ready.value, 'fixture server did not start');
  return JSON.parse(ready.value);
}

try {
  const {url, pid, doc, cards, path:learningPath} = await open();
  browser = await chromium.launch({headless: true, chromiumSandbox: true});
  const tab = await browser.newPage();
  tab.setDefaultTimeout(12000);
  await tab.context().route('**/*', route => new URL(route.request().url()).hostname === '127.0.0.1'
    ? route.continue() : route.abort('blockedbyclient'));
  const button = name => tab.getByRole('button', {name, exact: true});
  const openOptions = async () => {
    const trigger = button('本轮选项');
    if (await trigger.getAttribute('aria-expanded') !== 'true') await trigger.click();
  };
  const closeOptions = async () => {
    if (await button('本轮选项').getAttribute('aria-expanded') === 'true') await button('关闭本轮选项').click();
  };
  const article = prompt => tab.locator('article[id^="chat-message-"]').filter({has: tab.getByRole('heading', {name: prompt, exact: true})});
  const task = prompt => tab.locator('.task-row').filter({has:tab.getByRole('heading', {name:prompt,exact:true})});
  const process = async prompt => {
    const details = article(prompt).locator('details.chat-retrieval');
    if (!await details.evaluate(node => node.open)) await details.locator('summary').click();
    return details;
  };
  const send = async prompt => {
    await tab.getByRole('textbox', {name: '消息', exact: true}).fill(prompt);
    await button('发送').click();
    await expect(article(prompt)).toBeVisible();
  };
  let submitted;
  tab.on('request', req => {
    if (req.method() === 'POST' && req.url() === url + '/api/projects/' + pid + '/runs/activity') {
      const input = req.postDataJSON();
      if (input.prompt === question) submitted = input;
    }
  });
  const sessions = url + '/api/projects/' + pid + '/chats';
  const {session_id:session} = await (await tab.request.post(sessions)).json();
  assert.ok(session);
  const path = hash(pid, session);
  await tab.goto(url + path);
  await button('会话资料库').click();
  const selected = tab.getByRole('combobox', {name:'选库方式'});
  await selected.selectOption('none');
  const choice = tab.waitForResponse(r => r.url().endsWith('/chat-library-selection/' + session) && r.request().method() === 'PUT');
  await button('保存会话选库').click();
  assert.deepEqual(await (await choice).json(), {mode:'none', library_ids:[]});
  await tab.reload();
  await button('会话资料库').click();
  await expect(selected).toHaveValue('none');
  // The server accepts the POST, but the browser loses its receipt before refresh.
  const sendUrl = url + '/api/projects/' + pid + '/runs/activity';
  const directPrompt = '合成常识';
  let acceptedId;
  let browserPosts = 0;
  const isDirectSend = req => req.url() === sendUrl && req.method() === 'POST'
    && req.postDataJSON().prompt === directPrompt;
  tab.on('request', req => { if (isDirectSend(req)) browserPosts += 1; });
  const brokenReceipt = tab.waitForEvent('requestfailed', isDirectSend);
  brokenReceipt.catch(() => {});
  const loseReceipt = async route => {
    if (!isDirectSend(route.request())) return route.fallback();
    const received = await route.fetch();
    assert.equal(received.status(), 202);
    const receipt = await received.json();
    acceptedId = receipt.run_id;
    const lookup = await tab.request.get(sendUrl + '/receipts/' + route.request().postDataJSON().request_id);
    assert.equal((await lookup.json()).run_id, acceptedId);
    assert.ok(receipt.task_id);
    await route.abort('failed');
  };
  await tab.route(sendUrl, loseReceipt);
  await tab.getByRole('textbox', {name: '消息', exact: true}).fill(directPrompt);
  await expect(button('发送')).toBeEnabled({timeout:8000});
  await button('发送').click();
  await brokenReceipt;
  assert.ok(acceptedId);
  await tab.unroute(sendUrl, loseReceipt);
  await tab.reload();
  await expect(article(directPrompt)).toContainText('离线固定回答', {timeout:14000});
  await expect(article(directPrompt)).toHaveAttribute('id', 'chat-message-' + acceptedId);
  await expect(await process(directPrompt)).toContainText('本轮没有检索资料');
  assert.equal(browserPosts, 1);
  const initialCalls = await (await tab.request.get(
    url + '/api/v2/projects/' + pid + '/turns/' + acceptedId + '/calls')).json();
  assert.deepEqual(initialCalls.calls.map(c => [c.step, c.attempts]), [['plan.0', 1]]);
  console.log('Verified: lost browser receipt recovers the same reply after reload, with no second POST.');

  const rail = tab.getByRole('navigation', {name:'最近对话'});
  await button('新对话').click();
  const remove = rail.getByRole('button', {name:/^删除对话/}).first();
  await expect(remove).toBeVisible();
  tab.once('dialog', dialog => dialog.accept());
  await remove.click();
  await expect(tab).toHaveURL(url + path);
  await rail.getByRole('button', {name:'归档对话「' + directPrompt + '」'}).click();
  await expect(rail.getByRole('link', {name:directPrompt})).toHaveCount(0);
  await button('已归档').click();
  await button('恢复对话「' + directPrompt + '」').click();
  await rail.getByRole('link', {name:directPrompt}).click();
  await expect(article(directPrompt)).toHaveAttribute('id', 'chat-message-' + acceptedId);
  const restoredAnswer = article(directPrompt).locator('.chat-answer');
  await expect(restoredAnswer.locator('strong')).toHaveText('离线固定回答');
  await expect(restoredAnswer.locator('.katex')).toBeVisible();
  await tab.evaluate(() => document.fonts.ready);
  assert.ok(await tab.evaluate(() => [...document.fonts].some(font =>
    font.family.startsWith('KaTeX') && font.status === 'loaded')));
  assert.equal(browserPosts, 1);
  console.log('Verified: empty deletion and archive/restore preserve the same conversation and answer.');

  await expect(article(directPrompt).getByRole('link', {name:'查看学习建议'})).toHaveCount(0);
  await verifyHandoff({tab, url, pid, send, article, expect, cards, learningPath, session});
  await tab.goto(url + path);
  await openOptions();
  await tab.getByRole('checkbox', {name: '规程.txt', exact: true}).check();
  await closeOptions();
  await send('零命中');
  await expect(article('零命中').locator('.chat-answer')).toBeVisible({timeout:14000});
  await expect(await process('零命中')).toContainText('首查 · 没有找到资料',{timeout:14000});

  await openOptions();
  await tab.getByRole('checkbox', {name: '规程.txt', exact: true}).check();
  await closeOptions();
  await send(question);
  assert.deepEqual(submitted.material_ids,[doc.id]);
  await expect(task(question)).toContainText('请指明要核对的合成项目？',{timeout:14000});
  const details = await process(question);
  await expect(details).toContainText('首查 · 找到资料',{timeout:14000});
  await tab.reload();
  await expect(task(question)).toContainText('请指明要核对的合成项目？',{timeout:14000});
  await expect(await process(question)).toContainText('首查 · 找到资料',{timeout:14000});
  await task(question).getByRole('textbox', {name: '补充回答'}).fill('沿用原问题，只问纸轮。');
  await task(question).getByRole('button', {name: '提交回答'}).click();
  await expect(article(question).locator('.chat-answer')).toBeVisible({timeout:14000});
  await expect(await process(question)).toContainText('补查 · 没有找到资料',{timeout:14000});
  await expect(article(question).getByText(note, {exact: true}).first()).toBeVisible();
  await expect(article(question)).not.toContainText('赤九');
  const link = (await process(question)).getByRole('link', {name: /规程.txt/}).first();
  const href = await link.getAttribute('href');
  assert.ok(href.includes('/versions/' + doc.version) && href.includes('#p-'));
  await link.click();
  await expect(tab.getByRole('dialog', {name: '原文预览'})).toBeVisible();
  await expect(tab.frameLocator('dialog iframe').locator(href.slice(href.indexOf('#')))).toContainText(note);
  await button('关闭原文预览').click();
  await tab.reload();
  await expect(await process(question)).toContainText('补查 · 没有找到资料',{timeout:14000});
  const history = await (await tab.request.get(sessions + '/' + session)).json();
  const saved = history.messages.find(entry => entry.prompt === question);
  assert.deepEqual(saved.retrieval.steps.map(step => [step.status, step.attempts]), [['found', 1], ['empty', 1]]);
  assert.equal(saved.clarifications.length, 1);
  assert.equal(saved.sources[0].quote, note);

  await openOptions();
  await tab.getByRole('checkbox', {name: '规程.txt', exact: true}).check();
  await closeOptions();
  await send('沿用刚才核对过的出处');
  await expect(article('沿用刚才核对过的出处').locator('.chat-answer')).toBeVisible({timeout:14000});
  const reused = await process('沿用刚才核对过的出处');
  await expect(reused).toContainText('复用已有出处 · 未重新检索',{timeout:14000});

  // Exercise the library page reader separately from the manual material selection.
  const prompt = '请直接核对第一段的纸轮记录';
  const original = '原始核对记录写明：纸轮登记为青六。';
  const api = '/api/projects/' + pid;
  const libraries = url + '/api/source-libraries';
  const {id:lid} = await (await tab.request.post(libraries, {data: {name:'直读验收'}})).json();
  assert.ok(lid);
  const [book] = await (await tab.request.post(libraries + '/' + lid + '/files', {
    multipart: {files: {name: '规程.txt', mimeType: 'text/plain', buffer: Buffer.from(original)}, paths: '规程.txt'},
  })).json();
  assert.ok(book.material_id && book.version);
  const putSelection = async (path, data) => {
    const current = await tab.request.get(url + path);
    assert.ok(current.ok());
    const tag = current.headers().etag;
    assert.ok(tag);
    return tab.request.put(url + path, {data, headers: {'If-Match': tag}});
  };
  const access = await putSelection(api + '/library-access', {library_ids:[lid], default_library_ids:[]});
  assert.ok(access.ok());
  const {session_id:sid} = await (await tab.request.post(sessions)).json();
  assert.ok(sid);
  const select = api + '/chat-library-selection/' + sid;
  const granted = await putSelection(select, {mode:'selected', library_ids:[lid]});
  assert.ok(granted.ok());
  await tab.goto(url + hash(pid, sid));
  await button('会话资料库').click();
  await expect(selected).toHaveValue('selected');
  await send(prompt);
  await expect(article(prompt).locator('aside[aria-label="核验提示"], .chat-answer')).toBeVisible({timeout:20000});
  const checkRead = async () => {
    await expect(article(prompt)).toContainText('回答未能通过核验');
    await expect(article(prompt)).not.toContainText('PRIVATE');
    const source = (await process(prompt)).getByRole('link', {name: /规程.txt/}).first();
    await expect(source).toBeVisible();
    await expect(await process(prompt)).toContainText('直接读取 · 找到资料');
    const target = new URL(await source.getAttribute('href'), url);
    assert.equal(target.pathname, api + '/materials/' + book.material_id + '/versions/' + book.version + '/units/1/view');
    const passage = target.searchParams.get('passage_id');
    assert.ok(passage);
    assert.equal(target.hash, '#p-' + passage);
    await source.click();
    await expect(tab.getByRole('dialog', {name:'原文预览'})).toBeVisible();
    await expect(tab.frameLocator('dialog iframe').locator(target.hash)).toContainText(original);
    await button('关闭原文预览').click();
    return target;
  };
  const target = await checkRead();
  await tab.reload();
  assert.equal((await checkRead()).href, target.href);
  const historyPath = api + '/chats/' + sid;
  const [fallback] = (await (await tab.request.get(url + historyPath)).json()).messages;
  assert.equal(fallback.reason, 'unverified_evidence');
  assert.deepEqual(fallback.sources, []);
  assert.equal(target.searchParams.get('turn_id'), fallback.id);
  const detailPath = api + '/activities/' + fallback.id;
  const detail = await (await tab.request.get(url + detailPath)).json();
  assert.deepEqual(detail.retrieval, fallback.retrieval);
  assert.deepEqual(fallback.retrieval.steps.map(step => [step.kind, step.status]), [['read','found']]);
  const [ref] = fallback.retrieval.steps[0].sources;
  assert.deepEqual([ref.material_id, ref.version, ref.quote, ref.passage_id],
    [book.material_id, book.version, original, target.searchParams.get('passage_id')]);
  assert.ok(!JSON.stringify([fallback, detail]).includes('PRIVATE'));
  const {calls} = await (await tab.request.get(
    url + '/api/v2/projects/' + pid + '/turns/' + fallback.id + '/calls')).json();
  assert.deepEqual(calls.filter(c => c.step.startsWith('verify.')).map(c => [c.step, c.attempts]),
    [['verify.plan.2',1], ['verify.plan.2.repair',1]]);
  const withdrawn = await putSelection(select, {mode:'none', library_ids:[]});
  assert.ok(withdrawn.ok());
  console.log('Verified: exhausted verification hides the draft, preserves the exact original and reopens the same anchor after reload.');

  await tab.goto(url + hash(pid, 'legacy-proof'));
  await expect(await process('旧版会话')).toContainText('无过程记录');
  console.log('Verified: no search, zero hits, wait/reload/resume, empty follow-up retains exact citation, zero-attempt reuse, and legacy history.');

  await active(); active = undefined;
  const restricted = await open(true);
  await tab.goto(restricted.url + hash(pid, sid));
  await expect(await process(prompt)).toContainText('原出处当前不可查看');
  await expect((await process(prompt)).getByRole('link')).toHaveCount(0);
  await expect(article(prompt)).not.toContainText(/规程\.txt|PRIVATE|青六/);
  for (const endpoint of [historyPath, detailPath]) {
    const result = await tab.request.get(restricted.url + endpoint);
    assert.ok(result.ok());
    const body = await result.json();
    const record = endpoint === historyPath ? body.messages[0] : body;
    assert.equal(record.id, fallback.id);
    assert.deepEqual(record.retrieval, {status:'unavailable', steps:[]});
    assert.doesNotMatch(JSON.stringify(record), /规程\.txt|PRIVATE|青六/);
  }
  assert.equal((await tab.request.get(restricted.url + target.pathname + target.search)).status(), 404);
  console.log('Verified: withdrawal and restart remove the expired title, quote and link from chat, history and activity.');
  await tab.goto(restricted.url + path);
  await expect(await process(question)).toContainText('原出处当前不可查看');
  await expect(article(question)).not.toContainText(note);
  for (const suffix of ['/api/projects/' + pid + '/activities/' + saved.id,
    '/api/v2/projects/' + pid + '/turns/' + saved.id,
    '/api/v2/projects/' + pid + '/turns/' + saved.id + '/calls']) {
    const response = await tab.request.get(restricted.url + suffix);
    assert.equal(response.ok(), true);
    assert.ok(!(await response.text()).includes(note));
  }
  assert.ok(submitted);
  const {activity, request_id, tools, ...input} = submitted;
  assert.deepEqual(tools, ['materials']);
  const replay = await tab.request.post(restricted.url + '/api/v2/projects/' + pid + '/turns', {
    data: {...input, capability: activity, submission_id: request_id},
  });
  assert.equal(replay.status(), 202);
  const receipt = await replay.json();
  assert.equal(receipt.turn_id, saved.id);
  assert.equal(receipt.text, null);
  assert.deepEqual(receipt.sources, []);
  await expect(article('合成常识')).toContainText('离线固定回答', {timeout:14000});
  await active(); active = undefined;
  const restored = await open();
  const replacement = await tab.request.post(restored.url + '/api/projects/' + pid + '/materials', {
    multipart: {file: {name: '规程.txt', mimeType: 'text/plain', buffer: Buffer.from('新版本不再给出编号。')}},
  });
  assert.ok(replacement.ok());
  const newDoc = await replacement.json();
  assert.equal(newDoc.id, doc.id); assert.notEqual(newDoc.version, doc.version);
  await tab.goto(restored.url + path);
  const changed = await process(question);
  await expect(changed).toContainText('原版本已更换，不用新版代替');
  await expect(changed).toContainText(doc.version);
  await expect(article(question)).not.toContainText(note);
  await expect(changed.getByRole('link')).toHaveCount(0);
  console.log('Verified: revocation hides saved quotes in the UI and alternate reads; version change preserves only the old version marker.');
} finally {
  try { await browser?.close(); }
  finally {
    await active?.();
    await rm(data, {recursive: true, force: true});
  }
}
