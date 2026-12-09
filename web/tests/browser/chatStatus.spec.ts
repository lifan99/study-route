import { expect, test, type Page } from '@playwright/test';
import { progressPage } from './runPage';

async function activityPage(page: Page, chatCompleted: () => boolean, unknown = false) {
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
    output: done ? {kind: 'insufficient_evidence', text: '当前可核对的依据不足。', sources: []} : {},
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
    if (pathname.endsWith('/activities')) return route.fulfill({json: [chatJob(false), report]});
    if (pathname.endsWith('/activities/chat-1')) return route.fulfill({json: chatJob(chatCompleted())});
    if (pathname.endsWith('/activities/report-1')) return route.fulfill({json: report});
    if (pathname.endsWith('/runs/activity/chat-1') || pathname.endsWith('/runs/activity/report-1')) {
      const id = pathname.split('/').at(-1)!;
      const done = id === report.id || chatCompleted();
      return route.fulfill({json: {
        ...progressPage('activity', id, done ? ['running', 'completed'] : unknown ? ['running', 'interrupted'] : ['running'], Number(url.searchParams.get('after'))),
        reason: done ? 'missing_evidence' : unknown ? 'external_result_unknown' : null,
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
