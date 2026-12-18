import { expect, test } from '@playwright/test';
import { progressPage } from './runPage';
import { readFile } from 'node:fs/promises';

test('迁移回看先登记，看到引文才确认；完成目标后可以完整核对和导出', async ({ page }) => {
  const project = { id: 'p', title: '速度与方向', goal: '说明速度变化' };
  const cite = {
    material_id: 'm',
    version: 'v',
    name: '教材.pdf',
    page: 1,
    passage_id: 'm1',
    quote: '历史关键引文',
  };
  const old = {
    id: 'old',
    state: 'completed',
    status: 'assisted',
    help_kind: 'key_hint',
    delivery: 'delivered',
    answer: '学生此前已经写出的答案',
    text: '历史关键提示原话',
    prompt: '原来的问题',
    stage: 'initial',
    key_hint_ids: [],
    citations: [cite],
    support: [],
  };
  const missing = {
    ...old,
    id: 'earliest',
    status: 'unconfirmed',
    reason: 'assessment_uncertain',
    coverage: 'missing',
    help_kind: 'clarification',
    answer: '第一轮解释',
    citations: [],
    support: [],
  };
  const newer = {
    id: 'new',
    state: 'completed',
    status: 'independent',
    help_kind: 'clarification',
    delivery: 'delivered',
    answer: '另一轮的正确解释',
    text: '请独立解释新情境。',
    prompt: '旧题',
    stage: 'initial',
    next_action: 'verify_in_new_situation',
    citations: [],
    support: [],
    key_hint_ids: [],
  };
  let complete = false,
    reads = 0;
  const deliveries: string[] = [];
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/status'))
      return route.fulfill({ json: { model_configured: true, model: 'test' } });
    if (path.endsWith('/projects')) return route.fulfill({ json: [project] });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    if (path.endsWith('/reviews')) {
      const body = route.request().postDataJSON();
      expect(body.source_turn_id).toBe('old');
      expect(body.in_reply_to).toBe('new');
      deliveries.push(body.delivery);
      if (deliveries.length === 1)
        return route.fulfill({ status: 503, json: { detail: '回看登记失败' } });
      return route.fulfill({ status: 204 });
    }
    reads++;
    return route.fulfill({
      json: {
        project, objective: {id: 'goal', goal: project.goal}, study_state:complete?'completed':'awaiting_answer',
        stage: 'transfer',
        prompt: '新情境',
        in_reply_to: 'new',
        turns: [
          missing,
          old,
          { ...newer, question_id:'transfer-question', support:complete?[{...cite,quote:'仅用于判读的原文'}]:[], next_action: complete ? 'complete_goal' : 'verify_in_new_situation' },
        ],
      },
    });
  });
  await page.setViewportSize({ width: 900, height: 650 });
  await page.addInitScript(() => {
    const mount = new MutationObserver(() => {
      if (!document.head || document.getElementById('review-layout')) return;
      const s = document.createElement('style');
      s.id = 'review-layout';
      s.textContent = '.sources {margin-top:115vh!important}';
      document.head.appendChild(s);
    });
    mount.observe(document, { childList: true, subtree: true });
  });
  await page.goto('/#/projects/p/study');
  await page.getByRole('navigation', { name: '引导学习分区' }).getByRole('link', { name: '学习记录', exact: true }).click();
  await expect(page.getByRole('navigation', { name: '引导学习分区' }).getByRole('link', { name: '学习记录', exact: true })).toHaveAttribute('aria-current', 'page');
  await expect(page.getByRole('region', { name: '本轮判定依据' })).toBeVisible();
  expect(deliveries).toEqual([]);
  await expect(page.getByText(old.text, { exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: '导出', exact: true })).toBeDisabled();
  await expect(page.getByText(old.answer, { exact: true })).toHaveCount(0);
  await expect(page.getByText(newer.answer, { exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: '导出', exact: true })).toBeDisabled();
  await expect(page.getByText('本次材料中未找到判断这个目标的依据。', { exact: true })).toHaveCount(1);
  await expect(page.getByText('仅用于判读的原文', { exact: true })).toHaveCount(0);
  const reveal = page.getByRole('button', { name: '查看先前提示', exact: true });
  await reveal.click();
  await expect(page.getByRole('alert')).toContainText('回看登记失败');
  await expect(page.getByText(old.text, { exact: true })).toHaveCount(0);
  await reveal.click();
  await expect(page.getByText(old.text, { exact: true })).toBeInViewport();
  await expect(page.getByText(cite.quote, { exact: true })).not.toBeInViewport();
  expect(deliveries).toEqual(['uncertain', 'uncertain']);
  await page.getByText(cite.quote, { exact: true }).scrollIntoViewIfNeeded();
  await expect.poll(() => deliveries).toEqual(['uncertain', 'uncertain', 'delivered']);
  await expect(page.getByText(old.answer, { exact: true })).toHaveCount(0);
  complete = true;
  const prior = reads;
  await page.getByRole('navigation', { name: '引导学习分区' }).getByRole('link', { name: '继续学习', exact: true }).click();
  await expect.poll(() => reads).toBeGreaterThan(prior);
  await expect(page.getByText('已完成本次学习目标', { exact: true })).toBeVisible();
  await page.getByRole('navigation', { name: '引导学习分区' }).getByRole('link', { name: '学习记录', exact: true }).click();
  await page.getByRole('button', { name: new RegExp(newer.answer) }).click();
  await expect(page.getByRole('heading', { name: '判读参考材料' })).toBeVisible();
  await expect(page.getByText('仅用于判读的原文', { exact: true })).toBeVisible();
  const waiting = page.waitForEvent('download');
  await page.getByRole('button', { name: '导出', exact: true }).click();
  const file = await (await waiting).path();
  const output = await readFile(file!, 'utf8');
  expect(output).toContain('仅用于判读的原文');
});

test('另一个标签页推进后保留旧题草稿，新情境输入为空', async ({ page, context }) => {
  const p = { id: 'p', title: '速度', goal: '速度与方向' };
  const newTurn = {
    id: 't',
    submission_id: 'b',
    state: 'completed',
    answer: '第二个标签页的回答',
    text: '请看新情境。',
    delivery: 'delivered',
    next_action: 'verify_in_new_situation',
    stage: 'initial',
    citations: [],
  };
  let stage = 'initial';
  let complete = false;
  await context.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/status'))
      return route.fulfill({ json: { model_configured: true, model: 't' } });
    if (path.endsWith('/projects')) return route.fulfill({ json: [p] });
    if (path.endsWith('/materials')) return route.fulfill({ json: [] });
    if (path.endsWith('/runs/study') && route.request().method() === 'POST') {
      newTurn.submission_id = route.request().postDataJSON().submission_id;
      return route.fulfill({ status: 202, json: progressPage('study', newTurn.id, ['running']) });
    }
    if (path.endsWith('/runs/study/t')) {
      stage = 'transfer';
      const after = Number(new URL(route.request().url()).searchParams.get('after'));
      return route.fulfill({ json: progressPage('study', newTurn.id, ['running', 'completed'], after) });
    }
    return route.fulfill({
      json: {
        project: p, objective: {id: 'goal', goal: p.goal}, study_state:complete?'completed':'awaiting_answer',
        stage,
        prompt: stage === 'initial' ? '旧题' : '迁移新题',
        in_reply_to: stage === 'initial' ? null : 't',
        turns:
          stage === 'initial'
            ? []
            : [{ ...newTurn, next_action: complete ? 'complete_goal' : newTurn.next_action }],
      },
    });
  });
  await page.goto('/#/projects/p/study');
  await page.getByLabel('我的解释').fill('第一标签页尚未发出的旧答案');
  const other = await context.newPage();
  await other.goto('/#/projects/p/study');
  await other.getByLabel('我的解释').fill('第二个标签页的回答');
  await other.getByRole('button', { name: '提交解释' }).click();
  await expect(other.getByText('迁移新题', { exact: true })).toBeVisible();
  await other.close();
  await page.reload();
  await expect(page.getByLabel('我的解释')).toHaveValue('');
  await expect(page.getByText('第一标签页尚未发出的旧答案', { exact: true })).toHaveCount(0);
  await expect(page.getByText('已保留旧问题的草稿', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: '提交解释' })).toBeDisabled();
  complete = true;
  await page.reload();
  await page.getByText('已保留旧问题的草稿', { exact: true }).click();
  await expect(page.getByText('第一标签页尚未发出的旧答案', { exact: true })).toBeVisible();
});
