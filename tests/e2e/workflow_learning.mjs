// 固定模型只生成结构化回复。所有点击、来源定位、写入和教学判定走真实应用。
import assert from 'node:assert/strict';
import { submitExplanation } from './study-run.mjs';
import { confirmChatRecipient } from "./ui-fixture.mjs";

export async function verifyLearningWorkflow(page, base, expect) {
  const button = name => page.getByRole('button', {name, exact: true});
  const fixture = (await (await page.request.get(base + '/fixture')).json()).chat_fixture;
  const seeded = new Map(fixture.projects.map(item => [item.title, item]));
  const get = async url => {
    const response = await page.request.get(url);
    assert.equal(response.status(), 200);
    return response.json();
  };
  for (const [subject, goal, fact] of [
    ['植物观察', '比较叶片观测', '同一株植物的两次叶片观测需要记录光照条件。'],
    ['地层观察', '比较地层观测', '比较两次地层观测需要记录岩层顺序。'],
  ]) {
    const enterGoal = async (name) => {
      const heading = page.locator('h4').filter({hasText: name});
      await expect(heading.first()).toBeVisible();
      await heading.first().locator('xpath=..').getByRole('button', {name: '进入作答', exact: true}).click();
    };
    const project = seeded.get(subject);
    assert.ok(project, 'seeded workflow project: ' + subject);
    const {id} = project;
    const api = base + '/api/projects/' + id;
    await page.goto(base + '/#/projects/' + id + '/study');
    await page.reload();
    await page.getByLabel('导入学习材料').setInputFiles({
      name: subject + '.txt', mimeType: 'text/plain', buffer: Buffer.from(fact),
    });
    await expect(page.getByRole('checkbox', {name: subject + '.txt'})).toBeChecked();
    await page.getByRole('navigation', {name:'引导学习分区'}).getByRole('link', {name:'路径与复习', exact:true}).click();
    await button('新建路径').click();
    await page.getByLabel('路径名称').fill(subject);
    await button('加入模块末尾').click();
    await page.getByLabel('新增知识点').fill('检查第二个条件');
    await button('创建知识点').click();
    const choice = page.getByRole('combobox', {name: '知识点', exact: true});
    await expect.poll(() => choice.evaluate(s => s.selectedOptions[0].text)).toBe('检查第二个条件');
    await button('加入模块末尾').click();
    await button('保存路径').click();
    await expect(button('调整路径')).toBeVisible();
    if (subject === '植物观察') {
      // 另一个客户端保存后，在旧编辑器中新建知识点会刷新路径列表。
      // 这次后台刷新不能让旧草稿获得覆盖更新的资格。
      await button('调整路径').click();
      const editUrl = api + '/paths/' + await page.getByLabel('当前路径').inputValue();
      const path = await get(editUrl);
      const extra = await page.request.post(api + '/objectives', {data: {goal: '不同模块的观测'}});
      const otherModule = {name: path.modules[0].name, objectives: [
        {...path.modules[0].objectives[0], objective_id: (await extra.json()).id}
      ]};
      const edited = {name: '第二窗口的修订', strategy: path.strategy, modules: [...path.modules, otherModule]};
      const preview = await page.request.post(editUrl + '/preview?expected_revision=' + path.revision, {data: edited});
      assert.equal(preview.status(), 200);
      assert.equal((await page.request.post(editUrl + '/apply', {data: await preview.json()})).status(), 200);
      await page.getByLabel('新增知识点').fill('另一项观测');
      await button('创建知识点').click();
      await expect.poll(() => choice.evaluate(s => s.selectedOptions[0].text)).toBe('另一项观测');
      const [stale] = await Promise.all([
        page.waitForResponse(r => r.url().startsWith(editUrl + '/preview?')),
        button('预览改纲').click(),
      ]);
      assert.equal(stale.status(), 409, '旧编辑器不能在后台刷新后自动获得新版次');
      assert.equal((await get(editUrl)).name, edited.name);
      await button('取消编辑').click();
    }
    await button('进入作答').first().click();
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'阅读与笔记', exact:true}).click();
    await confirmChatRecipient(page, expect);
    await page.getByLabel('阅读材料').selectOption({label: subject + '.txt'});
    await page.getByLabel('就此选段提问').fill('这指的是哪一处？');
    const [start] = await Promise.all([
      page.waitForResponse(r => r.url() === api + '/runs/activity' && r.request().method() === 'POST'),
      button('创建选段问答').click(),
    ]);
    assert.equal(start.status(), 202);
    const run = (await start.json()).run_id;
    const toolUrl = api + '/runs/activity/' + run + '/tool-response';
    await expect(page.getByLabel('补充回答')).toBeVisible();
    await page.reload();
    await expect(page.getByLabel('已保存活动')).toHaveValue(run);
    await expect(page.getByLabel('补充回答')).toBeVisible();
    const waiting = await get(api + '/runs/activity/' + run);
    assert.equal(waiting.state, 'waiting');
    const pending = waiting.chat_runtime.pending;
    assert.equal(pending.kind, 'answer');
    await page.getByLabel('补充回答').fill(goal);
    const [response] = await Promise.all([
      page.waitForResponse(r => r.url() === toolUrl && r.request().method() === 'POST'),
      button('提交回答').click(),
    ]);
    assert.equal(response.status(), 200);
    const request = response.request().postDataJSON();
    assert.equal(request.kind, 'answer');
    assert.equal(request.answers[0].question_id, 'detail');
    assert.deepEqual(request.answers[0].option_ids, []);
    assert.equal(request.answers[0].text, goal);
    assert.equal(request.wait_id, pending.wait_id);
    assert.equal(request.expected_revision, pending.expected_revision);
    assert.ok(request.command_id);
    const replay = await page.request.post(toolUrl, {data: request});
    assert.equal(replay.status(), 200);
    const receipt = page.waitForResponse(r => r.url().endsWith('/' + run + '/display') &&
      r.request().postDataJSON()?.delivery === 'delivered');
    await button('打开资料问答内容').click();
    const source = page.getByRole('link', {name: new RegExp(subject + '.txt')});
    await source.scrollIntoViewIfNeeded();
    const firstDisplay = await receipt;
    assert.equal(firstDisplay.status(), 200);
    const firstExposure = (await firstDisplay.json()).id;
    await source.click();
    const dialog = page.getByRole('dialog', {name:'原文预览'});
    const job = await get(api + '/activities/' + run);
    assert.equal(job.state, 'completed');
    assert.equal(job.output.sources[0].passage_id, job.source.passage_id);
    const href = await dialog.locator('iframe').getAttribute('src');
    assert.ok(href.includes(job.source.version) && href.includes(job.source.passage_id));
    await expect(dialog.frameLocator('iframe').locator('body')).toContainText(fact);
    await button('关闭原文预览').click();
    assert.equal((await get(api + '/activities')).length, 1);
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'引导学习', exact:true}).click();
    await expect(page.getByRole('heading', {name:'引导学习', exact:true})).toBeVisible();
    const resumeStudy = page.getByRole('button', {name:'继续上次', exact:true});
    await expect(resumeStudy).toBeVisible();
    const studyMaterial = page.getByRole('checkbox', {name: new RegExp(subject + '\.txt')});
    await expect(studyMaterial).toBeVisible();
    await studyMaterial.check();
    await resumeStudy.click();
    await page.getByLabel('我的解释').fill(fact);
    const first = await submitExplanation(page, expect);
    assert.equal(first.status, 'independent');
    assert.equal(first.next_action, 'verify_in_new_situation');
    assert.ok(first.transfer_prompt);
    await expect.poll(async () => (await get(api)).turns.find(t => t.id === first.id)?.delivery).toBe('delivered');
    await page.getByRole('navigation', {name:'引导学习分区'}).getByRole('link', {name:'路径与复习', exact:true}).click();
    await expect(button('调整路径')).toBeVisible();
    const pathId = await page.getByLabel('当前路径').inputValue();
    const pathUrl = api + '/paths/' + pathId;
    const before = await get(pathUrl);
    const active = await get(pathUrl + '/queue');
    assert.equal(active.next?.reason, 'teach');
    assert.equal(active.next?.objective_id, before.modules[0].objectives[0].objective_id);
    await button('调整路径').click();
    await button('下移' + goal).click();
    await button('预览改纲').click();
    await expect(button('核对并提交改纲')).toBeVisible();
    assert.deepEqual(await get(pathUrl), before);
    await button('核对并提交改纲').click();
    await expect(button('核对并提交改纲')).toHaveCount(0);
    const revised = await get(pathUrl);
    assert.deepEqual(revised.modules[0].objectives, [...before.modules[0].objectives].reverse());
    assert.deepEqual(revised.modules.slice(1), before.modules.slice(1));
    assert.deepEqual(revised.progress, before.progress);
    const revisedQueue = await get(pathUrl + '/queue');
    assert.equal(revisedQueue.next?.reason, 'teach');
    assert.equal(revisedQueue.next?.objective_id, revised.modules[0].objectives[0].objective_id);
    assert.notEqual(revisedQueue.next?.objective_id, active.next?.objective_id,
      '改纲后队列应指向新的首目标');
    await page.reload();
    await expect(page.getByRole('button', {name: /^先听讲 · /})).toBeVisible();
    await enterGoal(goal);
    await expect(page.getByRole('heading', {name: first.transfer_prompt, exact: true})).toBeVisible();
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'学习活动与作品', exact:true}).click();
    const reopened = page.waitForResponse(r => r.url().endsWith('/' + run + '/display') &&
      r.request().postDataJSON()?.delivery === 'delivered');
    await button('打开资料问答内容').click();
    await source.scrollIntoViewIfNeeded();
    const again = await reopened;
    assert.equal(again.status(), 200);
    assert.notEqual((await again.json()).id, firstExposure);
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'引导学习', exact:true}).click();
    await expect(page.getByRole('heading', {name:'引导学习', exact:true})).toBeVisible();
    await page.getByRole('navigation', {name:'引导学习分区'}).getByRole('link', {name:'路径与复习', exact:true}).click();
    await expect(page.getByRole('button', {name: '进入作答', exact: true}).first()).toBeVisible();
    await enterGoal(goal);
    await expect(page.getByRole('heading', {name: first.transfer_prompt, exact: true})).toBeVisible();
    await page.getByLabel('我的解释').fill(fact);
    const assistedTransfer = await submitExplanation(page, expect);
    assert.notEqual(assistedTransfer.question_id, first.question_id);
    assert.equal(assistedTransfer.question_id, first.next_question_id,
      '改纲并重新进入目标后，题目身份仍是首次提交交出的下一题');
    assert.equal(assistedTransfer.learning_path_id, pathId);
    assert.equal(assistedTransfer.status, 'assisted');
    assert.equal(assistedTransfer.next_action, 'verify_in_new_situation');
    await page.getByRole('heading', {name: assistedTransfer.transfer_prompt, exact: true}).scrollIntoViewIfNeeded();
    await expect.poll(async () => (await get(api)).turns.find(t => t.id === assistedTransfer.id)?.delivery).toBe('delivered');
    await page.reload();
    await page.getByLabel('我的解释').fill(fact);
    const second = await submitExplanation(page, expect);
    assert.equal(second.stage, 'transfer');
    assert.notEqual(second.question_id, assistedTransfer.question_id);
    assert.equal(second.question_id, assistedTransfer.next_question_id);
    assert.equal(second.learning_path_id, pathId);
    assert.equal(second.status, 'independent');
    assert.equal(second.next_action, 'complete_goal');
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'学习活动与作品', exact:true}).click();
    const ask = async prompt => {
      const materialChoice = page.getByRole('group', {name:'本次选材'})
        .getByRole('checkbox', {name: new RegExp(subject + '\.txt')});
      await expect(materialChoice).toBeVisible();
      if (!(await materialChoice.isChecked())) await materialChoice.check();
      await page.getByLabel('学习任务').fill(prompt);
      const [start] = await Promise.all([
        page.waitForResponse(r => r.url() === api + '/runs/activity' && r.request().method() === 'POST'),
        button('创建活动').click(),
      ]);
      const id = (await start.json()).run_id;
      await expect(page.getByLabel('已保存活动')).toHaveValue(id);
      await expect.poll(async () => (await get(api + '/runs/activity/' + id)).state).toBe('completed');
      return get(api + '/activities/' + id);
    };
    const paraphrase = await ask('咋琢磨呀');
    assert.equal(paraphrase.output.kind, 'answer');
    assert.equal(paraphrase.output.sources[0].version, job.source.version);
    await expect(button('打开资料问答内容')).toBeVisible();
    const noEvidence = await ask('虚构恒星物种');
    assert.equal(noEvidence.output.kind, 'insufficient_evidence');
    await expect(page.getByText(noEvidence.output.text, {exact:true})).toBeVisible();
    await expect(button('打开资料问答内容')).toHaveCount(0);
    assert.equal((await get(api)).turns.length, 3);
    if (subject === '植物观察') {
      const changedText = '同一株植物的两次叶片观测需要记录土壤湿度。';
      const replaced = await page.request.post(api + '/materials', {multipart: {file: {
        name: subject + '.txt', mimeType: 'text/plain', buffer: Buffer.from(changedText),
      }}});
      assert.equal(replaced.status(), 201);
      const updated = await replaced.json();
      assert.equal(updated.id, job.source.material_id);
      assert.notEqual(updated.version, job.source.version);

      await page.reload();
      await page.getByLabel('已保存活动').selectOption(run);
      const hidden = await get(api + '/activities/' + run);
      assert.equal(hidden.output.kind, 'insufficient_evidence');
      await expect(page.getByText(hidden.output.text, {exact: true})).toBeVisible();
      await expect(page.getByText(fact, {exact: true})).toHaveCount(0);
      await expect(button('打开资料问答内容')).toHaveCount(0);
      const latest = await ask('叶片观测记录什么？');
      assert.equal(latest.output.kind, 'answer');
      assert.equal(latest.output.sources[0].version, updated.version);
      await button('打开资料问答内容').click();
      await source.click();
      await expect(dialog.frameLocator('iframe').locator('body')).toContainText(changedText);
      await button('关闭原文预览').click();
      assert.equal((await get(api)).turns.length, 3);
      console.log(JSON.stringify({sameMaterialUpdated: true, previousCitationRejected: true,
        currentCitationVerified: true}));

      // A02: keep the original ChatGateway checks visible with real HTTP writes.
      // Uploading a new material id does not add it to the explicit model grant.
      const fresh = await page.request.post(api + '/materials', {multipart: {file: {
        name: '未授权材料.txt', mimeType: 'text/plain', buffer: Buffer.from('这段资料没有获得固定模型许可。'),
      }}});
      assert.equal(fresh.status(), 201);
      const unlicensed = await fresh.json();
      const sessionCreated = await page.request.post(api + '/chats', {data: {}});
      assert.ok(sessionCreated.ok());
      const auditSession = (await sessionCreated.json()).session_id;
      const materialAttempt = await page.request.post(api + '/runs/activity', {data: {
        activity: 'chat', prompt: '读取这份未授权材料', session_id: auditSession, request_id: crypto.randomUUID(),
        material_ids: [unlicensed.id], editions: {[unlicensed.id]: unlicensed.version},
      }});
      assert.equal(materialAttempt.status(), 202, '未授权材料只能被任务网关拒绝或异步失败');
      const materialRun = (await materialAttempt.json()).run_id;
      let materialState;
      for (let i = 0; i < 80; i++) {
        materialState = await get(api + '/runs/activity/' + materialRun);
        if (!['queued', 'running'].includes(materialState.state)) break;
        await page.waitForTimeout(200);
      }
      assert.notEqual(materialState.state, 'completed', '未授权材料不得完成模型读取');
      assert.ok(['queued', 'failed', 'cancelled'].includes(materialState.state));
      console.log('A02-MATERIAL-RUN', JSON.stringify({state: materialState.state,
        reason: materialState.reason, runtime: materialState.chat_runtime?.phase}));

      const privateOrigin = await page.request.post(api + '/organizer/imports', {data: {
        source: '未授权导入', text: '这段私人输入没有获得模型许可。',
      }});
      assert.equal(privateOrigin.status(), 201);
      const privateId = (await privateOrigin.json()).id;
      const privateAttempt = await page.request.post(api + '/runs/activity', {data: {
        activity: 'chat', prompt: '续聊这份未授权导入', session_id: auditSession, import_id: privateId, request_id: crypto.randomUUID(),
      }});
      assert.equal(privateAttempt.status(), 403, '未授权私人输入应被拒绝');

      const recipient = await get(api + '/chat-recipient');
      assert.equal(recipient.enabled, true);
      const revoked = await page.request.put(api + '/chat-recipient', {data: {
        enabled: false, revision: recipient.revision,
      }});
      assert.equal(revoked.status(), 200);
      assert.equal((await revoked.json()).enabled, false);
      const revokedAttempt = await page.request.post(api + '/runs/activity', {data: {
        activity: 'chat', prompt: '撤回许可后不应读取材料', session_id: auditSession, request_id: crypto.randomUUID(),
        material_ids: [updated.id], editions: {[updated.id]: updated.version},
      }});
      assert.equal(revokedAttempt.status(), 403, '撤回接收方授权后应拒绝材料读取');
      console.log(JSON.stringify({fixtureAuthorization: {
        allowed: job.state === 'completed', unlicensedMaterial: materialState.state,
        unlicensedPrivateInput: privateAttempt.status(), revokedRecipient: revokedAttempt.status(),
      }}));
    }
    console.log(JSON.stringify({subject, run, revision: revised.revision, lookup: paraphrase.output.kind, gap: noEvidence.output.kind,
      version: job.source.version, question: assistedTransfer.question_id,
      judgments: [first.status, assistedTransfer.status, second.status], next: second.next_action}));
  }
}
