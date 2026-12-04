import assert from 'node:assert/strict';

export async function completedStudyTurn(page, expect, projectUrl, runId) {
  let turn;
  await expect.poll(async () => {
    const response = await page.request.get(projectUrl);
    assert.equal(response.status(), 200);
    turn = (await response.json()).turns.find(item => item.id === runId);
    return turn?.state;
  }, { timeout: 120000 }).toBe('completed');
  return turn;
}

export async function submitExplanation(page, expect) {
  const [accepted] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/runs/study') &&
      r.request().method() === 'POST'),
    page.getByRole('button', { name: '提交解释', exact: true }).click(),
  ]);
  assert.equal(accepted.status(), 202);
  const run = await accepted.json();
  assert.equal(run.kind, 'study');
  assert.ok(run.run_id);
  const projectUrl = accepted.url().slice(0, -'/runs/study'.length);
  return completedStudyTurn(page, expect, projectUrl, run.run_id);
}
