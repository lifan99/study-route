// Exercise the actual student workbench, binary readers, retrieval and pinned source views.
import assert from "node:assert/strict";
import { join } from "node:path";
import { submitExplanation } from "./study-run.mjs";
import { openNewProject } from "./ui-fixture.mjs";

export async function verifyMaterials(page, samples, expect) {
  await openNewProject(page, expect);
  await page.getByLabel('工作区名称').fill('讲义和课件');
  await page.getByLabel('学习目标').fill('解释汽车转弯时速度的方向，以及第3张的转弯例子');
  await page.getByRole("button", {name:"创建项目", exact:true}).click();
  await page.getByRole("link", { name: "引导学习", exact: true }).click();
  await page.getByRole("navigation", { name: "引导学习分区" }).getByRole("link", { name: "路径与复习", exact: true }).click();
  await page.getByRole("link", { name: "开始学习", exact: true }).click();
  const upload = page.getByLabel("导入学习材料");
  for (const filename of ["direction.docx","curve.pptx"]) {
    await expect(upload).toBeEnabled();
    await upload.setInputFiles(join(samples,filename));
    await expect(page.getByRole("checkbox", {name:filename})).toBeChecked();
  }
  await page.getByLabel("我的解释").fill("请给我 direction 的定义和第3张的转弯例子。");
  const turn = await submitExplanation(page, expect);
  assert.equal(turn.state,"completed", turn.error);
  assert.equal(turn.citations.length,2);
  const sources = page.locator(".sources");
  for (const [filename,quote] of [["direction.docx","汽车转弯时速度的方向改变。"],["curve.pptx","第3张的转弯例子"]]) {
    const link = sources.getByRole("link",{name: new RegExp(filename)});
    await expect(link).toBeVisible();
    await link.click();
    const panel = page.getByRole("dialog", {name: "原文预览"});
    const view = panel.frameLocator("iframe");
    await expect(view.locator('[aria-current="location"]')).toContainText(quote);
    await expect(view.getByRole("link",{name:"下载同版原件"})).toBeVisible();
    await panel.getByRole("button", {name: "关闭原文预览"}).click();
  }
  const ppt = page.locator('.material-list > li').filter({hasText:'curve.pptx'});
  await ppt.getByRole("button",{name:"查看解析情况"}).click();
  const gap = ppt.locator(".quality-list a").first();
  await expect(gap).toHaveAttribute("href", /\/units\/2\/view/);
  const popup = page.waitForEvent("popup");
  await gap.click();
  const issue = await popup;
  await expect(issue.locator('[aria-current="location"]')).toContainText("图像");
  await issue.close();
  console.log("Mixed Office workbench: imported DOCX/PPTX; verified two exact source links and the unparsed slide image.");
}
