import { expect, test, type Page } from '@playwright/test';

const pointer = { material_id:'material1', version:'v1', unit:1, passage_id:'para1' };
const material = { id:pointer.material_id, version:pointer.version, format:'pdf', name:'检索实验讲义.pdf', pages:2 };
const sample = '同一份讲义可以由不同的线索检索。记录候选段落，并核对它们在原文中的位置。';
const article = '第一次检索没有命中标题。\n复核原文后，发现答案写在第二段。';
const note = { id:'note1', revision:2, title:'检索实验记录', blocks:[{text:article, source:pointer}] };

async function visit(page: Page, tab: 'reading' | 'notebook', shared: boolean, annotations = false) {
  const project = { id:'test', title:'阅读验收', goal:'核对引文' };
  const writes: string[] = [];
  await page.route('/api/**', async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const entry = '/api/projects/test';
    const response = (json: unknown) => route.fulfill({json});
    if (req.method() !== 'GET') writes.push(req.method()+' '+path);
    if (path === '/api/status') return response({model_configured:true, chat_model_configured:false, shared_demo:shared});
    if (path === '/api/projects') return response([project]);
    if (path === entry) return response({project, objective:{id:'g', goal:project.goal}, stage:'initial', study_state:'awaiting_answer', prompt:project.goal, turns:[]});
    if (path === entry+'/materials') return response([material]);
    if (path.endsWith('/chats')) return response({sessions:[], before:null});
    if (path === entry+'/reading') return response(pointer);
    if (path === entry+'/notes') return response([note]);
    if (path === entry+'/notes/note1') {
      return response(req.method()==='PUT' ? {...req.postDataJSON(), revision:3}
        : new URL(req.url()).searchParams.get('revision')==='1' ? {...note, revision:1, title:'上一版检索记录'} : note);
    }
    if (path === entry+'/annotations') return response(annotations ? [{id:'a',source:pointer,text:'和附录对照'}] : []);
    if (path === entry+'/reading/extensions') return response([]);
    if (path === entry+'/reading/display') return response({id:null});
    if (path === entry+'/materials/material1/versions/v1/units/1') return response({blocks:[{id:'para1',text:sample}]});
    return route.fulfill({status:404});
  });
  await page.goto('/#/projects/test/library' + (tab==='notebook' ? '?tab=notebook' : ''));
  return writes;
}

test('手机只读阅读首屏展示正文，保留选段、原文和导出，不创建空批注栏', async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  const writes=await visit(page,'reading',true);
  const passage=page.getByText(sample,{exact:true});
  await expect(passage).toBeInViewport();
  await expect(page.getByRole('combobox',{name:'阅读材料',exact:true})).toHaveValue('material1.v1');
  await expect(page.getByRole('spinbutton',{name:'页或结构单元'})).toHaveValue('1');
  await expect(page.getByRole('combobox',{name:'选段', exact:true})).toHaveValue('para1');
  await expect(page.getByRole('link',{name:'打开此版原文'})).toHaveAttribute('href',/material1.*v1/);
  await expect(page.getByRole('link',{name:'导出 Markdown 批注'})).toHaveAttribute('download','');
  await expect(page.getByRole('link',{name:'导出 PDF 批注'})).toHaveAttribute('download','');
  await expect(page.locator('.reading-notes')).toHaveCount(0);
  const box=await passage.boundingBox();
  expect(box!.y).toBeLessThan(390);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  expect(writes).toEqual([]);
});

test('桌面仅在批注有内容时显示只读边栏，边栏位于正文右侧', async ({page}) => {
  await page.setViewportSize({width:1440,height:900});
  await visit(page,'reading',true,true);
  const main=page.locator('.reading-paper'), aside=page.locator('.reading-notes');
  await expect(aside).toContainText('和附录对照');
  await expect(aside.getByRole('button',{name:'回到批注位置'})).toBeVisible();
  expect((await aside.boundingBox())!.x).toBeGreaterThan((await main.boundingBox())!.x+(await main.boundingBox())!.width-1);
  await expect(aside.getByRole('textbox')).toHaveCount(0);
});

test('共享笔记以文章显示，可切换版本、跳回原文而不写回', async ({page}) => {
  const writes=await visit(page,'notebook',true);
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  const reader=page.getByRole('article',{name:note.title});
  await expect(reader.getByRole('heading',{name:note.title})).toBeVisible();
  await expect(reader).toContainText(article);
  await expect(page.locator('.notebook-pane').getByRole('textbox')).toHaveCount(0);
  await expect(page.locator('.notebook-block-actions')).toHaveCount(0);
  await page.getByLabel('修订版本').selectOption('1');
  await expect(page.getByRole('article').getByRole('heading',{name:'上一版检索记录'})).toBeVisible();
  await page.getByRole('button',{name:/笔记来源.*打开原文/}).click();
  await expect(page.getByText(sample,{exact:true})).toBeVisible();
  expect(writes).toEqual([]);
});

test('可预览未保存的笔记块，保留原文、顺序和来源，切回编辑不写入', async ({page}) => {
  const writes = await visit(page,'notebook',false);
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  const original = '**平方** $n^2$';
  const body = page.getByRole('textbox',{name:/^第 1 块/});
  await body.fill(original);
  await page.getByRole('button',{name:'添加笔记块'}).click();
  await page.getByRole('textbox',{name:/^第 2 块/}).fill('```js\nconst n = 2;\n```');
  await page.getByRole('button',{name:'预览笔记'}).click();
  const blocks = page.locator('.note-passage');
  await expect(blocks.first().locator('strong')).toHaveText('平方');
  await expect(blocks.first().locator('.katex')).toHaveCount(1);
  await expect(blocks.first().getByRole('button',{name:/笔记来源/})).toBeVisible();
  await expect(blocks.last().getByRole('button',{name:'复制代码'})).toBeVisible();
  await expect(blocks.last().getByRole('button',{name:/笔记来源/})).toHaveCount(0);
  await page.getByRole('button',{name:'继续编辑'}).click();
  await expect(body).toHaveValue(original);
  expect(writes).toEqual([]);
});

test('历史笔记的数学公式按原版内容显示，正文和来源不能编辑', async ({page}) => {
  const writes = await visit(page,'notebook',false);
  await page.route('**/notes/note1?revision=1', r => r.fulfill({json:{
    ...note, revision:1, blocks:[{text:'## 旧版\n\n\\[x+y\\]', source:pointer}],
  }}));
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  await page.getByLabel('修订版本').selectOption('1');
  const reader = page.getByRole('article',{name:note.title});
  await expect(reader.getByRole('heading',{name:'旧版'})).toBeVisible();
  await expect(reader.locator('.katex-display')).toHaveCount(1);
  await expect(reader.getByRole('button',{name:/笔记来源/})).toBeVisible();
  await expect(page.getByRole('button',{name:/继续编辑|保存笔记/})).toHaveCount(0);
  expect(writes).toEqual([]);
});

test('可编辑的当前版本仍能保存，历史版本只读', async ({page}) => {
  const writes=await visit(page,'notebook',false);
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  await page.getByLabel('修订版本').selectOption('1');
  await expect(page.getByRole('heading',{name:'上一版检索记录'})).toBeVisible();
  await expect(page.getByRole('button',{name:'保存笔记'})).toHaveCount(0);
  await page.getByLabel('修订版本').selectOption('2');
  await page.getByLabel('标题',{exact:true}).fill('新的笔记标题');
  await page.getByRole('textbox',{name:/^第 1 块/}).fill('已核对来源。');
  await page.getByRole('button',{name:'保存笔记'}).click();
  await expect(page.getByLabel('修订版本')).toHaveValue('3');
  expect(writes).toContain('PUT /api/projects/test/notes/note1');
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption('');
  await expect(page.getByLabel('标题',{exact:true})).toHaveValue('');
});

test('修改正文后取消切换修订版本，保留当前版本和草稿', async ({page}) => {
  const writes = await visit(page,'notebook',false);
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  const body = page.getByRole('textbox',{name:/^第 1 块/});
  await body.fill('尚未保存的正文');
  const prompts: string[] = [];
  page.on('dialog', async dialog => {
    prompts.push(dialog.type());
    await dialog.dismiss();
  });
  await page.getByLabel('修订版本').selectOption('1');
  expect(prompts).toEqual(['confirm']);
  await expect(page.getByLabel('修订版本')).toHaveValue('2');
  await expect(body).toHaveValue('尚未保存的正文');
  expect(writes).toEqual([]);
});

test('修改标题后确认放弃草稿才能查看历史版本，返回最新版不再提示', async ({page}) => {
  const writes = await visit(page,'notebook',false);
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  const title = page.getByLabel('标题',{exact:true});
  await title.fill('临时标题');
  const prompts: string[] = [];
  page.on('dialog', async dialog => {
    prompts.push(dialog.message());
    await dialog.accept();
  });
  await page.getByLabel('修订版本').selectOption('1');
  await expect(page.getByRole('heading',{name:'上一版检索记录'})).toBeVisible();
  await page.getByLabel('修订版本').selectOption('2');
  await expect(title).toHaveValue(note.title);
  expect(prompts).toEqual([expect.stringContaining('未保存')]);
  expect(writes).toEqual([]);
});

test('新建笔记切换到已保存页时，取消保留草稿，确认才切换', async ({page}) => {
  const writes = await visit(page,'notebook',false);
  const picker = page.getByRole('combobox',{name:/^笔记页/});
  const body = page.getByRole('textbox',{name:/^第 1 块/});
  await body.fill('新笔记的草稿');
  page.once('dialog', dialog => dialog.dismiss());
  await picker.selectOption(note.id);
  await expect(picker).toHaveValue('');
  await expect(body).toHaveValue('新笔记的草稿');
  page.once('dialog', dialog => dialog.accept());
  await picker.selectOption(note.id);
  await expect(picker).toHaveValue(note.id);
  await expect(body).toHaveValue(article);
  expect(writes).toEqual([]);
});

test('手机笔记保持正文换行，标题与引用可见且不横向溢出', async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await visit(page,'notebook',true);
  await page.getByRole('combobox',{name:/^笔记页/}).selectOption(note.id);
  const doc = page.getByRole('article',{name:note.title});
  await expect(doc.getByRole('heading')).toBeInViewport();
  await expect(doc.locator('.note-passage p')).toHaveCSS('white-space','pre-wrap');
  await expect(doc.getByRole('button',{name:/笔记来源/})).toBeInViewport();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
