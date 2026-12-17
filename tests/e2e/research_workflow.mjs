// WF-05: production UI + live loopback FastAPI + temporary SQLite + fixed model.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const { chromium, expect } = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'study-route-wf05-'));
const server = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'),
  ['-B', join(repo, 'tests/e2e/research_fixture.py'), data], {
    cwd: repo,
    env: {...process.env, PYTHONPATH: join(repo, 'src'), STUDYROUTE_WEB_DIR: join(repo, 'web/dist')},
    stdio: ['ignore', 'pipe', 'inherit'],
  });
const closed = once(server, 'exit');
let browser;
try {
  const { value: base } = await createInterface({input: server.stdout})[Symbol.asyncIterator]().next();
  assert.match(base || '', /^http:\/\/127\.0\.0\.1:\d+$/);
  browser = await chromium.launch({headless: true, chromiumSandbox: true});
  const page = await browser.newPage();
  page.setDefaultTimeout(12000);
  await page.context().route(url => url.origin !== base, route => route.abort('blockedbyclient'));
  const create = await page.request.post(base + '/api/projects', {data: {
    title: '合成解题', goal: '解释条件冲突',
  }});
  assert.equal(create.status(), 201);
  const root = '/api/projects/' + (await create.json()).id;
  const actions = [];
  page.on('request', req => {
    if (req.method() === 'POST') actions.push(new URL(req.url()).pathname);
  });
  await page.goto(base + '/#' + root.replace('/api', '') + '/activities');
  await expect(page.getByRole('heading', {name: '学习活动与作品'})).toBeVisible();
  await page.getByRole('group', {name: '创建活动'}).getByRole('combobox').selectOption('research');
  await page.getByLabel('学习任务').fill('核实两份合成来源');
  await page.getByLabel('允许网页检索').check();
  await page.getByLabel('允许论文检索').check();
  const submitted = page.waitForResponse(r => new URL(r.url()).pathname === root + '/runs/activity'
    && r.request().method() === 'POST');
  await page.getByRole('button', {name: '创建活动', exact: true}).click();
  const response = await submitted;
  assert.equal(response.status(), 202);
  const {run_id} = await response.json();
  const detail = base + root + '/activities/' + run_id;
  const partial = page.getByRole('status').filter({hasText: '部分完成'});
  await expect(partial).toBeVisible();
  await page.reload();
  await expect(partial).toBeVisible();
  await expect(page.getByText('来源冲突：两份来源对结果的结论相反')).toBeVisible();
  await expect(page.getByText('保留的研究结论：试验结果')).toBeVisible();
  await expect(page.getByText('保留的研究结论：样本范围')).toBeVisible();
  assert.match(await (await page.request.get(detail + '/download')).text(), /来源冲突：两份来源/);
  await writeFile(join(data, 'recovered'), '');
  await page.getByRole('button', {name: '仅重试失败子题'}).click();
  await expect(page.getByRole('status').filter({hasText: '已完成'})).toBeVisible();
  await expect(page.getByText('保留的研究结论：待核对记录')).toBeVisible();
  await expect(page.getByText('来源冲突：两份来源对结果的结论相反')).toBeVisible();
  assert.equal(actions.filter(path => path.endsWith('/runs/activity')).length, 1);
  assert.equal(actions.filter(path => path.endsWith('/retry')).length, 1);
  assert.equal(actions.filter(path => path.endsWith('/advance')).length, 0);
  const calls = (await readFile(join(data, 'calls.jsonl'), 'utf8')).trim().split('\n').map(JSON.parse);
  assert.deepEqual(calls.map(c => c[1]), ['待核对记录', '待核对记录', '试验结果', '试验结果',
    '样本范围', '样本范围', '待核对记录', '待核对记录']);
  console.log(JSON.stringify({run_id, calls, partialAndRecovered: true, conflictVisibleAndExported: true}));
} finally {
  try { await browser?.close(); }
  finally {
    server.kill('SIGTERM');
    await closed;
    await rm(data, {recursive: true, force: true});
  }
}
