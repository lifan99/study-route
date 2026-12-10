import assert from 'node:assert/strict';
import { completedStudyTurn } from './study-run.mjs';

export async function verifyLearningSubmitRetry(page, url, expect) {
  const definition = '速度既有大小，也有方向。';
  const answer = '汽车转弯时速率保持不变，但速度的方向改变。';
  const button = name => page.getByRole('button', { name, exact: true });
  for (const replaceMaterial of [false, true]) {
    const goal = '解释转弯时速度是否变化';
    const project = await page.request.post(url + '/api/projects', { data: { title: goal, goal } });
    assert.equal(project.status(), 201);
    const { id } = await project.json();
    const api = url + '/api/projects/' + id;
    const read = async () => {
      const response = await page.request.get(api);
      assert.equal(response.status(), 200);
      return response.json();
    };
    const originalQuestion = (await read()).question;
    const path = await page.request.post(api + '/paths', { data: {
      name: '合成学习路径', strategy: 'probe_first',
      modules: [{ name: '开始学习', objectives: [{ objective_id: originalQuestion.objective_id, kind: 'concept' }] }],
    } });
    assert.equal(path.status(), 201);
    async function upload(text) {
      const result = await page.request.post(api + '/materials', { multipart: {
        file: { name: '速度讲义.txt', mimeType: 'text/plain', buffer: Buffer.from(text) },
      } });
      assert.equal(result.status(), 201);
      return result.json();
    }
    const original = await upload('汽车转弯时速率保持不变，但速度的方向改变。' + definition);
    const learn = url + '/#/projects/' + id + '/learn';
    const checkbox = page.getByRole('checkbox', { name: /速度讲义/ });
    await page.goto(url + '/#/projects/' + id + '/path');
    await page.reload();
    await button('进入作答').click();
    await expect.poll(async () => (await (await page.request.get(api + '/learning-home')).json()).next?.session_id).toBeTruthy();
    await page.getByLabel('我的解释').fill(answer);
    await page.getByRole('navigation', { name: '学习导航' }).getByText('引导学习').click();
    await button('继续上次').click();
    await expect(page.getByLabel('我的解释')).toHaveValue(answer);
    await button('回学习首页').click();
    await expect(page).toHaveURL(learn);
    await page.reload();
    await checkbox.check();
    await button('继续上次').click();
    const answerBox = page.getByLabel('我的解释');
    await answerBox.fill(answer);
    const submitURL = api + '/runs/study';
    const outbound = page.waitForRequest(r => r.method() === 'POST' && r.url() === submitURL);
    // Drop the request before sending it to the server, not after getting a receipt.
    await page.route(submitURL, route => route.abort('failed'), { times: 1 });
    await button('提交解释').click();
    const first = (await outbound).postDataJSON();
    await expect(button('重试提交')).toBeEnabled();
    assert.deepEqual(first.material_ids, [original.id]);
    assert.equal(first.editions[original.id], original.version);
    assert.equal(first.question_id, originalQuestion.question_id);
    assert.equal((await read()).turns.length, 0);

    const newer = replaceMaterial ? await upload('新版讲义。' + definition) : null;
    await page.reload();
    if (newer) {
      assert.equal(newer.id, original.id);
      assert.notEqual(newer.version, original.version);
      await button('继续上次').click();
      await expect(page.getByRole('alert')).toContainText('所选材料已变化，请重新确认版本。');
      await expect(answerBox).toHaveCount(0);
      assert.equal((await read()).turns.length, 0);
      await checkbox.check();
    } else {
      await expect(checkbox, '刷新后原材料仍应勾选').toBeChecked();
    }
    await button('继续上次').click();
    await expect(answerBox).toHaveValue(answer);
    const accepted = page.waitForResponse(r => r.request().method() === 'POST' && r.url() === submitURL);
    await button(newer ? '提交解释' : '重试提交').click();
    const response = await accepted;
    assert.equal(response.status(), 202, await response.text());
    const retried = response.request().postDataJSON();
    if (newer) {
      assert.notEqual(retried.submission_id, first.submission_id);
      assert.deepEqual(retried.editions, { [newer.id]: newer.version });
      assert.deepEqual(retried.material_ids, [newer.id]);
      assert.equal(retried.answer, first.answer);
      assert.equal(retried.question_id, first.question_id);
    } else {
      assert.deepEqual(retried, first);
    }
    const run = await response.json();
    await completedStudyTurn(page, expect, api, run.run_id);
    const turns = (await read()).turns;
    assert.equal(turns.length, 1);
    assert.equal(turns[0].submission_id, retried.submission_id);
    console.log(newer ? '材料已换版，先拦截；明确重选后才用新编号提交。' : '没有送达的作答刷新后以原编号和原选材重试。');
  }
}
