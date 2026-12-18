import { expect, test } from '@playwright/test';

test('从总览进入路径与复习，恢复草稿并从后端读取到期复习与作答', async ({ page }, info) => {
  const data = {
    id: 'tables',
    title: '采样数据解读',
    goal: '从实验表格中定位数据，并用行列标题说明依据。',
  };
  const motion = { id: 'motion', title: '运动与速度', goal: '解释方向变化与速度之间的关系。' };
  const question = '火山组乙在 2025 年的温度是多少？';
  const answer = '采样结果中火山组乙的 2025 温度为 24 ℃。';
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/status')) return route.fulfill({ json: { model_configured: true } });
    if (path.endsWith('/projects')) return route.fulfill({ json: [data, motion] });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    if (path.endsWith('/paths'))
      return route.fulfill({
        json: { active_path_id: path.includes('/tables/') ? 'study-path' : null, paths: [] },
      });
    if (path.endsWith('/objectives'))
      return route.fulfill({ json: [{ id: 'data-goal', goal: data.goal }] });
    if (path.endsWith('/quizzes') || path.endsWith('/practice/mistakes'))
      return route.fulfill({ json: [] });
    if (path.endsWith('/queue'))
      return route.fulfill({
        json: {
          next: { reason: 'review', objective_id: 'data-goal' },
          reviews: [
            {
              objective_id: 'data-goal',
              due_local: '2026-11-30T09:00:00+08:00',
              attempt_ids: ['t1'],
            },
          ],
        },
      });
    if (path.endsWith('/motion'))
      return route.fulfill({
        json: {
          project: motion,
          objective: { id: 'motion-goal', goal: motion.goal },
          study_state: 'awaiting_answer',
          in_reply_to: null,
          prompt: motion.goal,
          stage: 'initial',
          turns: [],
        },
      });
    if (path.endsWith('/tables'))
      return route.fulfill({
        json: {
          project: data,
          objective: { id: 'data-goal', goal: data.goal },
          study_state: 'completed',
          in_reply_to: 't2',
          prompt: question,
          stage: 'transfer',
          turns: [
            {
              id: 't1',
              state: 'completed',
              stage: 'initial',
              prompt: question,
              answer,
              text: '请换一个组别说明。',
              citations: [],
              delivery: 'delivered',
              next_action: 'verify_in_new_situation',
            },
            {
              id: 't2',
              state: 'completed',
              stage: 'transfer',
              prompt: '换一组后应核对哪些条件？',
              answer: '同时核对组别、年份和单位。',
              citations: [],
              delivery: 'delivered',
              next_action: 'complete_goal',
            },
          ],
        },
      });
    return route.fulfill({ status: 404 });
  });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/#/');
  await expect(page.locator('.activity')).toHaveCount(2);
  await page.screenshot({ path: info.outputPath('overview.png') });
  await page.getByRole('searchbox').fill('运动');
  await expect(page.locator('.activity')).toHaveCount(1);
  await page.getByRole('button', { name: '掌握路径', exact: true }).click();
  await page.locator('.activity').filter({ hasText: '掌握路径' }).click();
  await page.screenshot({ path: info.outputPath('path.png') });
  await page.getByRole('link', { name: '开始学习', exact: true }).click();
  await page.getByLabel('我的解释').fill('我先考虑方向');
  await page.goBack();
  await page.getByRole('link', { name: '开始学习', exact: true }).click();
  await expect(page.getByLabel('我的解释')).toHaveValue('我先考虑方向');
  const nav = page.getByRole('navigation', { name: '引导学习分区' });
  await nav.getByRole('link', { name: '练习题库', exact: true }).click();
  await expect(page).toHaveURL(/\/practice(?:\?|$)/);
  await expect(page.getByRole('heading', { name: '今日复习' })).toBeVisible();
  await expect(page.getByRole('region', { name: '题库与组卷' })).toBeVisible();
  await nav.getByRole('link', { name: '路径与复习', exact: true }).click();
  await expect(page).toHaveURL(/\/path(?:\?|$)/);
  await expect(page.getByRole('heading', { name: '运动与速度' })).toBeVisible();
  await page.goto('/#/');
  await page.getByRole('button', { name: '练习', exact: true }).click();
  await page.locator('.activity').filter({ hasText: data.title }).click();
  await expect(page.getByRole('heading', { name: '今日复习' })).toBeVisible();
  await page.screenshot({ path: info.outputPath('practice.png') });
  await page.getByRole('button', { name: '回忆上次问题' }).click();
  await expect(page.getByText(answer)).toHaveCount(0);
  await page.getByRole('button', { name: '回忆后查看原回答' }).click();
  await expect(page.getByText(answer, { exact: true })).toBeVisible();
  await page.getByRole('button', { name: '收起原答' }).click();
  await page.reload();
  await expect(page.getByText(/2026-11-30T09:00/)).toBeVisible();
  await page.setViewportSize({ width: 375, height: 812 });
  await page.screenshot({ path: info.outputPath('practice-mobile.png') });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
