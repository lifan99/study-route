import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { progressPage } from './runPage';

test('编辑、断线、刷新、重试、展示回执与原页引用', async ({ page }) => {
  const project = { id: 'p', title: '运动与速度', goal: '理解速度与方向' };
  const material = { id: 'm', name: '速度.pdf', version: 'version-a', pages: 2 };
  const bodies: { submission_id: string; answer: string; material_ids: string[] }[] = [];
  let completed = false;
  let acknowledged = false;
  const turn = {
    id: 't',
    submission_id: '',
    state: 'completed',
    answer: '方向变了',
    text: '请比较两个方向。',
    status: 'unconfirmed',
    reason: 'assessment_uncertain',
    coverage: 'partial',
    next_action: 'ask_for_explanation',
    stage: 'initial',
    prompt: '为什么速度有变化？',
    help_kind: 'key_hint',
    delivery: 'uncertain',
    support: [{ quote: '后台核对专用原文' }],
    citations: [
      { material_id: 'm', version: 'version-a', page: 2, name: '速度.pdf', quote: '速度有方向。' },
    ],
  };
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    const json = (data: unknown) => route.fulfill({ json: data });
    if (path === '/api/status') return json({ model_configured: true, model: 'test' });
    if (path === '/api/projects') return json([project]);
    if (path.endsWith('/materials')) return json([material]);
    if (path.endsWith('/p'))
      return json({
        project, objective: {id: 'goal', goal: project.goal}, in_reply_to:completed?turn.id:null,study_state:'awaiting_answer',
        stage: 'initial',
        prompt: '为什么速度有变化？',
        turns: completed ? [turn] : [],
      });
    if (path.endsWith('/runs/study') && route.request().method() === 'POST') {
      const payload = route.request().postDataJSON();
      bodies.push(payload);
      if (bodies.length === 1) return route.abort();
      turn.submission_id = payload.submission_id;
      return route.fulfill({ status: 202, json: progressPage('study', turn.id, ['running']) });
    }
    if (path.endsWith('/runs/study/t')) {
      completed = true;
      const after = Number(new URL(route.request().url()).searchParams.get('after'));
      return json(progressPage('study', turn.id, ['running', 'completed'], after));
    }
    if (path.endsWith('/receipt')) {
      acknowledged = await page.getByText(turn.text, { exact: true }).isVisible();
      return route.fulfill({ status: 204 });
    }
    return route.fulfill({ status: 404 });
  });
  await page.goto('/#/projects/p/study');
  await expect(page.getByRole('navigation', { name: '引导学习分区' })).toBeVisible();
  await page.getByRole('textbox', { name: '我的解释' }).fill('方向变了');
  await page.getByRole('button', { name: '提交解释' }).click();
  await expect(page.getByRole('alert').filter({hasText:'连接中断'})).toBeVisible();
  await page.reload();
  await expect(page.getByRole('textbox', { name: '我的解释' })).toHaveValue('方向变了');
  await page.getByRole('button', { name: '重试提交' }).click();
  await expect(page.getByText(turn.text, { exact: true })).toBeVisible();
  await expect.poll(() => acknowledged).toBe(true);
  expect(bodies).toHaveLength(2);
  expect(bodies[1]).toEqual(bodies[0]);
  expect(bodies[1].material_ids).toEqual(['m']);
  await expect(page.getByRole('link', { name: '速度.pdf · 第 2 页' })).toHaveAttribute(
    'href',
    '/api/projects/p/materials/m/versions/version-a/pdf#page=2',
  );
  await page.getByRole('navigation', { name: '引导学习分区' }).getByRole('link', { name: '学习记录', exact: true }).click();
  await expect(page.getByText('待确认', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: /方向变了/ }).click();
  await expect(page.getByText('本次材料只支持判断目标的一部分。', { exact: true })).toBeVisible();
  await expect(page.getByText('后台核对专用原文', { exact: true })).toHaveCount(0);
  const waiting = page.waitForEvent('download');
  await page.getByRole('button', { name: '导出' }).click();
  const file = await (await waiting).path();
  const record = await readFile(file!, 'utf8');
  expect(record).toContain('方向变了');
  expect(JSON.parse(record).turns[0].evidence.coverage).toBe('partial');
  expect(record).not.toContain('后台核对专用原文');
});

test('窄屏能创建项目并从工作台切换', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  let projects: { id: string; title: string; goal: string }[] = [];
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/status')
      return route.fulfill({ json: { model_configured: false, model: '' } });
    if (path === '/api/material-formats')
      return route.fulfill({ json: { extensions: ['.pdf'], previews: { pdf: 'pdf' } } });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    if (path.endsWith('/projects') && route.request().method() === 'POST') {
      const project = { id: 'new', ...route.request().postDataJSON() };
      projects = [project];
      return route.fulfill({ status: 201, json: project });
    }
    if (path.endsWith('/projects')) return route.fulfill({ json: projects });
    const project = projects[0];
    if (project) {
      const objective = { id: 'goal-new', goal: project.goal };
      if (path === '/api/projects/new/paths')
        return route.fulfill({ json: { active_path_id: null, paths: [] } });
      if (path === '/api/projects/new/objectives') return route.fulfill({ json: [objective] });
      if (path === '/api/projects/new')
        return route.fulfill({
          json: {
            project, objective, study_state: 'awaiting_answer', in_reply_to: null,
            stage: 'initial', prompt: '写下你的初步理解。', turns: [],
          },
        });
    }
    return route.fulfill({ status: 404 });
  });
  await page.goto('/#/');
  await page.getByRole('link', { name: '创建第一个工作区' }).click();
  await page.getByLabel('工作区名称').fill('生物复习');
  await page.getByLabel('学习目标').fill('区分遗传和变异');
  await page.getByRole('button', { name: '创建项目', exact: true }).click();
  await expect(page).toHaveURL(/#\/projects\/new\/chat/);
  await page.getByRole('button', {name:'打开导航', exact:true}).click();
  await page.getByRole('link', {name:'学习活动与作品', exact:true}).click();
  await page.getByRole('button', {name:'打开导航', exact:true}).click();
  await page.getByRole('link', {name:'引导学习', exact:true}).click();
  await page.getByRole('navigation', {name:'引导学习分区'}).getByRole('link', {name:'路径与复习', exact:true}).click();
  await expect(page.getByRole('heading', { name: '生物复习' })).toBeVisible();
  await page.getByRole('link', { name: '开始学习', exact: true }).click();
  await expect(page.getByLabel('我的解释')).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  );
});

test('助教反馈与学习记录共用数学排版，学生原话和资料引文按原样保留', async ({page}) => {
  const project = {id:'p', title:'向量', goal:'内积'};
  const turn = {
    id:'one', state:'completed', stage:'initial', prompt:'怎样判断正交？',
    answer:'**我的猜测** $x$', text:'**条件** \\(x \\cdot y=0\\)', delivery:'uncertain',
    citations:[{material_id:'m',version:'a',name:'几何',page:1,quote:'**引用** $y$'}],
  };
  let receipts = 0;
  await page.route('/api/**', route => {
    const path = new URL(route.request().url()).pathname;
    const json = (data:unknown) => route.fulfill({json:data});
    if (path.endsWith('/status')) return json({model_configured:true});
    if (path.endsWith('/projects')) return json([project]);
    if (path.endsWith('/p')) return json({project, objective:{id:'g',goal:project.goal}, stage:'initial',
      study_state:'awaiting_answer', in_reply_to:turn.id, prompt:turn.prompt, turns:[turn]});
    if (path.endsWith('/receipt')) { receipts++; return route.fulfill({status:204}); }
    if (path.endsWith('/learning-home')) return json({paths:[],next:null,last:{...turn,feedback:turn.text}});
    return json([]);
  });
  await page.goto('/#/projects/p/study');
  await expect(page.locator('.feedback strong')).toHaveText('条件');
  await expect(page.locator('.feedback .katex')).toHaveCount(1);
  await expect(page.locator('.feedback blockquote')).toHaveText(turn.citations[0].quote);
  await expect.poll(() => receipts).toBe(1);
  await page.getByRole('navigation',{name:'引导学习分区'}).getByRole('link',{name:'学习记录'}).click();
  await page.getByRole('button',{name:/我的猜测/}).click();
  await expect(page.locator('.record-detail .katex')).toHaveCount(1);
  await expect(page.locator('.record-detail')).toContainText(turn.answer);
  await page.goto('/#/projects/p/learn');
  await page.getByText('回看上次作答').click();
  const history = page.getByRole('region',{name:'原作答和反馈'});
  await expect(history.locator('.katex')).toHaveCount(1);
  await expect(history).toContainText(turn.answer);
  expect(receipts).toBe(1);
});

test('最后一段关键引文进入视口之后才回执', async ({ page }) => {
  const p = { id: 'p', title: '速度', goal: '理解方向' };
  const turn = {
    id: 'hint',
    submission_id: 's',
    state: 'completed',
    answer: '再帮我想想',
    text: '请看下面两处原文。',
    status: 'unconfirmed',
    help_kind: 'key_hint',
    delivery: 'uncertain',
    citations: ['先比较两个时刻', '最后比较方向'].map((quote, i) => ({
      material_id: 'm',
      version: 'v',
      page: i + 1,
      name: '教材.pdf',
      passage_id: 'f' + i,
      quote,
    })),
  };
  let receipts = 0;
  await page.route(/\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (!path.startsWith('/api/')) return route.continue();
    if (path.endsWith('/receipt')) {
      receipts++;
      return route.fulfill({ status: 204 });
    }
    if (path.endsWith('/status'))
      return route.fulfill({ json: { model_configured: true, model: 'test' } });
    if (path.endsWith('/projects')) return route.fulfill({ json: [p] });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    return route.fulfill({
      json: {
        project: p, objective: {id: 'goal', goal: p.goal},
        stage: 'initial',
        in_reply_to: turn.id,
        prompt: '再解释一次',
        turns: [turn],
      },
    });
  });
  await page.setViewportSize({ width: 860, height: 640 });
  await page.addInitScript(() => {
    const observer = new MutationObserver(() => {
      if (!document.head || document.getElementById('citation-layout')) return;
      const style = document.createElement('style');
      style.id = 'citation-layout';
      style.textContent = '.sources li:last-child {margin-top:110vh!important}';
      document.head.appendChild(style);
    });
    observer.observe(document, { childList: true, subtree: true });
  });
  await page.goto('/#/projects/p/study');
  await expect(page.getByText(turn.text, { exact: true })).toBeInViewport();
  await expect(page.getByText('最后比较方向', { exact: true })).not.toBeInViewport();
  await page.evaluate(
    () =>
      new Promise<void>((resolve) =>
        requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
      ),
  );
  expect(receipts).toBe(0);
  await page.getByText('最后比较方向', { exact: true }).scrollIntoViewIfNeeded();
  await expect.poll(() => receipts).toBe(1);
});

test('失败的作答保留在记录中，原请求和依据不会伪装为判定', async ({ page }) => {
  const p = { id: 'p', title: '速度', goal: '区分速度与方向' };
  const failed = {
    id: 'failed',
    submission_id: 's',
    in_reply_to: null,
    state: 'failed',
    material_ids: [],
    answer: '我认为方向改变',
    text: '',
    stage: 'initial',
    prompt: '写初步解释',
    status: null,
    citations: [],
  };
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/status'))
      return route.fulfill({ json: { model_configured: true, model: 'test' } });
    if (path.endsWith('/projects')) return route.fulfill({ json: [p] });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    if (path.endsWith('/runs/study/failed')) {
      const after = Number(new URL(route.request().url()).searchParams.get('after'));
      return route.fulfill({ json: progressPage('study', failed.id, ['running', 'failed'], after) });
    }
    return route.fulfill({
      json: {
        project: p, objective: {id: 'goal', goal: p.goal},
        turns: [failed],
        stage: 'initial',
        prompt: failed.prompt,
        in_reply_to: null,
      },
    });
  });
  await page.goto('/#/projects/p/study');
  await expect(page.getByRole('textbox', { name: '我的解释' })).toHaveValue(failed.answer);
  await page.getByRole('navigation', { name: '引导学习分区' }).getByRole('link', { name: '学习记录', exact: true }).click();
  await expect(page.getByText('回复失败', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: /我认为方向改变/ }).click();
  await expect(page.getByText(failed.prompt, { exact: true })).toBeVisible();
  await expect(page.getByText('判定依据', { exact: true })).toHaveCount(0);
});
