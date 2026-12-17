import assert from 'node:assert/strict';

export async function verifyLearningQuizRetry(page, url, expect, engine, releaseWorkers) {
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
      const draftKey = ['studyroute.draft', id, path.id, oid, 'quiz-session', questionId].join('.');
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
    if (changed === '出题讲义.txt') {
      // The issued question itself is stale. Reload must neither silently
      // substitute a new edition nor retry an answer against the old card.
      const writes = [];
      const track = r => { if (r.method() === 'POST' && r.url().startsWith(api)) writes.push(r.url()); };
      page.on('request', track);
      const home = page.waitForResponse(r => r.url().startsWith(api + '/learning-home'));
      await page.reload();
      assert.equal((await home).status(), 409);
      await expect(page.getByRole('alert')).toContainText('学习目标已变化，请重新选择');
      await expect(resume).toHaveCount(0);
      await expect(submit).toHaveCount(0);
      await expect(choice).toHaveCount(0);
      assert.notEqual(newer.version, originalVersions[source.id]);
      assert.equal((await read()).turns.length, 0);
      assert.deepEqual(writes, []);
      page.off('request', track);
      console.log('出题讲义换版后旧题失效，未恢复旧卡，也未发出或保存作答。');
      continue;
    }
    await page.reload();
    if (changed && newer) {
      assert.notEqual(newer.version, originalVersions[newer.id]);
      await expect(sourceBox).toBeChecked();
      await expect(notesBox).not.toBeChecked();
      await resume.click();
      await expect(page.getByRole('alert')).toContainText('所选材料已变化，请重新确认版本。');
      await expect(choice).toHaveCount(0);
      assert.equal((await read()).turns.length, 0);
      await notesBox.check();
    } else {
      await expect(sourceBox, '同材料刷新后仍应勾选原讲义').toBeChecked();
      await expect(notesBox).toBeChecked();
    }
    await resume.click();
    await expect(choice).toBeChecked();
    if (engine && !changed) {
      await occupyWorkers(page, url, expect);
      let receipt;
      await page.route(submitUrl, async route => {
        const response = await route.fetch();
        receipt = {status: response.status(), location: response.headers().location, turn: await response.json()};
        await route.abort('failed');
      }, {times: 1});
      try {
        await submit.click();
        await expect.poll(() => receipt?.status).toBe(202);
        assert.equal(receipt.turn.state, 'running');
        assert.equal(receipt.location, '/api/projects/' + id + '/runs/study/' + receipt.turn.id);
        const writes = [];
        const track = req => {if (req.method() === 'POST' && req.url().startsWith(api)) writes.push(req.url());};
        page.on('request', track);
        await page.reload();
        await resume.click();
        const original = page.getByRole('region', {name:'原作答和反馈'});
        await expect(original.getByText(first.answer, {exact:true})).toBeVisible();
        await expect(original.getByText('已排队', {exact:false}).first()).toBeVisible();
        assert.deepEqual(writes, []);
        releaseWorkers();
        await expect(original.getByText('本题答对。', {exact:true})).toBeVisible();
        assert.deepEqual(writes, []);
        const review = await json(page.request.get(api + '/runs/study/' + receipt.turn.id + '/attempt'), 200);
        assert.equal(review.answer, first.answer);
        assert.ok(Object.keys(review.options).length > 1);
        for (const [key, value] of Object.entries(review.options)) {
          await expect(original.getByText(key + ' · ' + value, {exact:true})).toBeVisible();
        }
        assert.equal((await read()).turns.length, 1);
        assert.equal((await json(page.request.get(api + '/runs/study/' + receipt.turn.id), 200)).engine_version, engine);
        page.off('request', track);
        console.log('练习 202 与 Location 丢失后冷开：原题原选项、原答和原回执可读，恢复 POST=0。');
      } finally { releaseWorkers(); }
      continue;
    }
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
    if (engine) {
      const run = await json(page.request.get(api + '/runs/study/' + grade.id), 200);
      assert.equal(run.engine_version, engine);
      assert.deepEqual(run.usage, {});
    }
    assert.equal(grade.score, 'correct');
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
    console.log(changed ? '练习重选新版后用新编号，原题依据仍有效。' : '练习刷新后恢复原答和原选材，原编号重试只保存一次。');
  }
}


async function occupyWorkers(page, url, expect) {
  for (let n = 0; n < 2; n++) {
    const goal = '并发观察固定题：解释索引如何按标签查找地址。';
    const created = await page.request.post(url + '/api/projects', {data: {title: goal, goal}});
    const {id} = await created.json();
    const api = url + '/api/projects/' + id;
    const {question} = await (await page.request.get(api)).json();
    const material = await page.request.post(api + '/materials', {multipart: {file: {
      name:'固定资料.txt', mimeType:'text/plain', buffer: Buffer.from(goal),
    }}});
    const run = await page.request.post(api + '/runs/study', {data: {
      question_id: question.question_id, objective_id: question.objective_id,
      submission_id:'fill-worker', answer:goal, material_ids:[(await material.json()).id],
    }});
    const {run_id} = await run.json();
    await expect.poll(async () => {
      const history = await page.request.get(url + '/api/v2/projects/' + id + '/turns/' + run_id + '/calls');
      return (await history.json()).calls?.[0]?.state;
    }).toBe('sent');
  }
}
