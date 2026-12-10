import assert from 'node:assert/strict';

export async function verifyLearningQuizRetry(page, url, expect) {
  const definition = '索引把标签映射到地址。';
  const notes = '初版复习笔记。';
  const button = name => page.getByRole('button', { name, exact: true });
  const resume = button('继续上次');
  const submit = button('提交作答');

  async function json(response, status) {
    const result = await response;
    assert.equal(result.status(), status, await result.text());
    return result.json();
  }

  for (const changed of [null, '辅助笔记.txt', '出题讲义.txt']) {
    const goal = '解释索引如何按标签查找地址';
    const { id } = await json(page.request.post(url + '/api/projects', { data: { title: goal, goal } }), 201);
    const api = url + '/api/projects/' + id;
    const read = () => json(page.request.get(api), 200);
    const oid = (await read()).question.objective_id;
    const path = await json(page.request.post(api + '/paths', { data: {
      name: '索引路径', strategy: 'probe_first', modules: [
        { name: '练习', objectives: [{ objective_id: oid, kind: 'memory' }] },
      ],
    } }), 201);
    const upload = (name, text) => json(page.request.post(api + '/materials', { multipart: {
      file: { name, mimeType: 'text/plain', buffer: Buffer.from(text) },
    } }), 201);
    const source = await upload('出题讲义.txt', definition);
    const supplement = await upload('辅助笔记.txt', notes);
    const originalVersions = { [source.id]: source.version, [supplement.id]: supplement.version };
    const quiz = await json(page.request.post(api + '/quizzes', { data: {
      request_id: 'quiz', objective_id: oid, material_ids: [source.id], count: 1,
      difficulty: 'medium', question_types: ['choice'],
    } }), 201);
    const questionId = quiz.questions[0].question_id;
    await json(page.request.post(api + '/questions', { data: {
      request_id: 'issue', objective_id: oid, path_id: path.id, session_id: 'quiz-session',
      question_id: questionId, in_reply_to: null,
    } }), 200);
    const sourceBox = page.getByRole('checkbox', { name: /出题讲义/ });
    const notesBox = page.getByRole('checkbox', { name: /辅助笔记/ });
    const choice = page.getByRole('radio', { name: definition, exact: true });
    await page.goto(url + '/#/projects/' + id + '/path');
    await page.reload();
    await page.getByRole('button', { name: /继续待答题/ }).click();
    await choice.check();
    await page.getByRole('navigation', { name: '学习导航' }).getByText('引导学习').click();
    await resume.click();
    await expect(choice).toBeChecked();
    await button('回学习首页').click();
    await page.reload();
    await sourceBox.check();
    await notesBox.check();
    await resume.click();
    await choice.check();
    await page.reload();
    await expect(sourceBox).toBeChecked();
    await expect(notesBox).toBeChecked();
    if (!changed) {
      const current = await upload('辅助笔记.txt', notes + '首次交卷前换版。');
      await page.reload();
      await expect(notesBox).not.toBeChecked();
      await resume.click();
      await expect(page.getByRole('alert')).toContainText('所选材料已变化');
      assert.equal((await read()).turns.length, 0);
      const draftKey = ['zhibu.draft', id, path.id, oid, 'quiz-session', questionId].join('.');
      assert.equal(await page.evaluate(key => JSON.parse(sessionStorage.getItem(key)).pending, draftKey), null);
      await notesBox.check();
      originalVersions[supplement.id] = current.version;
    }
    await notesBox.uncheck();
    await sourceBox.uncheck();
    await page.reload();
    await expect(sourceBox).not.toBeChecked();
    await expect(notesBox).not.toBeChecked();
    await sourceBox.check();
    await notesBox.check();
    await resume.click();
    await expect(choice).toBeChecked();
    const submitUrl = api + '/turns';
    await page.route(submitUrl, route => route.abort('failed'), { times: 1 });
    const outbound = page.waitForRequest(r => r.method() === 'POST' && r.url() === submitUrl);
    await submit.click();
    const first = (await outbound).postDataJSON();
    await expect(page.getByRole('alert')).toBeVisible();
    assert.equal(first.question_id, questionId);
    assert.deepEqual(first.editions, originalVersions);
    assert.equal((await read()).turns.length, 0);

    const newer = changed ? await upload(changed, (changed === '出题讲义.txt' ? definition : notes) + '新版补充。') : null;
    await page.reload();
    if (changed && newer) {
      assert.notEqual(newer.version, originalVersions[newer.id]);
      const changedBox = changed === '出题讲义.txt' ? sourceBox : notesBox;
      await expect(changed === '出题讲义.txt' ? notesBox : sourceBox).toBeChecked();
      await expect(changedBox).not.toBeChecked();
      await resume.click();
      await expect(page.getByRole('alert')).toContainText('所选材料已变化，请重新确认版本。');
      await expect(choice).toHaveCount(0);
      assert.equal((await read()).turns.length, 0);
      await changedBox.check();
    } else {
      await expect(sourceBox, '同材料刷新后仍应勾选原讲义').toBeChecked();
      await expect(notesBox).toBeChecked();
    }
    await resume.click();
    await expect(choice).toBeChecked();
    const response = page.waitForResponse(r => r.request().method() === 'POST' && r.url() === submitUrl);
    await submit.click();
    const received = await response;
    const sent = received.request().postDataJSON();
    if (newer) {
      assert.notEqual(sent.submission_id, first.submission_id);
      assert.deepEqual(sent.editions, { ...originalVersions, [newer.id]: newer.version });
      assert.deepEqual(sent.material_ids, first.material_ids);
      assert.equal(sent.answer, first.answer);
      assert.equal(sent.question_id, first.question_id);
    } else {
      assert.deepEqual(sent, first);
    }
    const grade = await json(received, 200);
    assert.equal(grade.score, changed === '出题讲义.txt' ? 'unconfirmed' : 'correct');
    await expect(page.getByText(grade.text, { exact: true })).toBeVisible();
    const saved = (await read()).turns;
    assert.equal(saved.length, 1);
    assert.equal(saved[0].submission_id, sent.submission_id);
    if (!changed) {
      await page.goto(url + '/#/projects/' + id + '/practice');
      await expect(button('再答一次')).toBeVisible();
      await button('再答一次').click();
      await choice.check();
      const settled = page.waitForResponse(r => r.url() === submitUrl && r.request().method() === 'POST');
      await submit.click();
      const repeated = await json(await settled, 200);
      assert.equal(repeated.question_id, questionId);
      assert.notEqual(repeated.submission_id, sent.submission_id);
    }
    console.log(changed === '出题讲义.txt' ? '出题讲义换版：只保留作答，评分待确认。' :
      changed ? '练习重选新版后用新编号，原题依据仍有效。' : '练习刷新后恢复原答和原选材，原编号重试只保存一次。');
  }
}
