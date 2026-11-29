import { expect, test, type Page } from '@playwright/test';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const binding = JSON.parse(readFileSync(process.env.DISPATCH_BATCH4_BINDING || '', 'utf8')) as {
  backend_url: string;
  token: string;
  workspace: string;
  pool_id: string;
  clauses_file: string;
  other_workspace: string;
};

const headers = {
  Authorization: `Bearer ${binding.token}`,
  'Content-Type': 'application/json',
};

function column(page: Page, name: string) {
  return page.locator(`[data-ledger-column="${name}"]`);
}

async function api(page: Page, method: string, path: string, body?: unknown) {
  const response = await page.request.fetch(`${binding.backend_url}${path}`, {
    method,
    headers,
    data: body,
  });
  const text = await response.text();
  let payload: any = text;
  try {
    payload = JSON.parse(text);
  } catch {
    /* keep text */
  }
  return { status: response.status(), payload };
}

test('dispatch ledger follows claim, review, and independent QA without impersonation', async ({ page, context }) => {
  const stamp = Date.now().toString();
  const marker = '2';
  const candidate = createHash('sha256').update(marker).digest('hex');
  const plan = {
    schema: 'engineering.work-plan.v1',
    project: 'batch4-ledger',
    pm: {
      goal: `验收只认独立审查 ${stamp}`,
      materials: ['value.txt'],
      completion_criteria: [{ id: 'value', statement: 'The artifact contains 2.' }],
    },
    tasks: [
      {
        id: 'integrate-creator',
        package: 'creator',
        kind: 'integration',
        deliverable: '同一版产物',
        inputs: [],
        outputs: ['product'],
        depends_on: [],
        write_boundary: 'integrate-creator',
        exclusive_resources: [],
      },
      {
        id: 'accept-product',
        package: 'creator',
        kind: 'acceptance',
        deliverable: '客户路径验收',
        inputs: ['product'],
        outputs: ['verdict'],
        depends_on: ['integrate-creator'],
        write_boundary: 'accept-product',
        exclusive_resources: [],
        covers: ['value'],
      },
      {
        id: 'prep-check',
        package: 'creator',
        kind: 'verification',
        deliverable: '固定核对',
        inputs: [],
        outputs: ['note'],
        depends_on: [],
        write_boundary: 'prep-check',
        exclusive_resources: [],
      },
    ],
  };
  const published = await api(page, 'POST', '/v2/engineering/work-plans', {
    workspace: binding.workspace,
    request_key: `batch4-plan-${stamp}`,
    plan,
  });
  expect(published.status, JSON.stringify(published.payload)).toBe(200);
  const digest = published.payload.plan_sha256 as string;
  const url = `/dispatch?workspace=${encodeURIComponent(binding.workspace)}&token=${encodeURIComponent(binding.token)}&dispatch_source=live`;
  await page.goto(url);
  await expect(page.getByText('实时推送已连接')).toBeVisible();
  const versionButton = page.getByRole('button', { name: new RegExp(`batch4-plan-${stamp}`) });
  if (await versionButton.count()) await versionButton.click();
  await expect(column(page, '等待领取')).toContainText('integrate-creator');

  const revised = structuredClone(plan);
  revised.project = 'batch4-other';
  revised.tasks[0].id = 'other-revision';
  revised.tasks[1].depends_on = ['other-revision'];
  const second = await api(page, 'POST', '/v2/engineering/work-plans', {
    workspace: binding.workspace,
    request_key: `batch4-other-${stamp}`,
    plan: revised,
  });
  expect(second.status, JSON.stringify(second.payload)).toBe(200);
  await expect(page.getByRole('heading', { name: '请选择计划版本' })).toBeVisible();
  await expect(page.locator('body')).not.toContainText('other-revision');
  await page.getByRole('button', { name: new RegExp(`batch4-plan-${stamp}`) }).click();
  await expect(column(page, '等待领取')).toContainText('integrate-creator');
  await expect(page.getByRole('region', { name: '任务账本' })).not.toContainText('other-revision');

  const foreign = await context.newPage();
  await foreign.goto(
    `/dispatch?workspace=${encodeURIComponent(binding.other_workspace)}&token=${encodeURIComponent(binding.token)}&dispatch_source=live`,
  );
  await expect(foreign.locator('[data-ledger-column="等待领取"]')).toHaveCount(0);
  await expect(foreign.locator('body')).not.toContainText('integrate-creator');
  await foreign.close();

  let drop = false;
  let opened: { close: () => void } | null = null;
  await page.routeWebSocket(/\/v2\/ws\/runtime/, (ws) => {
    if (drop) {
      ws.close();
      return;
    }
    opened = ws;
    const server = ws.connectToServer();
    ws.onMessage((message) => server.send(message));
    server.onMessage((message) => ws.send(message));
    server.onClose(() => ws.close());
  });
  await page.reload();
  await expect(page.getByText('实时推送已连接')).toBeVisible();
  await page.getByRole('button', { name: new RegExp(`batch4-plan-${stamp}`) }).click();
  await expect(column(page, '等待领取')).toContainText('integrate-creator');

  const claimed = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/claims`, {
    workspace: binding.workspace,
    task_id: 'integrate-creator',
    agent_id: 'director-batch4',
    pool_id: binding.pool_id,
    attempt_id: 'integrate-1',
  });
  expect(claimed.status, JSON.stringify(claimed.payload)).toBe(200);
  await expect(column(page, '执行中')).toContainText('director-batch4');
  drop = true;
  opened?.close();
  await expect(page.getByText('实时推送未连接')).toBeVisible();
  await expect(column(page, '执行中')).toContainText('integrate-creator');
  await expect(column(page, '已闭合')).not.toContainText('integrate-creator');
  drop = false;
  await page.reload();
  await expect(page.getByText('实时推送已连接')).toBeVisible();
  await page.getByRole('button', { name: new RegExp(`batch4-plan-${stamp}`) }).click();
  await expect(column(page, '执行中')).toContainText('director-batch4');

  const submitted = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/integrate-1/submission`, {
    workspace: binding.workspace,
    candidate_sha256: candidate,
    evidence: [{ kind: 'artifact', ref: 'workspace:value.txt' }],
  });
  expect(submitted.status, JSON.stringify(submitted.payload)).toBe(200);
  await expect(column(page, '等待审核')).toContainText('integrate-creator');
  const integrated = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/integrate-1/verdict`, {
    workspace: binding.workspace,
    approved: true,
  });
  expect(integrated.status, JSON.stringify(integrated.payload)).toBe(200);
  await expect(column(page, '已闭合')).toContainText('integrate-creator');
  await expect(column(page, '等待领取')).toContainText('accept-product');

  // Counter-example A: a verdict that names a candidate other than the accepted
  // integration candidate cannot close the product. The task stays rejected, the
  // ledger keeps it out of the four columns, and the console shows the same reason.
  const stale = createHash('sha256').update('1').digest('hex');
  const staleClaim = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/claims`, {
    workspace: binding.workspace,
    task_id: 'accept-product',
    agent_id: 'director-batch4',
    pool_id: binding.pool_id,
    attempt_id: 'accept-stale',
  });
  expect(staleClaim.status, JSON.stringify(staleClaim.payload)).toBe(200);
  const staleSubmit = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/accept-stale/submission`, {
    workspace: binding.workspace,
    candidate_sha256: stale,
    evidence: [{ kind: 'artifact', ref: 'workspace:value.txt' }],
  });
  expect(staleSubmit.status, JSON.stringify(staleSubmit.payload)).toBe(200);
  const staleVerdict = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/accept-stale/verdict`, {
    workspace: binding.workspace,
    approved: true,
    reviewed_candidate_sha256: candidate,
  });
  expect(staleVerdict.status, JSON.stringify(staleVerdict.payload)).toBe(200);
  expect(staleVerdict.payload?.reason).toBe('version_mismatch');
  const ledgerSection = page.locator('section[aria-label="任务账本"]');
  await expect(ledgerSection.locator('h3', { hasText: '未进入这四列' })).toBeVisible();
  await expect(ledgerSection).toContainText('旧候选不能关闭产品');
  const waitingList = page.getByRole('heading', { name: '在等谁' }).locator('xpath=following-sibling::ul');
  await expect(waitingList).toContainText('accept-product');
  await expect(waitingList).toContainText('旧候选不能关闭产品');
  const reopenedStale = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/tasks/accept-product/reopen`, {
    workspace: binding.workspace,
  });
  expect(reopenedStale.status, JSON.stringify(reopenedStale.payload)).toBe(200);
  await expect(column(page, '等待领取')).toContainText('accept-product');

  // Counter-example B: a placeholder declaration cannot close the product either.
  const placeholderClaim = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/claims`, {
    workspace: binding.workspace,
    task_id: 'accept-product',
    agent_id: 'director-batch4',
    pool_id: binding.pool_id,
    attempt_id: 'accept-placeholder',
  });
  expect(placeholderClaim.status, JSON.stringify(placeholderClaim.payload)).toBe(200);
  const placeholderSubmit = await api(
    page,
    'POST',
    `/v2/engineering/work-plans/${digest}/attempts/accept-placeholder/submission`,
    {
      workspace: binding.workspace,
      candidate_sha256: candidate,
      evidence: [{ kind: 'observation', ref: 'declaration' }],
    },
  );
  expect(placeholderSubmit.status, JSON.stringify(placeholderSubmit.payload)).toBe(200);
  const placeholderVerdict = await api(
    page,
    'POST',
    `/v2/engineering/work-plans/${digest}/attempts/accept-placeholder/verdict`,
    { workspace: binding.workspace, approved: true },
  );
  expect(placeholderVerdict.status, JSON.stringify(placeholderVerdict.payload)).toBe(200);
  expect(placeholderVerdict.payload?.reason).toBe('insufficient_evidence');
  await expect(ledgerSection).toContainText('占位声明不能关闭产品');
  await expect(waitingList).toContainText('占位声明不能关闭产品');
  const reopenedPlaceholder = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/tasks/accept-product/reopen`, {
    workspace: binding.workspace,
  });
  expect(reopenedPlaceholder.status, JSON.stringify(reopenedPlaceholder.payload)).toBe(200);
  await expect(column(page, '等待领取')).toContainText('accept-product');

  const acceptClaim = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/claims`, {
    workspace: binding.workspace,
    task_id: 'accept-product',
    agent_id: 'director-batch4',
    pool_id: binding.pool_id,
    attempt_id: 'accept-1',
  });
  expect(acceptClaim.status, JSON.stringify(acceptClaim.payload)).toBe(200);
  const acceptSubmit = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/accept-1/submission`, {
    workspace: binding.workspace,
    candidate_sha256: candidate,
    evidence: [{ kind: 'artifact', ref: 'workspace:value.txt' }],
  });
  expect(acceptSubmit.status, JSON.stringify(acceptSubmit.payload)).toBe(200);
  await expect(column(page, '等待审核')).toContainText('accept-product');
  const operator = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/accept-1/verdict`, {
    workspace: binding.workspace,
    approved: true,
    findings: [{ criterion_id: 'value', deed_ref: 'workspace:value.txt' }],
  });
  expect(operator.status, JSON.stringify(operator.payload)).toBe(200);
  await expect(page.getByText('独立验收未证')).toBeVisible();
  await expect(column(page, '等待审核')).toContainText('操作者裁决不是独立验收');
  await expect(column(page, '已闭合')).not.toContainText('accept-product');

  const prepared = await api(page, 'GET', `/v2/engineering/work-plans/${digest}/attempts/accept-1/qa-request?workspace=${encodeURIComponent(binding.workspace)}`);
  expect(prepared.status, JSON.stringify(prepared.payload)).toBe(200);
  const fs = await import('node:fs');
  fs.writeFileSync(
    binding.clauses_file,
    JSON.stringify({ clauses: prepared.payload.criteria, artifact: 'value.txt' }),
    'utf8',
  );

  const started = await api(page, 'POST', '/v2/engineering/runs', {
    workspace: binding.workspace,
    role: 'director',
    workflow: 'direct',
    instruction: prepared.payload.instruction,
    request_key: prepared.payload.request_key,
    required_checks: [
      "python3 -c \"from pathlib import Path; assert Path('value.txt').read_text(encoding='utf-8')=='2'\"",
    ],
  });
  expect(started.status, JSON.stringify(started.payload)).toBe(200);
  const sessionId = started.payload.session_id as string;
  let finished: any = null;
  for (let i = 0; i < 40; i += 1) {
    const observed = await api(page, 'GET', `/v2/engineering/runs/${sessionId}?workspace=${encodeURIComponent(binding.workspace)}`);
    finished = observed.payload;
    if (['completed', 'failed', 'cancelled', 'canceled'].includes(finished.status)) break;
    await page.waitForTimeout(1500);
  }
  expect(finished?.qa_verdict, JSON.stringify(finished)).toBe('approved');
  const bound = await api(page, 'POST', `/v2/engineering/work-plans/${digest}/attempts/accept-1/independent-qa`, {
    workspace: binding.workspace,
    session_id: sessionId,
  });
  expect(bound.status, JSON.stringify(bound.payload)).toBe(200);
  await expect(page.getByText('已独立接受')).toBeVisible();
  await expect(column(page, '已闭合')).toContainText('accept-product');
});
