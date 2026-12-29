// Fixed structured replies, real browser controls and a new local SQLite workspace.
import assert from 'node:assert/strict';
import { confirmChatRecipient } from "./ui-fixture.mjs";

export async function verifyMigration(page, base, expect, { transcriptOnly = false } = {}) {
  const button = (name) => page.getByRole('button', { name, exact: true });
  const trace = [];
  const check = async (name, fn) => {
    const evidence = await fn();
    trace.push({ name, evidence });
    console.log(JSON.stringify(trace.at(-1)));
    return evidence;
  };
  const fixture = (await (await page.request.get(base + '/fixture')).json()).chat_fixture;
  const seeded = new Map(fixture.projects.map(item => [item.title, item]));
  for (const example of [
    { title: '植物观察', goal: '观测叶片', text: '观测叶片：晨间记录叶片，午后再次比较。' },
    { title: '地层观察', goal: '观测地层', text: '观测地层：上层为砂岩，下层为泥岩。' },
  ]) {
    const project = seeded.get(example.title);
    assert.ok(project, 'seeded migration project: ' + example.title);
    const pid = project.id;
    const api = base + '/api/projects/' + pid;
    const state = async () => await (await page.request.get(api)).json();
    const first = await state();
    await page.goto(base + '/#/projects/' + pid + '/study');
    await page.getByLabel('导入学习材料').setInputFiles({
      name: '观测.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from(example.text),
    });
    await expect(page.getByRole('checkbox', { name: '观测.txt' })).toBeChecked();
    if (example.title === '植物观察') {
      await page.getByLabel('导入学习材料').setInputFiles({
        name: '复测.txt', mimeType: 'text/plain', buffer: Buffer.from('观测叶片：复测记录与首份记录不同。'),
      });
      await expect(page.getByRole('checkbox', { name: '复测.txt' })).toBeChecked();
    }
    await page.getByRole('navigation', {name:'引导学习分区'}).getByRole('link', {name:'路径与复习', exact:true}).click();
    await button('新建路径').click();
    await page.getByLabel('路径名称').fill(example.title);
    await button('加入模块末尾').click();
    await page.getByLabel('新增知识点').fill('解释第二个条件');
    await button('创建知识点').click();
    const objectivePicker = page.getByRole('combobox', { name: '知识点', exact: true });
    await expect.poll(() => objectivePicker.evaluate(select => select.selectedOptions[0]?.text))
      .toBe('解释第二个条件');
    await button('加入模块末尾').click();
    await button('保存路径').click();
    await page.getByRole('button', { name: '看讲解', exact: true }).first().click();
    await expect(page.getByRole('heading', { name: '目标讲解' })).toBeVisible();
    await check(example.title + ' · 只读后离开', async () => {
      assert.equal((await state()).turns.length, 0);
      return { objective: first.objective.id, attempts: 0 };
    });
    await page.reload();
    await page.getByRole('button', { name: '重开上次讲解' }).first().click();
    await expect(page.getByRole('heading', { name: '目标讲解' })).toBeVisible();
    await page.getByRole('navigation', {name:'引导学习分区'}).getByRole('link', {name:'练习题库', exact:true}).click();
    await page.getByRole('checkbox', { name: '观测.txt' }).check();
    for (const type of ['选择', '判断', '填空', '短答', '书面作答', '编程'])
      await page.getByRole('checkbox', { name: type, exact: true }).check();
    await page.getByLabel('题量').fill('6');
    const receivedIssues = [];
    await page.route(api + '/questions', async (route) => {
      const request = route.request().postDataJSON();
      if (receivedIssues.length > 1) {
        await route.continue();
        return;
      }
      const upstream = await route.fetch();
      assert.equal(upstream.status(), 200);
      receivedIssues.push({ request, card: await upstream.json() });
      if (receivedIssues.length === 1) await route.abort('connectionreset');
      else await route.fulfill({ response: upstream });
    });
    const creating = page.waitForResponse(
      (r) => r.url().endsWith('/quizzes') && r.request().method() === 'POST',
    );
    await button('生成并保存题组').click();
    const paper = await (await creating).json();
    assert.equal(paper.questions.length, 6);
    await button('重试签领').click();
    await expect.poll(() => receivedIssues.length).toBe(2);
    assert.deepEqual(receivedIssues[0], receivedIssues[1]);
    await page.unroute(api + '/questions');
    await check(example.title + ' · 发题回包丢失', async () => ({
      request_id: receivedIssues[0].request.request_id,
      question_id: receivedIssues[0].card.question_id,
    }));
    for (const q of paper.questions) {
      await page.getByRole('combobox', { name: '题卡', exact: true }).selectOption(q.question_id);
      if (q.question_type === 'concept') await page.getByRole('radio', { name: '错误' }).check();
      else if (q.question_type === 'choice') await page.getByRole('radio').first().check();
      else
        await page
          .getByLabel('我的作答', { exact: true })
          .fill(q.question_type === 'fill_in_blank' ? '观测' : '合成作答');
      const settling = page.waitForResponse(
        (r) => r.url().endsWith('/turns') && r.request().method() === 'POST',
      );
      await button('提交作答').click();
      const t = await (await settling).json();
      assert.equal(t.state, 'completed');
      assert.equal(t.question_id, q.question_id);
      assert.ok(t.attempt_id);
      await expect(button('再答一次')).toBeVisible();
    }
    await page.reload();
    await expect(button('再答一次')).toBeVisible();
    await check(example.title + ' · 六类交卷重开', async () => {
      const s = await state();
      assert.equal(s.turns.length, 6);
      return s.turns.map((t) => ({
        q: t.question_id,
        attempt: t.attempt_id,
        score: t.score,
        status: t.status,
      }));
    });
    const wrongCard = paper.questions.find(q => q.question_type === 'concept');
    assert.notEqual(wrongCard.question_id, paper.questions[0].question_id);
    await button(wrongCard.prompt).click();
    await expect(page.getByRole('combobox', { name: '题卡', exact: true })).toHaveValue(wrongCard.question_id);
    await page.reload();
    await expect(page.getByRole('combobox', { name: '题卡', exact: true })).toHaveValue(wrongCard.question_id);
    await expect(button('再答一次')).toBeVisible();
    await check(example.title + ' · 错题点击与刷新', async () => ({
      question_id: wrongCard.question_id,
    }));
    await page.getByRole('navigation', { name:'学习导航' }).getByRole('link', { name:'阅读与笔记', exact:true }).click();
    await confirmChatRecipient(page, expect);
    await page.getByRole('combobox', { name: '阅读材料', exact: true }).selectOption({ label: '观测.txt' });
    await page.getByRole('textbox', {name: '就此选段提问'}).fill('这段记录的是什么？');
    const deliveries = [];
    const captureDisplay = request => {
      if (request.method() === 'POST' && request.url().includes('/activities/') && request.url().endsWith('/display')) {
        deliveries.push(request.postDataJSON().delivery);
      }
    };
    page.on('request', captureDisplay);
    await button('创建选段问答').click();
    const openAnswer = button('打开资料问答内容');
    const answerText = page.getByText('先读原始记录，再比较观测条件。', {exact: true});
    await expect(openAnswer).toBeVisible();
    await expect(answerText).toHaveCount(0);
    assert.deepEqual(deliveries, []);
    await openAnswer.click();
    await expect(answerText).toBeVisible();
    assert.equal(deliveries[0], 'uncertain');
    page.off('request', captureDisplay);
    await page.getByRole('textbox', {name: '继续追问'}).fill('能再解释一次吗？');
    const [followup] = await Promise.all([
      page.waitForResponse(r => r.url() === api + '/runs/activity' && r.request().method() === 'POST'),
      button('提交追问').click(),
    ]);
    assert.equal(followup.status(), 202);
    const childId = (await followup.json()).run_id;
    await expect(page.getByLabel('已保存活动')).toHaveValue(childId);
    await page.reload();
    await expect(page.getByLabel('已保存活动')).toHaveValue(childId);
    await expect(button('打开资料问答内容')).toBeVisible();
    await check(example.title + ' · 选段追问刷新', async () => {
      const jobs = await (await page.request.get(api + '/activities')).json();
      const child = jobs.find(j => j.prompt === '能再解释一次吗？');
      const parent = jobs.find(j => j.id === child.parent_run_id);
      assert.equal(child.state, 'completed');
      assert.deepEqual(child.source, parent.source);
      assert.equal(child.output.sources[0].passage_id, parent.source.passage_id);
      assert.equal(child.output.sources[0].version, parent.source.version);
      assert.equal((await state()).turns.length, 6);
      return { version: parent.source.version, passage_id: parent.source.passage_id };
    });
    if (example.title !== '植物观察') continue;
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'阅读与笔记', exact:true}).click();
    await page.getByLabel('批注', { exact: true }).fill('核对第一次观测');
    await button('保存批注').click();
    const noteTab = page.getByRole('link', {name:'笔记本', exact:true});
    await noteTab.click();
    await expect(page).toHaveURL(/\/library\?.*tab=notebook/);
    const noteTitle = page.getByLabel('标题', {exact:true});
    await noteTitle.fill('观测笔记');
    await page.getByRole('link', {name:'阅读材料', exact:true}).click();
    await noteTab.click();
    await expect(noteTitle).toHaveValue('观测笔记');
    await page.getByLabel('标题', { exact: true }).fill('观测笔记');
    await page.getByLabel('第 1 块').fill('我观察到的条件');
    await button('关联当前选段').click();
    const createdNote = page.waitForResponse(r => r.url() === api + '/notes' && r.request().method() === 'POST');
    await button('保存笔记').click();
    assert.equal((await createdNote).status(), 201);
    const revisions = page.getByRole('combobox', { name: '修订版本', exact: true });
    await expect(revisions).toHaveValue('1');
    await page.getByLabel('第 1 块').fill('修改后的条件');
    const revisedNote = page.waitForResponse(r => r.url().startsWith(api + '/notes/') && r.request().method() === 'PUT' && !r.url().includes('/rewrite'));
    await button('保存笔记').click();
    assert.equal((await revisedNote).status(), 200);
    await expect(revisions).toHaveValue('2');
    await revisions.selectOption('1');
    const previous = page.getByRole('article', { name: '观测笔记', exact: true });
    await expect(previous.getByText('我观察到的条件', { exact: true })).toBeVisible();
    await expect(page.getByLabel('第 1 块')).toHaveCount(0);
    await expect(button('保存笔记')).toHaveCount(0);
    await check('阅读、批注与修订', async () => {
      const n = await (await page.request.get(api + '/notes')).json();
      assert.equal(n[0].revision, 2);
      return { note: n[0].id, version: 2, attempts: (await state()).turns.length };
    });
    await page.getByRole('navigation', {name:'学习导航'}).getByRole('link', {name:'学习活动与作品', exact:true}).click();
    for (const kind of ['solve', 'book', 'research', 'diagram', 'audio']) {
      await page.getByRole('combobox', { name: '活动', exact: true }).selectOption(kind);
      await page.getByLabel('学习任务').fill('观测 ' + kind);
      if (kind === 'research') {
        const sources = page.getByRole('group', { name: '本次选材' });
        await sources.getByRole('checkbox', { name: '观测.txt' }).check();
        await sources.getByRole('checkbox', { name: '复测.txt' }).check();
      }
      const creating = page.waitForResponse(
        (r) => r.url() === api + '/runs/activity' && r.request().method() === 'POST',
      );
      await button('创建活动').click();
      const accepted = await creating;
      assert.equal(accepted.status(), 202);
      const { run_id: id } = await accepted.json();
      assert.ok(id);
      const url = api + '/activities/' + id;
      const progressUrl = api + '/runs/activity/' + id;
      await expect(page.getByLabel('已保存活动')).toHaveValue(id);
      if (kind === 'solve') {
        await page.reload();
        await expect(page.getByLabel('已保存活动')).toHaveValue(id);
      }
      if (kind === 'book') {
        for (const [name, action, reason] of [
          [/^确认提案/, 'confirm-proposal', 'confirm_proposal'],
          ['确认目录', 'confirm', 'confirm_outline'],
        ]) {
          const confirm = page.getByRole('button', { name });
          await expect(confirm).toBeVisible();
          const waiting = await (await page.request.get(progressUrl)).json();
          assert.equal(waiting.state, 'waiting');
          assert.equal(waiting.reason, reason);
          const [confirmed] = await Promise.all([
            page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/' + id + '/' + action)
              && r.request().method() === 'POST'),
            confirm.click(),
          ]);
          assert.equal(new URL(confirmed.url()).searchParams.get('after'), String(waiting.last_seq));
          assert.ok(confirmed.ok());
        }
      }
      if (kind === 'audio' && transcriptOnly) {
        await expect(page.getByRole('status').filter({ hasText: '执行失败' })).toBeVisible();
        const draft = await (await page.request.get(url)).json();
        assert.equal(draft.state, 'failed');
        assert.deepEqual(draft.output.lines.map(line => line.speaker), ['host', 'tutor']);
        assert.equal((await page.request.get(url + '/file')).status(), 404);
        await check('双人文字稿已准备，真实语音待最终验收', async () => ({ job: id, state: draft.state }));
        continue;
      }
      const status = kind === 'research' ? '部分完成' : '已完成';
      await expect(page.getByRole('status').filter({ hasText: status })).toBeVisible();
      if (kind !== 'research') await page.getByRole('button', { name: /^打开.*内容$/ }).click();
      if (kind === 'diagram')
        await expect
          .poll(() =>
            page.locator('img.teaching-diagram').evaluate((e) => e.complete && e.naturalWidth > 0),
          )
          .toBe(true);
      if (kind === 'audio') {
        const seconds = await page.locator('audio').evaluate(async (a) => {
          await a.play();
          await new Promise((res, rej) => {
            a.addEventListener('ended', res, { once: true });
            a.addEventListener('error', rej, { once: true });
          });
          return a.duration;
        });
        assert.ok(seconds > 1);
      }
      await check(kind + ' · 重开作品', async () => {
        const report = await (await page.request.get(url)).json();
        assert.equal(report.state, 'completed');
        if (kind === 'research') {
          const [supported, missing] = report.output.sections;
          assert.equal(new Set(supported.sources.map(s => s.material_id)).size, 2);
          assert.ok(missing.gap && missing.sources.length === 0);
          for (const ref of supported.sources) {
            const original = await page.request.get(api + '/materials/' + ref.material_id + '/versions/' + ref.version + '/original');
            assert.ok(original.ok() && (await original.text()).includes(ref.quote));
            const link = page.getByRole('link', { name: ref.name + ' · ' + ref.locator.label, exact: true });
            const href = await link.getAttribute('href');
            assert.ok(href?.includes('/versions/' + ref.version + '/'), href);
            const previewUrl = new URL(href, base);
            previewUrl.hash = '';
            const preview = page.waitForResponse(response => response.url() === previewUrl.href);
            await link.click();
            assert.equal((await preview).status(), 200);
            const drawer = page.getByRole('dialog', { name: '原文预览' });
            await expect(drawer).toBeVisible();
            await expect(drawer.frameLocator('iframe').locator('body')).toContainText(ref.quote);
            await drawer.getByRole('button', { name: '关闭原文预览' }).click();
          }
        }
        assert.equal((await state()).turns.length, 6);
        const progress = await (await page.request.get(progressUrl)).json();
        assert.equal(progress.state, kind === 'research' ? 'partial' : 'completed');
        return { job: id, state: progress.state, fields: Object.keys(report.output) };
      });
    }
  }
}
