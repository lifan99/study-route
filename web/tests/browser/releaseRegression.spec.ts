import { expect, test, type Page } from '@playwright/test';
import { progressPage } from './runPage';

function barrier() {
  let release!: () => void;
  const ready = new Promise<void>(resolve => { release = resolve; });
  return {ready, release};
}

const settings = (id: string) => '#/settings?' + new URLSearchParams({return:'#/projects/' + id + '/chat'});
const tab = (page: Page, name: string) => page.locator('.section-tabs').getByRole('link', {name, exact:true});
const saved = {id:'n', title:'已保存的笔记', revision:1, blocks:[{text:'旧内容'}]};

async function fixture(page: Page, demo = false) {
  const projects = [{id:'a',title:'甲区',goal:'阅读'}, {id:'b',title:'乙区',goal:'复习'}];
  const writes:string[] = [];
  await page.route('/api/**', route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    const json = (value:unknown) => route.fulfill({json:value});
    if (req.method() !== 'GET') {
      writes.push(path);
      return route.fulfill({status:403, json:{detail:'不允许写入'}});
    }
    if (path === '/api/status') return json({model_configured:true,chat_model_configured:false,shared_demo:demo});
    if (path === '/api/projects') return json(projects);
    const project = projects.find(p => path === '/api/projects/' + p.id);
    if (project) return json({project,objective:{id:'goal',goal:project.goal},study_state:'awaiting_answer',
      stage:'initial',prompt:project.goal,turns:[],in_reply_to:null});
    if (path.endsWith('/chats')) return json({sessions:path.includes('/a/')
      ? [{session_id:'only-a',title:'甲的对话'}] : [], before:null});
    if (path.endsWith('/organizer')) return json({entries:[],references:[],imports:[],memories:[],
      settings:{style:'standard',week_start:1}});
    if (demo && path.endsWith('/notes')) return json([{...saved, blocks:[{text:'旧内容',
      source:{material_id:'m',version:'v1',unit:1,passage_id:'p'}}]}]);
    if (demo && path.endsWith('/materials')) return json([{id:'m',name:'样例.txt',version:'v1'}]);
    if (demo && path.endsWith('/materials/m/versions/v1/units/1'))
      return json({id:'unit',blocks:[{id:'p',text:'可查看的样例原文'}]});
    if (path.endsWith('/notes')) return json([saved]);
    if (path.endsWith('/reading')) return route.fulfill({body:'null',contentType:'application/json'});
    if (/\/(materials|annotations|extensions|activities|capabilities)$/.test(path)) return json([]);
    return route.fulfill({status:404,json:{detail:'未配置'}});
  });
  return writes;
}

test('发布回归：切换设置的工作区时，加载、失败和重试都不借用旧会话', async ({page}) => {
  await fixture(page);
  await page.goto('/'+settings('a'));
  await expect(page.getByText('甲的对话')).toBeVisible();
  const seen = barrier(), hold = barrier();
  let fail = true;
  await page.route('**/projects/b/chats', async route => {
    if (!fail) return route.fulfill({json:{sessions:[{session_id:'only-b',title:'乙的对话'}],before:null}});
    seen.release();
    await hold.ready;
    return route.fulfill({status:503,json:{detail:'暂时不可用'}});
  });
  await page.evaluate(hash => { window.location.hash = hash; },settings('b'));
  await seen.ready;
  try {
    await expect(page.locator('.side-recent-item')).toHaveCount(0);
  } finally { hold.release(); }
  const retry = page.getByRole('button',{name:'重新读取最近对话'});
  await expect(retry).toBeVisible();
  await expect(page.getByText('甲的对话')).toHaveCount(0);
  fail = false;
  await retry.click();
  await expect(page.locator('.side-recent-item')).toHaveAttribute('href','#/projects/b/chat?session=only-b');
});

test('发布回归：笔记保存期间保护编辑区和版本选择，失败保留内容', async ({page}) => {
  await fixture(page);
  const hold = barrier(), seen = barrier();
  await page.route('**/projects/a/notes',async route => {
    if (route.request().method() === 'GET') return route.fallback();
    seen.release();
    await hold.ready;
    return route.fulfill({status:201,json:{...route.request().postDataJSON(),id:'new',revision:1}});
  });
  await page.goto('/#/projects/a/library?tab=notebook');
  const title = page.locator('.notebook-title input'), body = page.locator('.notebook-blocks textarea');
  const save = page.getByRole('button',{name:'保存笔记',exact:true});
  await title.fill('第一版');
  await body.fill('保存这一段');
  await save.click();
  await seen.ready;
  try {
    await expect(body).not.toBeEditable();
    await expect(title).not.toBeEditable();
    await expect(page.getByRole('combobox',{name:/^笔记页/})).toBeDisabled();
    await expect(save).toBeDisabled();
  } finally { hold.release(); }
  await expect(page.getByRole('combobox',{name:/^笔记页/})).toHaveValue('new');
  await body.fill('失败后也保留');
  await save.click();
  await expect(page.getByRole('alert')).toBeVisible();
  await expect(body).toHaveValue('失败后也保留');
  await expect(save).toBeEnabled();
});

test('发布回归：共享样例可查看笔记，不能编辑或提交', async ({page}) => {
  const writes = await fixture(page,true);
  await page.goto('/#/projects/a/library?tab=notebook');
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption('n');
  const notebook = page.getByRole('group',{name:'笔记本',exact:true});
  await expect(notebook.getByRole('article',{name:saved.title})).toContainText('旧内容');
  await expect(notebook.getByRole('textbox')).toHaveCount(0);
  await expect(page.getByRole('button',{name:/保存笔记|添加笔记块|移除这块|从此版笔记生成课程/})).toHaveCount(0);
  await expect(page.getByRole('combobox',{name:/^修订版本/})).toBeEnabled();
  await page.getByRole('button',{name:/笔记来源/}).click();
  await expect(page.getByText('可查看的样例原文')).toBeVisible();
  await expect(page.getByRole('button',{name:/保存批注|创建选段问答/})).toHaveCount(0);
  expect(writes).toEqual([]);
});

test('发布回归：跨日历、看板与记忆分区保留导入内容，不跨工作区', async ({page}) => {
  const writes = await fixture(page);
  await page.goto('/#/projects/a/organizer?tab=imports');
  const source = page.getByPlaceholder('导入对话时必填'), text = page.locator('.organizer-imports textarea');
  await source.fill('课程讨论');
  await text.fill('继续学习'.repeat(50));
  for (const name of ['日历','学习看板','记忆']) {
    await tab(page,name).click();
    await tab(page,'导入对话').click();
    await expect(text).toHaveValue('继续学习'.repeat(50));
    await expect(source).toHaveValue('课程讨论');
  }
  await page.evaluate(() => { window.location.hash = '#/projects/b/organizer?tab=imports'; });
  await expect(text).toHaveValue('');
  expect(writes).toEqual([]);
});

test('发布回归：分区往返保留未保存的教学偏好，切换工作区时清空',async ({page}) => {
  const writes = await fixture(page);
  await page.goto('/'+settings('a')+'&tab=habit');
  const week = page.getByLabel('日历周首日'), style = page.getByLabel('教学风格');
  await week.selectOption('7');
  await style.selectOption('questions');
  await tab(page,'连接与授权').click();
  await tab(page,'教学偏好').click();
  await expect(week).toHaveValue('7');
  await expect(style).toHaveValue('questions');
  await page.evaluate(hash => { window.location.hash = hash; },settings('b')+'&tab=habit');
  await expect(week).toHaveValue('1');
  await expect(style).toHaveValue('standard');
  expect(writes).toEqual([]);
});

for (const view of ['activities','study']) {
  test('合并回归：只读样例不能选择文件或上传 · '+view, async ({page}) => {
    const writes = await fixture(page, true);
    await page.route('**/material-formats', r => r.fulfill({json:{extensions:['.txt'],previews:{}}}));
    await page.goto('/#/projects/a/'+view);
    const f = page.locator(view === 'activities' ? '.activity-attachment input' : '.materials input[type=file]');
    if (view === 'study') await expect(page.locator('.formats-note').first()).toContainText('.txt');
    await expect(f).toBeDisabled();
    // A synthetic change event must not get as far as the HTTP client either.
    await f.setInputFiles({name:'测试.txt',mimeType:'text/plain',buffer:Buffer.from('本地测试')});
    await page.waitForLoadState('networkidle');
    expect(writes).toEqual([]);
  });
}

for (const target of ['organizer?tab=imports','library?tab=notebook']) {
  test('合并回归：切回窗口、收到工作区更新均保留未保存文字 · '+target, async ({page}) => {
    await fixture(page);
    await page.goto('/#/projects/a/'+target);
    const field=page.locator('.organizer-imports textarea, .notebook-blocks textarea').first();
    await field.fill('这段内容尚未保存');
    for (const event of ['visibilitychange','storage']) {
      const loaded=page.waitForResponse(r=>r.url().endsWith('/projects/a'));
      await page.evaluate(event=>{
        if (event==='storage') window.dispatchEvent(new StorageEvent('storage',{key:'studyroute.revision.a',newValue:'new'}));
        else document.dispatchEvent(new Event('visibilitychange'));
      },event);
      await loaded;
      await page.waitForLoadState('networkidle');
      await expect(field).toHaveValue('这段内容尚未保存');
    }
  });
}

test('合并回归：阅读摘录另建笔记，保留当前尚未保存的笔记', async ({page}) => {
  await fixture(page);
  await page.route('**/a/materials', r=>r.fulfill({json:[{id:'m',name:'课本.txt',version:'v1'}]}));
  await page.route('**/versions/v1/units/1',r=>r.fulfill({json:{id:'u',blocks:[{id:'p',text:'正文'}]}}));
  await page.route('**/a/reading/extensions',r=>r.fulfill({json:[{id:'note',path:'note'}]}));
  await page.route('**/a/reading/display',r=>r.fulfill({json:{id:null}}));
  await page.route('**/a/reading',r=>r.fulfill({body:'null',contentType:'application/json'}));
  await page.route('**/a/reading/extensions/note',r=>r.fulfill({json:{id:'copy',revision:1,title:'摘录一',blocks:[{text:'正文'}]}}));
  await page.goto('/#/projects/a/library?tab=notebook');
  const title = page.locator('.notebook-title input'), body=page.locator('.notebook-blocks textarea');
  await title.fill('自己写的笔记');
  await body.fill('我的原稿');
  await tab(page,'阅读材料').click();
  await page.locator('.reading-picker select').first().selectOption({index:1});
  await page.getByRole('button',{name:'摘录选段到笔记'}).click();
  await page.waitForLoadState('networkidle');
  await tab(page,'笔记本').click();
  await expect(page.locator('option[value=copy]')).toHaveText('摘录一');
  await expect(title).toHaveValue('自己写的笔记');
  await expect(body).toHaveValue('我的原稿');
});

test('合并回归：刷新中迟到的笔记列表不会把刚保存的版本锁成只读',async({page})=>{
  await fixture(page);
  const hold = barrier(), seen = barrier();
  let slow=false;
  await page.route('**/a/notes', async route=>{
    if (slow) { seen.release(); await hold.ready; }
    await route.fulfill({json:[saved]});
  });
  await page.route('**/a/notes/n',route=>route.fulfill({json:{...saved,revision:2,blocks:[{text:'更新后的笔记'}]}}));
  await page.goto('/#/projects/a/library?tab=notebook');
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption('n');
  const body=page.locator('.notebook-blocks textarea');
  await body.fill('更新后的笔记');
  slow=true;
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  await seen.ready;
  try {
    await page.getByRole('button',{name:'保存笔记'}).click();
    await expect(page.getByRole('combobox',{name:/^修订版本/})).toHaveValue('2');
  } finally {hold.release();}
  await page.waitForLoadState('networkidle');
  await expect(body).toBeEditable();
  await expect(body).toHaveValue('更新后的笔记');
});

for (const action of ['按选段练习', '本章检查题']) {
  for (const destination of ['留在原页', '切换分区', '切换分区再返回', '切至会话', '切换工作区', '跨区后返回原地址']) {
    test('练习回包 · ' + action + ' · ' + destination, async ({page}) => {
      await fixture(page);
      const reading = action === '按选段练习';
      const source = {material_id:'m', version:'v1', unit:1, passage_id:'p'};
      const book = {
        id:'book', activity:'book', revision:2, objective_id:'goal', material_ids:['m'],
        prompt:'合成教材', state:'completed', workflow_state:'completed',
        output:{kind:'book', chapters:[{title:'合成章节', text:'课本正文', sources:[]}]},
      };
      const paper = {id:'new', objective_id:'goal', difficulty:'medium', material_ids:['m'], questions:[
        {question_id:'q', objective_id:'goal', question_type:'choice', prompt:'练习问题', options:{A:'甲', B:'乙'}},
      ]};
      const origin = '?fromProject=a&fromSession=previous';
      const start = '/#/projects/a/' + (reading ? 'library' : 'activities') + origin;
      const post = '/api/projects/a/' + (reading ? 'reading/quizzes' : 'activities/book/chapters/0/quizzes?revision=2');
      const hold = barrier();
      await page.route('**/a/materials', r => r.fulfill({json:[{id:'m', name:'课本.txt', version:'v1'}]}));
      if (reading) {
        await page.route('**/a/reading', r => r.request().method() === 'PUT'
          ? r.fulfill({json:source}) : r.fulfill({body:'null', contentType:'application/json'}));
        await page.route('**/versions/v1/units/1', r => r.fulfill({
          json:{id:'u', blocks:[{id:'p', text:'正文', evidence_use:'eligible'}]},
        }));
        await page.route('**/a/reading/extensions', r => r.fulfill({json:[{id:'quiz', path:'reading/quizzes'}]}));
        await page.route('**/a/reading/display', r => r.fulfill({json:{id:null}}));
      } else {
        await page.route('**/a/activities', r => r.fulfill({json:[book]}));
        await page.route('**/a/activities/book', r => r.fulfill({json:book}));
        await page.route('**/a/activities/book/place', r => r.fulfill({json:{chapter:0}}));
        await page.route('**/a/activities/book/display', r => r.fulfill({json:{id:'display'}}));
        await page.route('**/a/runs/activity/book*', r => r.fulfill({
          json:progressPage('activity','book',['completed'],Number(new URL(r.request().url()).searchParams.get('after'))),
        }));
      }
      await page.route('**/a/paths', r => r.fulfill({json:{active_path_id:null}}));
      await page.route('**/a/runs/study?*', r => r.fulfill({body:'null', contentType:'application/json'}));
      await page.route('**/a/questions', r => r.fulfill({json:{id:'q'}}));
      await page.route('**/a/objectives', r => r.fulfill({json:[{id:'goal', goal:'阅读'}]}));
      await page.route('**/a/practice/mistakes', r => r.fulfill({json:[]}));
      await page.route('**/a/quizzes', r => r.fulfill({json:[paper]}));
      await page.route(post, async r => {
        await hold.ready;
        await r.fulfill({status:201, json:paper});
      });
      await page.goto(start);
      if (reading) {
        await page.getByRole('combobox', {name:'阅读材料', exact:true}).selectOption('m.v1');
      } else {
        await page.getByLabel('已保存活动').selectOption('book');
        await page.getByRole('button', {name:'打开制作教材内容'}).click();
      }
      const request = page.waitForRequest(post);
      await page.getByRole('button', {name:action}).click();
      const sent = await request;
      let expected = '#/projects/a/practice' + origin;
      try {
        const spec = {material_ids:['m'], objective_id:'goal'};
        expect(sent.method()).toBe('POST');
        expect(sent.postDataJSON()).toMatchObject(reading ? {source, body:spec} : spec);
        if (destination.startsWith('切换分区')) {
          await tab(page, reading ? '笔记本' : '我的作品').click();
          await expect(page.locator(reading ? '.notebook-pane' : '.works-mode')).toBeVisible();
          if (destination === '切换分区再返回') {
            await tab(page, reading ? '阅读材料' : '学习活动').click();
            await expect(page.getByRole('button', {name:action})).toBeVisible();
          }
        } else if (destination === '切至会话') {
          await page.locator('.side-recent-item').click();
          await expect(page).toHaveURL(/chat\?session=only-a$/);
        } else if (destination !== '留在原页') {
          await page.goto('/#/projects/b/library?tab=notebook');
          await expect(page.locator('.notebook-pane')).toBeVisible();
          if (destination === '跨区后返回原地址') {
            await page.goto(start);
            await expect(page.locator(reading ? '.reading-desk' : '.activity-desk')).toBeVisible();
          }
        }
        if (destination !== '留在原页') expected = new URL(page.url()).hash;
        await page.evaluate(() => {
          sessionStorage.setItem('studyroute.quiz.open./api/projects/a', 'previous-paper');
          sessionStorage.setItem('studyroute.quiz.question./api/projects/a', 'previous-question');
        });
      } finally {
        hold.release();
      }
      // A successful response consumes the pending request, even after leaving the page.
      await page.waitForFunction(path => !sessionStorage.getItem('studyroute.chapter.quiz.' + path), post);
      expect(await page.evaluate(() => ({
        hash: location.hash,
        paper: sessionStorage.getItem('studyroute.quiz.open./api/projects/a'),
        question: sessionStorage.getItem('studyroute.quiz.question./api/projects/a'),
      }))).toEqual(destination === '留在原页'
        ? {hash:expected, paper:'new', question:null}
        : {hash:expected, paper:'previous-paper', question:'previous-question'});
      if (destination === '留在原页') {
        await expect(page.getByLabel('已保存题组')).toHaveValue('new');
        await expect(page.getByRole('heading',{name:'练习问题'})).toBeVisible();
      }
    });
  }
}

for (const reason of ['review', 'answer_pending', 'teach', 'reopen'] as const) {
  for (const leave of [false, true]) {
    test('路径下一项 · ' + reason + (leave ? ' · 离开后保留当前选择' : ' · 留在原页'), async ({page}) => {
      await fixture(page);
      const seen = barrier(), hold = barrier();
      const path = {id:'path', name:'复习路径', modules:[{name:'模块', objectives:[{
        objective_id:'goal', kind:'concept', prerequisites:[], required_visual_tasks:[],
      }]}], progress:{goal:{last_lesson_id:'lesson', evidence_ids:[]}}};
      const pending = reason === 'answer_pending';
      const lesson = reason === 'teach' || reason === 'reopen';
      const next = reason === 'reopen' ? null : {reason, objective_id:'goal', ...(pending && {question_id:'q', session_id:'session'})};
      const paper = {id:'paper', objective_id:'goal', material_ids:[], questions:[
        {question_id:'q', objective_id:'goal', question_type:'choice', prompt:'练习问题', options:{A:'甲', B:'乙'}},
      ]};
      const route = '/api/projects/a/' + (reason === 'reopen' ? 'lessons/lesson/reopen' : lesson ? 'lessons' : 'quizzes');
      await page.route('**/b/chats', r => r.fulfill({json:{sessions:[{session_id:'b',title:'乙的对话'}],before:null}}));
      await page.route('**/a/paths', r => r.fulfill({json:{active_path_id:'path',paths:[path]}}));
      await page.route('**/a/paths/path', r => r.fulfill({json:path}));
      await page.route('**/a/paths/path/queue', r => r.fulfill({json:{next, reviews:[]}}));
      await page.route('**/a/objectives', r => r.fulfill({json:[{id:'goal', goal:'阅读'}]}));
      await page.route('**/a/lessons/lesson/display', r => r.fulfill({json:{}}));
      await page.route('**/a/practice/mistakes', r => r.fulfill({json:[]}));
      await page.route('**/a/quizzes', r => r.fulfill({json:[paper]}));
      await page.route(route, async r => {
        seen.release();
        await hold.ready;
        await r.fulfill({json:lesson
          ? {id:'lesson', session_id:'lesson-session', text:'讲解正文', coverage:'full', sources:[]}
          : [paper]});
      }, {times:1});
      await page.goto('/#/projects/a/path');
      const label = {review:'到期复习 · 阅读', answer_pending:'继续待答题 · 阅读',
        teach:'先听讲 · 阅读', reopen:'重开上次讲解'}[reason];
      await page.getByRole('button', {name:label, exact:true}).click();
      await seen.ready;
      const received = page.waitForResponse(route);
      const selection = () => page.evaluate(() => ({
        hash:location.hash, selection:sessionStorage.getItem('studyroute.selection.a'),
        paper:sessionStorage.getItem('studyroute.quiz.open./api/projects/a'),
        question:sessionStorage.getItem('studyroute.quiz.question./api/projects/a'),
      }));
      try {
        if (leave) {
          await page.locator('.workspace-switch').click();
          await page.getByRole('menuitem', {name:'乙区', exact:true}).click();
          await expect(page).toHaveURL(/projects\/b\/chat\?session=b$/);
        }
        await page.evaluate(() => {
          sessionStorage.setItem('studyroute.quiz.open./api/projects/a','other');
          sessionStorage.setItem('studyroute.quiz.question./api/projects/a','other-q');
        });
      } finally {
        hold.release();
      }
      await (await received).finished();
      if (leave) {
        await page.evaluate(() => new Promise<void>(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
        expect(await selection()).toEqual({hash:'#/projects/b/chat?session=b', selection:null, paper:'other', question:'other-q'});
      } else if (lesson) {
        await expect(page.getByText('讲解正文')).toBeVisible();
        expect(JSON.parse((await selection()).selection!)).toMatchObject({pathId:'path', sessionId:'lesson-session'});
      } else {
        await expect(page.getByLabel('已保存题组')).toHaveValue('paper');
        expect(await selection()).toMatchObject({hash:'#/projects/a/practice', paper:'paper', question:pending?'q':null});
      }
    });
  }
}

for (const move of ['留页', '笔记本', '笔记本往返']) {
  test('选段问答回包 · ' + move, async ({page}) => {
    await fixture(page);
    const seen = barrier(), hold = barrier();
    const source = {material_id:'m', version:'v1', unit:1, passage_id:'p'};
    const job = {id:'asked', activity:'chat', prompt:'解释这一段', objective_id:'goal', source,
      state:'completed', workflow_state:'completed', material_ids:['m'],
      output:{kind:'answer', text:'已收到选段问题', sources:[]}};
    let submissions = 0;
    await page.route('**/a/materials', r => r.fulfill({json:[{id:'m', name:'课本.txt', version:'v1'}]}));
    await page.route('**/a/reading', r => r.request().method() === 'PUT'
      ? r.fulfill({json:source}) : r.fulfill({body:'null', contentType:'application/json'}));
    await page.route('**/versions/v1/units/1', r => r.fulfill({
      json:{id:'u', blocks:[{id:'p', text:'正文', evidence_use:'eligible'}]},
    }));
    await page.route('**/a/reading/display', r => r.fulfill({json:{id:null}}));
    await page.route('**/a/activities', r => r.fulfill({json:submissions ? [job] : []}));
    await page.route('**/a/activities/asked', r => r.fulfill({json:job}));
    await page.route('**/a/runs/activity', async r => {
      submissions++;
      seen.release();
      await hold.ready;
      await r.fulfill({status:202,json:{run_id:job.id}});
    });
    await page.goto('/#/projects/a/library?tab=notebook');
    const notes = page.locator('.notebook-blocks textarea');
    if (move !== '留页') await notes.fill('笔记草稿');
    await tab(page,'阅读材料').click();
    await page.getByRole('combobox',{name:'阅读材料',exact:true}).selectOption('m.v1');
    await page.getByLabel('就此选段提问').fill(job.prompt);
    await page.getByRole('button',{name:'创建选段问答'}).click();
    await seen.ready;
    try {
      if (move !== '留页') {
        await tab(page,'笔记本').click();
        await expect(notes).toHaveValue('笔记草稿');
        if (move === '笔记本往返') await tab(page,'阅读材料').click();
      }
    } finally { hold.release(); }
    await page.waitForFunction(() => !sessionStorage.getItem('studyroute.command./api/projects/a/runs/activity'));
    const savedJob = page.getByLabel('已保存活动');
    if (move !== '留页') {
      expect(new URL(page.url()).hash).toBe('#/projects/a/library' + (move === '笔记本' ? '?tab=notebook' : ''));
      expect(await page.evaluate(() => sessionStorage.getItem('studyroute.activity.selected.a'))).toBeNull();
      if (move === '笔记本往返') await tab(page,'笔记本').click();
      await expect(notes).toHaveValue('笔记草稿');
      const leave = page.waitForEvent('dialog').then(async dialog => {
        const message = dialog.message();
        await dialog.accept();
        return message;
      });
      await page.getByRole('link',{name:'学习活动与作品', exact:true}).click();
      expect(await leave).toContain('未保存');
      await savedJob.selectOption('asked');
    }
    await expect(savedJob).toHaveValue('asked');
    await expect(savedJob.locator('option:checked')).toContainText(job.prompt);
    expect(submissions).toBe(1);
  });
}

for (const move of ['留页', '离开', '往返后改选', '原页改选']) {
  test('独立复习回包 · ' + move, async ({page}) => {
    await fixture(page);
    const seen = barrier(), hold = barrier();
    const papers = ['review', 'other'].map((id,i) => ({
      id, objective_id:i ? 'other-goal' : 'goal', difficulty:'medium', material_ids:[],
      questions:[{question_id:id+'-q', objective_id:i ? 'other-goal' : 'goal', question_type:'choice',
        prompt:'复习题'+i, options:{A:'草稿选项', B:'其他选项'}}],
    }));
    await page.route('**/a/paths', r => r.fulfill({json:{active_path_id:'path',paths:[]}}));
    await page.route('**/a/paths/path/queue', r => r.fulfill({json:{
      reviews:[{objective_id:'goal', attempt_ids:['one'], due_local:'2026-11-30T09:00:00+08:00'}],
    }}));
    await page.route('**/a/objectives', r => r.fulfill({json:[{id:'goal',goal:'阅读'},{id:'other-goal',goal:'比较'}]}));
    await page.route('**/a/practice/mistakes', r => r.fulfill({json:[]}));
    await page.route('**/a/runs/study?*', r => r.fulfill({body:'null', contentType:'application/json'}));
    await page.route('**/a/questions', r => r.fulfill({json:{id:'q'}}));
    await page.route('**/a/quizzes', r => r.fulfill({json:papers}));
    await page.goto('/#/projects/a/practice');
    const picker = page.getByLabel('已保存题组');
    const answer = page.getByRole('radio',{name:'草稿选项'});
    await expect(picker.locator('option')).toHaveCount(3);
    if (move === '离开') await picker.selectOption('other');
    await page.route('**/a/quizzes', async r => {
      seen.release();
      await hold.ready;
      await r.fulfill({json:papers});
    },{times:1});
    await page.getByRole('button',{name:'进入复习作答'}).click();
    await seen.ready;
    const received = page.waitForResponse('**/a/quizzes');
    try {
      if (move === '离开' || move === '往返后改选') {
        await page.getByRole('link',{name:'阅读与笔记', exact:true}).click();
        await expect(page.locator('.reading-desk')).toBeVisible();
        if (move === '往返后改选') await page.goBack();
      }
      if (move.endsWith('改选')) {
        await picker.selectOption('other');
        await answer.check();
      }
    } finally { hold.release(); }
    await (await received).finished();
    if (move === '留页') {
      await expect(picker).toHaveValue('review');
      const selection = await page.evaluate(() => sessionStorage.getItem('studyroute.selection.a'));
      expect(JSON.parse(selection!)).toMatchObject({pathId:'path',objectiveId:'goal'});
    } else {
      await page.evaluate(() => new Promise<void>(done => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
      expect(await page.evaluate(() => ({
        paper:sessionStorage.getItem('studyroute.quiz.open./api/projects/a'),
        selection:sessionStorage.getItem('studyroute.selection.a'),
      }))).toEqual({paper:'other',selection:null});
      if (move.endsWith('改选')) {
        await expect(picker).toHaveValue('other');
        await expect(answer).toBeChecked();
      }
    }
  });
}

for (const task of ['选段问答', '选段练习']) {
  test('取消离开时保留草稿并显示已创建的' + task, async ({page}) => {
    await fixture(page);
    const quiz = task === '选段练习';
    let submitted = 0;
    const source = {material_id:'m', version:'v1', unit:1, passage_id:'p'};
    await page.route('**/a/materials', r => r.fulfill({json:[{id:'m', name:'课本.txt', version:'v1'}]}));
    await page.route('**/a/reading', r => r.fulfill({json:source}));
    await page.route('**/versions/v1/units/1?passage_id=p', r => r.fulfill({
      json:{id:'u', blocks:[{id:'p', text:'正文', evidence_use:'eligible'}]},
    }));
    await page.route('**/a/reading/extensions', r => r.fulfill({json:[{id:'quiz', path:'reading/quizzes'}]}));
    await page.route('**/a/reading/display', r => r.fulfill({json:{id:null}}));
    await page.route(quiz ? '**/a/reading/quizzes' : '**/a/runs/activity', r => {
      submitted++;
      return r.fulfill({json:quiz ? {id:'paper'} : {run_id:'asked'}});
    });
    await page.goto('/#/projects/a/library?tab=notebook');
    const notes = page.locator('.notebook-blocks textarea');
    await notes.fill('还有一段没写完');
    await tab(page,'阅读材料').click();
    if (!quiz) await page.getByLabel('就此选段提问').fill('解释选中的段落');
    const leave = page.waitForEvent('dialog').then(dialog => dialog.dismiss());
    await page.getByRole('button', {name:quiz ? '按选段练习' : '创建选段问答'}).click();
    await leave;
    await expect(page.getByRole('status').filter({hasText:task})).toContainText('已创建');
    await tab(page,'笔记本').click();
    await expect(notes).toHaveValue('还有一段没写完');
    expect(submitted).toBe(1);
  });
}

test('手写草稿只在离开阅读工作区时询问，确认放弃不会自动保存', async ({page}) => {
  const writes = await fixture(page);
  await page.goto('/#/projects/a/library?tab=notebook');
  const body = page.locator('.notebook-blocks textarea');
  await body.fill('新写的段落');
  const prompts:string[] = [];
  let discard = false;
  page.on('dialog', async dialog => {
    prompts.push(dialog.message());
    if (discard) await dialog.accept(); else await dialog.dismiss();
  });
  await tab(page, '阅读材料').click();
  await tab(page, '笔记本').click();
  await expect(body).toHaveValue('新写的段落');
  expect(prompts).toEqual([]);
  const settings = page.locator('.rail-settings');
  await settings.click();
  await expect.poll(() => prompts.length).toBe(1);
  await expect(page).toHaveURL(/library\?tab=notebook/);
  await expect(body).toHaveValue('新写的段落');
  discard = true;
  await settings.click();
  await expect(page).toHaveURL(/#\/settings/);
  await page.goBack();
  await expect(body).toHaveValue('');
  expect(prompts).toEqual([expect.stringContaining('未保存'), expect.stringContaining('未保存')]);
  expect(writes).toEqual([]);
});

test('浏览器后退不会默默丢掉保存失败的修改', async ({page}) => {
  await fixture(page);
  await page.goto('/#/settings');
  await page.goto('/#/projects/a/library?tab=notebook');
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption('n');
  const body = page.locator('.notebook-blocks textarea');
  await body.fill('旧版本上的修订');
  await page.getByRole('button',{name:'保存笔记',exact:true}).click();
  await expect(page.getByRole('alert')).toBeVisible();
  const prompts:string[] = [];
  page.on('dialog', async dialog => {
    prompts.push(dialog.message());
    await dialog.dismiss();
  });
  await page.evaluate(() => history.back());
  await expect.poll(() => prompts.length).toBe(1);
  await expect(page).toHaveURL(/library\?tab=notebook/);
  await expect(body).toHaveValue('旧版本上的修订');
});
