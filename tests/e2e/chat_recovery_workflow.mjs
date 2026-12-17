// Real browser and FastAPI, disposable SQLite and a controlled model response.
import assert from 'node:assert/strict';
import { readFile, writeFile, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { join } from 'node:path';

const artifacts = process.argv[2];
const {chromium, expect} = (process.env.STUDYROUTE_PLAYWRIGHT_PACKAGE
  ? createRequire(process.env.STUDYROUTE_PLAYWRIGHT_PACKAGE)
  : createRequire(new URL('../../web/package.json', import.meta.url)))('@playwright/test');
const config = JSON.parse(await readFile(join(artifacts, 'ready.json'), 'utf8'));
assert.match(config.url, /^http:\/\/127\.0\.0\.1:\d+$/);
const browser = await chromium.launch({
  headless: true, chromiumSandbox: true,
  ...(process.env.STUDYROUTE_CHROME ? {executablePath: process.env.STUDYROUTE_CHROME} : {}),
});
const results = [];

async function log() {
  const lines = await readFile(join(artifacts, 'dispatches.jsonl'), 'utf8').catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return '';
  });
  return lines.trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
}

async function scenario(name, engine, fn) {
  const context = await browser.newContext();
  await context.route(url => url.origin !== config.url, route => route.abort('blockedbyclient'));
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const project = config.projects[engine];
  const route = '/api/projects/' + project;
  const listing = route + '/activities';
  const progress = route + '/runs/activity/';
  const native = '/api/v2/projects/' + project + '/turns/';
  const post = route + '/runs/activity';
  const url = config.url + '/#/projects/' + project + '/activities';
  const selected = page.getByLabel('已保存活动');
  const pending = page.getByRole('group', {name: '上一条聊天发送'});
  async function get(path) {
    const response = await page.request.get(config.url + path);
    assert.ok(response.ok(), path + ' HTTP ' + response.status());
    return response.json();
  }
  async function start() {
    await page.getByLabel('学习任务').fill(name);
    await page.getByRole('button', {name: '创建活动', exact: true}).click();
  }
  try {
    await page.goto(url);
    const detail = await fn({context, page, route, post, progress, native, listing, url, selected, pending, get, start});
    assert.deepEqual(errors, []);
    results.push({case: name, engine, ...detail});
    console.log('PASS', name, engine);
  } finally {
    await context.close();
  }
}

try {
  for (const [mode, engine] of [
    ['发送未到服务器', 'v2'],
    ['服务器已受理但回执丢失', 'v2'],
    ['服务器已受理但旧版回执丢失', 'legacy'],
    ['已收到回执但活动列表断开', 'v2'],
  ]) {
    await scenario(mode, engine, async ({page, post, progress, listing, selected, pending, get, start}) => {
      const posts = [];
      const receipts = [];
      let accepted;
      let breakList = false;
      const before = (await log()).length;
      page.on('request', request => {
        if (new URL(request.url()).pathname.startsWith(progress + 'receipts/')) receipts.push(request.method());
      });
      await page.route(url => url.pathname === listing, async route => {
        if (!breakList) return route.continue();
        breakList = false;
        await route.abort('internetdisconnected');
      });
      await page.route(url => url.pathname === post, async route => {
        assert.equal(route.request().method(), 'POST');
        posts.push(route.request().postDataJSON());
        if (posts.length === 1 && mode === '发送未到服务器') return route.abort('internetdisconnected');
        const rsp = await route.fetch();
        assert.equal(rsp.status(), 202, await rsp.text());
        accepted = (await rsp.json()).run_id;
        if (mode.includes('回执丢失')) return route.abort('internetdisconnected');
        if (mode.includes('列表断开')) breakList = true;
        return route.fulfill({response: rsp});
      });
      await start();
      await expect(pending).toBeVisible();
      await expect(page.getByRole('alert')).toContainText('连接中断');
      const first = posts[0];
      assert.equal(posts.length, 1);
      await page.reload();
      if (mode === '发送未到服务器') {
        await expect(pending).toContainText('尚未确认');
        await expect.poll(() => receipts.length).toBeGreaterThan(0);
        const missing = await page.request.get(config.url + progress + 'receipts/' + first.request_id);
        assert.equal(missing.status(), 404);
        assert.equal(posts.length, 1);
        assert.equal((await log()).length, before);
        await pending.getByRole('button', {name: '按原编号补交'}).click();
        await expect.poll(() => posts.length).toBe(2);
        assert.deepEqual(posts[1], first);
      }
      await expect.poll(() => accepted).toBeTruthy();
      await expect(selected).toHaveValue(accepted);
      await expect(pending).toHaveCount(0);
      await expect.poll(async () => (await get(progress + accepted)).state).toBe('completed');
      assert.equal(posts.length, mode === '发送未到服务器' ? 2 : 1);
      if (mode.includes('回执丢失')) assert.deepEqual(receipts, ['GET']);
      if (mode.includes('列表断开')) assert.deepEqual(receipts, []);
      const activity = (await get(listing)).filter(row => row.prompt === mode);
      assert.deepEqual(activity.map(row => row.id), [accepted]);
      const view = await get(progress + accepted);
      if (engine === 'legacy') assert.equal(view.chat_runtime, null);
      else assert.deepEqual(view.chat_runtime, {phase: 'completed', allowed_actions: []});
      const calls = (await log()).slice(before);
      assert.deepEqual(calls.map(c => [c.engine, c.stage]), engine === 'legacy'
        ? [['legacy', 'activity_chat']] : [['v2', 'plan'], ['v2', 'answer']]);
      return {run_id: accepted, browser_posts: posts.length, receipt_gets: receipts.length, calls};
    });
  }

  await scenario('外部回执待核对', 'v2', async ({page, selected, get, native, start}) => {
    const before = (await log()).length;
    const retries = [];
    page.on('request', request => {
      if (request.method() === 'POST' && new URL(request.url()).pathname.endsWith('/retry')) retries.push(1);
    });
    await start();
    const label = page.getByRole('status').filter({hasText: '结果待核对'});
    await expect(label).toContainText('不会自动重发');
    await expect(page.getByRole('button', {name: '从已存步骤恢复'})).toHaveCount(0);
    await expect(page.getByRole('button', {name: '取消任务'})).toBeVisible();
    const id = await selected.inputValue();
    await page.getByRole('button', {name: '刷新进度'}).click();
    assert.equal((await get(native + id)).phase, 'reconciliation_required');
    assert.deepEqual(retries, []);
    assert.deepEqual((await log()).slice(before), [{engine: 'v2', stage: 'plan'}]);
    return {run_id: id};
  });

  for (const mode of ['取消后的回执', '关闭标签后完成']) {
    await scenario(mode, 'v2', async ({context, page, progress, native, selected, listing, url, get, start}) => {
      const marker = join(artifacts, 'answer-started');
      const release = join(artifacts, 'release-answer');
      await rm(marker, {force: true});
      await rm(release, {force: true});
      await start();
      await expect.poll(async () => readFile(marker, 'utf8').then(() => true, () => false)).toBe(true);
      await expect.poll(() => selected.inputValue()).not.toBe('');
      const id = await selected.inputValue();
      await page.reload();
      await expect(selected).toHaveValue(id);
      const sibling = await context.newPage();
      await sibling.goto(url);
      await sibling.getByLabel('已保存活动').selectOption(id);
      try {
        if (mode === '取消后的回执') {
          await expect(page.getByRole('button', {name: '取消任务'})).toBeVisible();
          await page.getByRole('button', {name: '取消任务'}).click();
          await expect.poll(async () => (await get(native + id)).phase).toBe('canceled');
        } else {
          await page.close();
        }
      } finally {
        await writeFile(release, '');
      }
      if (mode === '取消后的回执') {
        await expect.poll(async () => (await get(native + id + '/calls')).calls
          .some(call => call.step === 'answer' && call.usage.total_tokens > 0)).toBe(true);
        await sibling.getByRole('button', {name: '刷新进度'}).click();
        await expect(sibling.getByRole('status').filter({hasText:'已取消'})).toContainText('已报告');
        assert.equal((await get(native + id)).text, null);
        assert.equal((await get(progress + id)).events.some(e => e.state === 'completed'), false);
      } else {
        await expect(sibling.getByRole('status').filter({hasText:'已完成'})).toBeVisible();
        const state = await sibling.request.get(config.url + native + id).then(r => r.json());
        assert.equal(state.phase, 'completed');
        assert.equal(state.text, '这是固定模型的本轮回答。');
        const list = await sibling.request.get(config.url + listing).then(r => r.json());
        assert.equal(list.filter(row => row.prompt === mode).length, 1);
        await sibling.getByRole('button', {name: '刷新进度'}).click();
        await expect(sibling.getByRole('button', {name: '取消任务'})).toHaveCount(0);
        // An already-open tab may have held the old button when completion won the race.
        const lostRace = await sibling.request.post(config.url + progress + id + '/cancel');
        assert.equal(lostRace.status(), 200);
        assert.equal((await lostRace.json()).state, 'completed');
      }
      return {run_id:id};
    });
  }
  await writeFile(join(artifacts, 'browser.json'), JSON.stringify(results, null, 2) + '\n');
} finally {
  await writeFile(join(artifacts, 'stop'), '');
  await browser.close();
}
