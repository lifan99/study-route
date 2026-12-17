// WF-04: production UI + live loopback FastAPI + temporary SQLite + fixed model.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const repo = fileURLToPath(new URL('../../', import.meta.url));
const { chromium, expect } = createRequire(join(repo, 'web/package.json'))('@playwright/test');
const data = await mkdtemp(join(tmpdir(), 'study-route-wf04-'));
const server = spawn(process.env.STUDYROUTE_PYTHON || join(repo, '.venv/bin/python'),
  ['-B', join(repo, 'tests/e2e/solve_fixture.py'), data], {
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
  const snapshots = [];
  await expect(page.getByRole('heading', {name: '学习活动与作品'})).toBeVisible();
  const activitySelect = page.getByRole('group', {name: '创建活动'}).getByRole('combobox');
  for (const [prompt, expected] of [['重规划对照', '已完成'], ['预算上限对照', '部分完成']]) {
    await activitySelect.selectOption('solve');
    await page.getByLabel('学习任务').fill(prompt);
    const response = page.waitForResponse(r => new URL(r.url()).pathname === root + '/runs/activity'
      && r.request().method() === 'POST');
    await page.getByRole('button', {name: '创建活动', exact: true}).click();
    const posted = await response;
    assert.equal(posted.status(), 202);
    const {run_id} = await posted.json();
    const status = page.getByRole('status').filter({hasText: expected});
    await expect(status).toBeVisible();
    await page.reload();
    await expect(status).toBeVisible();
    await page.getByRole('button', {name: '打开分步解题内容', exact: true}).click();
    await expect(page.getByText('已核对：核对原题', {exact: true})).toBeVisible();
    assert.equal(await page.getByText('未执行的冲突步骤', {exact: true}).count(), 0);
    if (expected === '部分完成') {
      await expect(page.getByText('未解决的条件：题设里的条件互相矛盾')).toBeVisible();
      assert.equal(await page.getByRole('button', {name: '从已存步骤恢复'}).count(), 0);
    } else {
      await expect(page.getByText('已核对：替代条件甲', {exact: true})).toBeVisible();
    }
    const state = await (await page.request.get(base + root + '/runs/activity/' + run_id)).json();
    snapshots.push({prompt, state: state.state, reason: state.reason, run: run_id});
  }
  assert.equal(actions.filter(path => path.endsWith('/runs/activity')).length, 2);
  assert.equal(actions.filter(path => path.endsWith('/advance')).length, 0);
  const calls = (await readFile(join(data, 'calls.jsonl'), 'utf8')).trim().split('\n').map(JSON.parse);
  assert.deepEqual(calls.filter(c => c[0] === '重规划对照').map(c => c[2]),
    [null, '核对原题', '使用旧条件', '替代条件甲']);
  assert.deepEqual(calls.filter(c => c[0] === '预算上限对照').map(c => c[2]),
    [null, '核对原题', '使用旧条件', '替代条件甲', '替代条件乙']);
  assert.deepEqual((await (await page.request.get(base + root)).json()).turns, []);
  console.log(JSON.stringify({snapshots, calls, submissions: 2, manualAdvance: 0, learnerTurns: 0}));
} finally {
  try { await browser?.close(); }
  finally {
    server.kill('SIGTERM');
    await closed;
    await rm(data, {recursive: true, force: true});
  }
}
