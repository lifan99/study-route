import { expect, test } from '@playwright/test';

test('材料问题按需展开，按版本打开整页、旧引文和标出的区域', async ({ page }) => {
  const project = { id: 'p', title: '速度与方向', goal: '解释方向的意义' };
  const material = { id: 'm', name: '物理.pdf', version: 'new', pages: 50 };
  const quality = '/api/projects/p/materials/m/versions/new/quality';
  const issues = Array.from({ length: 21 }, (_, i) => ({
    page: i + 2,
    kind: ['image', 'blank', 'legacy', 'unsupported_layout', 'encoding'][i] ?? 'needs_ocr',
    box: i === 0 ? [0.1, 0.2, 0.3, 0.4] : null,
  }));
  const qualityOffsets: number[] = [];
  const ocrRequests: string[] = [];
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async (route) => {
    const url = new URL(route.request().url());
    const json = (data: unknown) => route.fulfill({ json: data });
    if (url.pathname.endsWith('/ocr') && route.request().method() === 'POST') {
      ocrRequests.push(url.pathname + url.search);
      return json({ text: '扫描区域候选文字' });
    }
    if (url.pathname.endsWith('/material-formats')) return json({extensions:['.pdf'], previews:{pdf:'pdf'}});
    if (url.pathname === quality) {
      const offset = Number(url.searchParams.get('offset') || '0');
      qualityOffsets.push(offset);
      return json({ total: 21, issues: issues.slice(offset, offset + 20) });
    }
    if (url.pathname.endsWith('/status')) return json({ model_configured: true });
    if (url.pathname.endsWith('/projects')) return json([project]);
    if (url.pathname.endsWith('/materials')) return json([material]);
    if (url.pathname.endsWith('/p')) return json({
      project, objective: {id: 'goal', goal: project.goal}, study_state: 'awaiting_answer', in_reply_to: 't',
      stage: 'initial', prompt: project.goal, turns: [{
        id: 't', submission_id: 's', state: 'completed', delivery: 'delivered', text: '请回看材料。',
        citations: [{ name: '物理.pdf', material_id: 'm', version: 'old', page: 5,
          quote: '原文', box: [0.1, 0.2, 0.3, 0.4] }],
      }],
    });
    return route.fulfill({ status: 404 });
  });
  await page.goto('/#/projects/p/study');
  const pane = page.locator('aside.materials');
  const open = pane.getByRole('button', { name: '查看解析情况' });
  await expect(open).toBeVisible({ timeout: 2000 });
  expect(qualityOffsets).toEqual([]);
  await open.click();
  await expect(pane.getByText(/空白页/)).toBeVisible();
  await expect(pane.getByText(/旧版.*未评估/)).toBeVisible();
  await expect(pane.getByText(/扫描/).first()).toBeVisible();
  await expect(pane.getByRole('link', { name: '第 2 页区域' })).toHaveAttribute('href',
    '/api/projects/p/materials/m/versions/new/pages/2/region?left=0.1&top=0.2&right=0.3&bottom=0.4');
  await expect(pane.getByRole('link', { name: '第 2 页原页', exact: true })).toHaveAttribute('href',
    '/api/projects/p/materials/m/versions/new/pdf#page=2');
  await pane.getByRole('button', { name: '显示更多' }).click();
  await expect(pane.getByRole('link', { name: '第 22 页原页' })).toBeVisible();
  expect(qualityOffsets).toEqual([0, 20]);
  expect(ocrRequests).toEqual([]);
  await expect(pane.getByRole('button', { name: '识别第 5 页文字' })).toBeVisible();
  await expect(pane.getByRole('button', { name: '识别第 6 页文字' })).toBeVisible();
  await pane.getByRole('button', { name: '识别第 2 页区域文字', exact: true }).click();
  await expect(pane.getByText('扫描区域候选文字', { exact: true })).toBeVisible();
  await expect(pane.getByText(/待核对文字/)).toBeVisible();
  expect(ocrRequests).toEqual(['/api/projects/p/materials/m/versions/new/pages/2/ocr?left=0.1&top=0.2&right=0.3&bottom=0.4']);
  await expect(page.getByRole('link', { name: '查看引文区域' })).toHaveAttribute('href',
    '/api/projects/p/materials/m/versions/old/pages/5/region?left=0.1&top=0.2&right=0.3&bottom=0.4');
  await expect(page.getByRole('link', { name: '物理.pdf · 第 5 页' })).toHaveAttribute('href',
    '/api/projects/p/materials/m/versions/old/pdf#page=5');
});


test('表格引文保留行列标题，滚动看到最右列才确认提示', async ({ page }) => {
  const project = { id: 'table', title: '年度读数', goal: '比较年度读数' };
  const units = '地区（从供电公司全年电费账单汇总，计量单位为千瓦时）';
  const firstYear = '2024 年实际用电量（含上半年与下半年）';
  const turn = {
    id: 't', submission_id: 's', state: 'completed', delivery: 'uncertain', text: '请比较这两年的读数。',
    citations: [{
      material_id: 'm', version: 'v1', page: 4, name: '读数.pdf', kind: 'table',
      quote: [units, firstYear, '2025 年'].join('\t') + '\n甲地\t24\t31\n乙地\t15\t24',
    }],
  };
  let receipts = 0;
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/receipt')) {
      receipts++;
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith('/status')) return route.fulfill({ json: { model_configured: true } });
    if (path.endsWith('/projects')) return route.fulfill({ json: [project] });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    if (path === '/api/material-formats') return route.fulfill({ json: { extensions: ['.pdf'], previews: { pdf: 'pdf' } } });
    if (path === '/api/projects/table') return route.fulfill({ json: { project, objective: {id: 'goal', goal: project.goal}, study_state:'awaiting_answer',in_reply_to:turn.id,stage: 'initial', prompt: project.goal, turns: [turn] } });
    return route.fulfill({ status: 404 });
  });
  await page.setViewportSize({ width: 470, height: 840 });
  await page.goto('/#/projects/table/study');
  const table = page.getByRole('table', { name: /读数.pdf/ });
  await expect(table).toBeVisible();
  await expect(table.getByRole('columnheader')).toHaveText([units, firstYear, '2025 年']);
  await expect(table.getByRole('row', { name: /甲地/ }).getByRole('cell')).toHaveText(['24', '31']);
  await expect(table.getByRole('row', { name: /乙地/ }).getByRole('cell')).toHaveText(['15', '24']);
  const right = table.getByRole('columnheader', { name: '2025 年' });
  await expect(right).not.toBeInViewport();
  const afterPaint = () => page.evaluate(() => new Promise<void>((done) =>
    requestAnimationFrame(() => requestAnimationFrame(() => done()))));
  await afterPaint();
  expect(receipts).toBe(0);
  const scroll = table.locator('..');
  const { width, last } = await scroll.evaluate(node => ({
    width: node.clientWidth, last: node.scrollWidth - node.clientWidth,
  }));
  expect(width).toBeGreaterThan(0);
  expect(last).toBeGreaterThan(0);
  // 逐段阅读，避免直接跳到末列时跳过较长中文列名的结尾。
  for (let offset = width / 2; offset < last; offset += width / 2) {
    await scroll.evaluate((node, left) => { node.scrollLeft = left; }, offset);
    await afterPaint();
  }
  await right.scrollIntoViewIfNeeded();
  await expect(right).toBeInViewport({ ratio: 1 });
  expect(await scroll.evaluate((node) => node.scrollLeft)).toBeGreaterThan(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(470);
  await expect.poll(() => receipts).toBe(1);
});


test('原件不变的旧材料重新导入后可就地看到新版解析报告', async ({ page }) => {
  const project = { id: 'p', title: '旧项目', goal: '区分速度和速率' };
  const material = { id: 'm', name: '旧教材.pdf', version: 'same-hash', pages: 2 };
  let uploads = 0;
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, (route) => {
    const path = new URL(route.request().url()).pathname;
    const json = (body: unknown) => route.fulfill({ json: body });
    if (path.endsWith('/material-formats')) return json({extensions:['.pdf'], previews:{pdf:'pdf'}});
    if (path.endsWith('/status')) return json({ model_configured: true });
    if (path.endsWith('/projects')) return json([project]);
    if (path.endsWith('/materials')) {
      if (route.request().method() === 'GET') return json([material]);
      uploads++;
      return json(material);
    }
    if (path.endsWith('/quality')) return json(uploads === 0
      ? { total: 1, issues: [{ page: 1, kind: 'legacy', box: null }] }
      : { total: 1, issues: [{ page: 2, kind: 'encoding', box: null }] });
    return json({ project, objective: {id: 'goal', goal: project.goal}, stage: 'initial', prompt: project.goal, turns: [] });
  });
  await page.goto('/#/projects/p/study');
  const pane = page.locator('aside.materials');
  const open = pane.getByRole('button', { name: '查看解析情况' });
  await open.click();
  await expect(pane.getByText(/旧版导入/)).toBeVisible();
  await pane.getByLabel('导入学习材料').setInputFiles({
    name: material.name, mimeType: 'application/pdf', buffer: Buffer.from('%PDF-1.7'),
  });
  await expect.poll(() => uploads).toBe(1);
  await expect(pane.getByText(/旧版导入/)).toHaveCount(0);
  await open.click();
  await expect(pane.getByText(/文字编码异常/)).toBeVisible();
  await expect(pane.getByRole('link', { name: '第 2 页原页' })).toHaveAttribute('href',
    '/api/projects/p/materials/m/versions/same-hash/pdf#page=2');
});
