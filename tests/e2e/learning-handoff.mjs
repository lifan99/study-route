import assert from 'node:assert/strict';

export async function verifyHandoff({tab, url, pid, send, article, expect, cards, learningPath, session}) {
  const api = url + '/api/projects/' + pid;
  const path = {id:learningPath};
  const [a,,fresh] = cards;
  const activity = [];
  const track = req => {
    if (req.url().startsWith(api) && /\/(questions|turns|runs\/study|lessons|paths|learning-home|learning-handoffs\/)/.test(req.url().slice(api.length))) {
      activity.push({url: req.url(), method: req.method(), body: req.postDataJSON()});
    }
  };
  tab.on('request', track);
  const resume = '请继续会话 session-a 的待答题';
  const start = '我想在演练路径开始新一轮';
  await send(resume);
  const card = article(resume).getByRole('link', {name: '查看学习建议'});
  await expect(card).toBeVisible({timeout:14000});
  const messageId = (await article(resume).getAttribute('id')).slice('chat-message-'.length);
  await tab.reload();
  await expect(card).toBeVisible({timeout:14000});
  assert.deepEqual(activity, []);
  const href = await card.getAttribute('href');
  const queueLink = tab.locator('.task-row').getByRole('link', {name:'继续待答题'});
  await expect(queueLink).toHaveAttribute('href', href);
  const next = async path => (await (await tab.request.get(api + path)).json()).next;
  const manual = await next('/learning-home?path_id=' + path.id);
  assert.equal(manual.issue_id, 'session-a');
  assert.equal(manual.card.question_id, a.question_id);
  const other = (await (await tab.request.get(url + '/api/projects')).json()).find(p => p.id !== pid);
  for (const address of [href.replace('path_id=' + path.id, 'path_id=missing'),
    href.replaceAll(pid, other.id)]) {
    await tab.goto(url + '/' + address);
    await expect(tab.getByRole('alert')).toContainText('重新选择');
    await expect(tab.getByRole('button', {name:'开始这一轮'})).toHaveCount(0);
  }
  await tab.goto(url + '/#/projects/' + pid + '/chat?session=' + session);
  await card.click();
  await expect(tab.getByRole('heading', {name: '纸轮的部件号'})).toBeVisible();
  await expect(tab.getByText(a.prompt, {exact: true})).toBeVisible();
  await expect(tab.getByRole('navigation', {name: '引导学习分区'})).toBeVisible();
  await expect(tab.getByRole('navigation', {name: '引导学习分区'}).getByRole('link', {name: '继续学习', exact:true})).toHaveAttribute('aria-current', 'page');
  assert.equal(activity.filter(x => x.method === 'POST' && !x.url.includes('/lessons/')).length, 0);
  const material = tab.getByRole('checkbox', {name: /规程.txt/});
  await material.check();
  await tab.getByRole('button', {name: '继续原待答题'}).click();
  const editor = tab.getByRole('textbox', {name: '我的解释'});
  await editor.fill('原待答会话写了一半');
  const hint = tab.waitForResponse(r => r.url() === api + '/question-hints');
  await tab.getByRole('button', {name:'查看原题提示'}).click();
  const delivered = await hint;
  assert.ok(delivered.ok(), await delivered.text());
  const body = delivered.request().postDataJSON();
  assert.deepEqual([body.path_id,body.session_id,body.question_id], [path.id,'session-a',a.question_id]);
  await expect(tab.getByLabel('原题提示')).toContainText((await delivered.json()).text);
  assert.deepEqual(await next('/learning-home?path_id=' + path.id), manual);
  assert.equal(activity.filter(a => a.method==='POST' && !a.url.includes('/lessons/')).length,0);
  await tab.getByRole('link', {name: '回到对话'}).click();
  await expect(article(resume)).toBeFocused();
  assert.ok(tab.url().includes('message=' + messageId));
  await card.click();
  await expect(material).toBeChecked();
  await tab.getByRole('button', {name: '继续原待答题'}).click();
  await expect(editor).toHaveValue('原待答会话写了一半');
  await tab.getByRole('link', {name: '回到对话'}).click();
  // Only resume_learning is active. A saved historical recommendation for a
  // new session must still be readable and must not issue until the user clicks.
  await tab.goto(url + '/#/projects/' + pid + '/chat?session=legacy-start');
  const newCard = article(start).getByRole('link', {name: '查看学习建议'});
  await newCard.click();
  await expect(tab.getByRole('heading', {name: '未开始的目标'})).toBeVisible();
  const originalUrl = tab.url();
  await tab.reload();
  await expect(tab.getByRole('button', {name: '开始这一轮'})).toBeVisible();
  assert.equal(activity.filter(a => a.method === 'POST' && !a.url.includes('/lessons/')).length, 0);
  const issuance = tab.waitForResponse(r => r.url() === api + '/questions' && r.request().method() === 'POST');
  await tab.getByRole('button', {name: '开始这一轮'}).click();
  const issued = await issuance;
  assert.ok(issued.ok(), await issued.text());
  const payload = issued.request().postDataJSON();
  assert.equal(payload.path_id, path.id);
  assert.equal(payload.question_id, fresh.question_id);
  assert.ok(payload.session_id && !['session-a','session-b'].includes(payload.session_id));
  await expect(editor).toHaveValue('');
  assert.equal(activity.filter(a => a.method === 'POST' && !a.url.includes('/lessons/')).length, 1);
  await tab.goto(originalUrl);
  await tab.reload();
  await expect(tab.getByRole('alert')).toContainText('重新选择');
  await expect(tab.getByRole('button', {name: '开始这一轮'})).toHaveCount(0);
  assert.equal(activity.filter(a => a.method === 'POST' && !a.url.includes('/lessons/')).length, 1);
  tab.off('request', track);
  console.log('Verified: same-path exact pending session, draft, message focus, inert reloads, distinct new session, stale-card recovery without submission.');
}
