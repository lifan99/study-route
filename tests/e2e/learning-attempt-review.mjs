import assert from 'node:assert/strict';
import { completedStudyTurn } from './study-run.mjs';

export async function verifyLearningAttemptReview(page, url, expect, engine) {
  for (const protectedHint of [false, true]) {
    const goal = '解释转弯时速度是否变化';
    const answer = protectedHint ? '表针没动，我认为速度没变。' : '汽车转弯时速率不变，但速度方向改变。';
    const project = await page.request.post(url + '/api/projects', { data: { title: goal, goal } });
    assert.equal(project.status(), 201);
    const { id } = await project.json();
    const api = url + '/api/projects/' + id;
    const snapshot = async () => (await page.request.get(api)).json();
    const { question } = await snapshot();
    const body = { name: '速度学习路径', strategy: 'probe_first', modules: [{
      name: '概念', objectives: [{ objective_id: question.objective_id, kind: 'concept' }],
    }] };
    const created = await page.request.post(api + '/paths', { data: body });
    assert.equal(created.status(), 201);
    const path = await created.json();
    const alternate = await page.request.post(api + '/paths', { data: { ...body, name: '另一条路径' } });
    assert.equal(alternate.status(), 201);
    const otherPath = await alternate.json();
    const foreign = await page.request.post(url + '/api/projects', {data: {title: '隔离项目', goal: '另一项目目标'}});
    assert.equal(foreign.status(), 201);
    const foreignApi = url + '/api/projects/' + (await foreign.json()).id;
    const foreignObjective = (await (await page.request.get(foreignApi)).json()).objective.id;
    const foreignPath = await page.request.post(foreignApi + '/paths', {data: {
      ...body, modules: [{name: '独立模块', objectives: [{objective_id: foreignObjective, kind: 'concept'}]}],
    }});
    assert.equal(foreignPath.status(), 201);
    const foreignId = (await foreignPath.json()).id;
    const uploaded = await page.request.post(api + '/materials', { multipart: { file: {
      name: '速度讲义.txt', mimeType: 'text/plain',
      buffer: Buffer.from('汽车转弯时速度的方向改变。速度既有大小，也有方向。'),
    } } });
    assert.equal(uploaded.status(), 201);
    await page.goto(url + '/#/projects/' + id + '/learn');
    await page.reload();
    await expect(page.getByLabel('学习路径')).toHaveValue(path.id);
    const lecture = page.getByRole('checkbox', { name: /速度讲义/ });
    await lecture.check();
    await page.reload();
    await expect(lecture).toBeChecked();
    await page.getByRole('button', { name: '继续上次', exact: true }).click();
    await page.getByLabel('我的解释').fill(answer);
    let accepted;
    await page.route(api + '/runs/study', async route => {
      const response = await route.fetch();
      accepted = { status: response.status(), ...(await response.json()) };
      // The server admitted the turn, but the browser never receives that receipt.
      await route.abort('failed');
    }, { times: 1 });
    await page.getByRole('button', { name: '提交解释', exact: true }).click();
    await expect.poll(() => accepted?.status).toBe(202);
    if (engine) assert.equal(accepted.engine_version, engine);
    const saved = await completedStudyTurn(page, expect, api, accepted.run_id);
    assert.equal(saved.answer, answer);
    assert.equal(saved.learning_path_id, path.id);
    assert.equal(saved.help_kind, protectedHint ? 'key_hint' : 'clarification');
    const before = await snapshot();
    const progressBefore = await (await page.request.get(api + '/runs/study/' + saved.id)).json();
    const writes = [];
    const track = r => { if (r.method() !== 'GET' && r.url().startsWith(api)) writes.push(r.url()); };
    page.on('request', track);

    const openReview = async () => {
      await page.getByText('回看上次作答', { exact: true }).click();
      const record = page.getByRole('region', { name: '原作答和反馈' });
      await expect(record.getByText(saved.prompt, { exact: true })).toBeVisible();
      await expect(record.getByText(answer, { exact: true })).toBeVisible();
      await expect(record.getByRole('button')).toHaveCount(0);
      return record;
    };
    await page.reload();
    await openReview();
    await page.reload();
    const record = await openReview();

    const review = await page.request.get(api + '/learning-home?path_id=' + path.id);
    assert.equal(review.status(), 200);
    const exposed = (await review.json()).last;
    assert.equal(exposed.id, saved.id);
    assert.equal(exposed.feedback, protectedHint ? null : saved.text);
    assert.equal(exposed.feedback_protected, protectedHint);
    for (const key of ['support', 'citations', 'transfer_prompt', 'prior_help']) {
      assert.equal(key in exposed, false, 'Do not publish ' + key + ' in attempt review.');
    }
    if (protectedHint) {
      await expect(record.getByText(saved.text, { exact: true })).toHaveCount(0);
      await expect(record.getByText(/关键提示/)).toBeVisible();
    } else {
      await expect(record.getByText(saved.text, { exact: true })).toBeVisible();
    }
    const pathPicker = page.getByLabel('学习路径');
    await pathPicker.selectOption(otherPath.id);
    await expect(pathPicker).toHaveValue(otherPath.id);
    const alternateUrl = page.url();
    await page.reload();
    await expect(pathPicker).toHaveValue(otherPath.id);
    await page.locator('.rail-settings').click();
    await page.getByRole('link', { name: '返回原项目' }).click();
    await expect(pathPicker).toHaveValue(otherPath.id);
    await page.goto(url + '/#/projects/' + id + '/learn');
    await expect(pathPicker).toHaveValue(path.id);
    for (const invalid of ['missing-path', foreignId]) {
      await page.goto(url + '/#/projects/' + id + '/learn?path_id=' + invalid);
      await expect(page.getByRole('alert')).toBeVisible();
      await expect(page.getByRole('button', {name: '继续上次'})).toHaveCount(0);
      await page.getByRole('link', {name: '返回默认路径重新选择'}).click();
      await expect(pathPicker).toHaveValue(path.id);
    }
    await page.goto(alternateUrl);
    await expect(pathPicker).toHaveValue(otherPath.id);
    await expect(page.getByText('回看上次作答', { exact: true })).toHaveCount(0);
    assert.equal((await (await page.request.get(api + '/learning-home?path_id=' + otherPath.id)).json()).last, null);
    await pathPicker.selectOption(path.id);
    await openReview();
    assert.deepEqual(writes, []);
    assert.deepEqual((await snapshot()).turns, before.turns);
    assert.deepEqual(await (await page.request.get(api + '/runs/study/' + saved.id)).json(), progressBefore);
    page.off('request', track);
    console.log(protectedHint ? '回看原话不显示关键提示，也不确认提示已展示。' : '丢失回执后可按原记录回看；刷新和返回不重交。');
  }
}
