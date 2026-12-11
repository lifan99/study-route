import { expect, test } from '@playwright/test';

test('根据后端能力导入，按版本返回 Word 段落，照片识别只在手动操作后运行', async ({ page }) => {
  const project = { id: 'p', title: '实验', goal: '说明观察结果' };
  const word = { id: 'w', version: 'new', name: '观察.docx', format: 'docx', pages: 2 };
  const photo = { id: 'i', version: 'image', name: '黑板.jpg', format: 'photo', pages: 1 };
  const loc = { kind: 'paragraph', unit: 2, label: '第 2 段' };
  const cite = { material_id: 'w', version: 'old', passage_id: 'old-block', page: 2, name: word.name,
    locator: loc, parser_version: 'docx-1', kind: 'text', quote: '方向改变。' };
  const turn = { id:'t', submission_id:'s', state:'completed', answer:'举例', text:'看讲义',
    status:'unconfirmed', help_kind:'key_hint', delivery:'delivered', citations:[cite] };
  let ocr = '';
  let policy = 0;
  await page.route(/^http:\/\/127\.0\.0\.1:4183\/api\//, (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const json = (body: unknown) => route.fulfill({ json: body });
    if (path === '/api/material-formats') {
      policy++;
      return policy === 1 ? route.fulfill({status:503, json:{detail:'清单暂不可用'}})
        : json({extensions:['.pdf','.docx','.jpg'], previews:{pdf:'pdf',docx:'structure',photo:'image'}});
    }
    if (path.endsWith('/status')) return json({model_configured:true});
    if (path.endsWith('/projects')) return json([project]);
    if (path.endsWith('/materials')) return json([word,photo]);
    if (path.endsWith('/quality')) return json({total:1, issues:[{kind:'image', page:1, box:null}]});
    if (path.endsWith('/image/ocr')) { ocr = url.search; return json({text:'试读结果'}); }
    if (path.endsWith('/image')) return route.fulfill({contentType:'image/png', body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/atEAAAAASUVORK5CYII=','base64')});
    if (path === '/api/projects/p') return json({
      project, objective: {id: 'goal', goal: project.goal}, study_state: 'awaiting_answer', in_reply_to: turn.id,
      stage: 'initial', prompt: project.goal, turns: [turn],
    });
    return route.fulfill({ status: 404 });
  });
  await page.goto('/#/projects/p/study');
  const upload = page.getByLabel('导入学习材料');
  await expect(upload).toBeDisabled();
  await page.getByRole('button',{name:'重新获取格式'}).click();
  await expect(upload).toHaveAttribute('accept','.pdf,.docx,.jpg');
  await expect(upload).toBeEnabled();
  const source = page.getByRole('link',{name:'观察.docx · 第 2 段'});
  await expect(source).toHaveAttribute('href',/versions\/old\/units\/2\/view\?parser=docx-1&passage_id=old-block#p-old-block$/);
  const row=page.locator('.material-list li').filter({hasText:'黑板.jpg'});
  await expect(page.getByRole('link',{name:'阅读材料结构'})).toHaveCount(1);
  await row.getByRole('button',{name:'查看解析情况'}).click();
  await expect(row.getByRole('link',{name:'查看原位置'})).toHaveAttribute('href',/versions\/image\/image$/);
  await row.getByRole('button',{name:'选择图片区域'}).click();
  await expect(row.getByRole('img',{name:'黑板.jpg'})).toBeVisible();
  await row.getByLabel('左边界（%）').fill('25');
  expect(ocr).toBe('');
  await row.getByRole('button',{name:'识别所选区域文字'}).click();
  await expect(row.getByText('试读结果')).toBeVisible();
  expect(new URLSearchParams(ocr).get('left')).toBe('0.25');
});
