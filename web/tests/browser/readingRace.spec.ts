import { expect, test } from '@playwright/test';

test('F02 笔记回源不会改动另一工作区的页面，直接开笔记本也不登记隐藏阅读器', async ({ page }) => {
  const alpha = { id: 'p', title: '甲区', goal: '核对原文' };
  const beta = { id: 'q', title: '乙区', goal: '查看日历' };
  const pointer = { material_id: 'm', version: 'v1', unit: 1, passage_id: 'passage' };
  const material = { id: 'm', version: 'v1', name: '观测.txt', format: 'txt', pages: 1 };
  const note = { id: 'n1', revision: 2, title: '合成记录', blocks: [{ text: '观测的条件', source: pointer }] };
  const writes: { method: string; path: string }[] = [];
  let unitHits = 0, holdUnit = false, releaseUnit!: () => void, unitSeen!: () => void;
  const unitGate = new Promise<void>(resolve => { releaseUnit = resolve; });
  const unitStarted = new Promise<void>(resolve => { unitSeen = resolve; });
  const snapshot = (project: typeof alpha) => ({
    project, objective: { id: 'goal', goal: project.goal }, study_state: 'awaiting_answer',
    stage: 'initial', prompt: project.goal, turns: [], in_reply_to: null,
  });
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value: unknown) => route.fulfill({ json: value });
    const write = () => { if (method !== 'GET') writes.push({ method, path }); };
    if (path === '/api/status') return json({ model_configured: true, chat_model_configured: false });
    if (path === '/api/projects') return json([alpha, beta]);
    if (path === '/api/projects/p') return json(snapshot(alpha));
    if (path === '/api/projects/q') return json(snapshot(beta));
    if (path === '/api/projects/p/materials') return json([material]);
    if (path === '/api/projects/q/materials') return json([]);
    if (path.endsWith('/chats')) return json({ sessions: [], before: null });
    if (path === '/api/projects/p/reading' && method === 'GET') return json(pointer);
    if (path === '/api/projects/p/reading' && method === 'PUT') { write(); return json(pointer); }
    if (path === '/api/projects/p/reading/display') { write(); return json({ id: 'display-' + writes.length }); }
    if (path === '/api/projects/p/reading/extensions') return json([]);
    if (path === '/api/projects/p/annotations') return json([]);
    if (path === '/api/projects/p/notes') return json([note]);
    if (path === '/api/projects/p/materials/m/versions/v1/units/1') {
      unitHits++;
      if (holdUnit) {
        unitSeen();
        await unitGate;
      }
      return route.fulfill({ json: { id: 'unit', blocks: [{ id: 'passage', text: '观测正文：纸轮登记为青六。' }] } }).catch(() => undefined);
    }
    if (path === '/api/projects/q/organizer') return json({
      entries: [], references: [], imports: [], memories: [], settings: { style: 'standard', week_start: 1 },
    });
    if (path === '/api/projects/q/operations') return json({ usage: {}, turns: {}, modules: [], version: { source_sha256: '', web_sha256: null } });
    if (path === '/api/projects/q/activities') return json([]);
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/library');
  await expect(page.getByRole('combobox', { name: '阅读材料', exact: true })).toHaveValue('m.v1');
  expect(writes).toEqual([{ method: 'POST', path: '/api/projects/p/reading/display' }]);
  expect(unitHits).toBe(1);
  await page.getByRole('link', { name: '笔记本', exact: true }).click();
  await page.getByLabel('笔记页').selectOption('n1');
  const source = page.locator('.notebook-source').first();
  await expect(source).toBeVisible();
  holdUnit = true;
  await source.click();
  await unitStarted;
  await page.goto(new URL('/#/projects/q/organizer?tab=calendar', page.url()).href);
  await expect(page.locator('.organizer-calendar')).toBeVisible();
  const target = page.url(), afterSide = writes.length;
  releaseUnit();
  holdUnit = false;
  await page.waitForTimeout(750);
  expect(page.url()).toBe(target);
  await expect(page.locator('.organizer-calendar')).toBeVisible();
  expect(writes.slice(afterSide).filter(w => w.path.startsWith('/api/projects/p/'))).toEqual([]);
  expect(unitHits).toBe(2);

  const beforeHidden = writes.length;
  await page.goto(new URL('/#/projects/p/library?tab=notebook', page.url()).href);
  await expect(page.locator('.notebook-pane')).toBeVisible();
  await page.waitForTimeout(750);
  expect(writes.slice(beforeHidden)).toEqual([]);
  expect(unitHits).toBe(2);

  await page.getByRole('link', { name: '阅读材料', exact: true }).click();
  await expect(page.getByRole('combobox', { name: '阅读材料', exact: true })).toHaveValue('m.v1');
  expect(writes.slice(beforeHidden)).toEqual([{ method: 'POST', path: '/api/projects/p/reading/display' }]);
  expect(unitHits).toBe(3);
  await expect(page.getByText('观测正文：纸轮登记为青六。', { exact: true })).toBeVisible();
});


test('F02 阅读位置已保存但回包迟到时，切回阅读页仍恢复材料、版本与选段', async ({ page }) => {
  const project = { id: 'p', title: '甲区', goal: '核对原文' };
  const materials = [
    { id: 'm1', version: 'v1', name: '甲材料.txt', format: 'txt', pages: 1 },
    { id: 'm2', version: 'v1', name: '乙材料.txt', format: 'txt', pages: 1 },
  ];
  const blocks = { m1: '甲材料正文：第一段。', m2: '乙材料正文：第二段。' };
  const writes: { method: string; path: string }[] = [];
  let saved: { material_id: string; version: string; unit: number; passage_id?: string } | null = null;
  let holdPut = false, releasePut!: () => void, putSeen!: () => void;
  const gate = new Promise<void>(resolve => { releasePut = resolve; });
  const started = new Promise<void>(resolve => { putSeen = resolve; });
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value: unknown) => route.fulfill({ json: value });
    const write = () => { if (method !== 'GET') writes.push({ method, path }); };
    if (path === '/api/status') return json({ model_configured: true, chat_model_configured: false });
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({ project, objective: { id: 'goal', goal: project.goal },
      study_state: 'awaiting_answer', stage: 'initial', prompt: project.goal, turns: [], in_reply_to: null });
    if (path === '/api/projects/p/materials') return json(materials);
    if (path.endsWith('/chats')) return json({ sessions: [], before: null });
    if (path === '/api/projects/p/reading' && method === 'GET') return json(saved);
    if (path === '/api/projects/p/reading' && method === 'PUT') {
      write();
      saved = req.postDataJSON();
      if (holdPut) {
        holdPut = false;
        putSeen();
        await gate;
      }
      return json(saved);
    }
    if (path === '/api/projects/p/reading/display') { write(); return json({ id: null }); }
    if (path === '/api/projects/p/reading/extensions') return json([]);
    if (path === '/api/projects/p/annotations') return json([]);
    if (path === '/api/projects/p/notes') return json([]);
    for (const m of materials) {
      if (path === `/api/projects/p/materials/${m.id}/versions/v1/units/1`) {
        return json({ id: 'unit-' + m.id, blocks: [{ id: 'passage-' + m.id, text: blocks[m.id as 'm1' | 'm2'] }] });
      }
    }
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/library');
  const select = page.getByRole('combobox', { name: '阅读材料', exact: true });
  await expect(select).toHaveValue('');
  holdPut = true;
  await select.selectOption('m2.v1');
  await started;
  expect(saved).toMatchObject({ material_id: 'm2', version: 'v1' });

  await page.getByRole('link', { name: '笔记本', exact: true }).click();
  await expect(page.locator('.notebook-pane')).toBeVisible();
  const hiddenFrom = writes.length;
  releasePut();
  await page.waitForTimeout(450);
  expect(saved).toMatchObject({ material_id: 'm2', version: 'v1' });
  expect(writes.slice(hiddenFrom)).toEqual([]);
  expect(await select.isVisible()).toBe(false);

  await page.getByRole('link', { name: '阅读材料', exact: true }).click();
  await expect(select).toHaveValue('m2.v1');
  await expect(page.getByLabel('就此选段提问')).toBeVisible();
  await expect(page.getByText('乙材料正文：第二段。', { exact: true })).toBeVisible();
  expect(writes.filter(w => w.method === 'PUT' && w.path === '/api/projects/p/reading')).toHaveLength(1);
});

test('F02 返回阅读页时旧位置补读不能覆盖用户随后选择的材料', async ({ page }) => {
  const project = { id: 'p', title: '甲区', goal: '核对原文' };
  const materials = [
    { id: 'm1', version: 'v1', name: '甲材料.txt', format: 'txt', pages: 1 },
    { id: 'm2', version: 'v1', name: '乙材料.txt', format: 'txt', pages: 1 },
  ];
  let saved: { material_id: string; version: string; unit: number; passage_id?: string } | null = null;
  let m2Gets = 0;
  let holdM2 = false, releaseM2!: () => void, m2Seen!: () => void;
  const gate = new Promise<void>(resolve => { releaseM2 = resolve; });
  const started = new Promise<void>(resolve => { m2Seen = resolve; });
  let holdPut = false, releasePut!: () => void, putSeen!: () => void;
  const putGate = new Promise<void>(resolve => { releasePut = resolve; });
  const putStarted = new Promise<void>(resolve => { putSeen = resolve; });
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value: unknown) => route.fulfill({ json: value });
    if (path === '/api/status') return json({ model_configured: true, chat_model_configured: false });
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({ project, objective: { id: 'goal', goal: project.goal },
      study_state: 'awaiting_answer', stage: 'initial', prompt: project.goal, turns: [], in_reply_to: null });
    if (path === '/api/projects/p/materials') return json(materials);
    if (path.endsWith('/chats')) return json({ sessions: [], before: null });
    if (path === '/api/projects/p/reading' && method === 'GET') return json(saved);
    if (path === '/api/projects/p/reading' && method === 'PUT') {
      saved = req.postDataJSON();
      if (holdPut) { holdPut = false; putSeen(); await putGate; }
      return json(saved);
    }
    if (path === '/api/projects/p/reading/display') return json({ id: null });
    if (path === '/api/projects/p/reading/extensions') return json([]);
    if (path === '/api/projects/p/annotations') return json([]);
    if (path === '/api/projects/p/notes') return json([]);
    for (const m of materials) {
      if (path === `/api/projects/p/materials/${m.id}/versions/v1/units/1`) {
        if (m.id === 'm2') {
          m2Gets++;
          if (holdM2 && m2Gets === 2) { m2Seen(); await gate; }
        }
        return json({ id: 'unit-' + m.id, blocks: [{ id: 'passage-' + m.id, text: m.id === 'm1' ? '甲材料正文。' : '旧乙材料正文。' }] });
      }
    }
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/library');
  const select = page.getByRole('combobox', { name: '阅读材料', exact: true });
  await expect(select).toHaveValue('');
  holdPut = true;
  await select.selectOption('m2.v1');
  await putStarted;
  await page.getByRole('link', { name: '笔记本', exact: true }).click();
  await expect(page.locator('.notebook-pane')).toBeVisible();
  releasePut();
  await page.waitForTimeout(350);

  holdM2 = true;
  await page.getByRole('link', { name: '阅读材料', exact: true }).click();
  await started;
  await select.selectOption('m1.v1');
  const m2BeforeRelease = m2Gets;
  releaseM2();
  await page.waitForTimeout(450);
  expect(m2BeforeRelease).toBe(2);
  await expect(select).toHaveValue('m1.v1');
  await expect(page.getByText('甲材料正文。', { exact: true })).toBeVisible();
  await expect(page.getByText('旧乙材料正文。', { exact: true })).toHaveCount(0);
  expect(saved).toMatchObject({ material_id: 'm1', version: 'v1' });
});


test('R3-04 初始阅读位置回包迟到不能覆盖用户已保存的新材料与选段', async ({ page }) => {
  const project = { id: 'p', title: '甲区', goal: '核对原文' };
  const materials = [
    { id: 'm1', version: 'v1', name: '甲材料.txt', format: 'txt', pages: 1 },
    { id: 'm2', version: 'v1', name: '乙材料.txt', format: 'txt', pages: 1 },
  ];
  let saved = { material_id: 'm1', version: 'v1', unit: 1, passage_id: 'passage-m1' };
  const puts: typeof saved[] = [];
  let holdReading = false, releaseReading!: () => void, readingStarted!: () => void;
  const gate = new Promise<void>(resolve => { releaseReading = resolve; });
  const started = new Promise<void>(resolve => { readingStarted = resolve; });
  let readingGets = 0;
  await page.route('/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, method = req.method();
    const json = (value: unknown) => route.fulfill({ json: value });
    if (path === '/api/status') return json({ model_configured: true, chat_model_configured: false });
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({ project, objective: { id: 'goal', goal: project.goal },
      study_state: 'awaiting_answer', stage: 'initial', prompt: project.goal, turns: [], in_reply_to: null });
    if (path === '/api/projects/p/materials') return json(materials);
    if (path.endsWith('/chats')) return json({ sessions: [], before: null });
    if (path === '/api/projects/p/reading' && method === 'GET') {
      const snapshot = { ...saved };
      readingGets++;
      if (holdReading) {
        readingStarted();
        await gate;
      }
      return json(snapshot);
    }
    if (path === '/api/projects/p/reading' && method === 'PUT') {
      saved = req.postDataJSON();
      puts.push(saved);
      return json(saved);
    }
    if (path === '/api/projects/p/reading/display') return json({ id: null });
    if (path === '/api/projects/p/reading/extensions') return json([]);
    if (path === '/api/projects/p/annotations') return json([]);
    if (path === '/api/projects/p/notes') return json([]);
    for (const material of materials) {
      if (path === `/api/projects/p/materials/${material.id}/versions/v1/units/1`) {
        return json({ id: 'unit-' + material.id, blocks: [{
          id: 'passage-' + material.id,
          text: material.id === 'm1' ? '甲材料正文。' : '乙材料正文。',
        }] });
      }
    }
    return route.fulfill({ status: 404 });
  });

  await page.goto('/#/projects/p/library');
  const select = page.getByRole('combobox', { name: '阅读材料', exact: true });
  await expect(select).toHaveValue('m1.v1');
  await expect(page.getByText('甲材料正文。', { exact: true })).toBeVisible();
  expect(puts).toHaveLength(0);
  const before = puts.length;

  holdReading = true;
  await page.reload();
  await started;
  await expect(select).toBeEnabled();
  await select.selectOption('m2.v1');
  await expect(select).toHaveValue('m2.v1');
  await expect(page.getByText('乙材料正文。', { exact: true })).toBeVisible();
  await expect(page.getByLabel('就此选段提问')).toBeVisible();
  await expect.poll(() => puts.length).toBe(before + 1);
  expect(puts.slice(before)).toEqual([{ material_id: 'm2', version: 'v1', unit: 1, passage_id: 'passage-m2' }]);
  expect(saved).toMatchObject({ material_id: 'm2', version: 'v1', passage_id: 'passage-m2' });

  holdReading = false;
  releaseReading();
  await page.waitForTimeout(450);
  await expect(select).toHaveValue('m2.v1');
  await expect(page.getByText('乙材料正文。', { exact: true })).toBeVisible();
  await expect(page.getByText('甲材料正文。', { exact: true })).toHaveCount(0);
  expect(puts.slice(before)).toHaveLength(1);
  expect(saved).toMatchObject({ material_id: 'm2', version: 'v1', passage_id: 'passage-m2' });
  expect(readingGets).toBeGreaterThanOrEqual(2);

  await page.reload();
  await expect(select).toHaveValue('m2.v1');
  await expect(page.getByLabel('就此选段提问')).toBeVisible();
  expect(puts).toEqual([{ material_id: 'm2', version: 'v1', unit: 1, passage_id: 'passage-m2' }]);
});

for (const superseded of [false, true]) {
  test(superseded ? '刷新恢复的原文加载失败不能覆盖新选择' : '刷新恢复的原文加载失败时显示原因', async ({ page }) => {
    const project = { id: 'p', title: '甲区', goal: '核对原文' };
    const materials = [
      { id: 'm1', version: 'v1', name: '甲材料.txt', format: 'txt', pages: 1 },
      { id: 'm2', version: 'v1', name: '乙材料.txt', format: 'txt', pages: 1 },
    ];
    const original = '/api/projects/p/materials/m1/versions/v1/units/1';
    let failRestore = false, release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    await page.route('/api/**', async route => {
      const req = route.request(), path = new URL(req.url()).pathname;
      const json = (value: unknown) => route.fulfill({ json: value });
      if (path === '/api/status') return json({ model_configured: true, chat_model_configured: false });
      if (path === '/api/projects') return json([project]);
      if (path === '/api/projects/p') return json({ project, objective: { id: 'goal', goal: project.goal },
        study_state: 'awaiting_answer', stage: 'initial', prompt: project.goal, turns: [], in_reply_to: null });
      if (path === '/api/projects/p/materials') return json(materials);
      if (path.endsWith('/chats')) return json({ sessions: [], before: null });
      if (path === '/api/projects/p/reading') return json(req.method() === 'PUT' ? req.postDataJSON()
        : { material_id: 'm1', version: 'v1', unit: 1, passage_id: 'a' });
      if (path === '/api/projects/p/reading/display') return json({ id: null });
      if (['/api/projects/p/reading/extensions', '/api/projects/p/annotations', '/api/projects/p/notes'].includes(path)) return json([]);
      if (path === original) {
        if (!failRestore) return json({ id: 'u1', blocks: [{ id: 'a', text: '甲材料正文。' }] });
        await gate;
        return route.fulfill({ status: 404, json: { detail: '甲材料原文已失效。' } });
      }
      if (path === '/api/projects/p/materials/m2/versions/v1/units/1') {
        return json({ id: 'u2', blocks: [{ id: 'b', text: '乙材料正文。' }] });
      }
      return route.fulfill({ status: 404 });
    });
    await page.goto('/#/projects/p/library');
    await expect(page.getByText('甲材料正文。', { exact: true })).toBeVisible();
    failRestore = true;
    const started = page.waitForRequest(req => new URL(req.url()).pathname === original);
    await page.reload();
    const request = await started;
    const select = page.getByRole('combobox', { name: '阅读材料', exact: true });
    const alert = page.locator('.reading-desk').getByRole('alert');
    if (superseded) {
      await select.selectOption('m2.v1');
      await expect(page.getByText('乙材料正文。', { exact: true })).toBeVisible();
    }
    release();
    await (await request.response())!.finished();
    if (superseded) {
      await page.evaluate(() => new Promise<void>(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
      await expect(select).toHaveValue('m2.v1');
      await expect(page.getByText('乙材料正文。', { exact: true })).toBeVisible();
      await expect(alert).toHaveCount(0);
    } else {
      await expect(alert).toHaveText('甲材料原文已失效。');
      await expect(select).toHaveValue('');
    }
  });
}
