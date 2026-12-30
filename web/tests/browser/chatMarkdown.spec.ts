import { expect, test, type Page } from '@playwright/test';

async function openAnswer(page: Page, text: string) {
  const project = {id:'p', title:'课堂', goal:'复习'};
  const answer = {
    id:'saved', request_id:'task', prompt:'**题目** $x$', state:'completed', text,
    sources:[], web_sources:[], editions:{}, clarifications:[], notice:'', engine:2, can_link:false,
  };
  await page.route('/api/**', route => {
    const path = new URL(route.request().url()).pathname;
    const json = (value: unknown) => route.fulfill({json:value});
    if (path === '/api/status') return json({chat_model_configured:true});
    if (path === '/api/projects') return json([project]);
    if (path === '/api/projects/p') return json({project, objective:{id:'goal'}, turns:[]});
    if (path.endsWith('/chats')) return json({sessions:[{session_id:'s',title:'课堂'}],before:null});
    if (path.endsWith('/chats/s')) return json({messages:[answer],before:null,modern:true,can_send:true});
    if (path.endsWith('/tasks')) return json({tasks:[]});
    if (path.endsWith('/capabilities')) return json([{name:'chat',enabled:true,tools:[]}]);
    if (path.endsWith('/chat-recipient')) return json({enabled:true,recipient:'本地',revision:'r1'});
    if (path.endsWith('/library-access')) return json({home:false,library_ids:[],libraries:[],default_library_ids:[]});
    if (path.includes('/chat-library-selection/')) return json({mode:'none',library_ids:[]});
    return json([]);
  });
  await page.goto('/#/projects/p/chat?session=s');
  const message = page.locator('#chat-message-saved');
  await expect(message.locator('h3.verbatim')).toHaveText(answer.prompt);
  return message.locator('.chat-answer');
}

test('回答显示标题、重点、代码、表格和列表，问题仍显示原文', async ({page}) => {
  const answer = await openAnswer(page, [
    '# 向量数据库是什么', '', '**相似程度**和 `id = 42` 分属不同查询。', '',
    '## 查询方式', '', '- 关键词', '- 向量', '', '> 对照', '',
    '| 方法 | 结果 |', '| --- | ---: |', '| 向量 | 前 k 条 |',
  ].join('\n'));
  await expect(answer.getByRole('heading', {name:'向量数据库是什么'})).toBeVisible();
  await expect(answer.locator('strong')).toHaveText('相似程度');
  await expect(answer.locator('code')).toHaveText('id = 42');
  await expect(answer.locator('li')).toHaveText(['关键词','向量']);
  await expect(answer.locator('blockquote')).toHaveText('对照');
  await expect(answer.locator('table td')).toHaveText(['向量','前 k 条']);
});

test('行内和独立公式支持美元及 LaTeX 定界符，代码保持原样', async ({page}) => {
  const answer = await openAnswer(page, [
    String.raw`设 $x_i$，另有 \(\sqrt{y}\)。`, '',
    String.raw`\[\sum_{i=1}^n x_i\]`, '',
    '$$', String.raw`\frac{a}{b}`, '$$', '',
    '`$price$`', '', '```python', String.raw`print("\(x\) $z$")`, '```',
  ].join('\n'));
  await expect(answer.locator('.katex')).toHaveCount(4);
  await expect(answer.locator('.katex-display')).toHaveCount(2);
  await expect(answer.locator('math annotation')).toHaveText(['x_i','\\sqrt{y}','\\sum_{i=1}^n x_i','\\frac{a}{b}']);
  await expect(answer.locator('p code')).toHaveText('$price$');
  await expect(answer.locator('pre code')).toHaveText('print("\\(x\\) $z$")');
});

test('外部图片、原始 HTML 和公式命令不能发请求或冒充操作，坏公式旁的正文仍可读', async ({page}) => {
  const external:string[] = [];
  await page.route('https://example.invalid/**', r => { external.push(r.request().url());return r.abort(); });
  const answer = await openAnswer(page, [
    '![图片说明](https://example.invalid/pixel)', '',
    '<button>确认覆盖</button><img src="https://example.invalid/raw">', '',
    '[无效](javascript:noop) [站内](/api/status) [阅读](https://example.invalid/article)', '',
    String.raw`$\includegraphics{https://example.invalid/math}$`, '',
    String.raw`$\frac{1}{$ 仍能读到这行。`,
  ].join('\n'));
  await expect(answer).toContainText('仍能读到这行');
  await expect(answer.locator('button, img, iframe, script')).toHaveCount(0);
  await expect(answer.locator('a')).toHaveCount(1);
  await expect(answer.locator('a')).toHaveAttribute('rel', /noreferrer/);
  await expect(answer.locator('.katex-error')).toContainText('\\frac');
  expect(external).toEqual([]);
});

test('手机上的长公式、代码和宽表不会把对话撑出屏幕', async ({page}) => {
  await page.setViewportSize({width:375,height:760});
  const answer = await openAnswer(page, [
    '$$', 'x_1+'.repeat(32)+'x_n', '$$', '',
    '行内 $\\frac{' + 'q'.repeat(80) + '}{123}$。', '',
    '```', 'long_line_'.repeat(20), '```', '',
    '| 参数一 | 参数二 | 参数三 | 参数四 | 参数五 | 参数六 |',
    '| --- | --- | --- | --- | --- | --- |', '| 1 | 2 | 3 | 4 | 5 | 6 |',
  ].join('\n'));
  await expect(answer.locator('.katex-display')).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(answer.locator('p > .katex')).toBeVisible();
  expect(await answer.locator('p > .katex').evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true);
  expect(await answer.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(await answer.locator('pre, .katex-display').evaluateAll(els =>
    els.every(el => el.scrollWidth > el.clientWidth && getComputedStyle(el).overflowX === 'auto'))).toBe(true);
});

test('多行 LaTeX 公式保留每行内容，不影响同一段落前后的格式', async ({page}) => {
  const answer = await openAnswer(page, [
    '**余弦相似度**', String.raw`\[`, String.raw`\frac{x \cdot y}{\|x\|\|y\|}`, String.raw`\]`,
    '', String.raw`其中 \(x`, String.raw`+y\) 为向量和。`, '',
    '$$a^2 + b^2 = c^2$$',
  ].join('\n'));
  await expect(answer.locator('strong')).toHaveText('余弦相似度');
  await expect(answer.locator('.katex-display')).toHaveCount(2);
  await expect(answer.locator('math annotation')).toHaveText([
    String.raw`\frac{x \cdot y}{\|x\|\|y\|}`, 'x +y', 'a^2 + b^2 = c^2',
  ]);
  await expect(answer).toContainText('为向量和。');
});

test('代码块按声明的语言高亮，复制原文，不混入标签、按钮或另一块代码', async ({page, context}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const source = 'def show(x):\n    # 保留缩进\n    return "<b>" + x + " $i$"';
  const answer = await openAnswer(page, [
    '行内 `print()`', '', '```python', source, '```', '', '```unlisted', 'x < y && y > z', '```',
  ].join('\n'));
  const copy = answer.getByRole('button', {name:'复制代码'});
  await expect(copy).toHaveCount(2);
  await expect(answer.locator('pre').first().locator('.hljs-keyword').first()).toHaveText('def');
  await expect(answer.locator('pre').last().locator('span')).toHaveCount(0);
  await expect(answer.locator('b, .katex')).toHaveCount(0);
  await copy.first().click();
  await expect(answer.getByText('已复制', {exact:true})).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(source);
  await answer.getByRole('button').last().click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('x < y && y > z');
});

test('无剪贴板权限时保留代码供手动复制，未标注语言的代码也可用', async ({page}) => {
  await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', {value:undefined}));
  const answer = await openAnswer(page, '```\n  a + b\n```');
  await answer.getByRole('button',{name:'复制代码'}).click();
  await expect(answer).toContainText('手动复制');
  await expect(answer).not.toContainText('已复制');
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe('  a + b');
});
