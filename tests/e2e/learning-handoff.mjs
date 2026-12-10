import assert from 'node:assert/strict';

export async function verifyHandoff({tab, url, pid, send, article, expect}) {
  const api = url + '/api/projects/' + pid;
  async function post(path, body) {
    const response = await tab.request.post(api + path, {data: body});
    assert.ok(response.ok(), await response.text());
    return response.json();
  }
  const goals = await Promise.all(['旧目标', '较新的目标', '未开始的目标'].map(goal => post('/objectives', {goal})));
  const path = await post('/paths', {name: '演练路径', strategy: 'probe_first', modules: [
    {name: '合成模块', objectives: goals.map(g => ({objective_id: g.id, kind: 'concept'}))}
  ]});
  async function question(goal) {
    return (await (await tab.request.get(api + '?objective_id=' + goal.id)).json()).question;
  }
  const [a,b,fresh] = await Promise.all(goals.map(question));
  const issue = (card, session) => post('/questions', {request_id: session, objective_id: card.objective_id,
    question_id: card.question_id, session_id: session, path_id: path.id, in_reply_to: null});
  await issue(a, 'session-a');
  await issue(b, 'session-b');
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
  await expect(card).toBeVisible();
  const messageId = (await article(resume).getAttribute('id')).slice('chat-message-'.length);
  await tab.reload();
  await expect(card).toBeVisible();
  assert.deepEqual(activity, []);
  const href = await card.getAttribute('href');
  const other = (await (await tab.request.get(url + '/api/projects')).json()).find(p => p.id !== pid);
  for (const address of [href.replace('path_id=' + path.id, 'path_id=missing'),
    href.replaceAll(pid, other.id)]) {
    await tab.goto(url + '/' + address);
    await expect(tab.getByRole('alert')).toContainText('重新选择');
    await expect(tab.getByRole('button', {name:'开始这一轮'})).toHaveCount(0);
  }
  await tab.goto(url + '/#/projects/' + pid + '/chat?session=proof');
  await card.click();
  await expect(tab.getByRole('heading', {name: '旧目标'})).toBeVisible();
  await expect(tab.getByText(a.prompt, {exact: true})).toBeVisible();
  const material = tab.getByRole('checkbox', {name: /规程.txt/});
  await material.check();
  await tab.getByRole('button', {name: '继续原待答题'}).click();
  const editor = tab.getByRole('textbox', {name: '我的解释'});
  await editor.fill('原待答会话写了一半');
  await tab.getByRole('link', {name: '返回原聊天消息'}).click();
  await expect(article(resume)).toBeFocused();
  assert.ok(tab.url().includes('message=' + messageId));
  await card.click();
  await expect(material).toBeChecked();
  await tab.getByRole('button', {name: '继续原待答题'}).click();
  await expect(editor).toHaveValue('原待答会话写了一半');
  await tab.getByRole('link', {name: '返回原聊天消息'}).click();
  await send(start);
  const newCard = article(start).getByRole('link', {name: '查看学习建议'});
  await newCard.click();
  await expect(tab.getByRole('heading', {name: '未开始的目标'})).toBeVisible();
  const originalUrl = tab.url();
  await tab.reload();
  await expect(tab.getByRole('button', {name: '开始这一轮'})).toBeVisible();
  assert.equal(activity.filter(a => a.method === 'POST').length, 0);
  const issuance = tab.waitForResponse(r => r.url() === api + '/questions' && r.request().method() === 'POST');
  await tab.getByRole('button', {name: '开始这一轮'}).click();
  const issued = await issuance;
  assert.ok(issued.ok(), await issued.text());
  const payload = issued.request().postDataJSON();
  assert.equal(payload.path_id, path.id);
  assert.equal(payload.question_id, fresh.question_id);
  assert.ok(payload.session_id && !['session-a','session-b'].includes(payload.session_id));
  await expect(editor).toHaveValue('');
  assert.equal(activity.filter(a => a.method === 'POST').length, 1);
  await tab.goto(originalUrl);
  await tab.reload();
  await expect(tab.getByRole('alert')).toContainText('重新选择');
  await expect(tab.getByRole('button', {name: '开始这一轮'})).toHaveCount(0);
  assert.equal(activity.filter(a => a.method === 'POST').length, 1);
  tab.off('request', track);
  console.log('Verified: same-path exact pending session, draft, message focus, inert reloads, distinct new session, stale-card recovery without submission.');
}
