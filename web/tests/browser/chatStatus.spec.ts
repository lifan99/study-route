import { expect, test, type Page } from '@playwright/test';
import { progressPage } from './runPage';

async function activityPage(page: Page, chatCompleted: () => boolean, unknown = false,
  failedReview?: {retrieval: () => unknown; effects: object[]}, answer?: string) {
  const base = {
    material_ids: [], editions: {}, attachment_ids: [], objective_id: null,
    question_id: null, parent_run_id: null, source: null, tools: ['materials'],
  };
  const chat = { ...base, id: 'chat-1', activity: 'chat', prompt: '合成资料里的质保期？' };
  const report = {
    ...base, id: 'report-1', activity: 'research', prompt: '合成报告',
    state: 'completed', workflow_state: 'completed', output: {},
  };
  const chatJob = (done: boolean) => ({
    ...chat, state: done ? 'completed' : unknown ? 'interrupted' : 'running',
    workflow_state: done ? 'completed' : unknown ? 'interrupted' : 'running',
    ...(failedReview && {retrieval: failedReview.retrieval(), reason:'unverified_evidence'}),
    output: failedReview ? {kind:'insufficient_evidence', text:'回答未能通过核验，暂不展示结论。', sources:[]}
      : answer && done ? {kind:'answer', text:answer, sources:[]}
      : done ? {kind: 'insufficient_evidence', text: '当前可核对的依据不足。', sources: []} : {},
  });

  await page.route('/api/**', async route => {
    const url = new URL(route.request().url());
    const {pathname} = url;
    const project = {id: 'p', title: '状态验收', goal: '检查界面状态'};
    if (pathname === '/api/status') return route.fulfill({json: {model_configured: true}});
    if (pathname === '/api/projects') return route.fulfill({json: [project]});
    if (pathname === '/api/projects/p') {
      return route.fulfill({json: {project, objective: {id: 'goal'}, turns: []}});
    }
    if (pathname.endsWith('/capabilities')) {
      return route.fulfill({json: ['chat', 'research'].map(name => ({name, enabled: true, tools: ['materials']}))});
    }
    if (pathname.endsWith('/materials')) return route.fulfill({json: []});
    if (pathname.endsWith('/library-access')) return route.fulfill({json:{libraries:[], default_library_ids:[]}});
    if (pathname.endsWith('/chat-library-selection/s')) return route.fulfill({json:{mode:'none', library_ids:[]}});
    if (pathname.endsWith('/chats')) return route.fulfill({json:{sessions:[{session_id:'s', title:chat.prompt}],before:null}});
    if (pathname.endsWith('/chats/s') && failedReview) {
      const saved = {...chat, request_id:'req', engine:2, state:'completed', text:chatJob(true).output.text,
        sources:[], web_sources:[], clarifications:[], notice:'', can_link:false, reason:'unverified_evidence',
        retrieval:failedReview.retrieval(), chat_runtime:{phase:'completed',allowed_actions:[],effects:failedReview.effects}};
      return route.fulfill({json:{messages:[saved], before:null, modern:true, can_send:true}});
    }
    if (pathname.endsWith('/activities')) return route.fulfill({json: [chatJob(false), report]});
    if (pathname.endsWith('/activities/chat-1')) return route.fulfill({json: chatJob(chatCompleted())});
    if (pathname.endsWith('/activities/report-1')) return route.fulfill({json: report});
    if (pathname.endsWith('/runs/activity/chat-1') || pathname.endsWith('/runs/activity/report-1')) {
      const id = pathname.split('/').at(-1)!;
      const done = id === report.id || chatCompleted();
      return route.fulfill({json: {
        ...progressPage('activity', id, done ? ['running', 'completed'] : unknown ? ['running', 'interrupted'] : ['running'], Number(url.searchParams.get('after'))),
        ...(failedReview && {chat_runtime: {phase:'completed', allowed_actions:[], effects:failedReview.effects}}),
        reason: failedReview ? 'unverified_evidence' : done ? 'missing_evidence' : unknown ? 'external_result_unknown' : null,
        ...(unknown && {chat_runtime: {phase: 'reconciliation_required', allowed_actions: ['cancel']}}),
      }});
    }
    return route.fulfill({status: 404});
  });
  await page.goto('/#/projects/p/activities');
  const activities = page.getByLabel('已保存活动');
  await activities.selectOption(chat.id);
  return activities;
}

test('完成的问答无需刷新即可更新活动列表，切换活动后也保留新状态', async ({page}) => {
  let done = false;
  const activities = await activityPage(page, () => done);
  const option = activities.locator('option[value="chat-1"]');
  await expect(page.getByRole('status')).toContainText('正在执行');
  await expect(option).toContainText('正在执行');

  done = true;
  await expect(page.getByText('当前可核对的依据不足。', {exact: true})).toBeVisible();
  await expect(page.getByRole('status')).toContainText('已完成');
  await expect(option).toContainText('已完成', {timeout: 3500});

  await activities.selectOption('report-1');
  await expect(page.getByRole('heading', {name: '合成报告'})).toBeVisible();
  await expect(option).toContainText('已完成');
});

test('问答和报告的缺依据状态使用各自的文案', async ({page}) => {
  const activities = await activityPage(page, () => true);
  const status = page.getByRole('status');
  await expect(status).toContainText('当前资料不足以回答这个问题', {timeout: 3500});
  await expect(status).not.toContainText('报告正文');

  await activities.selectOption('report-1');
  await expect(page.getByRole('heading', {name: '合成报告'})).toBeVisible();
  await expect(status).toContainText('没有取得支撑报告正文的依据');
  await expect(status).not.toContainText('当前资料不足以回答这个问题');
});

test('外部结果未知时提示不自动重发，不能恢复原执行', async ({page}) => {
  await activityPage(page, () => false, true);
  await expect(page.getByRole('status')).toContainText('结果待核对');
  await expect(page.getByRole('status')).toContainText('不会自动重发');
  await expect(page.getByRole('button', {name: '从已存步骤恢复'})).toHaveCount(0);
  await expect(page.getByRole('button', {name: '取消任务'})).toBeVisible();
});

test('核验失败时可查原页与独立写入，刷新后隐藏旧资料', async ({page}) => {
  const ref = {material_id:'m', version:'v', page:2, passage_id:'p2', name:'合成教材.pdf', quote:'可查原文'};
  const effect = {file_id:'file', version:2, area:'file', operation:'append', effect_id:'done', applied:true,
    visible:true, can_open:true, target:'独立笔记.md'};
  let visible = true;
  await activityPage(page, () => true, false, {
    effects:[effect],
    retrieval:() => visible ? {status:'recorded', steps:[{kind:'read',status:'found',attempts:1,sources:[ref]}]}
      : {status:'unavailable', steps:[]},
  });
  await page.route('**/units/2/view**', route => route.fulfill({contentType:'text/html', body:'教材第 2 页'}));
  await expect(page.getByText('回答未能通过核验，暂不展示结论。')).toBeVisible();
  const receipt = page.getByText('已追加 · 独立笔记.md · 版本 2');
  await expect(receipt).toHaveCount(1);
  await page.getByText('查证过程', {exact:true}).click();
  const process = page.locator('.chat-retrieval');
  await expect(process).toContainText('直接读取');
  await expect(process).not.toContainText('首查');
  const link = process.getByRole('link', {name:'合成教材.pdf · 第 2 页'});
  await expect(link).toHaveAttribute('href','/api/projects/p/materials/m/versions/v/units/2/view?passage_id=p2&turn_id=chat-1#p-p2');
  await link.click();
  await expect(page.frameLocator('dialog iframe').getByText('教材第 2 页')).toBeVisible();
  await page.getByRole('button', {name:'关闭原文预览'}).click();
  visible = false;
  await page.getByRole('button', {name:'刷新进度'}).click();
  await expect(process).toContainText('原出处当前不可查看');
  await expect(page.locator('body')).not.toContainText(/可查原文|合成教材/);
  await expect(process.locator('a')).toHaveCount(0);
  await expect(receipt).toHaveCount(1);
});

test('聊天把核验提示、空检索和文件或网页回执分开显示', async ({page}) => {
  let found = false;
  await activityPage(page, () => true, false, {
    effects:[],
    retrieval:() => found ? {status:'recorded', steps:[],
      file_sources:[{file_id:'doc', version:3, path:'文件记录.txt', offset:8}],
      web_sources:[{title:'网页快照', kind:'summary', provider:'web', version:'v', quote:'公开摘要', url:'https://example.org/checked'}],
    } : {status:'recorded', steps:[{kind:'initial', status:'empty', attempts:1, sources:[]}]},
  });
  await page.goto('/#/projects/p/chat?session=s');
  const row = page.locator('#chat-message-chat-1');
  await expect(row.getByLabel('核验提示')).toContainText('暂不展示结论');
  await row.getByText('查证过程', {exact:true}).click();
  const process = row.locator('.chat-retrieval');
  await expect(process).toContainText('首查 · 没有找到资料');
  await expect(process).not.toContainText('已查到以下资料');
  found = true;
  await page.reload();
  await row.getByText('查证过程', {exact:true}).click();
  await expect(process.getByRole('link',{name:/文件记录.txt/})).toHaveAttribute('href','/api/projects/p/workspace-files/doc/versions/3');
  await expect(process.getByRole('link',{name:'网页快照'})).toHaveAttribute('href','https://example.org/checked');
  await expect(process).not.toContainText('本轮没有检索资料');
  await expect(row.locator(':scope > .sources')).toHaveCount(0);
});

for (const view of ['活动', '历史']) {
  test(view + '重开查证过程时慢请求和失败都不能显示旧来源', async ({page}) => {
    const ref = {material_id:'m', version:'v', page:2, passage_id:'p2', name:'旧标题.pdf', quote:'旧摘要'};
    let visible = true;
    await activityPage(page, () => true, false, {
      effects:[],
      retrieval:() => visible ? {status:'recorded', steps:[{kind:'read',status:'found',attempts:1,sources:[ref]}]}
        : {status:'unavailable', steps:[]},
    });
    if (view === '历史') await page.goto('/#/projects/p/chat?session=s');
    const trace = page.locator('details.chat-retrieval');
    const summary = trace.locator('summary').first();
    await summary.click();
    await expect(trace.getByRole('link', {name:/旧标题/})).toBeVisible();
    await summary.click();
    visible = false;

    const endpoint = view === '历史' ? '**/chats/s?through=chat-1' : '**/activities/chat-1';
    let resume!: () => void;
    const blocked = new Promise<void>(resolve => { resume = resolve; });
    await page.route(endpoint, async route => {
      await blocked;
      await route.fulfill({status:500, json:{detail:'模拟读取失败'}});
    });
    const request = page.waitForRequest(endpoint);
    await summary.click();
    await request;
    try {
      await expect(trace).not.toContainText(/旧标题|旧摘要/, {timeout:1500});
      await expect(trace.locator('a')).toHaveCount(0);
    } finally {
      resume();
    }
    await expect(trace).toContainText('暂时无法核对出处');
    await page.unroute(endpoint);
    await expect(trace).not.toContainText(/旧标题|旧摘要/);
    await expect(trace.locator('a')).toHaveCount(0);
    await summary.click();
    await summary.click();
    await expect(trace).toContainText('原出处当前不可查看');
    await expect(trace.locator('a')).toHaveCount(0);
  });
}

test('重开查证过程时较早的成功响应不能覆盖撤权结果', async ({page}) => {
  const ref = {material_id:'m', version:'v', page:2, passage_id:'p2', name:'旧标题.pdf', quote:'旧摘要'};
  let visible = true;
  await activityPage(page, () => true, false, {
    effects:[],
    retrieval:() => visible ? {status:'recorded', steps:[{kind:'read',status:'found',attempts:1,sources:[ref]}]}
      : {status:'unavailable', steps:[]},
  });
  await page.goto('/#/projects/p/chat?session=s');
  const trace = page.locator('details.chat-retrieval');
  const summary = trace.locator('summary').first();
  const endpoint = '**/chats/s?through=chat-1';
  const initial = page.waitForResponse(endpoint);
  await summary.click();
  const previous = await (await initial).json();
  await expect(trace.getByRole('link', {name:/旧标题/})).toBeVisible();
  await summary.click();

  let resume!: () => void;
  const blocked = new Promise<void>(resolve => { resume = resolve; });
  await page.route(endpoint, async route => {
    await blocked;
    await route.fulfill({json:previous});
  }, {times:1});
  const earlier = page.waitForRequest(endpoint);
  await summary.click();
  const old = await earlier;
  const completed = page.waitForResponse(response => response.request() === old);
  try {
    visible = false;
    await summary.click();
    await summary.click();
    await expect(trace).toContainText('原出处当前不可查看');
  } finally {
    resume();
  }
  await (await completed).finished();
  await expect(trace).toContainText('原出处当前不可查看');
  await expect(trace).not.toContainText(/旧标题|旧摘要/);
  await expect(trace.locator('a')).toHaveCount(0);
});

test('从已保存活动打开同一聊天时也显示 Markdown 和数学公式', async ({page}) => {
  await activityPage(page, () => true, false, undefined, '设 **速度** 为 $v$。');
  const answer = page.locator('.chat-answer');
  await expect(answer.locator('strong')).toHaveText('速度');
  await expect(answer.locator('.katex math annotation')).toHaveText('v');
});
