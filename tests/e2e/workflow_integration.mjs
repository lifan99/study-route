// WF-01 through WF-05: production UI + live loopback FastAPI + temporary SQLite + fixed model.
import assert from 'node:assert/strict';
import { submitExplanation } from './study-run.mjs';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { createRequire } from 'node:module';
import { delimiter, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const { chromium, expect } = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'study-route-wf-integration-'));
const server = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'),
  ['-B', join(repo, 'tests/e2e/integration_fixture.py'), data], {
    cwd: repo,
    env: {...process.env, PYTHONPATH: [join(repo, 'src'), join(repo, 'tests')].join(delimiter), STUDYROUTE_WEB_DIR: join(repo, 'web/dist')},
    stdio: ['ignore', 'pipe', 'inherit'],
  });
const closed = once(server, 'exit');
let browser;
try {
  const { value: seed } = await createInterface({input: server.stdout})[Symbol.asyncIterator]().next();
  const {base, pid, mat} = JSON.parse(seed);
  assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/);
  browser = await chromium.launch({headless: true, chromiumSandbox: true});
  const page = await browser.newPage();
  page.setDefaultTimeout(12000);
  await page.context().route(url => url.origin !== base, route => route.abort('blockedbyclient'));
  const api = base + '/api/projects/' + pid;
  const openView = view => page.goto(base + '/#/projects/' + pid + '/' + view);
  const get = async path => {
    const response = await page.request.get(api + path);
    assert.equal(response.status(), 200, await response.text());
    return response.json();
  };
  const upload = async text => {
    const response = await page.request.post(api + '/materials', {multipart: {file: {
      name: '观测.txt', mimeType: 'text/plain', buffer: Buffer.from(text),
    }}});
    assert.equal(response.status(), 201, await response.text());
    return response.json();
  };
  const original = '同一株植物的两次叶片观测需要记录光照条件。';
  const replacement = '同一株植物的两次叶片观测需要记录土壤湿度。';
  assert.ok((await get("/materials")).some(m => m.id === mat.id && m.version === mat.version));
  const button = name => page.getByRole('button', {name, exact: true});
  const chooseRun = page.getByLabel('已保存活动');
  const activityGroup = page.getByRole('group', {name: '创建活动'});
  const runState = (id, state) => expect.poll(async () =>
    (await get('/runs/activity/' + id)).state).toBe(state);
  const posts = [];
  page.on('request', req => {
    if (req.method() === 'POST') posts.push(new URL(req.url()).pathname);
  });
  await openView('activities');
  const start = async (kind, prompt, linked = false) => {
    await activityGroup.getByRole('combobox').selectOption(kind);
    await page.getByLabel('学习任务').fill(prompt);
    await activityGroup.getByRole('checkbox', {name: '观测.txt'}).check();
    if (linked) await page.getByRole('checkbox', {name: /关联当前题目/}).check();
    if (kind === 'research') await page.getByLabel('允许论文检索').check();
    const [response] = await Promise.all([
      page.waitForResponse(r => r.url() === api + '/runs/activity' && r.request().method() === 'POST'),
      button('创建活动').click(),
    ]);
    assert.equal(response.status(), 202, await response.text());
    const {run_id:id, task_id:task} = await response.json();
    if (kind === "chat") assert.ok(task);
    await expect(chooseRun).toHaveValue(id);
    return id;
  };

  const chat = await start('chat', '叶片观测记录什么？');
  await runState(chat, 'completed');
  const initial = await get('/activities/' + chat);
  assert.equal(initial.output.sources[0].version, mat.version);
  assert.equal(initial.output.sources[0].quote, original);
  const research = await start('research', '核查叶片观测的对照资料');
  await runState(research, 'partial');
  const beforeRetry = await get('/activities/' + research);
  const solve = await start('solve', '等待核对叶片观测的第一步', true);
  await runState(solve, 'running');
  await expect.poll(async () => readFile(join(data, 'solve-entered')).then(() => true, () => false)).toBe(true);
  assert.deepEqual((await get('')).turns, []);
  assert.equal(posts.filter(x => x.endsWith('/display')).length, 0);

  await chooseRun.selectOption(research);
  await expect(page.getByText('研究结论：对照', {exact:true})).toBeVisible();
  assert.equal(posts.filter(x => x.endsWith('/display')).length, 0);
  await writeFile(join(data, 'provider-ready'), '');
  const [retry] = await Promise.all([
    page.waitForResponse(r => r.url().startsWith(api + '/runs/activity/' + research + '/retry?')),
    button('仅重试失败子题').click(),
  ]);
  assert.equal(retry.status(), 200);
  await writeFile(join(data, 'solve-release'), '');
  await runState(research, 'completed');
  await runState(solve, 'completed');
  await expect(chooseRun).toHaveValue(research);
  await page.reload();
  await expect(chooseRun).toHaveValue(research);
  await expect(page.getByText('研究结论：对照', {exact:true})).toBeVisible();
  assert.deepEqual((await get('/activities/' + research)).output.sections[1], beforeRetry.output.sections[1]);
  assert.deepEqual((await readFile(join(data, 'research-calls.jsonl'), 'utf8')).trim().split('\n').map(JSON.parse),
    ['待复核', '对照', '待复核']);
  assert.deepEqual((await readFile(join(data, 'solve-calls.jsonl'), 'utf8')).trim().split('\n').map(JSON.parse),
    ['找到条件', '核对记录']);
  assert.equal(posts.filter(x => x.endsWith('/retry')).length, 1);
  assert.equal(posts.filter(x => x.endsWith('/runs/activity')).length, 3);
  assert.equal(posts.filter(x => x.endsWith('/advance') || x.endsWith('/display')).length, 0);
  assert.deepEqual((await get('')).turns, []);

  await chooseRun.selectOption(solve);
  const delivery = page.waitForResponse(r => r.url().endsWith('/' + solve + '/display')
    && r.request().postDataJSON()?.delivery === 'delivered').catch(error => error);
  await button('打开分步解题内容').click();
  const markers = page.locator('article [data-delivery-marker]');
  await expect(markers.first()).toBeAttached();
  assert.ok(await markers.count() >= 4);
  for (const marker of await markers.all()) {
    await marker.evaluate(e => new Promise(resolve => {
      e.scrollIntoView({block: 'center'});
      requestAnimationFrame(() => requestAnimationFrame(resolve));
    }));
  }
  const response = await delivery;
  if (response instanceof Error) throw response;
  assert.equal(response.status(), 200);
  const receipt = (await response.json()).id;
  await openView('study');
  await page.getByRole('checkbox', {name:'观测.txt'}).check();
  await page.getByLabel('我的解释').fill(original);
  const assisted = await submitExplanation(page, expect);
  assert.equal(assisted.status, 'assisted');
  assert.ok(assisted.key_hint_ids.includes(receipt));
  await expect(page.getByRole('heading', {name: assisted.transfer_prompt, exact:true})).toBeVisible();
  await expect.poll(async () => (await get('')).turns.find(t => t.id === assisted.id)?.delivery).toBe('delivered');
  await page.getByLabel('我的解释').fill(original);
  const independent = await submitExplanation(page, expect);
  assert.equal(independent.status, 'independent');
  assert.deepEqual(independent.key_hint_ids, []);

  const revised = await upload(replacement);
  assert.equal(revised.id, mat.id);
  assert.notEqual(revised.version, mat.version);
  await openView('activities');
  const redacted = await get('/activities/' + chat);
  assert.equal(redacted.output.kind, 'insufficient_evidence');
  assert.deepEqual(redacted.output.sources, []);
  assert.ok(!JSON.stringify(redacted.output).includes(original));
  assert.ok(!JSON.stringify(redacted.output).includes(replacement));
  await chooseRun.selectOption(chat);
  await expect(page.getByText(redacted.output.text, {exact:true})).toBeVisible();
  await expect(page.getByText(original, {exact:true})).toHaveCount(0);
  for (const [id, kind, originalText] of [[solve, '分步解题', original], [research, null, original]]) {
    await chooseRun.selectOption(id);
    if (kind) await button('打开' + kind + '内容').click();
    const saved = await get('/activities/' + id);
    const citations = saved.output.sources || (saved.output.steps || saved.output.sections).flatMap(s => s.sources);
    assert.ok(citations.some(c => c.quote === originalText && c.version === mat.version));
    await expect(page.getByText(originalText, {exact:true}).first()).toBeVisible();
    await page.getByRole('link', {name: /观测\.txt/}).first().click();
    const drawer = page.getByRole('dialog', {name:'原文预览'});
    await expect(drawer.frameLocator('iframe').locator('body')).toContainText('来源已更新');
    await expect(drawer.frameLocator('iframe').locator('body')).not.toContainText(replacement);
    await button('关闭原文预览').click();
  }
  const latest = await start('chat', '新版叶片观测记录什么？');
  await runState(latest, 'completed');
  const saved = await get('/activities/' + latest);
  assert.equal(saved.output.sources[0].version, revised.version);
  assert.equal(saved.output.sources[0].quote, replacement);
  await button('打开资料问答内容').click();
  await page.getByRole('link', {name: /观测\.txt/}).first().click();
  const drawer = page.getByRole('dialog', {name:'原文预览'});
  await expect(drawer.frameLocator('iframe').locator('body')).toContainText(replacement);
  await button('关闭原文预览').click();
  assert.equal((await get('')).turns.length, 2);
  console.log(JSON.stringify({cases:['material-update','help-attribution','interleaved-runs'],
    researchRetry:'only-failed-topic', teaching:[assisted.status, independent.status],
    historyPreserved:true, currentSourceConfirmed:true}));
} finally {
  try { await browser?.close(); }
  finally {
    server.kill('SIGTERM');
    await closed;
    await rm(data, {recursive: true, force: true});
  }
}
